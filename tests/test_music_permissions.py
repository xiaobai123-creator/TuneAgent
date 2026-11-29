from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.events import EventKind
from tuneagent.agent.llm_client import LLMCompletion, ToolCall
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.cleaning.models import Song, fee_category, fee_label
from tuneagent.platforms.base import AdapterError
from tuneagent.platforms.real_download import (
    CookieExpiredError,
    MissingCredentialsError,
    RealDownloadError,
    RealDownloadResult,
    SongAccessResult,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class FakeAccessDownloader:
    def __init__(self, accessible_ids: set[int] | None = None) -> None:
        self.accessible_ids = accessible_ids
        self.checked_ids: list[int] = []

    def check_song_access(
        self,
        song_ids: list[int],
    ) -> tuple[SongAccessResult, ...]:
        self.checked_ids = list(song_ids)
        allowed = (
            set(song_ids)
            if self.accessible_ids is None
            else self.accessible_ids
        )
        return tuple(
            SongAccessResult(
                song_id=song_id,
                accessible=song_id in allowed,
                status="accessible" if song_id in allowed else "restricted",
                message=(
                    "当前账号标准音质可下载"
                    if song_id in allowed
                    else "歌曲无可用地址（code=-110）"
                ),
                code=200 if song_id in allowed else -110,
                fee=0 if song_id in allowed else 1,
            )
            for song_id in song_ids
        )


class FakeNeteaseAdapter:
    def __init__(self, song_count: int = 15) -> None:
        self.song_count = song_count

    def search(
        self,
        keyword: str,
        sort_by: str,
        limit: int,
    ) -> list[Song]:
        del keyword, sort_by
        count = min(limit, self.song_count)
        return [
            Song(
                platform="netease",
                id=index,
                title=f"歌曲 {index}",
                artists=("测试歌手",),
                album="测试专辑",
                duration_ms=180_000,
                fee=0,
            )
            for index in range(1, count + 1)
        ]


class MultiDownloadLLM:
    def __init__(self) -> None:
        self.calls = 0
        self.expected_ids: list[int] = []

    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="deepseek")

    def has_any_api_key(self) -> bool:
        return True

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        on_switch: Any = None,
    ) -> LLMCompletion:
        del tools, on_switch
        self.calls += 1
        tool_messages = [
            message
            for message in messages
            if message.get("role") == "tool"
        ]
        if self.calls == 1:
            return LLMCompletion(
                content="",
                tool_calls=(
                    ToolCall(
                        id="search-1",
                        name="search_music",
                        arguments_json=json.dumps(
                            {
                                "keyword": "国风",
                                "sort_by": "hot",
                                "limit": 8,
                                "platform": "netease",
                                "availability": "all",
                            }
                        ),
                    ),
                ),
                model_name="deepseek",
            )
        if self.calls == 2:
            search_content = json.loads(tool_messages[0]["content"])
            songs = search_content["songs"]
            self.expected_ids = [songs[3]["id"], songs[7]["id"]]
            return LLMCompletion(
                content="",
                tool_calls=tuple(
                    ToolCall(
                        id=f"download-{index}",
                        name="download_song",
                        arguments_json=json.dumps({"song_id": song_id}),
                    )
                    for index, song_id in enumerate(self.expected_ids, start=1)
                ),
                model_name="deepseek",
            )

        download_results = [
            json.loads(message["content"])
            for message in tool_messages[1:]
        ]
        return LLMCompletion(
            content=(
                f"下载结果：第4条{'成功' if download_results[0]['ok'] else '失败'}，"
                f"第8条{'成功' if download_results[1]['ok'] else '失败'}。"
            ),
            tool_calls=(),
            model_name="deepseek",
        )


class MultiSongDownloader:
    def __init__(self, restricted_song_id: int) -> None:
        self.restricted_song_id = restricted_song_id
        self.downloaded_ids: list[int] = []

    def check_login(self) -> None:
        return None

    def download(
        self,
        song_id: int,
        dest_dir: str | Path,
        *,
        overwrite: bool = False,
        progress_callback: Any = None,
    ) -> RealDownloadResult:
        del dest_dir, overwrite
        self.downloaded_ids.append(song_id)
        if progress_callback:
            progress_callback(100, 100)
        if song_id == self.restricted_song_id:
            raise RealDownloadError(
                f"歌曲 {song_id} 无可用地址（code=-110）"
            )
        root = Path(tempfile.gettempdir())
        return RealDownloadResult(
            song_id=song_id,
            path=root / f"netease-{song_id}-standard.mp3",
            manifest_path=root / f"netease-{song_id}-standard.mp3.json",
            quality="standard",
            size_bytes=100,
            sha256="test-sha256",
        )


class MusicPermissionTests(unittest.TestCase):
    def test_fee_labels_cover_free_vip_paid_restricted_unknown(self) -> None:
        self.assertEqual(fee_label(0), "免费")
        self.assertEqual(fee_label(1), "VIP 歌曲")
        self.assertEqual(fee_label(4), "付费专辑")
        self.assertEqual(fee_label(8), "VIP/版权受限")
        self.assertEqual(fee_label(None), "权限未知")
        self.assertEqual(fee_category(0), "free")
        self.assertEqual(fee_category(1), "vip")
        self.assertEqual(fee_category(4), "paid_album")
        self.assertEqual(fee_category(None), "unknown")

    def test_default_all_keeps_vip_and_does_not_check_permission(self) -> None:
        def unexpected_downloader() -> FakeAccessDownloader:
            raise AssertionError("default search must not check account access")

        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="mock",
            downloader_factory=unexpected_downloader,
        )
        result = tools.search_music(
            "国风",
            "hot",
            15,
            prefer_mock=True,
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.availability, "all")
        self.assertEqual(result.permission_status, "not_checked")
        self.assertTrue(any(song.fee != 0 for song in result.songs))
        self.assertEqual(result.report.permission_unknown_count, len(result.songs))

    def test_free_search_keeps_only_zero_fee_tracks(self) -> None:
        tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
        result = tools.search_music(
            "国风",
            "hot",
            15,
            availability="free",
            prefer_mock=True,
        )

        self.assertTrue(result.ok)
        self.assertTrue(result.songs)
        self.assertTrue(all(song.fee == 0 for song in result.songs))

    def test_playable_filters_by_current_account_access(self) -> None:
        allowed_ids = {2}
        access_downloader = FakeAccessDownloader(allowed_ids)
        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="netease",
            downloader_factory=lambda: access_downloader,
        )

        with patch.object(
            tools,
            "_search_adapter",
            return_value=(FakeNeteaseAdapter(), "netease", ""),
        ):
            result = tools.search_music(
                "国风",
                "hot",
                3,
                availability="playable",
            )

        self.assertTrue(result.ok)
        self.assertEqual(result.permission_status, "checked")
        self.assertEqual({song.id for song in result.songs}, allowed_ids)
        self.assertTrue(access_downloader.checked_ids)
        payload_song = result.to_tool_content()["songs"][0]
        self.assertEqual(payload_song["permission_status"], "accessible")
        self.assertEqual(payload_song["permission_label"], "当前账号可下载")

    def test_playable_without_cookie_is_explicitly_not_checked(self) -> None:
        def missing_cookie() -> FakeAccessDownloader:
            raise MissingCredentialsError("Cookie 文件不存在")

        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="netease",
            downloader_factory=missing_cookie,
        )
        with patch.object(
            tools,
            "_search_adapter",
            return_value=(FakeNeteaseAdapter(), "netease", ""),
        ):
            result = tools.search_music(
                "国风",
                "hot",
                3,
                availability="playable",
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.songs, ())
        self.assertEqual(result.permission_status, "not_logged_in")
        self.assertIn("无法检测当前账号权限", result.error)
        self.assertGreater(result.report.permission_unknown_count, 0)

    def test_mock_fallback_never_calls_real_permission_check(self) -> None:
        def unexpected_downloader() -> FakeAccessDownloader:
            raise AssertionError("Mock fallback must not check real account")

        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="auto",
            downloader_factory=unexpected_downloader,
        )
        with patch(
            "tuneagent.agent.tool_executor.NeteaseAdapter.search",
            side_effect=AdapterError("real search unavailable"),
        ):
            result = tools.search_music(
                "国风",
                "hot",
                5,
                availability="playable",
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.source, "netease-mock")
        self.assertEqual(result.permission_status, "not_supported")
        self.assertEqual(result.error, "Mock 数据不支持账号权限检测")
        self.assertIn("真实搜索失败", result.fallback_reason)
        self.assertEqual(result.songs, ())

    def test_playable_checks_at_most_first_ten_candidates(self) -> None:
        access_downloader = FakeAccessDownloader()
        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="netease",
            downloader_factory=lambda: access_downloader,
        )
        with patch.object(
            tools,
            "_search_adapter",
            return_value=(FakeNeteaseAdapter(), "netease", ""),
        ):
            result = tools.search_music(
                "国风",
                "hot",
                5,
                availability="playable",
            )

        self.assertTrue(result.ok)
        self.assertEqual(len(access_downloader.checked_ids), 10)
        self.assertEqual(access_downloader.checked_ids, list(range(1, 11)))
        self.assertEqual(result.report.permission_checked_count, 10)

    def test_playable_with_expired_cookie_is_not_treated_as_filtered(self) -> None:
        class ExpiredAccessDownloader(FakeAccessDownloader):
            def check_song_access(
                self,
                song_ids: list[int],
            ) -> tuple[SongAccessResult, ...]:
                del song_ids
                raise CookieExpiredError("Cookie 已失效")

        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="netease",
            downloader_factory=lambda: ExpiredAccessDownloader(),
        )
        with patch.object(
            tools,
            "_search_adapter",
            return_value=(FakeNeteaseAdapter(), "netease", ""),
        ):
            result = tools.search_music(
                "国风",
                "hot",
                3,
                availability="playable",
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.songs, ())
        self.assertEqual(result.permission_status, "not_logged_in")

    def test_check_song_access_tool_returns_per_song_status(self) -> None:
        allowed_ids = {101}
        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="mock",
            downloader_factory=lambda: FakeAccessDownloader(allowed_ids),
        )

        result = tools.execute(
            "check_song_access",
            {"song_ids": [101, 202]},
        )

        self.assertTrue(result.ok)
        self.assertEqual(
            [item["accessible"] for item in result.content["results"]],
            [True, False],
        )
        self.assertEqual(result.content["results"][1]["code"], -110)

    def test_check_song_access_tool_without_cookie_returns_per_song_state(
        self,
    ) -> None:
        def missing_cookie() -> FakeAccessDownloader:
            raise MissingCredentialsError("Cookie 文件不存在")

        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="mock",
            downloader_factory=missing_cookie,
        )

        result = tools.execute(
            "check_song_access",
            {"song_ids": [101, 202]},
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.content["status"], "not_logged_in")
        self.assertEqual(
            [item["status"] for item in result.content["results"]],
            ["not_logged_in", "not_logged_in"],
        )
        self.assertTrue(
            all(
                item["accessible"] is None
                for item in result.content["results"]
            )
        )

    def test_check_song_access_tool_rejects_more_than_ten_songs(self) -> None:
        tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
        with self.assertRaisesRegex(ValueError, "1 到 10"):
            tools.check_song_access(list(range(1, 12)))

    def test_agent_downloads_each_requested_song_and_reports_failure(self) -> None:
        llm = MultiDownloadLLM()
        restricted_id = 0

        class ConfiguredDownloader(MultiSongDownloader):
            pass

        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="mock",
            downloader_factory=lambda: ConfiguredDownloader(restricted_id),
        )
        engine = AgentEngine(llm, tools, max_tool_rounds=4)
        confirmations: list[int] = []

        downloadable = ConfiguredDownloader(restricted_id)
        tools.downloader_factory = lambda: downloadable
        downloadable.restricted_song_id = -1
        result = engine.run_turn(
            "下载第4条和第8条",
            confirm_download=lambda song_id: confirmations.append(song_id)
            or True,
        )

        self.assertEqual(confirmations, llm.expected_ids)
        self.assertEqual(downloadable.downloaded_ids, llm.expected_ids)
        self.assertIn("第4条成功", result.final_text)
        self.assertIn("第8条成功", result.final_text)

        llm = MultiDownloadLLM()
        downloadable = ConfiguredDownloader(restricted_id)
        downloadable.restricted_song_id = -2
        tools = MusicToolExecutor(
            PROJECT_ROOT,
            adapter_mode="mock",
            downloader_factory=lambda: downloadable,
        )
        engine = AgentEngine(llm, tools, max_tool_rounds=4)
        confirmations = []
        original_download = downloadable.download

        def download_with_second_failure(
            song_id: int,
            dest_dir: str | Path,
            **kwargs: Any,
        ) -> RealDownloadResult:
            if song_id == llm.expected_ids[1]:
                downloadable.downloaded_ids.append(song_id)
                raise RealDownloadError("code=-110")
            return original_download(song_id, dest_dir, **kwargs)

        downloadable.download = download_with_second_failure  # type: ignore[method-assign]
        result = engine.run_turn(
            "下载第4条和第8条",
            confirm_download=lambda song_id: confirmations.append(song_id)
            or True,
        )

        self.assertEqual(confirmations, llm.expected_ids)
        self.assertIn("第4条成功", result.final_text)
        self.assertIn("第8条失败", result.final_text)


if __name__ == "__main__":
    unittest.main()
