from __future__ import annotations

import io
import json
import os
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

from tests.test_web_fetch import FakePlaywrightFactory, FakeResponse
from tuneagent.agent.engine import AgentEngine
from tuneagent.agent.image_inspect import fetch_image_safe
from tuneagent.agent.llm_client import LLMCompletion, ToolCall
from tuneagent.agent.research import (
    AgentLimits,
    WebResearchState,
)
from tuneagent.agent.tool_executor import MusicToolExecutor
from tuneagent.evidence import (
    SOURCE_TIERS,
    classify_evidence_source,
    search_snippet_evidence,
)
from tuneagent.platforms import web_fetch
from tuneagent.platforms.firecrawl_fetch import (
    FirecrawlConfig,
    firecrawl_runtime_context,
)
from tuneagent.platforms.web_auth import (
    load_web_auth_config,
)
from tuneagent.platforms.web_fetch import (
    _SafeRedirectHandler,
    fetch_web_safe,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"VISION-EVIDENCE-TEST"
)


class CapturingOpener:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.requests: list[Request] = []

    def open(
        self,
        request: Request,
        timeout: float | None = None,
    ) -> FakeResponse:
        del timeout
        self.requests.append(request)
        return self.response


def _headers(request: Request) -> dict[str, str]:
    return {
        str(key).casefold(): str(value)
        for key, value in request.header_items()
    }


def _fetched(
    url: str,
    *,
    title: str,
    content: str,
    access_mode: str = "anonymous",
    auth_profile: str = "",
) -> dict[str, object]:
    evidence = classify_evidence_source(
        url,
        title=title,
        content_type="text/html",
        transport="static",
        access_mode=access_mode,
        auth_profile=auth_profile,
    )
    return {
        "ok": True,
        "url": url,
        "final_url": url,
        "title": title,
        "content": content,
        "truncated": False,
        "content_type": "text/html",
        "renderer": "static",
        "metadata": {"evidence_source": evidence},
        "assets": [],
        "verified_asset_urls": [],
        "artifact": None,
    }


class ScriptedLLM:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls = 0
        self.snapshots: list[list[dict[str, object]]] = []

    @property
    def current_model(self) -> SimpleNamespace:
        return SimpleNamespace(name="deepseek-flash")

    def has_any_api_key(self) -> bool:
        return True

    def complete(self, messages, tools, *, on_switch=None):
        del on_switch
        self.calls += 1
        self.snapshots.append(
            [
                {
                    "role": item.get("role"),
                    "content": str(item.get("content") or ""),
                }
                for item in messages
            ]
        )
        return self.handler(self.calls, messages, tools)


def _completion(*calls: ToolCall, content: str = "") -> LLMCompletion:
    return LLMCompletion(
        content=content,
        tool_calls=tuple(calls),
        model_name="deepseek-flash",
    )


def _tool_call(
    call_id: str,
    name: str,
    arguments: dict[str, object],
) -> ToolCall:
    return ToolCall(
        id=call_id,
        name=name,
        arguments_json=json.dumps(arguments, ensure_ascii=False),
    )


def _tool_payloads(messages) -> list[dict]:
    payloads = []
    for message in messages:
        if message.get("role") != "tool":
            continue
        payload = json.loads(str(message.get("content") or "{}"))
        if isinstance(payload, dict):
            payloads.append(payload)
    return payloads


class WebAuthenticationTests(unittest.TestCase):
    def test_environment_cookies_enable_profiles_without_exposing_values(
        self,
    ) -> None:
        env = {
            "WEIBO_COOKIE": (
                "SUB=weibo-secret-1; SUBP=weibo-secret-2; "
                "Path=/; Domain=.weibo.com; HttpOnly; Secure"
            ),
            "DOUYIN_COOKIE": "sessionid=douyin-secret-3",
            "ZHIHU_COOKIE": "z_c0=zhihu-secret-4",
            "XIAOHONGSHU_COOKIE": "web_session=xhs-secret-5",
            "UNRELATED_COOKIE": "must-not-be-loaded",
        }
        config = load_web_auth_config(env)

        self.assertEqual(
            [profile.platform for profile in config.profiles],
            ["weibo", "douyin", "zhihu", "xiaohongshu"],
        )
        self.assertEqual(
            config.profiles[0].cookie_header,
            "SUB=weibo-secret-1; SUBP=weibo-secret-2",
        )
        self.assertEqual(
            config.profile_for_url("https://m.weibo.cn/detail/1").platform,
            "weibo",
        )
        self.assertEqual(
            config.profile_for_url("https://www.douyin.com/user/1").platform,
            "douyin",
        )
        self.assertIsNone(config.profile_for_url("http://weibo.com/1"))
        self.assertIsNone(
            config.profile_for_url("https://wx1.sinaimg.cn/a.png")
        )
        rendered = repr(config)
        for secret in (
            "weibo-secret-1",
            "weibo-secret-2",
            "douyin-secret-3",
            "zhihu-secret-4",
            "xhs-secret-5",
            "must-not-be-loaded",
        ):
            self.assertNotIn(secret, rendered)

        invalid = load_web_auth_config(
            {"WEIBO_COOKIE": "SUB=bad\r\nInjected: yes"}
        )
        self.assertEqual(invalid.profiles, ())

    def test_cookie_parser_skips_trailing_placeholder_segment(self) -> None:
        config = load_web_auth_config(
            {"WEIBO_COOKIE": "SUB=secret-a; SUBP=secret-b; ..."}
        )
        self.assertEqual(
            [profile.platform for profile in config.profiles],
            ["weibo"],
        )
        self.assertEqual(
            config.profiles[0].cookie_header,
            "SUB=secret-a; SUBP=secret-b",
        )

    def test_cookie_parser_skips_empty_value_fields(self) -> None:
        config = load_web_auth_config(
            {"ZHIHU_COOKIE": "z_c0=secret-1; d_c0=; _zap=; _xsrf="}
        )
        self.assertEqual(
            [profile.platform for profile in config.profiles],
            ["zhihu"],
        )
        self.assertEqual(
            config.profiles[0].cookie_header,
            "z_c0=secret-1",
        )

    def test_cookie_parser_rejects_all_empty_fields(self) -> None:
        config = load_web_auth_config(
            {"ZHIHU_COOKIE": "d_c0=; _zap=; _xsrf="}
        )
        self.assertEqual(config.profiles, ())

    def test_cookie_parser_rejects_bare_token_without_name(self) -> None:
        config = load_web_auth_config(
            {"ZHIHU_COOKIE": "2|1:0|10:1797927224|token-tail"}
        )
        self.assertEqual(config.profiles, ())

    def test_bilibili_and_kuaishou_cookies_enable_profiles(self) -> None:
        config = load_web_auth_config(
            {
                "BILIBILI_COOKIE": "SESSDATA=bili-secret; bili_jct=bili-jct",
                "KUAISHOU_COOKIE": "did=ks-secret",
            }
        )
        self.assertEqual(
            [profile.platform for profile in config.profiles],
            ["bilibili", "kuaishou"],
        )
        self.assertEqual(
            config.profile_for_url(
                "https://www.bilibili.com/video/BV1xx"
            ).platform,
            "bilibili",
        )
        self.assertEqual(
            config.profile_for_url(
                "https://www.kuaishou.com/profile/abc"
            ).platform,
            "kuaishou",
        )
        self.assertIsNone(config.profile_for_url("http://bilibili.com/video/1"))

    def test_auth_cookie_is_sent_only_to_matching_https_hosts(self) -> None:
        cookie = "SUB=weibo-secret-1; SUBP=weibo-secret-2"
        page = FakeResponse(
            (
                "<html><body><article>"
                "This public post body is deliberately longer than eighty "
                "characters so it becomes accepted web evidence without "
                "depending on a real external website."
                "</article></body></html>"
            ).encode("utf-8"),
            final_url="https://weibo.com/2/detail/123",
        )
        opener = CapturingOpener(page)
        with (
            patch.dict(os.environ, {"WEIBO_COOKIE": cookie}, clear=True),
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch.urllib.request.build_opener",
                return_value=opener,
            ),
        ):
            result, error = fetch_web_safe(
                "https://weibo.com/2/detail/123"
            )
            other_opener = CapturingOpener(
                FakeResponse(
                    b"<html><body><article>" + b"Other public text. " * 8
                    + b"</article></body></html>",
                    final_url="https://example.com/public",
                )
            )
            with patch(
                "tuneagent.platforms.web_fetch.urllib.request.build_opener",
                return_value=other_opener,
            ):
                other_result, other_error = fetch_web_safe(
                    "https://example.com/public"
                )

        self.assertEqual(error, "")
        assert result is not None
        self.assertEqual(
            _headers(opener.requests[0]).get("cookie"),
            cookie,
        )
        evidence = result["metadata"]["evidence_source"]
        self.assertEqual(evidence["class"], "official_origin")
        self.assertEqual(evidence["tier"], 1)
        self.assertEqual(evidence["access_mode"], "authenticated")
        self.assertEqual(evidence["auth_profile"], "weibo")
        self.assertEqual(evidence["transport"], "static")
        self.assertNotIn("weibo-secret", json.dumps(result))

        self.assertEqual(other_error, "")
        assert other_result is not None
        self.assertNotIn(
            "cookie",
            _headers(other_opener.requests[0]),
        )
        other_evidence = other_result["metadata"]["evidence_source"]
        self.assertEqual(other_evidence["access_mode"], "anonymous")
        self.assertEqual(other_evidence["auth_profile"], "")

    def test_redirect_strips_cross_host_cookie_and_reuses_same_platform(
        self,
    ) -> None:
        cookie = "SUB=weibo-secret-1"
        handler = _SafeRedirectHandler()
        initial = Request("https://weibo.com/start")
        with (
            patch.dict(os.environ, {"WEIBO_COOKIE": cookie}, clear=True),
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
        ):
            same_platform = handler.redirect_request(
                initial,
                None,
                302,
                "Found",
                {},
                "https://m.weibo.cn/next",
            )
            assert same_platform is not None
            self.assertEqual(
                _headers(same_platform).get("cookie"),
                cookie,
            )
            unrelated = handler.redirect_request(
                same_platform,
                None,
                302,
                "Found",
                {},
                "https://example.com/outside",
            )
            assert unrelated is not None
            self.assertNotIn("cookie", _headers(unrelated))

    def test_playwright_receives_domain_scoped_secure_cookies(self) -> None:
        factory = FakePlaywrightFactory(
            "<html><body><article>Rendered public body.</article></body></html>"
        )
        context = factory.playwright.browser.context
        added: list[dict[str, object]] = []
        context.add_cookies = lambda cookies: added.extend(cookies)
        static_shell = (
            b"<html><head>"
            b"<script src='/a.js'></script>"
            b"<script src='/b.js'></script>"
            b"<script src='/c.js'></script>"
            b"</head><body><div id='root'></div></body></html>"
        )
        cookie = "SUB=weibo-secret-1; SUBP=weibo-secret-2"
        with (
            patch.dict(os.environ, {"WEIBO_COOKIE": cookie}, clear=True),
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._browser_fallback_enabled",
                return_value=True,
            ),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeResponse(
                    static_shell,
                    final_url="https://weibo.com/spa",
                ),
            ),
        ):
            result, error = fetch_web_safe(
                "https://weibo.com/spa",
                playwright_factory=lambda: factory,
            )

        self.assertEqual(error, "")
        assert result is not None
        self.assertEqual(result["renderer"], "playwright")
        self.assertEqual(
            {cookie["domain"] for cookie in added},
            {".weibo.com", ".weibo.cn"},
        )
        self.assertTrue(all(cookie["secure"] is True for cookie in added))
        self.assertEqual(
            result["metadata"]["evidence_source"]["access_mode"],
            "authenticated",
        )
        self.assertNotIn("weibo-secret", json.dumps(result))

    def test_auth_401_and_login_wall_remain_access_boundaries(self) -> None:
        cookie = "SUB=weibo-secret-1"
        url = "https://weibo.com/private"
        unauthorized = HTTPError(
            url,
            401,
            "Unauthorized",
            Message(),
            io.BytesIO(),
        )
        with (
            patch.dict(os.environ, {"WEIBO_COOKIE": cookie}, clear=True),
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                side_effect=unauthorized,
            ),
        ):
            result, error = fetch_web_safe(url)

        self.assertIsNone(result)
        self.assertIn("access_mode=authenticated", error)
        self.assertIn("auth_profile=weibo", error)
        self.assertNotIn("weibo-secret", error)

        login_page = FakeResponse(
            (
                "<html><body><p>请登录后查看</p>"
                "<input type='password'></body></html>"
            ).encode("utf-8"),
            final_url="https://weibo.com/login",
        )
        with (
            patch.dict(os.environ, {"WEIBO_COOKIE": cookie}, clear=True),
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=login_page,
            ),
        ):
            result, error = fetch_web_safe(url)

        self.assertIsNone(result)
        self.assertIn("已配置登录态", error)
        self.assertIn("access_mode=authenticated", error)
        self.assertNotIn("weibo-secret", error)

    def test_firecrawl_result_is_anonymous_and_never_inherits_cookie(
        self,
    ) -> None:
        cookie = "SUB=weibo-secret-1"
        url = "https://weibo.com/detail/public"
        fallback = {
            "url": url,
            "final_url": url,
            "title": "Public Weibo page",
            "content": (
                "Firecrawl retrieved public content. This deliberately long "
                "fictional body is more than eighty characters for evidence."
            ),
            "truncated": False,
            "content_type": "text/markdown",
            "metadata": {"statusCode": "200"},
            "images": [],
            "links": [],
            "html": "",
        }
        config = FirecrawlConfig(
            api_key="fc-test-key",
            fallback_enabled=True,
        )
        with (
            patch.dict(os.environ, {"WEIBO_COOKIE": cookie}, clear=True),
            firecrawl_runtime_context(config),
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                side_effect=HTTPError(
                    url,
                    403,
                    "Forbidden",
                    Message(),
                    io.BytesIO(),
                ),
            ),
            patch(
                "tuneagent.platforms.web_fetch.fetch_firecrawl_public",
                return_value=dict(fallback),
            ),
        ):
            result, error = fetch_web_safe(url)

        self.assertEqual(error, "")
        assert result is not None
        evidence = result["metadata"]["evidence_source"]
        self.assertEqual(evidence["transport"], "firecrawl")
        self.assertEqual(evidence["access_mode"], "anonymous")
        self.assertEqual(evidence["auth_profile"], "")
        self.assertEqual(result["metadata"]["firecrawl_fallback"], "success")
        self.assertNotIn("weibo-secret", json.dumps(result))

    def test_image_fetch_forwards_source_referer_but_not_weibo_cookie(
        self,
    ) -> None:
        source_url = "https://weibo.com/2/detail/123"
        image_url = "https://wx1.sinaimg.cn/public/chart.png"
        with (
            patch.dict(
                os.environ,
                {"WEIBO_COOKIE": "SUB=weibo-secret-1"},
                clear=True,
            ),
            patch("tuneagent.platforms.web_fetch._validate_remote_url"),
            patch(
                "tuneagent.platforms.web_fetch._open_url",
                return_value=FakeResponse(
                    PNG_BYTES,
                    "image/png",
                    final_url=image_url,
                ),
            ) as open_mock,
        ):
            image, error = fetch_image_safe(
                image_url,
                referer=source_url,
            )

        self.assertEqual(error, "")
        assert image is not None
        open_mock.assert_called_once_with(
            image_url,
            referer=source_url,
        )

        opener = CapturingOpener(
            FakeResponse(
                PNG_BYTES,
                "image/png",
                final_url=image_url,
            )
        )
        with (
            patch.dict(
                os.environ,
                {"WEIBO_COOKIE": "SUB=weibo-secret-1"},
                clear=True,
            ),
            patch(
                "tuneagent.platforms.web_fetch.urllib.request.build_opener",
                return_value=opener,
            ),
        ):
            web_fetch._open_url(image_url, referer=source_url)
        headers = _headers(opener.requests[0])
        self.assertEqual(headers.get("referer"), source_url)
        self.assertNotIn("cookie", headers)

    def test_evidence_source_tiers_are_orthogonal_to_access_and_transport(
        self,
    ) -> None:
        cases = (
            (
                "https://www.gov.cn/notice/1",
                "official_origin",
                1,
            ),
            (
                "https://www.python.org/api/releases.json",
                "official_api",
                2,
            ),
            (
                "https://www.xinhuanet.com/report/1",
                "authoritative_repost",
                3,
            ),
            (
                "https://www.chanmama.com/author/1",
                "third_party",
                4,
            ),
            (
                "https://web.archive.org/web/2026/report",
                "public_mirror",
                5,
            ),
        )
        for url, expected_class, expected_tier in cases:
            with self.subTest(url=url):
                evidence = classify_evidence_source(
                    url,
                    content_type="text/html",
                    transport="static",
                    access_mode="authenticated",
                    auth_profile="weibo",
                )
                self.assertEqual(evidence["class"], expected_class)
                self.assertEqual(evidence["tier"], expected_tier)
                self.assertEqual(evidence["access_mode"], "authenticated")
                self.assertEqual(evidence["auth_profile"], "weibo")

        snippet = search_snippet_evidence()
        self.assertEqual(snippet["tier"], SOURCE_TIERS["search_snippet"])
        self.assertEqual(snippet["transport"], "search")

        firecrawl = classify_evidence_source(
            "https://www.gov.cn/notice/1",
            transport="firecrawl",
            access_mode="authenticated",
            auth_profile="weibo",
        )
        self.assertEqual(firecrawl["transport"], "firecrawl")
        self.assertEqual(firecrawl["access_mode"], "anonymous")
        self.assertEqual(firecrawl["auth_profile"], "")


class EvidenceConflictTests(unittest.TestCase):
    def _run_conflict(self, *, third_party_only: bool = False):
        official_url = "https://www.gov.cn/alpha/notice.html"
        third_url = "https://www.chanmama.com/alpha/detail.html"
        official_body = (
            "官方主页公开记录当前版本为 Alpha-17。本段为虚构测试正文，"
            "只用于验证官方主页、第三方平台和冲突审计字段，不包含真实数据。"
            "补充说明：公开正文直接显示在当前页面，匿名即可完整读取。"
        )
        third_body = (
            "第三方数据平台页面将版本标注为 Alpha-19，并说明该数据由"
            "第三方汇总而非官方主页直接提供。本段为虚构测试正文，用于验证"
            "第三方标注、候选表述和官方来源冲突处理，不包含真实数据。"
        )
        responses = {
            official_url: _fetched(
                official_url,
                title="官方 Alpha 公告",
                content=official_body,
            ),
            third_url: _fetched(
                third_url,
                title="第三方 Alpha 数据",
                content=third_body,
            ),
        }
        urls = [third_url] if third_party_only else [
            official_url,
            third_url,
        ]

        def handler(call_number, messages, tools):
            del tools
            if call_number == 1:
                return _completion(
                    *[
                        _tool_call(
                            f"fetch-{index}",
                            "web_fetch",
                            {"url": url},
                        )
                        for index, url in enumerate(urls, start=1)
                    ]
                )
            payloads = _tool_payloads(messages)
            self.assertEqual(
                {item["url"] for item in payloads},
                set(urls),
            )
            for item in payloads:
                self.assertEqual(
                    item["metadata"]["evidence_source"]["tier"],
                    (
                        SOURCE_TIERS["third_party"]
                        if item["url"] == third_url
                        else SOURCE_TIERS["official_origin"]
                    ),
                )
            if third_party_only:
                return _completion(
                    content=f"Alpha-19。来源：{third_url}"
                )
            return _completion(
                content=(
                    "官方主页/原帖显示 Alpha-17；第三方公开平台"
                    "（第三方标注，非官方主页直接读取）显示 Alpha-19，"
                    "两者冲突，均列出且不擅自择一。"
                    f"来源：{official_url}，{third_url}"
                )
            )

        llm = ScriptedLLM(handler)
        tools = MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock")
        engine = AgentEngine(
            llm,
            tools,
            limits=AgentLimits(
                max_web_fetches=4,
                fetch_domain_interval_seconds=0,
            ),
        )
        with (
            patch.dict(os.environ, {}, clear=True),
            patch(
                "tuneagent.agent.tool_executor.fetch_web_safe",
                side_effect=lambda url, max_chars: (
                    responses[url],
                    "",
                ),
            ),
        ):
            result = engine.run_turn(
                "请核对最新 Alpha 版本的公开说法："
                + " ".join(urls)
            )
        return result, engine, official_url, third_url

    def test_official_and_third_party_conflict_lists_both_with_audit(
        self,
    ) -> None:
        result, engine, official_url, third_url = self._run_conflict()
        self.assertIn("Alpha-17", result.final_text)
        self.assertIn("Alpha-19", result.final_text)
        self.assertIn("第三方标注", result.final_text)
        self.assertIn("非官方主页直接读取", result.final_text)
        self.assertIn(official_url, result.final_text)
        self.assertIn(third_url, result.final_text)
        self.assertEqual(result.grounding_violations, ())
        system_prompt = engine.messages[0]["content"]
        normalized_prompt = " ".join(system_prompt.split())
        self.assertIn("多源证据按以下权重", normalized_prompt)
        self.assertIn("不得隐藏", normalized_prompt)
        self.assertIn("擅自择一", normalized_prompt)

        steps = [
            step
            for step in result.research_trace
            if step.get("type") == "web_fetch"
        ]
        by_url = {step["url"]: step for step in steps}
        self.assertEqual(
            by_url[official_url]["evidence_source"]["class"],
            "official_origin",
        )
        self.assertEqual(by_url[official_url]["source_tier"], 1)
        self.assertEqual(
            by_url[third_url]["evidence_source"]["class"],
            "third_party",
        )
        self.assertEqual(by_url[third_url]["source_tier"], 4)
        self.assertTrue(
            all(
                step["access_mode"] == "anonymous"
                and step["transport"] == "static"
                for step in steps
            )
        )

    def test_third_party_only_source_is_explicitly_labeled(self) -> None:
        result, _engine, _official_url, third_url = self._run_conflict(
            third_party_only=True
        )
        self.assertTrue(result.final_text.startswith("Alpha-19"))
        self.assertIn("第三方标注", result.final_text)
        self.assertIn("非官方主页直接读取", result.final_text)
        self.assertIn(third_url, result.final_text)


class RankingPeriodQueueTests(unittest.TestCase):
    def test_mismatched_month_does_not_become_ranking_image_and_match_reserves(
        self,
    ) -> None:
        state = WebResearchState(
            goal=(
                "微博博主「BILE比乐宠食」公布的2026年9月粉丝互动榜中，"
                "排名第一的粉丝昵称是什么？"
            ),
            limits=AgentLimits(fetch_domain_interval_seconds=0),
        )
        august_post = "https://weibo.com/2/detail/5339379767445197"
        september_post = "https://weibo.com/2/detail/9999999999999999"
        august_image = "https://wx1.sinaimg.cn/august-rank.png"
        september_image = "https://wx1.sinaimg.cn/september-rank.png"
        body = "本月互动榜前五名都在配图里，正文不直接列出昵称。"

        state.observe_social_post_fetch(
            requested_url=august_post,
            content=body,
            ok=True,
        )
        august_target = state.observe_target_date(
            body,
            readable=True,
            title="比乐8月微博互动榜单出炉",
        )
        self.assertFalse(august_target)
        state.observe_ranking_post_period(
            august_post,
            period_match=august_target,
        )
        state.observe_image_candidate(
            august_image,
            "fetch_asset",
            origin={
                "source_url": august_post,
                "period_match": august_target,
                "evidence_source": search_snippet_evidence(),
            },
        )
        state.observe_ranking_post_image(
            august_image,
            august_post,
            period_match=bool(august_target),
        )
        self.assertFalse(
            state.ranking_post_image_ready(august_image)
        )
        self.assertTrue(state.image_period_mismatch(august_image))
        self.assertEqual(state.ranking_image_reservation_reason(), "")

        state.observe_social_post_fetch(
            requested_url=september_post,
            content=body,
            ok=True,
        )
        september_target = state.observe_target_date(
            body,
            readable=True,
            title="比乐9月微博互动榜单出炉",
        )
        self.assertTrue(september_target)
        state.observe_image_candidate(
            september_image,
            "fetch_asset",
            origin={
                "source_url": september_post,
                "period_match": september_target,
                "evidence_source": classify_evidence_source(
                    september_post,
                    transport="static",
                    access_mode="authenticated",
                    auth_profile="weibo",
                ),
            },
        )
        state.observe_ranking_post_image(
            september_image,
            september_post,
            period_match=bool(september_target),
        )
        self.assertTrue(
            state.ranking_post_image_ready(september_image)
        )
        self.assertEqual(
            state.pending_ranking_image_urls(),
            [september_image],
        )
        self.assertIn(
            september_image,
            state.ranking_image_reservation_reason(),
        )

        engine = AgentEngine(
            None,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
        )
        reason, code, _details = engine._blocked_web_call(
            "web_search",
            {"query": "another query"},
            state,
        )
        self.assertEqual(code, "reserve_image")
        self.assertIn(september_image, reason)
        self.assertEqual(state.search_calls, 0)

        blocked = engine._execute_inspect_image(
            {"url": august_image},
            state,
            lambda *args, **kwargs: None,
            "reason",
            user_text=state.goal,
            image_intent=False,
        )
        self.assertEqual(blocked["blocked"], "period_mismatch")

    def test_declared_ranking_month_overrides_publish_date(self) -> None:
        state = WebResearchState(
            goal=(
                "微博博主「王者世界包打听」公布的2026年11月粉丝互动榜中，"
                "排名第一的粉丝昵称是什么？"
            ),
            limits=AgentLimits(fetch_domain_interval_seconds=0),
        )
        october_post = "https://weibo.com/2/detail/5360858797706596"
        october_image = "https://wx1.sinaimg.cn/october-rank.jpg"
        body = (
            "10月互动榜单来啦~\n发布时间：2026-11-02 17:30\n"
            "上榜的糖葫芦请私信领奖，正文不逐条列出名单，名单在配图里。"
        )
        state.observe_social_post_fetch(
            requested_url=october_post,
            content=body,
            ok=True,
        )
        generic_present = state.observe_target_date(
            body,
            readable=True,
            title="10月互动榜单来啦~",
        )
        self.assertTrue(generic_present)

        decision = state.observe_ranking_post_period_from_content(
            october_post,
            title="10月互动榜单来啦~",
            content=body,
            readable=True,
            fallback=generic_present,
        )

        self.assertFalse(decision)
        self.assertIn(october_post, state.ranking_post_period_mismatches)
        state.observe_image_candidate(
            october_image,
            "fetch_asset",
            origin={
                "source_url": october_post,
                "period_match": decision,
                "evidence_source": search_snippet_evidence(),
            },
        )
        state.observe_ranking_post_image(
            october_image,
            october_post,
            period_match=bool(decision),
        )
        self.assertFalse(state.ranking_post_image_ready(october_image))
        self.assertTrue(state.image_period_mismatch(october_image))

        engine = AgentEngine(
            None,
            MusicToolExecutor(PROJECT_ROOT, adapter_mode="mock"),
        )
        blocked = engine._execute_inspect_image(
            {"url": october_image},
            state,
            lambda *args, **kwargs: None,
            "reason",
            user_text=state.goal,
            image_intent=False,
        )
        self.assertEqual(blocked["blocked"], "period_mismatch")

    def test_ranking_declared_month_cross_publish_and_year_edges(self) -> None:
        state = WebResearchState(
            goal=(
                "微博博主「王者世界包打听」公布的2026年11月粉丝互动榜中，"
                "排名第一的粉丝昵称是什么？"
            ),
            limits=AgentLimits(fetch_domain_interval_seconds=0),
        )
        november_post = "https://weibo.com/2/detail/5360858797706596"
        november_image = "https://wx1.sinaimg.cn/november-rank.jpg"
        november_body = (
            "11月互动榜单来啦~\n发布时间：2026-12-01 17:30\n"
            "本月互动榜前五名都在配图里，正文不逐条列出昵称。"
        )
        state.observe_social_post_fetch(
            requested_url=november_post,
            content=november_body,
            ok=True,
        )
        november_match = state.observe_ranking_post_period_from_content(
            november_post,
            title="11月互动榜单来啦~",
            content=november_body,
            readable=True,
            fallback=False,
        )
        self.assertTrue(november_match)
        state.observe_image_candidate(
            november_image,
            "fetch_asset",
            origin={
                "source_url": november_post,
                "period_match": november_match,
                "evidence_source": search_snippet_evidence(),
            },
        )
        state.observe_ranking_post_image(
            november_image,
            november_post,
            period_match=bool(november_match),
        )
        self.assertTrue(state.ranking_post_image_ready(november_image))
        self.assertFalse(state.image_period_mismatch(november_image))

        year_post = "https://weibo.com/2/detail/9999999999999999"
        year_body = (
            "2025年11月互动榜单\n发布时间：2026-11-02\n"
            "正文说明名单在图片中。"
        )
        state.observe_social_post_fetch(
            requested_url=year_post,
            content=year_body,
            ok=True,
        )
        year_decision = state.observe_ranking_post_period_from_content(
            year_post,
            title="2025年11月互动榜单",
            content=year_body,
            readable=True,
            fallback=True,
        )
        self.assertFalse(year_decision)

    def test_ranking_without_declared_month_falls_back_to_date(self) -> None:
        state = WebResearchState(
            goal=(
                "微博博主「王者世界包打听」公布的2026年11月粉丝互动榜中，"
                "排名第一的粉丝昵称是什么？"
            ),
            limits=AgentLimits(fetch_domain_interval_seconds=0),
        )
        post = "https://weibo.com/2/detail/5360858797706596"
        body = "发布时间：2026-11-02 17:30\n公开资料正文，没有月份声明。"
        state.observe_social_post_fetch(
            requested_url=post,
            content=body,
            ok=True,
        )
        decision = state.observe_ranking_post_period_from_content(
            post,
            title="公开资料",
            content=body,
            readable=True,
            fallback=True,
        )
        self.assertTrue(decision)
        fallback_false = state.observe_ranking_post_period_from_content(
            post,
            title="公开资料",
            content=body,
            readable=True,
            fallback=False,
        )
        self.assertFalse(fallback_false)

    def test_feigua_third_party_candidate_is_not_falsely_skipped(self) -> None:
        state = WebResearchState(
            goal=(
                "请问抖音博主「马王堆堆花🌸」个人主页公开标注的年龄"
                "和所在地分别是什么？"
            ),
            limits=AgentLimits(fetch_domain_interval_seconds=0),
        )
        feigua = (
            "https://dy.feigua.cn/bloggeropen/"
            "820F4C6E93C03E664F8B6F6C5E0D0EF5"
        )
        state.observe_search_results(
            [
                {
                    "title": "飞瓜数据 - 抖音号数据分析",
                    "snippet": (
                        "抖音号 66172757685 长沙 年龄 25 种草"
                    ),
                    "url": feigua,
                    "authority_tier": "neutral",
                    "sources": ["tavily"],
                }
            ],
            query=(
                "班里烤肉 堆花 抖音号 粉丝数 长沙 老板娘 资料"
            ),
        )

        self.assertTrue(state.url_is_goal_relevant(feigua))
        self.assertEqual(
            state.fetch_candidate_reason(feigua)[0],
            "",
        )


if __name__ == "__main__":
    unittest.main()
