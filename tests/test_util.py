from __future__ import annotations

from pathlib import Path

import pytest

from dn.util import (
    file_code,
    filename_from_url,
    host_is_datanodes,
    is_direct_file_url,
    read_links,
    sanitize_filename,
    share_url,
    unique_path,
)


def test_file_code_shapes():
    assert file_code("https://datanodes.to/cw2l3rtgxpk3") == "cw2l3rtgxpk3"
    assert file_code("datanodes.to/cw2l3rtgxpk3/fixture.bin") == "cw2l3rtgxpk3"
    assert file_code("cw2l3rtgxpk3") == "cw2l3rtgxpk3"
    assert file_code("https://example.com/cw2l3rtgxpk3") is None


def test_share_url_normalizes():
    assert share_url("datanodes.to/cw2l3rtgxpk3/name.bin") == "https://datanodes.to/cw2l3rtgxpk3"
    assert share_url("cw2l3rtgxpk3") == "https://datanodes.to/cw2l3rtgxpk3"


def test_host_is_datanodes_only_real_subdomains():
    assert host_is_datanodes("datanodes.to")
    assert host_is_datanodes("node42.datanodes.to")
    assert not host_is_datanodes("evildatanodes.to")
    assert not host_is_datanodes("datanodes.to.evil.com")


def test_direct_file_url():
    assert is_direct_file_url(
        "https://node42.datanodes.to:8443/d/abc123/fixture_1mb.bin"
    )
    assert is_direct_file_url("https://s12.datanodes.to/d/abc/file.rar")
    assert not is_direct_file_url("https://datanodes.to/download")
    assert not is_direct_file_url("https://datanodes.to/cw2l3rtgxpk3")
    assert not is_direct_file_url("https://example.com/d/abc/file.bin")


def test_filename_sanitizes():
    assert filename_from_url("https://node42.datanodes.to:8443/d/x/a%20b.bin") == "a b.bin"
    assert sanitize_filename('a/b\\c:d*e?.bin') == "a_b_c_d_e_.bin"
    assert sanitize_filename("..") == "download.bin"
    assert len(sanitize_filename("x" * 400 + ".bin")) < 245


def test_unique_path(tmp_path: Path):
    (tmp_path / "a.bin").write_bytes(b"x")
    p = unique_path(tmp_path, "a.bin")
    assert p.name == "a (1).bin"
    (tmp_path / "a.bin.part").write_bytes(b"x")
    p2 = unique_path(tmp_path, "a.bin")
    assert p2.name == "a (1).bin"
    # A lone .part is an interrupted download, not a collision: resume it.
    (tmp_path / "a.bin").unlink()
    assert unique_path(tmp_path, "a.bin").name == "a.bin"


def test_read_links(tmp_path: Path):
    f = tmp_path / "links.txt"
    f.write_text(
        "\ufeff# comment\nhttps://datanodes.to/aaaaaaaa\n\n"
        "https://datanodes.to/bbbbbbbb, https://datanodes.to/cccccccc\n",
        encoding="utf-8",
    )
    assert read_links([str(f)]) == [
        "https://datanodes.to/aaaaaaaa",
        "https://datanodes.to/bbbbbbbb",
        "https://datanodes.to/cccccccc",
    ]
