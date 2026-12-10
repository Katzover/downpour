from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

from playwright.async_api import Error as PWError
from playwright.async_api import Page

from .browsers import BrowserSession
from .models import DeadLink, ResolveError, ResolvedFile
from .util import (
    app_dir,
    file_code,
    filename_from_url,
    is_direct_file_url,
    share_url,
    utc_now,
)

SHARE_TIMEOUT = 50.0
STEP1_WAIT = 30.0
STEP2_WAIT = 75.0
DOWNLOAD_WAIT = 90.0

SHAPE_JS = """() => {
    const t = document.body ? (document.body.innerText || '').toLowerCase() : '';
    if (t.includes('file not found') || t.includes('could not be found')
        || t.includes('file was deleted') || t.includes('file has been removed')
        || t.includes('file expired') || t.includes('no such file')) return 'dead';
    if (document.getElementById('downloadReveal') && document.getElementById('method_free'))
        return 'step1';
    if (document.querySelector('button[data-dl-free]')) return 'step2';
    if (/step\\s*2\\s*of\\s*2/i.test(t)) return 'step2';
    if (t.includes('just a moment') || t.includes('checking your browser')
        || t.includes('verify you are human') && !document.querySelector('.cf-turnstile'))
        return 'challenge';
    return 'unknown';
}"""

STEP1_READY_JS = """() => {
    const b = document.getElementById('method_free');
    if (!b) return false;
    const r = b.getBoundingClientRect();
    return !b.disabled && r.width > 0 && r.height > 0;
}"""

STEP1_SUBMIT_JS = """() => {
    const f = document.getElementById('downloadForm');
    if (!f) return false;
    if (window.__dnSubmitted) return false;
    window.__dnSubmitted = true;
    if (!f.querySelector('input[type=hidden][name=method_free]')) {
        const i = document.createElement('input');
        i.type = 'hidden';
        i.name = 'method_free';
        i.value = 'Free Download >>';
        f.appendChild(i);
    }
    HTMLFormElement.prototype.submit.call(f);
    return true;
}"""

TOKEN_JS = """() => {
    const i = document.querySelector('[name="cf-turnstile-response"]');
    return i && i.value ? i.value.length : 0;
}"""

TS_BOX_JS = """() => {
    const d = document.querySelector('.cf-turnstile, #cf-turnstile, [data-sitekey]');
    if (!d) return null;
    d.scrollIntoView({block: 'center', behavior: 'instant'});
    const r = d.getBoundingClientRect();
    if (r.width < 20 || r.height < 15) return null;
    return {x: r.x, y: r.y, w: r.width, h: r.height};
}"""

FREE_BOX_JS = """() => {
    const b = document.querySelector('button[data-dl-free]');
    if (!b) return null;
    b.scrollIntoView({block: 'center', behavior: 'instant'});
    const r = b.getBoundingClientRect();
    if (r.width < 5 || r.height < 5) return null;
    return {x: r.x, y: r.y, w: r.width, h: r.height, disabled: !!b.disabled};
}"""

ADBLOCK_JS = """() => {
    const t = (document.body ? document.body.innerText : '').toLowerCase();
    return t.includes('adblock') || t.includes('ad blocker');
}"""

TS_COUNT_JS = """() => document.querySelectorAll(
    'iframe[src*="challenges.cloudflare"], .cf-turnstile, #cf-turnstile, [data-sitekey]'
).length"""

FNAME_JS = """() => {
    const i = document.querySelector('#downloadForm input[name="fname"]');
    return i ? i.value : '';
}"""

HARD_FAIL_JS = """() => {
    const t = (document.body ? document.body.innerText : '').toLowerCase();
    return t.includes('verification failed') || t.includes('challenge failed');
}"""

DEBUG = os.environ.get("DN_DEBUG", "").strip().lower() not in ("", "0", "false", "no", "off")
FORCE_RELOAD = os.environ.get("DN_FORCE_RELOAD", "").strip().lower() in ("1", "true", "yes")


def _d(*args) -> None:
    if DEBUG:
        print("   [resolver]", *args, flush=True)


async def _eval(page: Page, js: str, default=None, tries: int = 5):
    for i in range(tries):
        try:
            return await page.evaluate(js)
        except PWError as e:
            msg = str(e)
            if (
                "Execution context was destroyed" in msg
                or "Target closed" in msg
                or "navigation" in msg.lower()
            ):
                await asyncio.sleep(0.3 * (i + 1))
                continue
            return default
    return default


class Resolver:
    """Turn a datanodes share link into a direct CDN URL.

    The browser is a real, normally-spawned Chromium attached over CDP. That is
    the only configuration that has passed datanodes' Turnstile in live tests.
    """

    def __init__(
        self,
        session: BrowserSession,
        *,
        block_heavy: bool = True,
        debug_dir: Path | None = None,
    ):
        self.session = session
        self.block_heavy = block_heavy
        self.debug_dir = debug_dir or (app_dir("state") / "failures")
        self._context = None
        self._ctx_lock = asyncio.Lock()
        self._keepalive: Page | None = None
        self.captcha_popups: list = []
        self.popup_events: list[dict] = []
        self.extra_captchas = 0

    async def _get_context(self):
        async with self._ctx_lock:
            if self._context is None:
                ctx = self.session.default_context()
                if ctx is None:
                    ctx = await self.session.browser_handle.new_context()
                self._context = ctx
            if self._keepalive is None or self._keepalive.is_closed():
                self._keepalive = await self._context.new_page()
                try:
                    await self._keepalive.goto("about:blank")
                except Exception:
                    pass
            return self._context

    def _route_filter(self, page: Page, captured: list[str], block_heavy: bool = True):
        async def handler(route):
            req = route.request
            url = req.url
            try:
                if is_direct_file_url(url):
                    captured.append(url)
                    await route.abort("aborted")
                    return
                if req.is_navigation_request() and req.frame == page.main_frame:
                    host = (urlparse(url).hostname or "").lower()
                    if host and not (
                        host == "datanodes.to"
                        or host.endswith(".datanodes.to")
                        or host == "challenges.cloudflare.com"
                        or host.endswith(".challenges.cloudflare.com")
                    ):
                        await route.abort("aborted")
                        return
                if block_heavy and req.resource_type in ("image", "media", "font"):
                    await route.abort()
                    return
                await route.continue_()
            except PWError:
                pass

        return handler

    async def resolve(self, raw_link: str, retries: int = 2) -> ResolvedFile:
        last: Exception | None = None
        block_heavy = self.block_heavy
        for attempt in range(retries + 1):
            try:
                return await self._resolve_once(raw_link, block_heavy=block_heavy)
            except DeadLink:
                raise
            except ResolveError as e:
                last = e
                if "adblock" in str(e).lower() and block_heavy:
                    block_heavy = False
                    continue
                if not e.retryable:
                    raise
                if attempt < retries:
                    await asyncio.sleep(2.0 + attempt * 2.0)
            except Exception as e:
                last = ResolveError(f"{type(e).__name__}: {e}", retryable=True)
                if attempt < retries:
                    await asyncio.sleep(2.0 + attempt * 2.0)
        raise last if isinstance(last, ResolveError) else ResolveError(str(last))

    async def _resolve_once(self, raw_link: str, block_heavy: bool = True) -> ResolvedFile:
        t_start = time.monotonic()
        share = share_url(raw_link) if file_code(raw_link) else raw_link
        code = file_code(share)
        context = await self._get_context()
        page = await context.new_page()
        captured: list[str] = []
        dl2: list[dict] = []
        popups: list = []
        reload_requested = False

        def on_popup(pop):
            popups.append(pop)

            async def handle():
                try:
                    await self._handle_popup(pop)
                except Exception as e:
                    _d(f"popup handler error: {type(e).__name__}: {e}")

            asyncio.ensure_future(handle())

        def on_download(d):
            try:
                captured.append(d.url)
            except Exception:
                pass

            async def cancel():
                try:
                    await d.cancel()
                except Exception:
                    pass

            asyncio.ensure_future(cancel())

        async def read_dl2(resp):
            nonlocal reload_requested
            try:
                text = await resp.text()
                payload = json.loads(text)
            except Exception as e:
                dl2.append({"error": f"unreadable answer: {type(e).__name__}"})
                return
            if isinstance(payload, dict) and payload.get("reload"):
                reload_requested = True
                dl2.append({"reload": True})
                return
            if isinstance(payload, dict) and isinstance(payload.get("url"), str):
                url = unquote(payload["url"].strip())
                if url:
                    captured.append(url)
                    dl2.append({"url": url})
                    return
            if isinstance(payload, dict) and payload.get("error"):
                dl2.append({"error": str(payload["error"])[:200]})
            else:
                dl2.append({"error": "no url in answer"})

        def on_response(resp):
            req = resp.request
            if req.method == "POST" and req.headers.get("x-dn-dl"):
                asyncio.ensure_future(read_dl2(resp))

        page.on("popup", on_popup)
        page.on("download", on_download)
        page.on("response", on_response)
        page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))
        await page.route("**/*", self._route_filter(page, captured, block_heavy))

        try:
            resp = await page.goto(share, wait_until="domcontentloaded", timeout=SHARE_TIMEOUT * 1000)
            _d(f"goto {share} -> {resp.status if resp else 'no response'} in {time.monotonic() - t_start:.1f}s")
            if resp is not None and resp.status >= 400:
                if resp.status in (404, 410):
                    raise DeadLink()
                # A Cloudflare challenge often arrives as 403. Give the real
                # browser a chance to clear it before treating this as fatal.
                shape = await self._wait_shape(page, 25.0)
                if shape == "challenge":
                    shape = await self._wait_past_challenge(page, 30.0)
                if shape not in ("step1", "step2"):
                    raise ResolveError(
                        f"share page HTTP {resp.status} ({shape})",
                        retryable=resp.status >= 500 or resp.status == 403,
                    )

            shape = await self._wait_shape(page, SHARE_TIMEOUT)
            _d(f"shape={shape} after {time.monotonic() - t_start:.1f}s")
            if shape == "dead":
                raise DeadLink()
            if shape == "challenge":
                # Give a real browser time to clear the full-page challenge.
                shape = await self._wait_past_challenge(page, 30.0)
                _d(f"challenge cleared to {shape} after {time.monotonic() - t_start:.1f}s")

            if shape == "step1":
                page_name = await _eval(page, FNAME_JS, default="") or ""
                await self._submit_step1(page)
                _d(f"step1 submitted at {time.monotonic() - t_start:.1f}s (page file={page_name!r})")
                shape = await self._wait_step2(page, STEP1_WAIT)
                _d(f"post-step1 shape={shape} at {time.monotonic() - t_start:.1f}s")
                if shape == "dead":
                    raise DeadLink()
            else:
                page_name = ""
            if shape != "step2":
                raise ResolveError(f"page shape is {shape!r}, expected step 2")

            await self._solve_turnstile(page)
            _d(f"turnstile token at {time.monotonic() - t_start:.1f}s")
            await self._press_free(page, captured, dl2, share)
            _d(f"captured {len(captured)} URL(s) at {time.monotonic() - t_start:.1f}s: {captured[:2]}")
            if reload_requested and not captured:
                raise ResolveError("server asked for a captcha reload", retryable=True)

            if not captured:
                # Last resort: the browser download event sometimes arrives late.
                await asyncio.sleep(2.0)
            if not captured:
                detail = (dl2[0] if dl2 else {}) or {}
                raise ResolveError(f"no direct URL captured ({detail})")

            direct = next((u for u in captured if is_direct_file_url(u)), None)
            if not direct:
                raise ResolveError(f"captured URL is not a datanodes file URL: {captured[0][:120]}")
            filename = filename_from_url(direct)
            if page_name and filename == "download.bin":
                filename = page_name
            if page_name and filename != page_name:
                raise ResolveError(
                    f"resolved the wrong file (page={page_name!r}, direct={filename!r}); "
                    "the site mixed concurrent sessions",
                    retryable=True,
                )
            return ResolvedFile(
                share_url=share,
                direct_url=direct,
                filename=filename,
                code=code,
                metadata={"attempts": 1},
            )
        except (DeadLink, ResolveError):
            raise
        except Exception as e:
            await self._dump_failure(page, code)
            raise ResolveError(f"{type(e).__name__}: {e}", retryable=True)
        finally:
            try:
                await page.close()
            except Exception:
                pass
            for pop in popups:
                try:
                    await pop.close()
                except Exception:
                    pass

    async def _wait_shape(self, page: Page, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        last = "unknown"
        while time.monotonic() < deadline:
            shape = await _eval(page, SHAPE_JS, default="unknown")
            if shape and shape != "unknown":
                return shape
            last = shape or last
            await asyncio.sleep(0.3)
        return last

    async def _wait_past_challenge(self, page: Page, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        last = "challenge"
        while time.monotonic() < deadline:
            shape = await _eval(page, SHAPE_JS, default="unknown")
            if shape in ("step1", "step2", "dead"):
                return shape
            if shape and shape != "unknown":
                last = shape
            await asyncio.sleep(0.5)
        return last

    async def _wait_step2(self, page: Page, timeout: float) -> str:
        """Wait until the step-1 POST lands on step 2 (or a dead/challenge page)."""
        deadline = time.monotonic() + timeout
        last = "step1"
        while time.monotonic() < deadline:
            shape = await _eval(page, SHAPE_JS, default="unknown")
            if shape == "step2":
                return "step2"
            if shape == "dead":
                return "dead"
            if shape:
                last = shape
            await asyncio.sleep(0.25)
        return last

    async def _submit_step1(self, page: Page) -> None:
        deadline = time.monotonic() + STEP1_WAIT
        while time.monotonic() < deadline:
            if await _eval(page, STEP1_READY_JS, default=False):
                break
            await asyncio.sleep(0.25)
        submitted = await _eval(page, STEP1_SUBMIT_JS, default=False)
        if not submitted:
            # A previous navigation may have already moved us on.
            shape = await _eval(page, SHAPE_JS, default="unknown")
            if shape == "step2":
                return
            raise ResolveError("could not submit step 1 form", retryable=True)

    async def _solve_turnstile(self, page: Page, *, raise_on_timeout: bool = True, timeout: float | None = None) -> bool:
        deadline = time.monotonic() + (timeout if timeout is not None else STEP2_WAIT)
        clicked_at = 0.0
        while time.monotonic() < deadline:
            if await _eval(page, TOKEN_JS, default=0):
                return True
            if await _eval(page, ADBLOCK_JS, default=False):
                raise ResolveError("adblock detected by datanodes", retryable=True)
            if await _eval(page, HARD_FAIL_JS, default=False):
                raise ResolveError("Turnstile hard-failed (verification failed)", retryable=True)
            now = time.monotonic()
            # Real Chrome normally solves on its own. If it has not after a
            # while, a single trusted click on the widget can unstick it.
            if now - clicked_at > 12.0:
                box = await _eval(page, TS_BOX_JS, default=None)
                if box:
                    _d(f"turnstile still empty; clicking {box}")
                    cx = box["x"] + 30
                    cy = box["y"] + box["h"] / 2
                    try:
                        await page.mouse.move(cx - 140, cy - 80, steps=10)
                        await asyncio.sleep(0.15)
                        await page.mouse.move(cx, cy, steps=8)
                        await asyncio.sleep(0.15)
                        await page.mouse.click(cx, cy, delay=90)
                    except PWError:
                        pass
                clicked_at = now
            await asyncio.sleep(0.5)
        if raise_on_timeout:
            raise ResolveError("Turnstile did not issue a token", retryable=True)
        return False

    async def _handle_popup(self, pop) -> None:
        """A popup is normally an ad. Keep and solve it only when it is a real
        Cloudflare/Turnstile interstitial (the rare late challenge)."""
        try:
            await pop.wait_for_load_state("domcontentloaded", timeout=6000)
        except Exception:
            pass
        for _ in range(12):
            try:
                if pop.url and pop.url != "about:blank":
                    break
            except Exception:
                break
            await asyncio.sleep(0.5)
        url = pop.url or ""
        host = (urlparse(url).hostname or "").lower()
        text = ""
        try:
            text = (await pop.inner_text("body"))[:800].lower()
        except Exception:
            pass
        is_cf = host == "challenges.cloudflare.com" or host.endswith(".challenges.cloudflare.com") or "cdn-cgi/challenge" in url
        is_dn = host == "datanodes.to" or host.endswith(".datanodes.to")
        has_ts = 0
        try:
            has_ts = int(await _eval(pop, TS_COUNT_JS, default=0) or 0)
        except Exception:
            pass
        is_captcha = is_cf or has_ts > 0 or (
            is_dn
            and (
                "verify you are human" in text
                or "just a moment" in text
                or "checking your browser" in text
            )
        )
        if is_captcha:
            self.captcha_popups.append(pop)
            _d(f"captcha popup detected: {url} {text[:120]!r}")
            try:
                self.debug_dir.mkdir(parents=True, exist_ok=True)
                stamp = utc_now().replace(":", "").replace("+", "_")
                await pop.screenshot(path=str(self.debug_dir / f"captcha-popup-{stamp}.png"))
            except Exception:
                pass
            solved = await self._solve_popup(pop)
            self.popup_events.append(
                {"url": url, "captcha": True, "solved": solved, "text": text[:120]}
            )
            _d(f"captcha popup solved={solved}")
            return
        self.popup_events.append({"url": url, "captcha": False, "solved": False})
        _d(f"closing ad popup: {url[:120]}")
        try:
            await pop.close()
        except Exception:
            pass

    async def _solve_popup(self, pop) -> bool:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            try:
                if pop.is_closed():
                    return True
                token = await _eval(
                    pop,
                    """() => { const i=document.querySelector('[name="cf-turnstile-response"]'); return i && i.value ? i.value.length : 0; }""",
                    default=0,
                )
                if token:
                    _d("captcha popup token acquired")
                    await asyncio.sleep(1.0)
                    return True
            except Exception:
                pass
            try:
                frame = pop.frame_locator('iframe[src*="challenges.cloudflare"]')
                for sel in ('input[type="checkbox"]', "label", "body"):
                    try:
                        await frame.locator(sel).first.click(timeout=2500)
                        break
                    except Exception:
                        continue
            except Exception:
                pass
            try:
                box = await _eval(
                    pop,
                    """() => { const d=document.querySelector('.cf-turnstile, #cf-turnstile, [data-sitekey]'); if(!d) return null; const r=d.getBoundingClientRect(); return r.width>20?{x:r.x,y:r.y,w:r.width,h:r.height}:null; }""",
                    default=None,
                )
                if box:
                    await pop.mouse.click(box["x"] + 28, box["y"] + box["h"] / 2)
            except Exception:
                pass
            await asyncio.sleep(1.5)
        return False

    async def _restart_from_share(self, page: Page, share: str) -> None:
        """Restart the free flow after the server asked for a captcha reload."""
        _d("restarting the free flow from the share URL")
        for attempt in range(2):
            try:
                await page.goto(share, wait_until="domcontentloaded", timeout=SHARE_TIMEOUT * 1000)
                break
            except PWError as e:
                _d(f"restart goto failed ({attempt}): {e}")
                await asyncio.sleep(1.0)
        try:
            await page.evaluate(
                "() => { try { sessionStorage.removeItem('dn_dl_retry'); } catch (e) {} }"
            )
        except PWError:
            pass
        shape = await self._wait_shape(page, SHARE_TIMEOUT)
        if shape == "dead":
            raise DeadLink()
        if shape == "challenge":
            shape = await self._wait_past_challenge(page, 30.0)
        if shape == "step1":
            await self._submit_step1(page)
            shape = await self._wait_step2(page, STEP1_WAIT)
        if shape == "dead":
            raise DeadLink()
        if shape != "step2":
            raise ResolveError(f"reload ended in {shape!r}, expected step 2", retryable=True)
        await self._solve_turnstile(page, raise_on_timeout=False, timeout=STEP2_WAIT)

    async def _press_free(self, page: Page, captured: list[str], dl2: list[dict], share: str | None = None) -> None:
        deadline = time.monotonic() + DOWNLOAD_WAIT
        clicks = 0
        reloads = 0
        while time.monotonic() < deadline and not captured:
            if await _eval(page, ADBLOCK_JS, default=False):
                raise ResolveError("adblock detected by datanodes", retryable=True)
            # The server can answer download2 with {"reload": true} when its
            # robot check wants a fresh token. The site reloads the page once;
            # start the whole free flow again from the share URL, which is more
            # reliable than reusing a page whose POST/state was invalidated.
            if any(d.get("reload") for d in dl2):
                reloads += 1
                _d(f"download2 requested a captcha reload (#{reloads})")
                if reloads > 3:
                    raise ResolveError("captcha reload loop", retryable=True)
                dl2[:] = [d for d in dl2 if not d.get("reload")]
                await asyncio.sleep(2.0)
                if share:
                    await self._restart_from_share(page, share)
                elif await self._solve_turnstile(page, raise_on_timeout=False, timeout=35.0):
                    _d("late captcha solved after reload")
                continue

            errors = [d.get("error") for d in dl2 if d.get("error")]
            if errors:
                raise ResolveError(f"download2 refused: {errors[0]}", retryable=True)

            # Close ad tabs, but leave a real Cloudflare/datanodes challenge tab
            # for _handle_popup to solve.
            for pop in list(page.context.pages):
                if pop is page or pop is self._keepalive or pop in self.captcha_popups:
                    continue
                host = (urlparse(pop.url).hostname or "").lower()
                if not host:
                    # Still about:blank; _handle_popup owns the decision.
                    continue
                if (
                    host == "challenges.cloudflare.com"
                    or host.endswith(".challenges.cloudflare.com")
                    or host == "datanodes.to"
                    or host.endswith(".datanodes.to")
                ):
                    continue
                try:
                    await pop.close()
                except Exception:
                    pass

            # A second Turnstile can appear after the countdown, or after a
            # reload. Re-check before every click.
            if not await _eval(page, TOKEN_JS, default=0):
                if await _eval(page, TS_BOX_JS, default=None):
                    self.extra_captchas += 1
                    _d(f"extra Turnstile in main page (#{self.extra_captchas})")
                    if await self._solve_turnstile(
                        page, raise_on_timeout=False, timeout=35.0
                    ):
                        _d("extra Turnstile solved")
                        continue

            box = await _eval(page, FREE_BOX_JS, default=None)
            if not box:
                await asyncio.sleep(0.4)
                continue
            if box.get("disabled"):
                await asyncio.sleep(0.4)
                continue
            cx = box["x"] + box["w"] / 2
            cy = box["y"] + box["h"] / 2
            try:
                await page.mouse.move(cx - 120, cy - 60, steps=8)
                await asyncio.sleep(0.12)
                await page.mouse.move(cx, cy, steps=6)
                await asyncio.sleep(0.12)
                await page.mouse.click(cx, cy, delay=80)
                clicks += 1
                _d(f"free click {clicks} at {cx:.0f},{cy:.0f}")
            except PWError:
                pass
            await asyncio.sleep(1.4)
            if FORCE_RELOAD and clicks >= 1 and reloads == 0 and not captured:
                _d("DN_FORCE_RELOAD: injecting a download2 reload")
                dl2.append({"reload": True})
        if not captured:
            raise ResolveError(f"free download did not start after {clicks} clicks", retryable=True)

    async def _dump_failure(self, page: Page, code: str | None) -> None:
        try:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            stamp = utc_now().replace(":", "").replace("+", "_")
            base = self.debug_dir / f"{code or 'link'}-{stamp}"
            await page.screenshot(path=str(base) + ".png", full_page=True)
            html = await page.content()
            base.with_suffix(".html").write_text(html, encoding="utf-8", errors="replace")
        except Exception:
            pass
