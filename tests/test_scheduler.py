from __future__ import annotations

from dn.scheduler import AdaptiveController, ControllerConfig, controller_from_max


def make(**kw):
    defaults = dict(
        measure_window=10,
        probe_window=10,
        probe_gain=0.05,
        probe_cooldown=60,
        cooldown_seconds=60,
        start_streams=2,
        max_streams=8,
        min_streams=1,
        interval=10,
    )
    defaults.update(kw)
    return AdaptiveController(ControllerConfig(**defaults), now=0.0)


def enter_probe(c: AdaptiveController) -> None:
    c.record_bytes(10_000_000)          # 1 MB/s baseline
    c.tick(active=c.limit, now=10.0)
    assert c.state.phase == "probe"
    assert c.limit == 3


def test_probe_accepts_gain():
    c = make()
    enter_probe(c)
    c.record_bytes(13_000_000)          # 1.3 MB/s while probing 3
    c.tick(active=3, now=20.0)
    assert c.limit == 3
    assert c.state.phase == "measure"


def test_probe_rejects_drop_and_cools_down():
    c = make()
    enter_probe(c)
    c.record_bytes(8_000_000)           # 0.8 MB/s while probing 3
    c.tick(active=3, now=20.0)
    assert c.limit == 2
    assert c.state.phase == "measure"
    assert c.state.cooldown_until > 20.0


def test_active_low_does_not_probe():
    c = make(start_streams=4)
    c.record_bytes(10_000_000)
    c.tick(active=2, now=10.0)
    assert c.limit == 4
    assert c.state.phase == "measure"


def test_429_halves_immediately():
    c = make()
    c.state.limit = 8
    c.note_429()
    c.tick(active=8, now=10.0)
    assert c.limit == 4
    assert c.state.cooldown_until > 10.0


def test_error_rate_halves():
    c = make()
    c.state.limit = 8
    for _ in range(10):
        c.record_request(error=True)
    c.tick(active=8, now=10.0)
    assert c.limit == 4


def test_max_limit_is_not_probed():
    c = make(max_streams=3, start_streams=3)
    c.record_bytes(10_000_000)
    c.tick(active=3, now=10.0)
    assert c.limit == 3
    assert c.state.phase == "measure"


def test_controller_from_max():
    assert controller_from_max("auto").cfg.max_streams == 24
    assert controller_from_max(7).cfg.max_streams == 7
    assert controller_from_max(1).limit == 1
