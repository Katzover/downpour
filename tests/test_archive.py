from __future__ import annotations

import subprocess
import zipfile
from pathlib import Path

import pytest

from dn.archive import (
    ArchiveSet,
    extract_all,
    extract_set,
    find_7z_binary,
    find_archive_sets,
)


def _touch(directory: Path, *names: str) -> None:
    for name in names:
        (directory / name).write_bytes(b"x")


def test_rar_part_grouping(tmp_path: Path):
    _touch(tmp_path, "Game.part1.rar", "Game.part2.rar", "Game.part03.rar")
    sets = find_archive_sets(tmp_path)
    assert len(sets) == 1
    s = sets[0]
    assert s.kind == "rar-part"
    assert s.name == "Game"
    assert [p.name for p in s.parts] == [
        "Game.part1.rar",
        "Game.part2.rar",
        "Game.part03.rar",
    ]
    assert s.first_part.name == "Game.part1.rar"


def test_seven_split_and_zip_split(tmp_path: Path):
    _touch(tmp_path, "a.7z.001", "a.7z.002", "b.zip.001", "b.zip.002")
    sets = {s.name: s for s in find_archive_sets(tmp_path)}
    assert sets["a"].kind == "seven-split"
    assert sets["a"].first_part.name == "a.7z.001"
    assert sets["b"].kind == "zip-split"
    assert sets["b"].first_part.name == "b.zip.001"


def test_zip_z_series_joins_closing_zip(tmp_path: Path):
    _touch(tmp_path, "g.z01", "g.z02", "g.zip")
    sets = find_archive_sets(tmp_path)
    assert len(sets) == 1
    s = sets[0]
    assert s.kind == "zip-z"
    assert s.name == "g"
    assert [p.name for p in s.parts] == ["g.z01", "g.z02", "g.zip"]
    assert s.first_part.name == "g.z01"


def test_lone_zip_is_single_not_split(tmp_path: Path):
    _touch(tmp_path, "g.zip")
    sets = find_archive_sets(tmp_path)
    assert len(sets) == 1
    assert sets[0].kind == "single"
    assert sets[0].name == "g"


def test_rar_old_style(tmp_path: Path):
    _touch(tmp_path, "old.rar", "old.r00", "old.r01", "lone.rar")
    sets = {s.name: s for s in find_archive_sets(tmp_path)}
    assert sets["old"].kind == "rar-old"
    assert [p.name for p in sets["old"].parts] == ["old.rar", "old.r00", "old.r01"]
    assert sets["lone"].kind == "single"


def test_generic_split_needs_two_parts(tmp_path: Path):
    _touch(tmp_path, "movie.mkv.001")
    assert find_archive_sets(tmp_path) == []
    _touch(tmp_path, "movie.mkv.002")
    sets = find_archive_sets(tmp_path)
    assert len(sets) == 1
    assert sets[0].kind == "split"
    assert sets[0].name == "movie.mkv"


def test_ignores_part_files_manifest_and_dotfiles(tmp_path: Path):
    _touch(
        tmp_path,
        "a.bin.part",
        "manifest.jsonl",
        ".dn.lock",
        "a.part1.rar",
    )
    sets = find_archive_sets(tmp_path)
    # Only a.part1.rar forms a set; the downloader .part is ignored.
    assert [s.first_part.name for s in sets] == ["a.part1.rar"]


def test_case_insensitive_suffix(tmp_path: Path):
    _touch(tmp_path, "G.PART1.RAR", "G.PART2.RAR")
    sets = find_archive_sets(tmp_path)
    assert len(sets) == 1
    assert sets[0].name == "G"


def test_extract_single_zip_fallback_without_7z(tmp_path: Path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "hello.txt").write_text("hi", encoding="utf-8")
    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(src / "hello.txt", "hello.txt")
    aset = find_archive_sets(tmp_path)[0]
    assert aset.kind == "single"
    res = extract_set(aset, tmp_path / "out", seven_z=None)
    assert res.status == "ok"
    assert (tmp_path / "out" / "pack" / "hello.txt").read_text(encoding="utf-8") == "hi"


def test_extract_skips_nonempty_dest(tmp_path: Path):
    (tmp_path / "pack.zip").write_bytes(b"not a zip")
    aset = ArchiveSet(kind="single", name="pack", first_part=tmp_path / "pack.zip",
                      parts=[tmp_path / "pack.zip"])
    dest = tmp_path / "out" / "pack"
    dest.mkdir(parents=True)
    (dest / "done.txt").write_text("x", encoding="utf-8")
    res = extract_set(aset, tmp_path / "out", seven_z=None, overwrite=False)
    assert res.status == "skipped"


def test_extract_needs_7z_for_rar_without_binary(tmp_path: Path):
    _touch(tmp_path, "g.part1.rar")
    aset = find_archive_sets(tmp_path)[0]
    res = extract_set(aset, tmp_path / "out", seven_z=None)
    assert res.status == "failed"
    assert "7-Zip" in res.message


def test_extract_all_uses_7z_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _touch(tmp_path, "g.part1.rar", "g.part2.rar")
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr("dn.archive.subprocess.run", fake_run)
    seven = Path("/fake/7z")
    results = extract_all(tmp_path, seven_z=seven)
    assert len(results) == 1
    assert results[0].status == "ok"
    assert calls[0][:3] == [str(seven), "x", "-y"]
    assert calls[0][3].startswith("-o")
    assert calls[0][4].endswith("g.part1.rar")


def test_extract_all_delete_parts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _touch(tmp_path, "g.part1.rar", "g.part2.rar")
    monkeypatch.setattr(
        "dn.archive.subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="", stderr=""),
    )
    results = extract_all(tmp_path, seven_z=Path("/fake/7z"), keep_parts=False)
    assert results[0].status == "ok"
    assert not (tmp_path / "g.part1.rar").exists()
    assert not (tmp_path / "g.part2.rar").exists()


def test_extract_all_7z_failure_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _touch(tmp_path, "g.part1.rar")
    monkeypatch.setattr(
        "dn.archive.subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 7, stdout="", stderr="missing volume"),
    )
    results = extract_all(tmp_path, seven_z=Path("/fake/7z"))
    assert results[0].status == "failed"
    assert "7" in results[0].message


def test_find_7z_binary_smoke():
    # Must not raise; the binary may or may not exist on the test machine.
    assert find_7z_binary() is None or find_7z_binary().name.lower().startswith("7")
