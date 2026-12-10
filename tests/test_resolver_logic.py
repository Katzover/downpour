from __future__ import annotations

from types import SimpleNamespace

import pytest

from dn.resolver import Resolver


class FakeMouse:
    def __init__(self, page):
        self.page = page

    async def move(self, *a, **kw):
        return None

    async def click(self, x, y, delay=0):
        self.page.clicks.append((x, y))
        if self.page.on_click:
            self.page.on_click()


class FakePage:
    def __init__(self):
        self.token = 1
        self.free_clicks = 0
        self.clicks = []
        self.on_click = None
        self.mouse = FakeMouse(self)
        self.context = SimpleNamespace(pages=[self])
        self.url = "https://datanodes.to/download"

    async def evaluate(self, js):
        if "cf-turnstile-response" in js:
            return self.token
        if "adblock" in js:
            return False
        if "verification failed" in js:
            return False
        if "data-dl-free" in js:
            return {"x": 100, "y": 100, "w": 200, "h": 50, "disabled": False}
        if ".cf-turnstile" in js:
            return None
        return None

    def is_closed(self):
        return False


@pytest.mark.asyncio
async def test_press_free_recovers_from_download2_reload():
    resolver = Resolver(None)  # browser not used by _press_free
    page = FakePage()
    captured: list[str] = []
    dl2 = [{"reload": True}]

    def on_free_click():
        page.free_clicks += 1
        if page.free_clicks >= 2:
            captured.append("https://node42.datanodes.to:8443/d/x/a.bin")

    page.on_click = on_free_click
    await resolver._press_free(page, captured, dl2)
    assert captured
    assert not any(d.get("reload") for d in dl2)
    assert page.free_clicks >= 2


@pytest.mark.asyncio
async def test_press_free_raises_on_server_error():
    from dn.models import ResolveError

    resolver = Resolver(None)
    page = FakePage()
    with pytest.raises(ResolveError):
        await resolver._press_free(page, [], [{"error": "captcha failed"}])
