from __future__ import annotations

import asyncio
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .util import app_dir, free_port, pid_alive

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")


@dataclass(frozen=True)
class BrowserInfo:
    name: str
    path: str
    family: str = "chromium"

    def version(self) -> str:
        try:
            out = subprocess.run(
                [self.path, "--version"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=subprocess.CREATE_NO_WINDOW if IS_WIN else 0,
            )
            text = (out.stdout or out.stderr or "").strip().splitlines()
            return text[0][:120] if text else "unknown"
        except Exception:
            return "unknown"


def _candidates() -> list[BrowserInfo]:
    out: list[BrowserInfo] = []
    seen: set[str] = set()

    def add(name: str, path: str | Path | None) -> None:
        if not path:
            return
        p = Path(path)
        if not p.is_file():
            return
        key = str(p).lower()
        if key in seen:
            return
        seen.add(key)
        out.append(BrowserInfo(name, str(p)))

    if IS_WIN:
        roots = [
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ]
        rels = {
            "chrome": [
                r"Google\Chrome\Application\chrome.exe",
                r"Google\Chrome Beta\Application\chrome.exe",
                r"Google\Chrome Dev\Application\chrome.exe",
            ],
            "edge": [r"Microsoft\Edge\Application\msedge.exe"],
            "brave": [r"BraveSoftware\Brave-Browser\Application\brave.exe"],
            "chromium": [r"Chromium\Application\chrome.exe"],
            "vivaldi": [r"Vivaldi\Application\vivaldi.exe"],
            "opera": [r"Programs\Opera\launcher.exe", r"Programs\Opera\opera.exe"],
        }
        for root in roots:
            if not root:
                continue
            for name, paths in rels.items():
                for rel in paths:
                    add(name, Path(root) / rel)
        # Playwright's bundled Chromium (works for upload; not preferred for Turnstile)
        ms = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
        if ms.is_dir():
            for d in sorted(ms.glob("chromium-*/chrome-win/chrome.exe"), reverse=True):
                add("playwright-chromium", d)
                break
    elif IS_MAC:
        for name, rel in {
            "chrome": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "edge": "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "brave": "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "chromium": "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "vivaldi": "/Applications/Vivaldi.app/Contents/MacOS/Vivaldi",
        }.items():
            add(name, rel)
    else:
        for name, bins in {
            "chrome": ["google-chrome", "google-chrome-stable"],
            "chromium": ["chromium", "chromium-browser"],
            "edge": ["microsoft-edge", "microsoft-edge-stable"],
            "brave": ["brave-browser", "brave"],
            "vivaldi": ["vivaldi-stable", "vivaldi"],
            "opera": ["opera"],
        }.items():
            for b in bins:
                add(name, shutil.which(b))

    order = {"chrome": 0, "chromium": 1, "edge": 2, "brave": 3, "vivaldi": 4, "opera": 5, "playwright-chromium": 9}
    out.sort(key=lambda b: (order.get(b.name, 8), b.path.lower()))
    return out


def discover_browsers() -> list[BrowserInfo]:
    return _candidates()


def pick_browser(name: str = "auto") -> BrowserInfo:
    browsers = discover_browsers()
    if not browsers:
        raise RuntimeError(
            "no Chromium-family browser found. Install Google Chrome, Chromium, Edge or Brave, "
            "or pass --browser /path/to/chrome"
        )
    if name and name != "auto":
        low = name.lower()
        for b in browsers:
            if b.name == low:
                return b
        p = Path(name).expanduser()
        if p.is_file():
            return BrowserInfo(p.name or "custom", str(p))
        raise RuntimeError(f"browser not found: {name}. Known: {', '.join(b.name for b in browsers)}")
    return browsers[0]


def xvfb_path() -> str | None:
    return shutil.which("Xvfb")


class VirtualDisplay:
    """A private Xvfb display so a headful Chrome is invisible on Linux."""

    def __init__(self, size: str = "1440x900x24"):
        self.size = size
        self.display: str | None = None
        self.proc: subprocess.Popen | None = None
        self.log_path = app_dir("state") / "logs" / "xvfb.log"

    def start(self) -> str:
        if not IS_LINUX:
            return ""
        # Always use a private display when asked: an existing $DISPLAY means a
        # real desktop, and a real desktop means a visible Chrome window.
        exe = xvfb_path()
        if not exe:
            raise RuntimeError(
                "no DISPLAY and Xvfb is not installed. Install xorg-x11-server-Xvfb "
                "(Fedora: sudo dnf install xorg-x11-server-Xvfb) or run inside the provided Distrobox."
            )
        for n in range(99, 199):
            if Path(f"/tmp/.X11-unix/X{n}").exists() or Path(f"/tmp/.X{n}-lock").exists():
                continue
            self.display = f":{n}"
            break
        if not self.display:
            raise RuntimeError("no free X display number")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            Path("/tmp/.X11-unix").mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        log = self.log_path.open("ab")
        self.proc = subprocess.Popen(
            [exe, self.display, "-screen", "0", self.size, "-nolisten", "tcp", "-ac"],
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        sock = Path(f"/tmp/.X11-unix/X{self.display[1:]}")
        deadline = time.time() + 10
        while time.time() < deadline:
            if sock.exists():
                return self.display
            if self.proc.poll() is not None:
                raise RuntimeError(f"Xvfb exited with {self.proc.returncode}; see {self.log_path}")
            time.sleep(0.1)
        raise RuntimeError(f"Xvfb did not create {sock}")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None


class BrowserSession:
    """Spawn a real Chromium-family browser and attach over CDP.

    This is deliberately *not* Playwright's launch path. Playwright adds
    automation switches and a fresh profile; Cloudflare's Turnstile rejects that
    combination on datanodes (challenge platform answers 401). A browser we
    spawn ourselves keeps a normal profile and normal command line.
    """

    def __init__(
        self,
        browser: BrowserInfo,
        *,
        profile_dir: Path | None = None,
        use_xvfb: bool = True,
        no_sandbox: bool = False,
        extra_args: list[str] | None = None,
        log_dir: Path | None = None,
    ):
        self.browser = browser
        self.profile_dir = profile_dir or (app_dir("data") / "browser" / browser.name)
        self.use_xvfb = use_xvfb
        self.no_sandbox = no_sandbox
        self.extra_args = extra_args or []
        self.log_dir = log_dir or (app_dir("state") / "logs")
        self.port = 0
        self.proc: subprocess.Popen | None = None
        self.display: VirtualDisplay | None = None
        self._browser = None
        self._playwright = None
        self._log = None
        self._profile_lock: Path | None = None

    def _args(self, display: str) -> list[str]:
        args = [
            self.browser.path,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-quic",
            "--disable-features=EncryptedClientHello,UseDnsHttpsSvcb",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
            "--disable-search-engine-choice-screen",
            "--window-size=1440,900",
            "--lang=en-US",
            "about:blank",
        ]
        if IS_LINUX:
            args.insert(-1, "--disable-dev-shm-usage")
            args.insert(-1, "--password-store=basic")
        if not display:
            args.insert(-1, "--window-position=-3000,-3000")
        else:
            args.insert(-1, "--window-position=0,0")
        if self.no_sandbox:
            args.insert(-1, "--no-sandbox")
        elif IS_LINUX and (
            Path("/run/.containerenv").exists() or os.environ.get("container")
        ):
            # Distrobox/Podman often lacks the setuid sandbox Chrome expects.
            args.insert(-1, "--no-sandbox")
        args[-1:-1] = self.extra_args
        return args

    def _acquire_profile_lock(self) -> None:
        lock = self.profile_dir / ".dn-profile.lock"
        for _ in range(2):
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode("ascii"))
                os.close(fd)
                self._profile_lock = lock
                return
            except FileExistsError:
                pid = None
                try:
                    pid = int(lock.read_text(encoding="ascii").strip())
                except Exception:
                    pass
                if pid and pid_alive(pid):
                    raise RuntimeError(
                        "browser profile is already in use by another dn run "
                        f"(pid {pid}). Wait for it, or pass --profile <dir>."
                    )
                try:
                    lock.unlink()
                except OSError:
                    pass
        raise RuntimeError(f"could not lock browser profile {self.profile_dir}")

    def _start_sync(self) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        if not IS_WIN:
            try:
                os.chmod(self.profile_dir, 0o700)
            except OSError:
                pass
        self._acquire_profile_lock()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        display = ""
        if IS_LINUX and self.use_xvfb:
            self.display = VirtualDisplay()
            display = self.display.start()
        self.port = free_port()
        self._log = (self.log_dir / f"browser-{self.browser.name}.log").open("ab")
        args = self._args(display)
        env = os.environ.copy()
        if display:
            env["DISPLAY"] = display
        self.proc = subprocess.Popen(
            args,
            env=env,
            stdout=self._log,
            stderr=self._log,
            start_new_session=not IS_WIN,
        )
        deadline = time.time() + 35
        last_err = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"{self.browser.name} exited with {self.proc.returncode}; "
                    f"see {self.log_dir / f'browser-{self.browser.name}.log'}"
                )
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/json/version", timeout=1.0
                ) as resp:
                    if resp.status == 200:
                        return
            except Exception as e:
                last_err = e
            time.sleep(0.25)
        raise RuntimeError(f"browser CDP did not start: {last_err}")

    async def start(self) -> "BrowserSession":
        await asyncio.to_thread(self._start_sync)
        return self

    async def connect(self):
        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.connect_over_cdp(
            f"http://127.0.0.1:{self.port}"
        )
        return self._browser

    @property
    def browser_handle(self):
        if self._browser is None:
            raise RuntimeError("browser not connected")
        return self._browser

    def default_context(self):
        contexts = self.browser_handle.contexts
        if contexts:
            return contexts[0]
        return None

    async def close(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=8)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None
        if self.display:
            self.display.stop()
            self.display = None
        if self._log:
            try:
                self._log.close()
            except Exception:
                pass
            self._log = None
        if self._profile_lock:
            try:
                self._profile_lock.unlink()
            except OSError:
                pass
            self._profile_lock = None

    def __enter__(self):
        raise TypeError("use 'await BrowserSession().start()'")

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, *exc):
        await self.close()


def browser_doctor() -> list[dict]:
    rows = []
    for b in discover_browsers():
        rows.append({"name": b.name, "path": b.path, "version": b.version()})
    return rows
