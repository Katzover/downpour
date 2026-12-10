from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .browsers import BrowserSession, browser_doctor, discover_browsers, pick_browser, xvfb_path
from .resolver import Resolver
from .runner import RunConfig, Runner
from .state import StateStore
from .util import (
    app_dir,
    human_bytes,
    pid_alive,
    read_links,
    utc_now,
)

DEFAULT_OUTPUT = Path.home() / "Downloads" / "datanodes"
IS_WIN = sys.platform.startswith("win")


def _console_utf8() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _cmd_get(args) -> int:
    if args.detach and not args._foreground:
        return _detach(args)

    raw = read_links(args.links)
    if not raw:
        print("no links given", file=sys.stderr)
        return 2
    output = Path(args.output).expanduser()
    cfg = RunConfig(
        links=raw,
        output_dir=output,
        max_streams=args.max_streams,
        browser=args.browser,
        profile_dir=Path(args.profile).expanduser() if args.profile else None,
        use_xvfb=not args.no_xvfb,
        no_sandbox=args.no_sandbox,
        retries=args.retries,
        resolve_retries=args.resolve_retries,
        block_heavy=not args.no_block_heavy,
        json_output=args.json,
        manifest=not args.no_manifest,
        force=args.force,
        extract=args.extract,
        extract_dir=Path(args.extract_dir).expanduser() if args.extract_dir else None,
        delete_parts=args.delete_parts,
    )
    runner = Runner(cfg)
    try:
        code = asyncio.run(runner.run())
    except KeyboardInterrupt:
        print("\n[stopped]", file=sys.stderr)
        code = 130
    if args.notify:
        _notify(
            "dn finished" if code == 0 else "dn finished with errors",
            f"{runner.done}/{runner.total} files in {output}",
        )
    return code


def _detach(args) -> int:
    log_dir = app_dir("state") / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    log_path = log_dir / f"run-{stamp}.log"
    pid_path = app_dir("state") / "dn.pid"
    argv = [a for a in sys.argv[1:] if a != "--detach"]
    if "--_foreground" not in argv:
        argv.append("--_foreground")
    exe = sys.executable
    if IS_WIN:
        pyw = Path(exe).with_name("pythonw.exe")
        if pyw.exists():
            exe = str(pyw)
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        log = log_path.open("ab")
        proc = subprocess.Popen(
            [exe, "-m", "dn", *argv],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
            creationflags=flags,
        )
    else:
        log = log_path.open("ab")
        proc = subprocess.Popen(
            [exe, "-m", "dn", *argv],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
            start_new_session=True,
            cwd=str(Path.cwd()),
        )
    pid_path.write_text(str(proc.pid), encoding="ascii")
    print(f"started pid {proc.pid}")
    print(f"log: {log_path}")
    print(f"status: dn status -o {args.output}")
    return 0


def _notify(title: str, body: str) -> None:
    try:
        if sys.platform.startswith("linux") and shutil.which("notify-send"):
            subprocess.run(["notify-send", title, body], check=False, timeout=5)
        elif sys.platform == "darwin":
            subprocess.run(
                ["osascript", "-e", f'display notification "{body}" with title "{title}"'],
                check=False,
                timeout=5,
            )
        else:
            print(f"[notify] {title}: {body}")
    except Exception:
        pass


def _cmd_doctor(args) -> int:
    print(f"dn {__version__}")
    print(f"platform: {sys.platform}  python: {sys.version.split()[0]}")
    print(f"state: {app_dir('state')}")
    print(f"data:  {app_dir('data')}")
    print(f"output: {Path(args.output).expanduser()}")

    ok = True
    try:
        import aiohttp  # noqa: F401

        print("[ok] aiohttp")
    except Exception as e:
        ok = False
        print(f"[fail] aiohttp: {e}")
    try:
        import playwright  # noqa: F401

        print("[ok] playwright")
    except Exception as e:
        ok = False
        print(f"[fail] playwright: {e}")

    browsers = discover_browsers()
    if browsers:
        print("[ok] browsers:")
        for b in browser_doctor():
            print(f"     {b['name']:<20} {b['version']:<40} {b['path']}")
    else:
        ok = False
        print("[fail] no Chromium-family browser found")

    if sys.platform.startswith("linux"):
        if xvfb_path():
            print(f"[ok] Xvfb: {xvfb_path()}")
            if os.environ.get("DISPLAY"):
                print(f"     DISPLAY={os.environ['DISPLAY']} (private Xvfb is still used)")
        elif os.environ.get("DISPLAY"):
            print(f"[ok] DISPLAY={os.environ['DISPLAY']} (only with --no-xvfb)")
        else:
            ok = False
            print("[fail] no DISPLAY and no Xvfb")

    from .archive import find_7z_binary

    seven_z = find_7z_binary()
    if seven_z:
        print(f"[ok] 7z: {seven_z}")
    else:
        print("[info] 7z not found (only plain .zip extraction available)")

    out = Path(args.output).expanduser()
    try:
        out.mkdir(parents=True, exist_ok=True)
        probe = out / ".dn-write-test"
        probe.write_text("ok", encoding="ascii")
        probe.unlink()
        print("[ok] output directory writable")
    except Exception as e:
        ok = False
        print(f"[fail] output directory: {e}")

    if args.live:
        print(f"[live] resolving {args.live} ...")
        code = _live_browser_test(args.live, args.browser, args.no_xvfb, args.no_sandbox)
        if code != 0:
            ok = False
    return 0 if ok else 1


def _live_browser_test(url: str, browser_name: str, no_xvfb: bool, no_sandbox: bool) -> int:
    async def run() -> int:
        info = pick_browser(browser_name)
        session = BrowserSession(
            info,
            profile_dir=app_dir("data") / "browser-test" / info.name,
            use_xvfb=not no_xvfb,
            no_sandbox=no_sandbox,
        )
        try:
            t0 = time.monotonic()
            await session.start()
            await session.connect()
            resolver = Resolver(session)
            resolved = await resolver.resolve(url, retries=1)
            dt = time.monotonic() - t0
            print(f"[ok] {info.name}: {resolved.filename} in {dt:.1f}s")
            print(f"     {resolved.direct_url[:140]}")
            return 0
        except Exception as e:
            print(f"[fail] {info.name}: {type(e).__name__}: {e}")
            return 1
        finally:
            await session.close()

    return asyncio.run(run())


def _cmd_browsers(args) -> int:
    rows = browser_doctor()
    if not rows:
        print("no Chromium-family browsers found")
        return 1
    for b in rows:
        print(f"{b['name']:<20} {b['version']:<45} {b['path']}")
    if args.test:
        print()
        for b in discover_browsers():
            print(f"== {b.name} ==")
            _live_browser_test(args.test, b.name, args.no_xvfb, args.no_sandbox)
    return 0


def _cmd_status(args) -> int:
    out = str(Path(args.output).expanduser().resolve())
    store = StateStore(Path(args.state).expanduser() if args.state else None)
    summary = store.summary(out)
    print(f"output: {out}")
    if summary:
        for status in sorted(summary):
            print(f"  {status:<12} {summary[status]}")
        done = [r for r in store.done(out)]
        total = sum(r["size"] or 0 for r in done)
        print(f"  downloaded   {human_bytes(total)}")
    else:
        print("  no records")
    pid_path = app_dir("state") / "dn.pid"
    if pid_path.exists():
        pid = pid_path.read_text(encoding="ascii").strip()
        alive = pid_alive(int(pid)) if pid.isdigit() else False
        print(f"  pid {pid}: {'running' if alive else 'stale'}")
    store.close()
    return 0


def _cmd_verify(args) -> int:
    out = Path(args.output).expanduser()
    manifest = out / "manifest.jsonl"
    if not manifest.exists():
        print(f"no manifest at {manifest}")
        return 2
    import hashlib

    ok = bad = missing = 0
    for line in manifest.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except Exception:
            continue
        path = out / row.get("file", "")
        if not path.is_file():
            missing += 1
            print(f"[missing] {path.name}")
            continue
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                h.update(chunk)
        if h.hexdigest().lower() == str(row.get("sha256", "")).lower():
            ok += 1
        else:
            bad += 1
            print(f"[bad] {path.name}")
    print(f"verified {ok}, bad {bad}, missing {missing}")
    return 0 if bad == 0 and missing == 0 else 1


def _cmd_extract(args) -> int:
    from .archive import describe_set, extract_all, find_7z_binary

    out = Path(args.output).expanduser()
    if not out.is_dir():
        print(f"not a directory: {out}", file=sys.stderr)
        return 2
    dest = Path(args.extract_dir).expanduser() if args.extract_dir else out
    seven_z = find_7z_binary()
    if seven_z is None:
        print("[info] 7-Zip not found; only plain .zip archives can be extracted")
    else:
        print(f"[info] using 7-Zip: {seven_z}")
    results = extract_all(
        out,
        dest_dir=dest,
        overwrite=args.force,
        keep_parts=not args.delete_parts,
        seven_z=seven_z,
    )
    if not results:
        print("no archives found")
        return 0
    ok = skipped = failed = 0
    for res in results:
        if res.status == "ok":
            ok += 1
            print(f"[ok] {describe_set(res.archive_set)} -> {res.dest}")
        elif res.status == "skipped":
            skipped += 1
            print(f"[skip] {res.archive_set.name} ({res.message})")
        else:
            failed += 1
            print(f"[fail] {res.archive_set.first_part.name}: {res.message}")
    print(f"extracted {ok}, skipped {skipped}, failed {failed}")
    return 0 if failed == 0 else 1


def _cmd_stop(args) -> int:
    pid_path = app_dir("state") / "dn.pid"
    stop_file = app_dir("state") / "dn.stop"
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    stop_file.write_text("stop", encoding="ascii")
    if not pid_path.exists():
        print("stop requested (no pid file; the next run will honour it)")
        return 0
    pid = int(pid_path.read_text(encoding="ascii").strip())
    if IS_WIN:
        # os.kill(pid, SIGTERM) is TerminateProcess on Windows and would skip
        # cleanup. The runner watches the stop file instead.
        print(f"stop requested for {pid}")
        return 0
    try:
        os.kill(pid, 15)
        print(f"sent SIGTERM to {pid}")
        return 0
    except Exception as e:
        print(f"could not stop {pid}: {e}")
        return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dn", description="Fast unattended datanodes.to batch downloader")
    p.add_argument("--version", action="version", version=f"dn {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    g = sub.add_parser("get", help="download one or more links")
    g.add_argument("links", nargs="+", help="URLs, a link file, a directory, or - for stdin")
    g.add_argument("-o", "--output", default=str(DEFAULT_OUTPUT), help="output directory")
    g.add_argument("--max-streams", default="auto", help="auto or a number (default: auto)")
    g.add_argument("--browser", default="auto", help="auto, chrome, chromium, edge, brave, or a path")
    g.add_argument("--profile", help="browser profile directory")
    g.add_argument("--no-xvfb", action="store_true", help="do not start Xvfb on Linux")
    g.add_argument("--no-sandbox", action="store_true", help="pass --no-sandbox to Chrome")
    g.add_argument("--no-block-heavy", action="store_true", help="allow images/fonts/media")
    g.add_argument("--retries", type=int, default=3)
    g.add_argument("--resolve-retries", type=int, default=2)
    g.add_argument("--json", action="store_true", help="JSON-lines event output")
    g.add_argument("--no-manifest", action="store_true")
    g.add_argument("--force", action="store_true", help="re-download files already marked done")
    g.add_argument("--extract", action="store_true", help="auto-extract archives after download")
    g.add_argument("--extract-dir", help="where to extract archives (default: per-archive folder in output)")
    g.add_argument("--delete-parts", action="store_true", help="delete archive parts after successful extraction")
    g.add_argument("--detach", action="store_true", help="run in the background")
    g.add_argument("--notify", action="store_true", help="desktop notification when finished")
    g.add_argument("--_foreground", action="store_true", help=argparse.SUPPRESS)
    g.set_defaults(func=_cmd_get)

    d = sub.add_parser("doctor", help="check environment and optionally a live link")
    d.add_argument("-o", "--output", default=str(DEFAULT_OUTPUT))
    d.add_argument("--live", help="resolve this live datanodes link as a browser test")
    d.add_argument("--browser", default="auto")
    d.add_argument("--no-xvfb", action="store_true")
    d.add_argument("--no-sandbox", action="store_true")
    d.set_defaults(func=_cmd_doctor)

    b = sub.add_parser("browsers", help="list browsers; optionally live-test each")
    b.add_argument("--test", help="live datanodes link to resolve with each browser")
    b.add_argument("--no-xvfb", action="store_true")
    b.add_argument("--no-sandbox", action="store_true")
    b.set_defaults(func=_cmd_browsers)

    s = sub.add_parser("status", help="show queue summary")
    s.add_argument("-o", "--output", default=str(DEFAULT_OUTPUT))
    s.add_argument("--state", help="state database path")
    s.set_defaults(func=_cmd_status)

    v = sub.add_parser("verify", help="verify files against manifest.jsonl")
    v.add_argument("-o", "--output", default=str(DEFAULT_OUTPUT))
    v.set_defaults(func=_cmd_verify)

    x = sub.add_parser("extract", help="extract single and multipart archives in a directory")
    x.add_argument("-o", "--output", default=str(DEFAULT_OUTPUT), help="directory to scan for archives")
    x.add_argument("--extract-dir", help="where to extract (default: per-archive folder in output)")
    x.add_argument("--delete-parts", action="store_true", help="delete archive parts after successful extraction")
    x.add_argument("--force", action="store_true", help="re-extract even if already extracted")
    x.set_defaults(func=_cmd_extract)

    stop = sub.add_parser("stop", help="stop a detached run")
    stop.set_defaults(func=_cmd_stop)
    return p


def main(argv: list[str] | None = None) -> int:
    _console_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except SystemExit:
        raise
    except BrokenPipeError:
        return 0
    except Exception as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
