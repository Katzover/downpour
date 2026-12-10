#!/usr/bin/env python3
"""Full live loop: resolve, download, hash, discard. Catches late-captcha paths."""
from __future__ import annotations

import argparse
import asyncio
import shutil
import tempfile
import time
from pathlib import Path

from dn.browsers import BrowserSession, pick_browser
from dn.downloader import Downloader
from dn.resolver import Resolver
from dn.util import app_dir


async def run(urls: list[str], runs: int, browser_name: str) -> int:
    info = pick_browser(browser_name)
    session = BrowserSession(
        info,
        profile_dir=app_dir("data") / "browser-stress-download" / info.name,
        use_xvfb=True,
    )
    downloader = Downloader()
    work = Path(tempfile.mkdtemp(prefix="dn-stress-"))
    ok = 0
    try:
        await session.start()
        await session.connect()
        resolver = Resolver(session)
        for i in range(runs):
            url = urls[i % len(urls)]
            t0 = time.monotonic()
            try:
                resolved = await resolver.resolve(url, retries=1)
                dest = work / f"run{i}"
                result = await downloader.download(resolved, dest)
                dt = time.monotonic() - t0
                ok += 1
                print(
                    f"[{i + 1}/{runs}] ok {dt:5.1f}s {resolved.filename} "
                    f"{result.size} bytes sha={result.sha256[:12]} "
                    f"extra={resolver.extra_captchas}",
                    flush=True,
                )
                shutil.rmtree(dest, ignore_errors=True)
            except Exception as e:
                dt = time.monotonic() - t0
                print(
                    f"[{i + 1}/{runs}] FAIL {dt:5.1f}s {type(e).__name__}: {e}",
                    flush=True,
                )
            await asyncio.sleep(1.0)
    finally:
        await downloader.close()
        await session.close()
        shutil.rmtree(work, ignore_errors=True)
    print(
        f"RESULT ok={ok}/{runs} extra_captchas={resolver.extra_captchas if 'resolver' in locals() else 0}",
        flush=True,
    )
    return 0 if ok == runs else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("urls", nargs="+")
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--browser", default="auto")
    args = ap.parse_args()
    return asyncio.run(run(args.urls, args.runs, args.browser))


if __name__ == "__main__":
    raise SystemExit(main())
