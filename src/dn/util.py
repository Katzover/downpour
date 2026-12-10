from __future__ import annotations

import os
import re
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

DATANODES_HOST = "datanodes.to"
CODE_RE = re.compile(r"^[A-Za-z0-9]{8,20}$")
INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
FILE_EXT_RE = re.compile(
    r"\.(?:r(?:ar|\d{2})|zip|7z|tar|gz|bz2|xz|bin|iso|exe|msi|apk|mkv|mp4|avi|mov|"
    r"wav|flac|mp3|png|jpe?g|webp|pdf|txt|part\d+|001)(?:$|[?#])",
    re.I,
)


class LinkError(ValueError):
    pass


def normalize_url(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        raise LinkError("empty link")
    if "://" not in raw:
        raw = "https://" + raw.lstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise LinkError(f"unsupported scheme: {parsed.scheme}")
    if not parsed.hostname:
        raise LinkError("link has no host")
    return raw


def host_is_datanodes(host: str | None) -> bool:
    if not host:
        return False
    host = host.lower().split(":", 1)[0].rstrip(".")
    return host == DATANODES_HOST or host.endswith("." + DATANODES_HOST)


def file_code(url: str) -> str | None:
    """Return the datanodes file code from a share URL or a bare code."""
    url = url.strip()
    if CODE_RE.match(url) and "/" not in url:
        return url
    try:
        parsed = urlparse(normalize_url(url))
    except LinkError:
        return None
    if not host_is_datanodes(parsed.hostname):
        return None
    for part in parsed.path.strip("/").split("/"):
        if CODE_RE.match(part):
            return part
    return None


def share_url(raw: str) -> str:
    """Canonical share URL for a datanodes link or bare file code."""
    code = file_code(raw)
    if not code:
        raise LinkError(f"not a datanodes share link: {raw}")
    return f"https://{DATANODES_HOST}/{code}"


def is_direct_file_url(url: str) -> bool:
    """True for the CDN/file handoff, never for a datanodes HTML page."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if not host_is_datanodes(host):
        return False
    path = unquote(parsed.path or "")
    if path in ("", "/") or path.rstrip("/") in (
        "/download",
        "/download/",
        "/premium",
        "/login",
        "/register",
        "/upload",
        "/check_files",
        "/app",
    ):
        return False
    low_path = path.lower()
    if "/d/" in low_path or low_path.startswith("/d/"):
        return True
    if "/dl/" in low_path or low_path.startswith("/dl/"):
        return True
    if "dlproxy" in url.lower():
        return True
    # A datanodes subdomain serving a file-shaped path.
    if host != DATANODES_HOST and host != "www." + DATANODES_HOST:
        return bool(FILE_EXT_RE.search(low_path))
    return False


def filename_from_url(url: str, fallback: str = "download.bin") -> str:
    parsed = urlparse(url)
    name = unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1])
    name = sanitize_filename(name)
    return name or fallback


def sanitize_filename(name: str, fallback: str = "download.bin") -> str:
    name = unquote(name or "").strip()
    name = INVALID_FILENAME.sub("_", name).strip(" .")
    if not name or name in (".", ".."):
        return fallback
    # Keep well below the common 255-byte filesystem limit.
    if len(name.encode("utf-8")) > 240:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 20:
            keep = 240 - len(ext.encode("utf-8")) - 1
            name = stem.encode("utf-8")[:keep].decode("utf-8", "ignore") + "." + ext
        else:
            name = name.encode("utf-8")[:240].decode("utf-8", "ignore")
    return name or fallback


def unique_path(directory: Path, filename: str) -> Path:
    """A path that does not collide with an existing complete file.

    An existing ``.part`` is deliberately *not* a collision: it is an
    interrupted download of this same file and the downloader must resume it.
    """
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for i in range(1, 10000):
        alt = directory / f"{stem} ({i}){suffix}"
        if not alt.exists():
            return alt
    raise RuntimeError(f"could not find a free filename for {filename}")


def read_links(inputs: list[str]) -> list[str]:
    """Expand CLI inputs: URLs, files, directories, or '-' for stdin."""
    out: list[str] = []
    seen: set[str] = set()

    def add(line: str) -> None:
        line = line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            return
        # Tolerate comma/space separated lists and quoted lines.
        for token in re.split(r"[,\s]+", line.strip().strip("\"'")):
            token = token.strip()
            if token and token not in seen:
                seen.add(token)
                out.append(token)

    for item in inputs:
        if item == "-":
            for line in sys.stdin:
                add(line)
            continue
        p = Path(item).expanduser()
        if p.is_dir():
            for child in sorted(p.iterdir()):
                if child.is_file() and not child.name.startswith("."):
                    with child.open("r", encoding="utf-8", errors="replace") as fh:
                        for line in fh:
                            add(line)
            continue
        if p.is_file():
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    add(line)
            continue
        add(item)
    return out


def human_bytes(n: float | int | None) -> str:
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def human_rate(bps: float | None) -> str:
    if not bps:
        return "0 B/s"
    return human_bytes(bps) + "/s"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pid_alive(pid: int) -> bool:
    """Cross-platform liveness check that never signals the target.

    On Windows os.kill(pid, 0) is not a no-op: it maps to TerminateProcess.
    """
    if pid <= 0:
        return False
    if sys.platform.startswith("win"):
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def app_dir(kind: str) -> Path:
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / "dn" / kind
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "dn"
        return base / kind
    if kind == "config":
        return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "dn"
    if kind == "state":
        return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "dn"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "dn"
