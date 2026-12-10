from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class ControllerConfig:
    min_streams: int = 1
    start_streams: int = 4
    max_streams: int = 24
    interval: float = 10.0
    measure_window: float = 30.0
    probe_window: float = 30.0
    probe_gain: float = 0.05
    probe_cooldown: float = 60.0
    error_rate_limit: float = 0.05
    cooldown_seconds: float = 60.0


@dataclass
class ControllerState:
    limit: int
    baseline_limit: int = 0
    baseline_bps: float = 0.0
    ema_bps: float = 0.0
    phase: str = "measure"      # measure | probe
    phase_start: float = 0.0
    phase_bytes: int = 0
    phase_requests: int = 0
    phase_errors: int = 0
    cooldown_until: float = 0.0
    history: list[tuple[float, int, float]] = field(default_factory=list)


class AdaptiveController:
    """Hill-climbing concurrency control with explicit probe windows.

    Comparing two consecutive 10 s samples is far too noisy: one random dip
    makes the controller back off, and one random spike makes it climb. Instead
    it measures a baseline at the current limit for `measure_window`, then runs
    exactly one extra stream for `probe_window`, and keeps the extra stream only
    if aggregate goodput improved by `probe_gain`. A failed probe reverts and
    cools down. 429/503 or a meaningful error rate halves immediately.
    """

    def __init__(self, config: ControllerConfig | None = None, *, now: float | None = None):
        self.cfg = config or ControllerConfig()
        if self.cfg.min_streams < 1:
            self.cfg.min_streams = 1
        if self.cfg.max_streams < self.cfg.min_streams:
            self.cfg.max_streams = self.cfg.min_streams
        start = max(self.cfg.min_streams, min(self.cfg.start_streams, self.cfg.max_streams))
        self.state = ControllerState(
            limit=start,
            baseline_limit=start,
            phase_start=now if now is not None else time.monotonic(),
        )
        self._now = now if now is not None else time.monotonic()
        self._last_tick = self._now
        self._interval_bytes = 0
        self._interval_requests = 0
        self._interval_errors = 0
        self._force_backoff = False

    @property
    def limit(self) -> int:
        return self.state.limit

    def record_bytes(self, n: int) -> None:
        if n > 0:
            self._interval_bytes += n
            self.state.phase_bytes += n

    def record_request(self, *, error: bool = False, status: int | None = None) -> None:
        self._interval_requests += 1
        self.state.phase_requests += 1
        if error:
            self._interval_errors += 1
            self.state.phase_errors += 1
        if status in (429, 503):
            self._force_backoff = True

    def note_429(self) -> None:
        self._force_backoff = True

    def _reset_phase(self, now: float, phase: str, limit: int | None = None) -> None:
        st = self.state
        if limit is not None:
            st.limit = limit
        st.phase = phase
        st.phase_start = now
        st.phase_bytes = 0
        st.phase_requests = 0
        st.phase_errors = 0

    def _backoff(self, now: float) -> None:
        st = self.state
        st.limit = max(self.cfg.min_streams, st.limit // 2)
        st.baseline_limit = st.limit
        st.baseline_bps = 0.0
        st.cooldown_until = now + self.cfg.cooldown_seconds
        self._reset_phase(now, "measure", st.limit)

    def tick(self, *, active: int, now: float | None = None) -> int:
        now = now if now is not None else time.monotonic()
        elapsed = max(now - self._last_tick, 1e-6)
        sample = self._interval_bytes / elapsed
        self._interval_bytes = 0
        self._last_tick = now
        st = self.state

        if sample > 0:
            st.ema_bps = 0.3 * sample + 0.7 * st.ema_bps

        if active <= 0:
            self._interval_requests = self._interval_errors = 0
            return st.limit

        if self._force_backoff:
            self._force_backoff = False
            self._backoff(now)
            self._interval_requests = self._interval_errors = 0
            st.history.append((now, st.limit, sample))
            return st.limit

        if st.phase_requests and st.phase_errors / st.phase_requests > self.cfg.error_rate_limit:
            self._backoff(now)
            self._interval_requests = self._interval_errors = 0
            st.history.append((now, st.limit, sample))
            return st.limit

        if now < st.cooldown_until:
            self._interval_requests = self._interval_errors = 0
            return st.limit

        if st.phase == "measure":
            if active < st.limit:
                # Too few files to measure this limit; wait for the queue to fill.
                st.phase_start = now
                st.phase_bytes = 0
                self._interval_requests = self._interval_errors = 0
                return st.limit
            if now - st.phase_start >= self.cfg.measure_window:
                bps = st.phase_bytes / max(now - st.phase_start, 1e-6)
                st.baseline_bps = bps
                st.baseline_limit = st.limit
                if st.limit < self.cfg.max_streams:
                    self._reset_phase(now, "probe", min(self.cfg.max_streams, st.limit + 1))
                else:
                    self._reset_phase(now, "measure", st.limit)
        elif st.phase == "probe":
            if now - st.phase_start >= self.cfg.probe_window:
                bps = st.phase_bytes / max(now - st.phase_start, 1e-6)
                if bps >= st.baseline_bps * (1.0 + self.cfg.probe_gain):
                    st.baseline_bps = bps
                    st.baseline_limit = st.limit
                    self._reset_phase(now, "measure", st.limit)
                else:
                    st.cooldown_until = now + self.cfg.probe_cooldown
                    self._reset_phase(now, "measure", st.baseline_limit)

        st.history.append((now, st.limit, sample))
        if len(st.history) > 240:
            del st.history[:120]
        self._interval_requests = self._interval_errors = 0
        return st.limit


def controller_from_max(max_streams: int | str) -> AdaptiveController:
    if isinstance(max_streams, str) and max_streams.lower() == "auto":
        return AdaptiveController()
    n = min(64, max(1, int(max_streams)))
    return AdaptiveController(
        ControllerConfig(max_streams=n, start_streams=min(4, n))
    )
