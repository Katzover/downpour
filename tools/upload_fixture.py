#!/usr/bin/env python3
"""Upload a disposable fixture to datanodes.to and print its share link.

Used only by the live test suite. The anonymous uploader does not present a
Turnstile challenge, so plain headless Chrome is enough and no window appears.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path

from playwright.async_api import async_playwright

LINK_RE = re.compile(r"datanodes\.to/([A-Za-z0-9]{8,20})")


async def upload(path: Path, timeout: float = 900.0, headless: bool = True) -> dict:
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            channel="chrome",
            headless=headless,
            args=["--disable-quic", "--disable-features=EncryptedClientHello,UseDnsHttpsSvcb"],
        )
        context = await browser.new_context(
            viewport={"width": 1440, "height": 900},
            locale="en-US",
        )
        page = await context.new_page()
        try:
            await page.goto("https://datanodes.to/upload", wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_selector("input[type=file]", state="attached", timeout=30000)
            await page.locator("input[type=file]").first.set_input_files(str(path))
            print(f"[upload] file set: {path.name} ({path.stat().st_size} bytes)", flush=True)
            await page.wait_for_function(
                "(name) => document.body && document.body.innerText.includes(name)",
                arg=path.stem,
                timeout=60000,
            )
            await page.wait_for_timeout(1000)
            await page.locator("#copyTos").check(timeout=10000)
            print("[upload] tos checked", flush=True)
            btn = page.locator("button").filter(
                has_text=re.compile(r"Upload\s+\d+\s+file", re.I)
            ).first
            await btn.wait_for(state="visible", timeout=30000)
            for _ in range(60):
                if not await btn.is_disabled():
                    break
                await page.wait_for_timeout(500)
            print(f"[upload] button enabled: {not await btn.is_disabled()}", flush=True)
            await btn.click(timeout=15000)
            print("[upload] clicked", flush=True)

            deadline = time.time() + timeout
            last = ""
            last_print = 0.0
            while time.time() < deadline:
                await page.wait_for_timeout(1000)
                try:
                    text = await page.inner_text("body")
                except Exception:
                    continue
                m = LINK_RE.search(text)
                if m:
                    return {
                        "url": f"https://datanodes.to/{m.group(1)}",
                        "code": m.group(1),
                        "file": path.name,
                        "size": path.stat().st_size,
                    }
                now = time.time()
                if now - last_print >= 5.0:
                    last_print = now
                    tail = text.replace("\n", " | ")
                    print(f"[upload] ...{tail[-420:]}", flush=True)
                if text != last:
                    last = text
            await page.screenshot(path=str(path) + ".upload-timeout.png", full_page=True)
            raise TimeoutError(f"upload did not finish in {timeout}s")
        finally:
            await browser.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--timeout", type=float, default=900.0)
    ap.add_argument("--headful", action="store_true")
    args = ap.parse_args()
    path = Path(args.file)
    if not path.is_file():
        print(f"not a file: {path}", file=sys.stderr)
        return 2
    result = asyncio.run(upload(path, timeout=args.timeout, headless=not args.headful))
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
