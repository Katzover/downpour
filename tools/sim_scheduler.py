#!/usr/bin/env python3
"""Offline sanity check for the adaptive concurrency controller.

The model has a global pipe and a per-stream efficiency penalty, so aggregate
throughput peaks at a finite number of streams. The controller only sees bytes
and errors, exactly like the real runner.
"""
from __future__ import annotations

import argparse
import random

from dn.scheduler import AdaptiveController, ControllerConfig


def throughput(limit: int, capacity: float, per_stream: float, penalty: float) -> float:
    """Bytes/s for a given number of streams."""
    if limit <= 0:
        return 0.0
    mib = 1024 * 1024
    return min(capacity, per_stream * limit) * mib * max(0.0, 1.0 - penalty * limit)


def run(controller: AdaptiveController, ticks: int, capacity: float, per_stream: float,
        penalty: float, noise: float, seed: int = 7) -> tuple[float, int]:
    rng = random.Random(seed)
    total = 0.0
    limits = []
    now = 0.0
    for _ in range(ticks):
        now += controller.cfg.interval
        limit = controller.limit
        rate = throughput(limit, capacity, per_stream, penalty)
        rate *= 1.0 + rng.uniform(-noise, noise)
        rate = max(0.0, rate)
        total += rate * controller.cfg.interval
        limits.append(limit)
        controller.record_bytes(int(rate * controller.cfg.interval))
        controller.tick(active=limit, now=now)
    return total, max(limits)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--capacity", type=float, default=100.0)
    ap.add_argument("--per-stream", type=float, default=20.0)
    ap.add_argument("--penalty", type=float, default=0.02)
    ap.add_argument("--noise", type=float, default=0.05)
    ap.add_argument("--ticks", type=int, default=90)
    args = ap.parse_args()

    oracle_best = (0.0, 1)
    for n in range(1, 17):
        total = throughput(n, args.capacity, args.per_stream, args.penalty) * args.ticks * 10
        if total > oracle_best[0]:
            oracle_best = (total, n)

    controller = AdaptiveController(
        ControllerConfig(
            start_streams=4,
            max_streams=16,
            interval=10,
            measure_window=30,
            probe_window=30,
        ),
        now=0.0,
    )
    total, peak = run(
        controller, args.ticks, args.capacity, args.per_stream, args.penalty, args.noise
    )
    ratio = total / oracle_best[0] if oracle_best[0] else 0
    print(f"oracle: limit={oracle_best[1]} bytes={oracle_best[0] / 1e9:.2f} GB")
    print(f"adaptive: final={controller.limit} peak={peak} bytes={total / 1e9:.2f} GB "
          f"({ratio * 100:.1f}% of oracle)")
    return 0 if ratio >= 0.85 else 1


if __name__ == "__main__":
    raise SystemExit(main())
