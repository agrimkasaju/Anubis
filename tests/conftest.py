"""Shared pytest configuration for Anubis test suite."""

from __future__ import annotations

import sys
from pathlib import Path

ANUBIS_DIR = Path(__file__).resolve().parent.parent
if str(ANUBIS_DIR) not in sys.path:
    sys.path.insert(0, str(ANUBIS_DIR))


def pytest_configure(config) -> None:
    config.addinivalue_line(
        "markers",
        "live_serpapi: opt-in live SerpApi smoke test (requires RUN_LIVE_SERPAPI=1 and configured key)",
    )
