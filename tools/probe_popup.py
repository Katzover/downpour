#!/usr/bin/env python3
"""Exercise the captcha-popup detection/solve branch with a local page."""
from __future__ import annotations

import asyncio

from dn.browsers import BrowserSession, pick_browser
from dn.resolver import Resolver
from dn.util import app_dir


async def main() -> int:
    info = pick_browser("auto")
    session = BrowserSession(
        info,
        profile_dir=app_dir("data") / "browser-popup-probe" / info.name,
        use_xvfb=True,
    )
    try:
        await session.start()
        await session.connect()
        ctx = session.default_context()
        page = await ctx.new_page()
        await page.set_content(
            "<html><body><div class='cf-turnstile' data-sitekey='x'></div>"
            "<input name='cf-turnstile-response' value='solved-token'></body></html>"
        )
        resolver = Resolver(session)
        await resolver._handle_popup(page)
        print("captcha_popups", len(resolver.captcha_popups))
        print("popup_events", resolver.popup_events)
        ok = len(resolver.captcha_popups) == 1 and any(
            p.get("captcha") and p.get("solved") for p in resolver.popup_events
        )
        print("RESULT", "ok" if ok else "fail")
        await page.close()
        return 0 if ok else 1
    finally:
        await session.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
