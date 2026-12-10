from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .browsers import BrowserSession, pick_browser
from .downloader import Downloader
from .models import DownloadError, ExpiredLink, RateLimited, ResolveError, ResolvedFile
from .resolver import Resolver
from .scheduler import AdaptiveController, controller_from_max
from .state import StateStore
from .util import (
    app_dir,
    filename_from_url,
    human_bytes,
    human_rate,
    is_direct_file_url,
    pid_alive,
    sanitize_filename,
    share_url,
)


@dataclass
class RunConfig:
    links: list[str]
    output_dir: Path
    max_streams: int | str = "auto"
    browser: str = "auto"
    profile_dir: Path | None = None
    use_xvfb: bool = True
    no_sandbox: bool = False
    retries: int = 3
    resolve_retries: int = 2
    resolve_concurrency: int = 1
    block_heavy: bool = True
    json_output: bool = False
    state_path: Path | None = None
    manifest: bool = True
    force: bool = False
    extra_browser_args: list[str] = field(default_factory=list)
    extract: bool = False
    extract_dir: Path | None = None
    delete_parts: bool = False


class Runner:
    def __init__(self, cfg: RunConfig):
        self.cfg = cfg
        self.output_dir = Path(cfg.output_dir).expanduser().resolve()
        self.state = StateStore(cfg.state_path)
        self.controller: AdaptiveController = controller_from_max(cfg.max_streams)
        self.downloader = Downloader()
        self.session: BrowserSession | None = None
        self.resolver: Resolver | None = None
        self.resolve_sem = asyncio.Semaphore(
            min(3, max(1, cfg.resolve_concurrency))
        )
        self.resolve_tasks: set[asyncio.Task] = set()
        self.stop = asyncio.Event()
        self.targets: dict[str, Path] = {}
        self.queue: asyncio.Queue[ResolvedFile | None] = asyncio.Queue()
        self.active: dict[asyncio.Task, ResolvedFile] = {}
        self.done = 0
        self.failed = 0
        self.failed_links: list[tuple[str, str]] = []
        self.extracted = 0
        self.total = 0
        self.started = time.monotonic()
        self.bytes_done = 0
        self.last_status = 0.0
        self.last_tick = time.monotonic()
        self._manifest = None
        self._run_id: int | None = None
        self._lock_path: Path | None = None
        self._stop_file = app_dir("state") / "dn.stop"
        self._stop_task: asyncio.Task | None = None
        self.show_progress = (not cfg.json_output) and bool(
            getattr(sys.stdout, "isatty", lambda: False)()
        )

    def _acquire_lock(self) -> None:
        lock = self.output_dir / ".dn.lock"
        for _ in range(2):
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode("ascii"))
                os.close(fd)
                self._lock_path = lock
                return
            except FileExistsError:
                pid = None
                try:
                    pid = int(lock.read_text(encoding="ascii").strip())
                except Exception:
                    pass
                if pid and pid_alive(pid):
                    raise SystemExit(
                        f"another dn run is already using {self.output_dir} (pid {pid})"
                    )
                try:
                    lock.unlink()
                except OSError:
                    pass
        raise SystemExit(f"could not lock {self.output_dir}")

    def _release_lock(self) -> None:
        if self._lock_path:
            try:
                self._lock_path.unlink()
            except OSError:
                pass
            self._lock_path = None

    def log(self, kind: str, message: str, **fields) -> None:
        if self.cfg.json_output:
            print(json.dumps({"type": kind, "msg": message, "ts": time.time(), **fields}), flush=True)
            return
        print(message, flush=True)

    def _prepare_links(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in self.cfg.links:
            raw = raw.strip()
            if not raw or raw.startswith("#"):
                continue
            if is_direct_file_url(raw):
                key = raw
            else:
                try:
                    key = share_url(raw)
                except Exception as e:
                    self.log("error", f"[skip] {raw}: {e}")
                    continue
            if key in seen:
                continue
            seen.add(key)
            out.append(key)
        return out

    def _assign_target(self, item: ResolvedFile) -> Path:
        existing = self.targets.get(item.share_url)
        if existing is not None:
            return existing
        base = sanitize_filename(item.filename)
        candidate = self.output_dir / base
        used = set(self.targets.values())
        if (candidate.exists() and not self.cfg.force) or candidate in used:
            stem = candidate.stem
            suffix = candidate.suffix
            for i in range(1, 10000):
                alt = self.output_dir / f"{stem} ({i}){suffix}"
                if not alt.exists() and alt not in used:
                    candidate = alt
                    break
        self.targets[item.share_url] = candidate
        return candidate

    async def _start_browser(self) -> None:
        info = pick_browser(self.cfg.browser)
        self.session = BrowserSession(
            info,
            profile_dir=self.cfg.profile_dir,
            use_xvfb=self.cfg.use_xvfb,
            no_sandbox=self.cfg.no_sandbox,
            extra_args=self.cfg.extra_browser_args,
        )
        self.log("browser", f"[browser] {info.name}: {info.path}")
        await self.session.start()
        await self.session.connect()
        self.resolver = Resolver(
            self.session,
            block_heavy=self.cfg.block_heavy,
        )

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            self._stop_file.unlink()
        except OSError:
            pass

        def request_stop() -> None:
            self.stop.set()
            for task in list(self.active) + list(self.resolve_tasks):
                task.cancel()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, request_stop)
            except (NotImplementedError, RuntimeError, ValueError):
                try:
                    signal.signal(
                        sig, lambda *_: loop.call_soon_threadsafe(request_stop)
                    )
                except Exception:
                    pass

    async def _watch_stop_file(self) -> None:
        while not self.stop.is_set():
            if self._stop_file.exists():
                self.stop.set()
                for task in list(self.active) + list(self.resolve_tasks):
                    task.cancel()
                return
            await asyncio.sleep(0.5)

    async def run(self) -> int:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._acquire_lock()
        self._install_signal_handlers()
        links = self._prepare_links()
        if not links:
            self.state.close()
            self._release_lock()
            raise SystemExit("no usable datanodes links")
        self.state.add_links(str(self.output_dir), links)

        pending: list[str] = []
        skipped = 0
        for link in links:
            row = self.state.get(str(self.output_dir), link)
            if row and row["filename"]:
                self.targets[link] = self.output_dir / row["filename"]
            if row and row["status"] == "done" and row["filename"]:
                if not self.cfg.force and (self.output_dir / row["filename"]).exists():
                    skipped += 1
                    continue
            pending.append(link)
        links = pending
        self.done = skipped
        self.total = len(links) + skipped
        if not links:
            self.log("summary", f"[done] all {skipped} file(s) already in {self.output_dir}")
            self.state.finish_run(
                self.state.start_run(str(self.output_dir), 0), done=skipped, failed=0, status="finished"
            )
            self.state.close()
            self._release_lock()
            return 0

        self._run_id = self.state.start_run(str(self.output_dir), self.total)
        if self.cfg.manifest:
            self._manifest = (self.output_dir / "manifest.jsonl").open("a", encoding="utf-8")

        shares = [l for l in links if not is_direct_file_url(l)]
        if shares:
            try:
                await self._start_browser()
            except Exception:
                if self.session:
                    await self.session.close()
                if self._manifest:
                    self._manifest.close()
                    self._manifest = None
                if self._run_id is not None:
                    self.state.finish_run(
                        self._run_id, done=self.done, failed=self.total, status="browser_failed"
                    )
                self.state.close()
                self._release_lock()
                raise

        self.log(
            "start",
            f"[start] {len(links)} link(s) -> {self.output_dir}  streams={self.controller.limit}"
            f"{' auto' if str(self.cfg.max_streams).lower() == 'auto' else ''}",
        )

        producer = asyncio.create_task(self._produce(links))
        consumer = asyncio.create_task(self._consume())
        self._stop_task = asyncio.create_task(self._watch_stop_file())
        try:
            await asyncio.gather(producer, consumer)
        except asyncio.CancelledError:
            pass
        finally:
            if self.cfg.extract and not self.stop.is_set():
                await self._extract_phase()
            self.stop.set()
            if self._stop_task:
                self._stop_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._stop_task
            try:
                self._stop_file.unlink()
            except OSError:
                pass
            for item in list(self.active.values()):
                try:
                    self.state.set_status(
                        str(self.output_dir),
                        item.share_url,
                        "pending",
                        error="stopped; .part kept for resume",
                    )
                except Exception:
                    pass
            for task in list(self.active):
                task.cancel()
            if self.active:
                await asyncio.gather(*self.active, return_exceptions=True)
            if self.session:
                await self.session.close()
            await self.downloader.close()
            if self._manifest:
                self._manifest.close()
            elapsed = time.monotonic() - self.started
            if self._run_id is not None:
                self.state.finish_run(
                    self._run_id,
                    done=self.done,
                    failed=self.failed,
                    status="finished" if self.failed == 0 else "finished_with_errors",
                )
            self.log(
                "summary",
                f"[done] {self.done}/{self.total} files, {self.failed} failed, "
                f"{human_bytes(self.bytes_done)} in {elapsed:.0f}s "
                f"({human_rate(self.bytes_done / elapsed if elapsed else 0)})"
                + (f", {self.extracted} extracted" if self.cfg.extract else ""),
                done=self.done,
                failed=self.failed,
                bytes=self.bytes_done,
                elapsed=elapsed,
            )
            if self.failed_links:
                self.log("failed", "[failed] " + ", ".join(u for u, _ in self.failed_links[:10]))
                if len(self.failed_links) > 10:
                    self.log("failed", f"[failed] ... and {len(self.failed_links) - 10} more")
            self.state.close()
            self._release_lock()
        return 0 if self.failed == 0 else 1

    async def _extract_phase(self) -> None:
        """Auto-extract single and multipart archives found in the output dir."""
        from .archive import describe_set, extract_all

        dest = self.cfg.extract_dir or self.output_dir
        try:
            results = await asyncio.to_thread(
                extract_all,
                self.output_dir,
                dest_dir=dest,
                overwrite=self.cfg.force,
                keep_parts=not self.cfg.delete_parts,
            )
        except Exception as e:
            self.log("error", f"[extract] scan failed: {type(e).__name__}: {e}")
            return
        if not results:
            self.log("extract", "[extract] no archives found")
            return
        for res in results:
            aset = res.archive_set
            if res.status == "ok":
                self.extracted += 1
                self.log(
                    "extract",
                    f"[extract] {describe_set(aset)} -> {res.dest}",
                    archive=aset.first_part.name,
                    dest=str(res.dest),
                )
            elif res.status == "skipped":
                self.log(
                    "extract",
                    f"[extract] skip {aset.name} ({res.message})",
                    archive=aset.first_part.name,
                )
            else:
                self.failed += 1
                self.failed_links.append((str(aset.first_part), res.message))
                self.log("error", f"[extract] {aset.first_part.name}: {res.message}")

    async def _produce(self, links: list[str]) -> None:
        async def one(link: str) -> None:
            if self.stop.is_set():
                return
            if is_direct_file_url(link):
                resolved = ResolvedFile(
                    share_url=link,
                    direct_url=link,
                    filename=filename_from_url(link),
                )
                self._assign_target(resolved)
                await self.queue.put(resolved)
                return
            self.state.set_status(str(self.output_dir), link, "resolving")
            try:
                if self.resolver is None:
                    raise ResolveError("browser resolver is not available", retryable=False)
                async with self.resolve_sem:
                    resolved = await self.resolver.resolve(link, retries=self.cfg.resolve_retries)
                self.state.set_resolved(
                    str(self.output_dir),
                    link,
                    direct_url=resolved.direct_url,
                    filename=resolved.filename,
                    code=resolved.code,
                    size=resolved.size,
                )
                self.log(
                    "resolved",
                    f"[resolve] {resolved.code or '?'} -> {resolved.filename}",
                    code=resolved.code,
                    filename=resolved.filename,
                )
                self._assign_target(resolved)
                await self.queue.put(resolved)
            except ResolveError as e:
                self.failed += 1
                self.failed_links.append((link, str(e)))
                self.state.set_status(
                    str(self.output_dir), link, "failed", error=str(e), increment_attempts=True
                )
                self.log("error", f"[fail] {link}: {e}", url=link)
            except Exception as e:
                self.failed += 1
                self.failed_links.append((link, str(e)))
                self.state.set_status(
                    str(self.output_dir), link, "failed", error=str(e), increment_attempts=True
                )
                self.log("error", f"[fail] {link}: {type(e).__name__}: {e}", url=link)

        tasks = [asyncio.create_task(one(link)) for link in links]
        self.resolve_tasks = set(tasks)
        try:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self.resolve_tasks.clear()
        await self.queue.put(None)

    async def _consume(self) -> None:
        sentinel_seen = False
        while not self.stop.is_set():
            # Start new downloads up to the current adaptive limit.
            while (
                not self.queue.empty()
                and len(self.active) < self.controller.limit
                and not self.stop.is_set()
            ):
                item = await self.queue.get()
                if item is None:
                    sentinel_seen = True
                    break
                task = asyncio.create_task(self._download_one(item))
                self.active[task] = item

            if self.active:
                done, _ = await asyncio.wait(
                    set(self.active), timeout=0.5, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    item = self.active.pop(task)
                    try:
                        task.result()
                    except asyncio.CancelledError:
                        self.state.set_status(
                            str(self.output_dir),
                            item.share_url,
                            "pending",
                            error="stopped; .part kept for resume",
                        )
                    except Exception as e:
                        # _download_one handles its own errors; this is a safety net.
                        self.failed += 1
                        self.failed_links.append((item.share_url, str(e)))
                        self.state.set_status(
                            str(self.output_dir), item.share_url, "failed", error=str(e)
                        )
                        self.log("error", f"[fail] {item.filename}: {e}")
            else:
                if sentinel_seen or (self.queue.empty() and self.stop.is_set()):
                    break
                await asyncio.sleep(0.1)

            now = time.monotonic()
            if now - self.last_tick >= self.controller.cfg.interval:
                old = self.controller.limit
                new = self.controller.tick(active=len(self.active), now=now)
                self.last_tick = now
                if new != old:
                    self.log(
                        "streams",
                        f"[streams] {old} -> {new} ({human_rate(self.controller.state.ema_bps)})",
                        old=old,
                        new=new,
                        rate=self.controller.state.ema_bps,
                    )
            if now - self.last_status >= 5.0:
                self.last_status = now
                active_names = ", ".join(i.filename for i in list(self.active.values())[:3])
                self.log(
                    "status",
                    f"[status] {self.done}/{self.total} done  {self.failed} failed  "
                    f"active={len(self.active)}  {human_rate(self.controller.state.ema_bps)}"
                    + (f"  {active_names}" if active_names else ""),
                    done=self.done,
                    failed=self.failed,
                    active=len(self.active),
                    limit=self.controller.limit,
                )
        # Drain tasks if stopping.
        if self.active:
            await asyncio.gather(*self.active, return_exceptions=True)

    async def _download_one(self, item: ResolvedFile) -> None:
        key = item.share_url
        target = self.targets.get(key)
        if target is None:
            target = self._assign_target(item)
        self.targets[key] = target
        if self.cfg.force:
            target.unlink(missing_ok=True)
            target.with_name(target.name + ".part").unlink(missing_ok=True)
        self.state.set_status(str(self.output_dir), key, "downloading")
        self.log("download", f"[get] {target.name}", filename=target.name)
        last_bytes = None
        last_state_update = 0.0

        def progress(downloaded: int, total: int | None, rate: float) -> None:
            nonlocal last_bytes, last_state_update
            if last_bytes is None:
                last_bytes = downloaded
            delta = downloaded - last_bytes
            if delta > 0:
                self.controller.record_bytes(delta)
                last_bytes = downloaded
            now = time.monotonic()
            if now - last_state_update >= 1.0:
                last_state_update = now
                self.state.set_progress(str(self.output_dir), key, downloaded, total)
                if self.show_progress:
                    pct = f"{downloaded / total * 100:5.1f}%" if total else "  ?  "
                    print(
                        f"\r  {pct} {human_bytes(downloaded)}/{human_bytes(total)} "
                        f"{human_rate(rate)}  {target.name[:60]}",
                        end="",
                        flush=True,
                    )

        for attempt in range(1, self.cfg.retries + 1):
            try:
                result = await self.downloader.download(
                    item,
                    self.output_dir,
                    target=target,
                    progress=progress,
                )
                if self.show_progress:
                    print("\r" + " " * 100 + "\r", end="", flush=True)
                self.bytes_done += result.size
                self.done += 1
                self.controller.record_request(error=False)
                self.state.set_done(
                    str(self.output_dir),
                    key,
                    size=result.size,
                    sha256=result.sha256,
                    filename=result.path.name,
                )
                if self._manifest:
                    self._manifest.write(
                        json.dumps(
                            {
                                "file": result.path.name,
                                "size": result.size,
                                "sha256": result.sha256,
                                "share_url": key,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    self._manifest.flush()
                speed = result.size / result.elapsed if result.elapsed > 0 else 0
                self.log(
                    "done",
                    f"[ok] {result.path.name}  {human_bytes(result.size)} in "
                    f"{result.elapsed:.1f}s ({human_rate(speed)})",
                    filename=result.path.name,
                    size=result.size,
                    sha256=result.sha256,
                    seconds=result.elapsed,
                )
                return
            except ExpiredLink as e:
                self.controller.record_request(error=True, status=e.status)
                if attempt >= self.cfg.retries or not item.code or self.resolver is None:
                    break
                self.log("retry", f"[retry] {target.name}: link expired, re-resolving")
                try:
                    async with self.resolve_sem:
                        fresh = await self.resolver.resolve(item.share_url, retries=1)
                    item = fresh
                    self.state.set_resolved(
                        str(self.output_dir),
                        key,
                        direct_url=fresh.direct_url,
                        filename=fresh.filename,
                        code=fresh.code,
                        size=fresh.size,
                    )
                except Exception as rexc:
                    self.log("error", f"[retry] re-resolve failed: {rexc}")
                await asyncio.sleep(1.5 * attempt)
            except RateLimited as e:
                self.controller.note_429()
                self.controller.record_request(error=True, status=e.status)
                self.log("retry", f"[retry] {target.name}: rate limited, cooling down")
                await asyncio.sleep(10.0 * attempt)
            except DownloadError as e:
                self.controller.record_request(error=True, status=e.status)
                if not e.retryable or attempt >= self.cfg.retries:
                    self.failed += 1
                    self.failed_links.append((key, str(e)))
                    self.state.set_status(
                        str(self.output_dir), key, "failed", error=str(e), increment_attempts=True
                    )
                    self.log("error", f"[fail] {target.name}: {e}")
                    return
                self.log("retry", f"[retry] {target.name}: {e} ({attempt}/{self.cfg.retries})")
                await asyncio.sleep(2.0 * attempt)
            except Exception as e:
                self.controller.record_request(error=True)
                if attempt >= self.cfg.retries:
                    self.failed += 1
                    self.failed_links.append((key, str(e)))
                    self.state.set_status(
                        str(self.output_dir), key, "failed", error=str(e), increment_attempts=True
                    )
                    self.log("error", f"[fail] {target.name}: {type(e).__name__}: {e}")
                    return
                await asyncio.sleep(2.0 * attempt)

        if self.show_progress:
            print("\r" + " " * 100 + "\r", end="", flush=True)
        # Fell out of the retry loop without a terminal error path.
        self.failed += 1
        self.failed_links.append((key, "retries exhausted"))
        self.state.set_status(
            str(self.output_dir), key, "failed", error="retries exhausted", increment_attempts=True
        )
        self.log("error", f"[fail] {target.name}: retries exhausted")
