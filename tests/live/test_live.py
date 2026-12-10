"""Live end-to-end test. Run explicitly:

    DN_TEST_URL=https://datanodes.to/<code> \
    DN_TEST_SHA256=<hex> \
    pytest tests/live -q

Without DN_TEST_URL the test is skipped, so the normal suite never touches the
network or opens a browser.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from dn.browsers import BrowserSession, pick_browser
from dn.downloader import Downloader
from dn.resolver import Resolver
from dn.util import app_dir

pytestmark = pytest.mark.skipif(
    not os.environ.get("DN_TEST_URL"), reason="set DN_TEST_URL to run live tests"
)


@pytest.mark.asyncio
async def test_live_resolve_and_download(tmp_path: Path):
    url = os.environ["DN_TEST_URL"]
    expected = os.environ.get("DN_TEST_SHA256", "").lower()
    info = pick_browser(os.environ.get("DN_BROWSER", "auto"))
    session = BrowserSession(
        info,
        profile_dir=app_dir("data") / "browser-live-test" / info.name,
        use_xvfb=True,
    )
    downloader = Downloader()
    try:
        await session.start()
        await session.connect()
        resolver = Resolver(session)
        first = await resolver.resolve(url, retries=1)
        assert first.direct_url.startswith("https://")
        assert first.filename
        result = await downloader.download(first, tmp_path)
        assert result.path.stat().st_size > 0
        if expected:
            assert result.sha256 == expected
        # A second resolve proves the context/keepalive survives page churn.
        second = await resolver.resolve(url, retries=1)
        assert second.direct_url.startswith("https://")
    finally:
        await downloader.close()
        await session.close()


@pytest.mark.asyncio
async def test_live_turnstile_repeats(tmp_path: Path):
    """Resolve several times to exercise late-captcha/reload edge cases."""
    url = os.environ["DN_TEST_URL"]
    runs = int(os.environ.get("DN_LIVE_RUNS", "3"))
    info = pick_browser(os.environ.get("DN_BROWSER", "auto"))
    session = BrowserSession(
        info,
        profile_dir=app_dir("data") / "browser-live-test" / info.name,
        use_xvfb=True,
    )
    try:
        await session.start()
        await session.connect()
        resolver = Resolver(session)
        for _ in range(runs):
            resolved = await resolver.resolve(url, retries=1)
            assert resolved.direct_url.startswith("https://")
        assert resolver.extra_captchas >= 0
    finally:
        await session.close()
