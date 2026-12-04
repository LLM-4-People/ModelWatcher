"""Shared helpers for the cold-tier suites.

Seeds raw rows exactly like the writer does (two clock reads, so ``timestamp``
differs from ``ts_epoch`` by microseconds), folds periods with the production
code path, and rebuilds ``model_cache`` from the startup loaders so a snapshot
taken before a fold and one taken after it describe the same public surface.

Not a test module: pytest ignores it because the name does not start with
``test_``.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

from backend import db
from backend import state as st
from backend import stats as stats_mod
from backend.metrics import make_cache_entry
from backend.state import c, model_cache

DAY = 86_400.0


class StreamOnlyIterator:
    """Iterator wrapper that refuses a ``list()`` materialisation.

    A streaming loop only calls ``__next__``; ``list(obj)`` first asks for
    ``__length_hint__``. Wrapping a decoder in this class makes a regression
    that drains a chunk into a list fail loudly, instead of passing a
    structural spy that still observes one chunk at a time because ``list``
    consumes the generator before the next chunk starts.
    """

    def __init__(self, iterator):
        self._iterator = iter(iterator)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._iterator)

    def __length_hint__(self):
        raise AssertionError(
            "a streaming cold read materialised its chunk with list()")


def stamp(ts: float) -> str:
    """ISO text for an instant (the writer's formatter)."""
    return st.utc_now_iso(datetime.fromtimestamp(ts, UTC))


def record(ts: float, *, test_type: str = "benchmark", available: bool = True,
           success: bool | None = None, **extra) -> dict:
    """One realistic result row. ``timestamp`` is a *separate* clock read."""
    row = {
        "ts_epoch": float(ts),
        "timestamp": stamp(ts + 0.000004),
        "test_type": test_type,
        "available": available,
        "success": available if success is None else success,
        "degraded": False,
        "ttft_ms": 100.0 + (ts % 37),
        "tps": 40.0 + (ts % 11),
        "consistency_score": 80.0,
        "speed_score": 70.0,
        "request_id": f"r{ts:.6f}",
    }
    row.update(extra)
    return row


def seed(rows_by_key: dict[str, list[dict]], *, commit: bool = True) -> None:
    for key, rows in rows_by_key.items():
        for row in rows:
            db.insert_result(key, dict(row))
    if commit:
        db.commit()


def state(key: str, **fields) -> None:
    db.upsert_model_state(key, fields)
    db.commit()


def configure(monkeypatch, *, window: float | None, period: int = 86_400,
              batch: int = 8, cache_mb: int = 8) -> None:
    """Point the cold tier at a test window (``None`` disables folding)."""
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", window)
    monkeypatch.setattr(st.c, "cold_chunk_period_seconds", period)
    monkeypatch.setattr(st.c, "cold_fold_batch_chunks", batch)
    monkeypatch.setattr(st.c, "cold_cache_mb", cache_mb)


def fold(now: float | None = None) -> dict:
    return db.fold_cold_once(now)


def chunk_count() -> int:
    with db._ReadConn() as conn:
        return conn.execute("SELECT COUNT(*) FROM cold_chunks").fetchone()[0]


def raw_count(key: str | None = None) -> int:
    with db._ReadConn() as conn:
        if key is None:
            return conn.execute("SELECT COUNT(*) FROM test_results").fetchone()[0]
        return conn.execute(
            "SELECT COUNT(*) FROM test_results WHERE model_key = ?", (key,)
        ).fetchone()[0]


def rebuild_cache(keys) -> None:
    """Recreate ``model_cache`` from the startup loaders (the restart shape)."""
    for key in keys:
        model_cache.pop(key, None)
    last_bench = db.load_all_last_benchmark_results()
    last_health = db.load_all_last_health_results()
    good_bench = db.load_all_last_successful_benchmarks()
    good_health = db.load_all_last_successful_health_results()
    recent = db.load_all_recent_history()
    states = db.get_all_model_states()
    for key in keys:
        stored = states.get(key, {})
        bench = last_bench.get(key)
        health = last_health.get(key)
        model_cache[key] = make_cache_entry(
            status=stored.get("status", "unknown"),
            degraded_source=stored.get("degraded_source"),
            degraded_since=stored.get("degraded_since"),
            uptime_pct=stored.get("uptime_pct"),
            total_tests=stored.get("total_tests", 0),
            total_success=stored.get("total_success", 0),
            first_ts_epoch=stored.get("first_ts_epoch"),
            last_test=bench,
            last_benchmark_epoch=(bench or {}).get("ts_epoch"),
            last_success_test=good_bench.get(key),
            last_success_epoch=(good_bench.get(key) or {}).get("ts_epoch"),
            last_health_epoch=(health or {}).get("ts_epoch"),
            last_health_success=(
                bool(health.get("available") and health.get("success"))
                if health else None
            ),
            last_health_error=(
                health.get("error") if health else None
            ),
            last_health_ttft_ms=(health or {}).get("ttft_ms"),
            last_health_request_id=(health or {}).get("request_id"),
            last_health_success_epoch=(good_health.get(key) or {}).get("ts_epoch"),
            recent_history=recent.get(key, []),
            _scores_version=len(recent.get(key, [])),
        )


def _dump(value) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def history_walk(key: str, test_type: str, page: int = 7) -> list[dict]:
    """Every history page through the composite cursor (the full walk)."""
    pages = []
    before = before_id = None
    while True:
        body = stats_mod.build_history_response(
            key, before=before, before_id=before_id, limit=page,
            test_type=test_type,
        )
        assert "error" not in body, body
        pages.append(body)
        rows = body["history"]
        if not body["has_more"] or not rows:
            return pages
        last = rows[-1]
        before, before_id = last["ts_epoch"], last["row_id"]


def snapshot(key: str, *, window_since: float) -> dict:
    """Every public reader's answer for one model, as stable JSON.

    ``window_since`` must be captured once and reused: a chart body echoes the
    caller's ``since`` as ``range_start``, so recomputing "now" between two
    snapshots would show a wall-clock difference, not a data difference.
    """
    charts = {}
    for test_type in ("benchmark", "health"):
        for detail in ("card", "modal"):
            for view in ("speed", "consistency", "scores", "health"):
                if view == "health" and test_type != "health":
                    continue
                for since_key, since_value in (
                    ("all", None),
                    ("window", window_since),
                ):
                    body = stats_mod.build_chart_response(
                        key, since_value, 12, detail, test_type, view,
                    )
                    charts[f"{test_type}:{detail}:{view}:{since_key}"] = _dump(body)
    histories = {
        test_type: [_dump(page) for page in history_walk(key, test_type)]
        for test_type in ("benchmark", "health")
    }
    # The envelope's build stamp is a transport ordering fact, not data: it
    # changes between two snapshots by design, so the identity dump drops it.
    summary = stats_mod.build_summary_response()
    summary.pop("_snapshot_ts", None)
    return {
        "summary": _dump(summary),
        "charts": charts,
        "history": histories,
        "rows": _dump(db.get_model_history(key, 500)),
    }


__all__ = [
    "DAY", "c", "chunk_count", "configure", "fold", "history_walk",
    "raw_count", "rebuild_cache", "record", "seed", "snapshot", "stamp",
    "state",
]
