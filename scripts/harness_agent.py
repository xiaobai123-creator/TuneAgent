#!/usr/bin/env python3
"""Executable wrapper for the Harness Bench headless adapter."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from _bootstrap import ensure_project_root_on_path

PROJECT_ROOT = ensure_project_root_on_path()

try:
    import openai  # noqa: F401
except ImportError:
    venv_python = PROJECT_ROOT / ".venv" / "bin" / "python"
    if (
        venv_python.is_file()
        and Path(sys.prefix).resolve()
        != (PROJECT_ROOT / ".venv").resolve()
    ):
        os.execv(
            str(venv_python),
            [str(venv_python), str(Path(__file__).resolve()), *sys.argv[1:]],
        )

from tuneagent.harness import main


if __name__ == "__main__":
    raise SystemExit(main())
