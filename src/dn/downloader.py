from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlparse

import aiohttp

from .models import (
    BadPayload,
    DownloadError,
    ExpiredLink,
    RateLimited,
    ResolvedFile,
)
from .util import filename_from_url, human_rate, is_direct_file_url

DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)


@dataclass
class DownloadResult:
    path: Path
    size: int
    sha256: str
    resumed_from: int = 0
    elapsed: float = 0.0
    skipped: bool = False


class Downloader:
    """One HTTP stream per file, with resume and integrity checks."""

    def __init__(
        self,
        *,
        user_agent: str = DEFAULT_UA,
        chunk_size: int = 1024 * 1024,
        connect_timeout: float = 30.0,
        read_timeout: float = 120.0,
        allowed_hosts: set[str] | None = None,
    ):
        self.user_agent = user_agent
        self.chunk_size = chunk_size
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.allowed_hosts = allowed_hosts
        self._session: aiohttp.ClientSession | None = None
        self._connector: aiohttp.TCPConnector | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._connector = aiohttp.TCPConnector(
                limit=0,
                limit_per_host=0,
                ttl_dns_cache=300,
                enable_cleanup_closed=True,
            )
            self._session = aiohttp.ClientSession(
                connector=self._connector,
                timeout=aiohttp.ClientTimeout(
                    total=None,
                    sock_connect=self.connect_timeout,
                    sock_read=self.read_timeout,
                ),
                auto_decompress=False,
                trust_env=False,
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
        if self._connector is not None:
            await self._connector.close()
            self._connector = None

    def _validate_url(self, url: str) -> None:
        if is_direct_file_url(url):
            return
        host = (urlparse(url).hostname or "").lower()
        if self.allowed_hosts and host in self.allowed_hosts:
            return
        raise DownloadError(f"refusing non-datanodes URL: {url[:140]}", retryable=False)

    async def _open(self, session: aiohttp.ClientSession, url: str, headers: dict[str, str]):
        """Open a response, validating every redirect hop before following it."""
        current = url
        for _ in range(4):
            self._validate_url(current)
            resp = await session.get(current, headers=headers, allow_redirects=False)
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
                await resp.release()
                if not loc:
                    raise DownloadError("redirect without Location", retryable=False)
                current = urljoin(current, loc)
                continue
            return resp
        raise DownloadError("too many redirects", retryable=False)

    async def download(
        self,
        resolved: ResolvedFile,
        dest_dir: Path,
        *,
        target: Path | None = None,
        progress=None,
        expected_sha256: str | None = None,
    ) -> DownloadResult:
        if not is_direct_file_url(resolved.direct_url):
            host = (urlparse(resolved.direct_url).hostname or "").lower()
            if not (self.allowed_hosts and host in self.allowed_hosts):
                raise DownloadError(
                    f"refusing non-datanodes URL: {resolved.direct_url[:120]}", retryable=False
                )
        dest_dir.mkdir(parents=True, exist_ok=True)
        final = target or (dest_dir / filename_from_url(resolved.direct_url, resolved.filename))
        part = final.with_name(final.name + ".part")

        if final.exists():
            size = final.stat().st_size
            digest = ""
            if expected_sha256:
                digest = await asyncio.to_thread(self._hash_file, final)
                if digest.lower() != expected_sha256.lower():
                    raise DownloadError(
                        f"existing file hash mismatch: {final.name}", retryable=False
                    )
            return DownloadResult(
                path=final, size=size, sha256=digest, skipped=True, elapsed=0.0
            )

        resumed_from = part.stat().st_size if part.exists() else 0
        headers = {
            "User-Agent": self.user_agent,
            "Referer": "https://datanodes.to/",
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Connection": "keep-alive",
        }
        if resumed_from:
            headers["Range"] = f"bytes={resumed_from}-"

        session = await self._get_session()
        t0 = time.monotonic()
        total: int | None = None
        written = resumed_from
        hash_obj = hashlib.sha256()
        last_report = 0.0
        rate = 0.0
        window_start = t0
        window_bytes = 0

        if resumed_from:
            # Hash the already-downloaded prefix so the final digest is complete.
            await asyncio.to_thread(self._hash_into, part, hash_obj)

        try:
            resp = await self._open(session, resolved.direct_url, headers)
            async with resp:
                if resp.status == 416:
                    total = self._total_from_content_range(resp.headers.get("Content-Range"))
                    if total is not None and resumed_from == total:
                        os.replace(part, final)
                        digest = await asyncio.to_thread(self._hash_file, final)
                        return DownloadResult(
                            path=final,
                            size=total,
                            sha256=digest,
                            resumed_from=resumed_from,
                            elapsed=time.monotonic() - t0,
                        )
                    part.unlink(missing_ok=True)
                    raise DownloadError("range rejected; restarting", retryable=True)
                if resp.status in (401, 403, 404, 410):
                    raise ExpiredLink(f"direct link rejected with HTTP {resp.status}")
                if resp.status in (429, 503):
                    raise RateLimited(f"server returned HTTP {resp.status}", status=resp.status)
                if resp.status not in (200, 206):
                    raise DownloadError(f"unexpected HTTP {resp.status}", retryable=resp.status >= 500)

                ctype = (resp.headers.get("Content-Type") or "").lower()
                lower_name = final.name.lower()
                if ctype.startswith("text/html") and not lower_name.endswith(
                    (".html", ".htm", ".xhtml")
                ):
                    raise BadPayload(f"server returned {ctype or 'HTML'} instead of a file")
                if "application/json" in ctype and not lower_name.endswith(".json"):
                    raise BadPayload(f"server returned {ctype} instead of a file")

                if resp.status == 200:
                    if resumed_from:
                        # Server ignored Range. Start over.
                        resumed_from = 0
                        written = 0
                        hash_obj = hashlib.sha256()
                        mode = "wb"
                    else:
                        mode = "wb"
                    length = resp.headers.get("Content-Length")
                    total = int(length) if length and length.isdigit() else None
                else:
                    mode = "ab"
                    cr_total = self._total_from_content_range(resp.headers.get("Content-Range"))
                    if cr_total is not None:
                        total = cr_total
                    else:
                        length = resp.headers.get("Content-Length")
                        total = (written + int(length)) if length and length.isdigit() else None

                if total is not None and written > total:
                    part.unlink(missing_ok=True)
                    raise DownloadError("partial larger than remote file; restarting", retryable=True)
                if total is not None:
                    free = shutil.disk_usage(dest_dir).free
                    if free < (total - written) + 64 * 1024 * 1024:
                        raise DownloadError(
                            f"not enough disk space for {final.name}: "
                            f"{free} free, {total - written} needed",
                            retryable=False,
                        )

                with part.open(mode) as fh:
                    async for chunk in resp.content.iter_chunked(self.chunk_size):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        hash_obj.update(chunk)
                        written += len(chunk)
                        window_bytes += len(chunk)
                        now = time.monotonic()
                        if now - last_report >= 0.5:
                            elapsed_window = max(now - window_start, 1e-6)
                            rate = window_bytes / elapsed_window
                            if progress:
                                progress(written, total, rate)
                            last_report = now
                            window_start = now
                            window_bytes = 0
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
        except (ExpiredLink, RateLimited, BadPayload, DownloadError):
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise DownloadError(f"{type(e).__name__}: {e}", retryable=True)
        except OSError as e:
            raise DownloadError(f"disk write failed: {e}", retryable=False)

        if total is not None and written != total:
            raise DownloadError(
                f"incomplete file: {written} of {total} bytes (kept .part for resume)",
                retryable=True,
            )
        if written == 0:
            raise DownloadError("empty response", retryable=True)

        os.replace(part, final)
        digest = hash_obj.hexdigest()
        if expected_sha256 and digest.lower() != expected_sha256.lower():
            final.unlink(missing_ok=True)
            raise DownloadError("downloaded file hash mismatch", retryable=True)
        if progress:
            progress(written, total or written, rate)
        return DownloadResult(
            path=final,
            size=written,
            sha256=digest,
            resumed_from=resumed_from,
            elapsed=time.monotonic() - t0,
        )

    @staticmethod
    def _total_from_content_range(value: str | None) -> int | None:
        if not value:
            return None
        # bytes 0-1023/1048576  or  bytes */1048576
        try:
            _, _, total = value.partition("/")
            total = total.strip()
            return int(total) if total.isdigit() else None
        except Exception:
            return None

    @staticmethod
    def _hash_file(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    @staticmethod
    def _hash_into(path: Path, h) -> None:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                h.update(chunk)
