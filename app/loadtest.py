"""Load testing: hammer each system with concurrent invocations over the test inputs.

Each system is a command-line program, so "load" means N process invocations with up
to C running at once, cycling through the test files. We measure throughput and the
latency distribution under that concurrency, plus the error rate.
"""

from __future__ import annotations

import itertools
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .manifest import SystemSpec
from .runner import execute


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * pct / 100
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo), 2)


def load_test(spec: SystemSpec, test_files: list[Path], iterations: int, concurrency: int,
              timeout: float) -> dict[str, Any]:
    if not test_files or iterations <= 0:
        return {"skipped": True, "reason": "no test files" if not test_files else "iterations=0"}
    inputs = list(itertools.islice(itertools.cycle(test_files), iterations))

    def one(path: Path) -> tuple[float, bool]:
        ex = execute(spec, path, timeout, sample_memory=False)
        return ex.duration_ms, ex.ok

    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(one, inputs))
    wall = time.perf_counter() - start

    latencies = [d for d, _ in results]
    errors = sum(not ok for _, ok in results)
    return {
        "skipped": False,
        "iterations": iterations,
        "concurrency": concurrency,
        "wall_seconds": round(wall, 3),
        "throughput_per_sec": round(iterations / wall, 2) if wall else None,
        "errors": errors,
        "error_rate_pct": round(100 * errors / iterations, 2),
        "latency_ms": {
            "min": round(min(latencies), 2),
            "mean": round(statistics.fmean(latencies), 2),
            "p50": percentile(latencies, 50),
            "p95": percentile(latencies, 95),
            "p99": percentile(latencies, 99),
            "max": round(max(latencies), 2),
            "stdev": round(statistics.pstdev(latencies), 2),
        },
    }
