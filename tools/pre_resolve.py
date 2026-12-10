#!/usr/bin/env python3
"""Resolve links ahead of time and print direct CDN URLs as JSON lines.

Useful for a live concurrency test: feed the output to `dn get`, which then
skips the browser and starts all downloads immediately.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from dn.browsers import BrowserSession, pick_browser
from dn.resolver import Resolver
from dn.util import app_dir


async def run(urls: list[str], browser_name: str) -> int:
    info = pick_browser(browser_name)
    session = BrowserSession(
        info,
        profile_dir=app_dir("data") / "browser-preresolve" / info.name,
        use_xvfb=True,
    )
    try:
        await session.start()
        await session.connect()
        resolver = Resolver(session)
        for url in urls:
            try:
                r = await resolver.resolve(url, retries=1)
                print(
                    json.dumps(
                        {
                            "url": r.direct_url,
                            "file": r.filename,
                            "share": r.share_url,
                        }
                    ),
                    flush=True,
                )
            except Exception as e:
                print(
                    json.dumps({"share": url, "error": f"{type(e).__name__}: {e}"}),
                    file=sys.stderr,
                    flush=True,
                )
    finally:
        await session.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("urls", nargs="+")
    ap.add_argument("--browser", default="auto")
    args = ap.parse_args()
    return asyncio.run(run(args.urls, args.browser))


if __name__ == "__main__":
    raise SystemExit(main())
