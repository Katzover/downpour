from __future__ import annotations

from pathlib import Path

from dn.state import StateStore


def test_state_roundtrip(tmp_path: Path):
    store = StateStore(tmp_path / "state.db")
    out = str(tmp_path / "out")
    links = ["https://datanodes.to/aaaaaaaa", "https://datanodes.to/bbbbbbbb"]
    store.add_links(out, links)
    store.add_links(out, links)  # idempotent
    assert len(store.pending(out)) == 2

    store.set_resolved(
        out,
        links[0],
        direct_url="https://node1.datanodes.to:8443/d/x/a.bin",
        filename="a.bin",
        code="aaaaaaaa",
        size=10,
    )
    row = store.get(out, links[0])
    assert row["status"] == "resolved"
    assert row["filename"] == "a.bin"

    store.set_done(out, links[0], size=10, sha256="deadbeef", filename="a.bin")
    assert store.summary(out)["done"] == 1
    assert [r["share_url"] for r in store.done(out)] == [links[0]]

    store.set_status(out, links[1], "failed", error="boom", increment_attempts=True)
    row = store.get(out, links[1])
    assert row["status"] == "failed"
    assert row["attempts"] == 1

    run = store.start_run(out, 2)
    store.finish_run(run, done=1, failed=1)
    store.close()
