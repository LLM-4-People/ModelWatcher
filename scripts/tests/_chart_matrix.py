"""Deterministic eight-model chart matrix for the one-pass chart contract.

The suite records this matrix's response hashes from the pre-fix commit and
replays it against the current tree, so the dataset and every ``since`` are
fixed constants rather than wall-clock values. It is the fixture generator for
``test_chart_onepass.py`` and is not a test module.

Each model covers a different chart path: ``m0``-``m5`` hold folded history plus
raw recent rows (partially cold), ``m6`` is fully folded (no raw row), and
``m7`` holds only recent raw rows (the RAM path). Failure/degraded/retry rows
are placed in different models so markers, R cells, and the finals-only filter
are all exercised without a second dataset.
"""
from __future__ import annotations

import hashlib

import _cold_helpers as h
import orjson

from backend import stats
from backend.metrics import make_cache_entry
from backend.state import model_cache

DAY = h.DAY
BASE = 1_700_000_000.0          # 2023-11-14T22:13:20Z, a fixed epoch
NOW = BASE + 40 * DAY           # the fold's reference instant
WINDOW = 3 * DAY                # metrics.raw_detail_window_seconds
PERIOD = 86_400                 # metrics.cold_chunk_period_seconds
BUCKETS = 12
MODELS = [f"Matrix::m{index}" for index in range(8)]
FULLY_COLD = MODELS[6]
RAM_ONLY = MODELS[7]

# raw is served from recent_history (RAM), mid straddles the fold frontier
# (cold rows from BASE+5d onward plus the recent raw rows), all starts at the
# model's first row (fully cold for every model with folded history).
RANGES = {
    "raw": NOW - 2 * 3600.0,
    "mid": NOW - 35 * DAY,
    "all": None,
}
VIEWS = ("speed", "consistency", "scores")


def _old_rows(index: int) -> list[dict]:
    """Ten folded days of benchmarks and health checks for one model."""
    rows: list[dict] = []
    end = BASE + 10 * DAY
    ts = BASE + 60.0
    step = 4 * 3600.0
    while ts < end:
        rows.append(h.record(
            ts,
            tps=40.0 + index + (ts % 11) * 0.1,
            ttft_ms=90.0 + index * 3 + (ts % 17) * 0.1,
            raw_p99_itl_ms=25.0 + index + (ts % 13) * 0.1,
            chunk_token_ratio=1.1 + (index % 4) * 0.2,
            effective_itl_tail_ratio=1.4 + (index % 3) * 0.1,
            stall_count=(index + int(ts // step)) % 3,
            consistency_score=80.0 + index,
            speed_score=70.0 + index,
        ))
        ts += step
    ts = BASE + 90.0
    while ts < end:
        rows.append(h.record(
            ts, test_type="health",
            ttft_ms=140.0 + index + (ts % 23) * 0.1,
            available=not (index == 3 and int(ts // 3600.0) % 17 == 0),
            degraded=index == 2 and int(ts // 7200.0) % 11 == 0,
        ))
        ts += 2 * 3600.0
    if index in (2, 5):
        rows.append(h.record(
            BASE + 2 * DAY + 100, available=False, success=False,
            error="HTTP 429: Rate limit exceeded"))
    if index == 5:
        rows.append(h.record(
            BASE + 7 * DAY + 100, degraded=True,
            degraded_reason="critical_tier", tps=4.0,
            critical_metrics=["tps"]))
        rows.append(h.record(
            BASE + 7 * DAY + 200, retry_attempt=1, retry_total=3,
            degraded=True, degraded_reason="stream_error"))
    if index == 4:
        rows.append(h.record(
            BASE + 5 * DAY + 30, test_type="health",
            available=False, success=False, error="HTTP 503: Service unavailable"))
    return rows


def _recent_rows(index: int) -> list[dict]:
    """Thirty hours of raw rows just before NOW (recent_history's window)."""
    rows: list[dict] = []
    end = NOW - 1800.0
    ts = NOW - 30 * 3600.0
    while ts < end:
        rows.append(h.record(
            ts,
            tps=50.0 + index + (ts % 7) * 0.1,
            ttft_ms=80.0 + index * 2 + (ts % 19) * 0.1,
            raw_p99_itl_ms=20.0 + index + (ts % 9) * 0.1,
            chunk_token_ratio=1.0 + (index % 3) * 0.1,
            effective_itl_tail_ratio=1.2 + (index % 4) * 0.1,
            stall_count=index % 2,
            consistency_score=85.0 + index,
            speed_score=75.0 + index,
        ))
        ts += 3600.0
    ts = NOW - 30 * 3600.0 + 900.0
    while ts < end:
        rows.append(h.record(
            ts, test_type="health",
            ttft_ms=130.0 + index + (ts % 29) * 0.1,
            available=not (index == 4 and int(ts // 1800.0) % 9 == 0),
            degraded=index == 1 and int(ts // 3600.0) % 13 == 0,
        ))
        ts += 1800.0
    if index == 0:
        rows.append(h.record(
            NOW - 7200.0, available=False, success=False,
            error="HTTP 500: Internal server error"))
    return rows


def _entry(key: str, old: list[dict], recent: list[dict]) -> dict:
    rows = old + recent
    benchmarks = [r for r in rows if r.get("test_type", "benchmark") == "benchmark"]
    health = [r for r in rows if r.get("test_type") == "health"]
    return make_cache_entry(
        status="online",
        uptime_pct=97.5,
        first_ts_epoch=min(r["ts_epoch"] for r in rows),
        last_benchmark_epoch=max((r["ts_epoch"] for r in benchmarks), default=None),
        last_health_epoch=max((r["ts_epoch"] for r in health), default=None),
        recent_history=sorted(recent, key=lambda r: r["ts_epoch"]),
        trends={},
        reliability_score=None,
        _scores_version=0,
    )


def prepare(monkeypatch) -> None:
    """Configure the cold tier, seed eight models, fold, and fill model_cache."""

    h.configure(monkeypatch, window=WINDOW, period=PERIOD, batch=8, cache_mb=8)
    seeded: dict[str, tuple[list[dict], list[dict]]] = {}
    for index, key in enumerate(MODELS):
        old = [] if index == len(MODELS) - 1 else _old_rows(index)
        recent = [] if index == len(MODELS) - 2 else _recent_rows(index)
        seeded[key] = (old, recent)
        h.seed({key: old + recent})
    passes = 0
    while h.fold(NOW)["chunks"]:
        passes += 1
        assert passes < 200, "the fold never drained"
    for key, (old, recent) in seeded.items():
        model_cache[key] = _entry(key, old, recent)


def matrix_hashes() -> dict[str, dict]:
    """sha256 and byte length of every case in the documented matrix."""
    out: dict[str, dict] = {}
    for key in MODELS:
        for view in VIEWS:
            for range_key, since in RANGES.items():
                body = stats.build_chart_response(
                    key, since, BUCKETS, "modal", "benchmark", view)
                raw = orjson.dumps(body)
                out[f"{key}|benchmark|{view}|{range_key}"] = {
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "bytes": len(raw),
                }
        for range_key, since in RANGES.items():
            body = stats.build_chart_response(
                key, since, BUCKETS, "modal", "health", "health")
            raw = orjson.dumps(body)
            out[f"{key}|health|health|{range_key}"] = {
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
            }
    return out


__all__ = [
    "BASE", "BUCKETS", "FULLY_COLD", "MODELS", "NOW", "PERIOD", "RAM_ONLY",
    "RANGES", "VIEWS", "WINDOW", "matrix_hashes", "prepare",
]
