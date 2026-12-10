from __future__ import annotations

import re
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

RAR_PART_RE = re.compile(r"^(?P<base>.+)\.part(?P<num>\d+)\.rar$", re.IGNORECASE)
RAR_OLD_RE = re.compile(r"^(?P<base>.+)\.r(?P<num>\d{2})$", re.IGNORECASE)
SEVEN_SPLIT_RE = re.compile(r"^(?P<base>.+)\.7z\.(?P<num>\d{3,})$", re.IGNORECASE)
ZIP_SPLIT_RE = re.compile(r"^(?P<base>.+)\.zip\.(?P<num>\d{3,})$", re.IGNORECASE)
ZIP_Z_RE = re.compile(r"^(?P<base>.+)\.z(?P<num>\d{2,})$", re.IGNORECASE)
GENERIC_SPLIT_RE = re.compile(r"^(?P<base>.+)\.(?P<num>\d{3,})$")

SINGLE_EXTS = (
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".tgz",
    ".tbz2",
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".gz",
    ".bz2",
    ".xz",
)

ZIP_LAST_NUM = 10**9
RAR_FIRST_NUM = -1


@dataclass
class ArchiveSet:
    """One single or multipart archive found in a directory."""

    kind: str  # rar-part | rar-old | seven-split | zip-split | zip-z | split | single
    name: str  # base name used for the extraction subdirectory
    first_part: Path
    parts: list[Path] = field(default_factory=list)

    @property
    def total_size(self) -> int:
        total = 0
        for p in self.parts:
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total


@dataclass
class ExtractResult:
    status: str  # "ok" | "skipped" | "failed"
    archive_set: ArchiveSet
    dest: Path | None = None
    message: str = ""


def _add(groups: dict, key: tuple[str, str], base: str, path: Path, num: int) -> None:
    entry = groups.get(key)
    if entry is None:
        entry = groups[key] = {"base": base, "parts": []}
    entry["parts"].append((num, path))


def _set_name(kind: str, first: Path, base: str) -> str:
    name = first.name
    if kind == "rar-part":
        name = RAR_PART_RE.sub(lambda m: m.group("base"), name)
    elif kind in ("seven-split", "zip-split"):
        name = re.sub(r"\.(7z|zip)\.\d{3,}$", "", name, flags=re.IGNORECASE)
    elif kind == "zip-z":
        name = ZIP_Z_RE.sub(lambda m: m.group("base"), name)
    elif kind == "rar-old":
        name = re.sub(r"\.rar$", "", name, flags=re.IGNORECASE)
    elif kind == "split":
        name = GENERIC_SPLIT_RE.sub(lambda m: m.group("base"), name)
    elif kind == "single":
        low = name.lower()
        for ext in sorted(SINGLE_EXTS, key=len, reverse=True):
            if low.endswith(ext):
                name = name[: -len(ext)]
                break
    return name or base


def find_archive_sets(directory: Path) -> list[ArchiveSet]:
    """Group single and multipart archives in *directory* (non-recursive).

    Skips dotfiles, ``manifest.jsonl``, and the downloader's ``.part`` files.
    Generic ``.001``-style splits only count when at least two parts exist.
    """
    directory = Path(directory)
    try:
        entries = sorted(
            (p for p in directory.iterdir() if p.is_file()),
            key=lambda p: p.name.lower(),
        )
    except OSError:
        return []

    groups: dict[tuple[str, str], dict] = {}
    singles: list[Path] = []
    for path in entries:
        name = path.name
        if name.startswith(".") or name == "manifest.jsonl":
            continue
        if path.suffix.lower() == ".part":
            continue
        m = RAR_PART_RE.match(name)
        if m:
            _add(groups, ("rar-part", m.group("base").lower()), m.group("base"), path, int(m.group("num")))
            continue
        m = SEVEN_SPLIT_RE.match(name)
        if m:
            _add(groups, ("seven-split", m.group("base").lower()), m.group("base"), path, int(m.group("num")))
            continue
        m = ZIP_SPLIT_RE.match(name)
        if m:
            _add(groups, ("zip-split", m.group("base").lower()), m.group("base"), path, int(m.group("num")))
            continue
        m = ZIP_Z_RE.match(name)
        if m:
            _add(groups, ("zip-z", m.group("base").lower()), m.group("base"), path, int(m.group("num")))
            continue
        m = RAR_OLD_RE.match(name)
        if m:
            _add(groups, ("rar-old", m.group("base").lower()), m.group("base"), path, int(m.group("num")))
            continue
        if name.lower().endswith(".rar"):
            base = name[:-4]
            _add(groups, ("rar-old", base.lower()), base, path, RAR_FIRST_NUM)
            continue
        m = GENERIC_SPLIT_RE.match(name)
        if m:
            _add(groups, ("split", m.group("base").lower()), m.group("base"), path, int(m.group("num")))
            continue
        if name.lower().endswith(SINGLE_EXTS):
            singles.append(path)

    out: list[ArchiveSet] = []
    # A `.zip` that closes a `.z01` series belongs to that set, not to singles.
    zip_z_bases = {key for (kind, key) in groups if kind == "zip-z"}
    remaining_singles: list[Path] = []
    for path in singles:
        low = path.name.lower()
        claimed = False
        if low.endswith(".zip") and low[:-4] in zip_z_bases:
            _add(groups, ("zip-z", low[:-4]), path.name[:-4], path, ZIP_LAST_NUM)
            claimed = True
        if not claimed:
            remaining_singles.append(path)
    singles = remaining_singles
    for (kind, _key), entry in groups.items():
        parts = sorted(entry["parts"], key=lambda t: (t[0], t[1].name.lower()))
        if kind == "zip-z" and not any(n != ZIP_LAST_NUM for n, _ in parts):
            # A lone .zip is a single archive, not a split set.
            singles.append(parts[0][1])
            continue
        if kind == "zip-z":
            # The .zip itself is the last volume.
            pass
        if kind == "rar-old" and len(parts) == 1:
            singles.append(parts[0][1])
            continue
        if kind == "split" and len(parts) < 2:
            continue
        paths = [p for _, p in parts]
        first = paths[0]
        out.append(
            ArchiveSet(
                kind=kind,
                name=_set_name(kind, first, entry["base"]),
                first_part=first,
                parts=paths,
            )
        )
    for path in singles:
        out.append(
            ArchiveSet(
                kind="single",
                name=_set_name("single", path, path.stem),
                first_part=path,
                parts=[path],
            )
        )
    # The .zip closing a z-series belongs to its set; mark it last.
    for aset in out:
        if aset.kind == "zip-z":
            zips = [p for p in aset.parts if p.suffix.lower() == ".zip"]
            rest = sorted(
                (p for p in aset.parts if p.suffix.lower() != ".zip"),
                key=lambda p: p.name.lower(),
            )
            aset.parts = rest + zips
            aset.first_part = aset.parts[0]
    out.sort(key=lambda s: s.first_part.name.lower())
    return out


def find_7z_binary() -> Path | None:
    """Locate a 7-Zip binary, or None when extraction needs the zip fallback."""
    for name in ("7z", "7zz", "7zr"):
        found = shutil.which(name)
        if found:
            return Path(found)
    if sys.platform.startswith("win"):
        for cand in (
            Path(r"C:\Program Files\7-Zip\7z.exe"),
            Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
        ):
            if cand.is_file():
                return cand
    return None


def _extract_zip_fallback(archive: Path, dest: Path) -> None:
    """Extract a plain .zip with the stdlib (zip-slip guarded)."""
    dest_resolved = dest.resolve()
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            target = (dest / member.filename).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise ExtractError(f"refusing unsafe entry: {member.filename}")
        zf.extractall(dest)


class ExtractError(RuntimeError):
    pass


def extract_set(
    archive_set: ArchiveSet,
    dest_dir: Path,
    *,
    seven_z: Path | None,
    overwrite: bool = False,
    keep_parts: bool = True,
) -> ExtractResult:
    """Extract one archive set into ``dest_dir/<set name>``."""
    dest = Path(dest_dir) / archive_set.name
    if dest.exists() and any(dest.iterdir()) and not overwrite:
        return ExtractResult("skipped", archive_set, dest, "already extracted")
    dest.mkdir(parents=True, exist_ok=True)

    if seven_z is None:
        if archive_set.kind == "single" and archive_set.first_part.suffix.lower() == ".zip":
            try:
                _extract_zip_fallback(archive_set.first_part, dest)
            except ExtractError as e:
                return ExtractResult("failed", archive_set, dest, str(e))
            except zipfile.BadZipFile as e:
                return ExtractResult("failed", archive_set, dest, f"bad zip: {e}")
        else:
            return ExtractResult(
                "failed",
                archive_set,
                dest,
                "7-Zip is required for this archive (only plain .zip works without it). "
                "Install 7-Zip: https://www.7-zip.org/",
            )
    else:
        cmd = [str(seven_z), "x", "-y", f"-o{dest}", str(archive_set.first_part)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True)
        except OSError as e:
            return ExtractResult("failed", archive_set, dest, f"could not run 7z: {e}")
        if proc.returncode != 0:
            detail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
            return ExtractResult(
                "failed",
                archive_set,
                dest,
                f"7z exited with {proc.returncode}: {detail[-500:]}",
            )

    if not keep_parts:
        for part in archive_set.parts:
            try:
                part.unlink()
            except OSError:
                pass
    return ExtractResult("ok", archive_set, dest, f"{len(archive_set.parts)} part(s)")


def extract_all(
    directory: Path,
    *,
    dest_dir: Path | None = None,
    overwrite: bool = False,
    keep_parts: bool = True,
    seven_z: Path | None | str = "auto",
) -> list[ExtractResult]:
    """Extract every archive set found in *directory*."""
    if seven_z == "auto":
        seven_z = find_7z_binary()
    target = Path(dest_dir) if dest_dir is not None else Path(directory)
    results: list[ExtractResult] = []
    for aset in find_archive_sets(directory):
        results.append(
            extract_set(
                aset,
                target,
                seven_z=seven_z,  # type: ignore[arg-type]
                overwrite=overwrite,
                keep_parts=keep_parts,
            )
        )
    return results


def describe_set(archive_set: ArchiveSet) -> str:
    parts = ", ".join(p.name for p in archive_set.parts[:3])
    if len(archive_set.parts) > 3:
        parts += f", ... ({len(archive_set.parts)} parts)"
    return f"{archive_set.kind}: {parts}"
