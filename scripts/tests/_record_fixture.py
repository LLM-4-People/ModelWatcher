"""The one benchmark-record fixture shared by the durability/retention suites.

These modules need the same object shape: a reachable, successful benchmark
with fixed metrics. Divergent private builders had already drifted in score
fields and request-id spelling, so the shape lives here once. Modules with a
genuinely different scoring surface (the trend and round-9 measurement suites)
still own their builders; this helper is not a universal factory.
"""
from __future__ import annotations

import time


def benchmark_record(ts, *, test_type="benchmark", available=True,
                     degraded=False, provider="Provider", request_id=None,
                     consistency_score=80.0, speed_score=70.0):
    """One result dict with a stable, reachable benchmark shape."""
    return {
        "ts_epoch": float(ts),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": available,
        "success": available,
        "degraded": degraded,
        "ttft_ms": 100.0 if available else None,
        "tps": 50.0 if available else None,
        "provider": provider,
        "consistency_score": consistency_score if available else None,
        "speed_score": speed_score if available else None,
        "request_id": request_id or f"r{ts}",
    }
