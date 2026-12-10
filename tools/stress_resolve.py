#!/usr/bin/env python3
"""Resolve live datanodes links repeatedly to exercise Turnstile edge cases."""
from __future__ import annotations

import argparse
import asyncio
import sys
import time

from dn.browsers import BrowserSession, pick_browser
from dn.resolver import Resolver
from dn.util import app_dir, human_rate


async def run(urls: list[str], runs: int, browser_name: str) -> int:
    info = pick_browser(browser_name)
    session = BrowserSession(
        info,
        profile_dir=app_dir("data") / "browser-stress" / info.name,
        use_xvfb=True,
    )
    ok = 0
    extra = 0
    popup_captchas = 0
    try:
        await session.start()
        await session.connect()
        resolver = Resolver(session)
        for i in range(runs):
            url = urls[i % len(urls)]
            t0 = time.monotonic()
            try:
                resolved = await asyncio.wait_for(resolver.resolve(url, retries=1), timeout=180)
                dt = time.monotonic() - t0
                ok += 1
                print(
                    f"[{i + 1}/{runs}] ok {dt:5.1f}s  {resolved.filename}  "
                    f"extra={resolver.extra_captchas}  {resolved.direct_url[:70]}",
                    flush=True,
                )
            except Exception as e:
                dt = time.monotonic() - t0
                print(f"[{i + 1}/{runs}] FAIL {dt:5.1f}s  {type(e).__name__}: {e}", flush=True)
            extra = resolver.extra_captchas
            popup_captchas = sum(1 for p in resolver.popup_events if p.get("captcha"))
            await asyncio.sleep(1.5)
    finally:
        await session.close()
    print(
        f"RESULT ok={ok}/{runs} extra_captchas={extra} captcha_popups={popup_captchas}",
        flush=True,
    )
    for p in resolver.popup_events if "resolver" in locals() else []:
        if p.get("captcha"):
            print("  captcha popup:", p, flush=True)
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
