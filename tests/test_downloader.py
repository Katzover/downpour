from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp import web

from dn.downloader import Downloader
from dn.models import BadPayload, DownloadError, RateLimited, ResolvedFile


@pytest_asyncio.fixture
async def server():
    data = os.urandom(3 * 1024 * 1024)

    async def file_handler(request: web.Request) -> web.StreamResponse:
        rng = request.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start = int(rng.split("=", 1)[1].split("-", 1)[0])
            body = data[start:]
            return web.Response(
                status=206,
                body=body,
                headers={
                    "Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}",
                    "Accept-Ranges": "bytes",
                },
                content_type="application/octet-stream",
            )
        return web.Response(
            body=data,
            headers={"Accept-Ranges": "bytes"},
            content_type="application/octet-stream",
        )

    async def norange_handler(request: web.Request) -> web.StreamResponse:
        return web.Response(body=data, content_type="application/octet-stream")

    async def html_handler(request: web.Request) -> web.StreamResponse:
        return web.Response(text="<html>ad</html>", content_type="text/html")

    async def real_html_handler(request: web.Request) -> web.StreamResponse:
        return web.Response(text="<html>real file</html>", content_type="text/html")

    async def rate_handler(request: web.Request) -> web.StreamResponse:
        return web.Response(status=429, text="slow down")

    async def redirect_bad_handler(request: web.Request) -> web.StreamResponse:
        raise web.HTTPFound("https://evil.example/payload.bin")

    app = web.Application()
    app.router.add_get("/file.bin", file_handler)
    app.router.add_get("/norange", norange_handler)
    app.router.add_get("/html", html_handler)
    app.router.add_get("/page.html", real_html_handler)
    app.router.add_get("/429", rate_handler)
    app.router.add_get("/redirect-bad", redirect_bad_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", data
    finally:
        await runner.cleanup()


def make_downloader():
    return Downloader(allowed_hosts={"127.0.0.1"})


def resolved(base: str, path: str = "/file.bin") -> ResolvedFile:
    return ResolvedFile(
        share_url="https://datanodes.to/test",
        direct_url=base + path,
        filename="file.bin",
    )


@pytest.mark.asyncio
async def test_full_download(server, tmp_path: Path):
    base, data = server
    d = make_downloader()
    try:
        result = await d.download(resolved(base), tmp_path)
    finally:
        await d.close()
    assert result.path.read_bytes() == data
    assert result.sha256 == hashlib.sha256(data).hexdigest()
    assert result.size == len(data)
    assert not (tmp_path / "file.bin.part").exists()


@pytest.mark.asyncio
async def test_resume_from_part(server, tmp_path: Path):
    base, data = server
    part = tmp_path / "file.bin.part"
    part.write_bytes(data[: 1024 * 1024])
    d = make_downloader()
    try:
        result = await d.download(resolved(base), tmp_path)
    finally:
        await d.close()
    assert result.path.read_bytes() == data
    assert result.resumed_from == 1024 * 1024
    assert result.sha256 == hashlib.sha256(data).hexdigest()


@pytest.mark.asyncio
async def test_restarts_when_server_ignores_range(server, tmp_path: Path):
    base, data = server
    part = tmp_path / "file.bin.part"
    part.write_bytes(data[: 1024 * 1024])
    d = make_downloader()
    try:
        result = await d.download(resolved(base, "/norange"), tmp_path)
    finally:
        await d.close()
    assert result.path.read_bytes() == data
    assert result.resumed_from == 0


@pytest.mark.asyncio
async def test_html_payload_rejected(server, tmp_path: Path):
    base, _ = server
    d = make_downloader()
    try:
        with pytest.raises(BadPayload):
            await d.download(resolved(base, "/html"), tmp_path)
    finally:
        await d.close()
    assert not (tmp_path / "file.bin").exists()


@pytest.mark.asyncio
async def test_real_html_file_is_allowed(server, tmp_path: Path):
    base, _ = server
    d = make_downloader()
    try:
        result = await d.download(
            ResolvedFile(
                share_url="https://datanodes.to/test",
                direct_url=base + "/page.html",
                filename="page.html",
            ),
            tmp_path,
        )
    finally:
        await d.close()
    assert result.path.read_text() == "<html>real file</html>"


@pytest.mark.asyncio
async def test_rate_limit(server, tmp_path: Path):
    base, _ = server
    d = make_downloader()
    try:
        with pytest.raises(RateLimited):
            await d.download(resolved(base, "/429"), tmp_path)
    finally:
        await d.close()


@pytest.mark.asyncio
async def test_refuses_offsite_redirect(server, tmp_path: Path):
    base, _ = server
    d = make_downloader()
    try:
        with pytest.raises(DownloadError) as exc:
            await d.download(resolved(base, "/redirect-bad"), tmp_path)
    finally:
        await d.close()
    assert "evil.example" in str(exc.value)


@pytest.mark.asyncio
async def test_refuses_non_allowlisted_host(tmp_path: Path):
    d = Downloader()
    try:
        with pytest.raises(DownloadError):
            await d.download(
                ResolvedFile(
                    share_url="https://datanodes.to/x",
                    direct_url="https://evil.example/file.bin",
                    filename="file.bin",
                ),
                tmp_path,
            )
    finally:
        await d.close()


@pytest.mark.asyncio
async def test_existing_file_is_skipped(server, tmp_path: Path):
    base, data = server
    (tmp_path / "file.bin").write_bytes(data)
    d = make_downloader()
    try:
        result = await d.download(resolved(base), tmp_path)
    finally:
        await d.close()
    assert result.skipped
    assert result.size == len(data)
