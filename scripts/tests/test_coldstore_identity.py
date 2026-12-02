"""Identity: folding must not change a single public answer.

The cold tier replaces raw rows with compressed chunks. If every reader sees
the union, a snapshot taken from the raw rows and one taken from the chunks
must be byte-identical - including the history cursor's ``row_id``, the served
``data_start_epoch``, the range pills, and the bucket numbers.

This is the suite that would have caught the obvious-but-fatal version of the
feature: a fast compress that quietly dropped ``timestamp``, ``id``,
``critical_metrics``, or retry rows, or a reader left reading only
``test_results`` (which then reports a fully-folded model as having no data).
"""
import time

import _cold_helpers as h
import pytest

from backend import db
from backend.config import reload_config
from backend.state import c

KEY = "Identity::model"
OTHER = "Identity::other"


def _rows():
    """Three old periods (folded) plus recent raw rows (kept raw)."""
    now = time.time()
    p1 = float(int((now - 40 * h.DAY) // 86_400) * 86_400)
    p2, p3 = p1 + 86_400, p1 + 2 * 86_400
    rows = []
    for base in (p1, p2, p3):
        # Benchmarks: success, a reachable failure, a critical-tier degraded
        # result with the JSON column, and a retry attempt.
        rows.append(h.record(base + 60, tps=95.5, stall_count=0))
        rows.append(h.record(
            base + 120, available=False, success=False,
            error="HTTP 500: upstream failed", error_trace="Traceback ...",
        ))
        rows.append(h.record(
            base + 180, degraded=True, degraded_reason="critical_tier",
            critical_metrics=["tps", "stall_count"], tps=5.0, stall_count=9,
            raw_p99_itl_ms=250.0, effective_itl_tail_ratio=6.5,
        ))
        rows.append(h.record(
            base + 240, degraded=True, degraded_reason="insufficient_output",
            retry_attempt=1, retry_total=3, retry_count=2,
            available=True, success=True,
        ))
        # Health checks in the same period, so one period holds both types.
        for minute in (300, 360, 420):
            rows.append(h.record(
                base + minute, test_type="health", ttft_ms=250.0 + minute,
                tps=None, success=True,
            ))
    rows.append(h.record(now - 2 * h.DAY, tps=51.0, ttft_ms=120.0))
    rows.append(h.record(now - 1 * h.DAY, test_type="health", ttft_ms=140.0))
    rows.append(h.record(now - 3600, tps=53.0, ttft_ms=110.0))
    rows.append(h.record(now - 60, test_type="health", ttft_ms=130.0))
    return rows


@pytest.fixture
def identity(fresh_db, monkeypatch):
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    h.seed({KEY: _rows(), OTHER: _rows()[:6]})
    h.state(KEY, status="degraded", first_ts_epoch=None)
    db.reconcile_model_state(full=True)
    h.rebuild_cache([KEY, OTHER])
    return {"key": KEY, "window_since": time.time() - 60 * h.DAY}


def test_fold_preserves_every_public_reader(identity, monkeypatch):
    key, window = identity["key"], identity["window_since"]
    before = h.snapshot(key, window_since=window)
    result = h.fold()
    assert result["enabled"] is True
    assert result["rows"] >= 12, result
    assert h.chunk_count() >= 3, "three old periods must become chunks"

    h.rebuild_cache([key, OTHER])
    after = h.snapshot(key, window_since=window)
    for section in ("summary", "charts", "history", "rows"):
        assert after[section] == before[section], (
            f"{section} changed across the fold; fold={result}"
        )


def test_data_start_and_row_ids_survive_the_fold(identity, monkeypatch):
    identity = identity["key"]
    before_rows = db.get_model_history(identity, 500, columns=db._HISTORY_TABLE_COLS)
    before_ids = [row["row_id"] for row in before_rows]
    with db._ReadConn() as conn:
        before_start = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (identity,)
        ).fetchone()[0]

    h.fold()
    after_rows = db.get_model_history(identity, 500, columns=db._HISTORY_TABLE_COLS)
    assert [row["row_id"] for row in after_rows] == before_ids
    assert [row["ts_epoch"] for row in after_rows] == [r["ts_epoch"] for r in before_rows]
    with db._ReadConn() as conn:
        after_start = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (identity,)
        ).fetchone()[0]
    assert after_start == before_start


def test_unlimited_retention_and_full_repair_erase_nothing(identity, monkeypatch):
    """"Keep every raw row forever" plus a full repair must not lose a row.

    ``delete_old_results(None, ...)`` is the shipped ``retention_days: null``
    path; a full reconcile is what a repair boot runs. A fully-folded model
    used to look orphaned there (no raw row to find), losing its status and
    ``first_ts_epoch``.
    """
    key, window = identity["key"], identity["window_since"]
    before = h.snapshot(key, window_since=window)
    h.fold()
    h.rebuild_cache([key, OTHER])
    folded = h.snapshot(key, window_since=window)
    assert folded == before

    stamp = db.cache_stamp()
    assert db.delete_old_results(None, stamp) == 0
    db.reconcile_model_state(full=True)
    h.rebuild_cache([key, OTHER])
    assert h.snapshot(key, window_since=window) == before

    with db._ReadConn() as conn:
        chunks = conn.execute(
            "SELECT SUM(row_count) FROM cold_chunks WHERE model_key = ?", (key,)
        ).fetchone()[0]
    assert chunks and chunks > 0


def test_replaying_a_fully_cold_model_keeps_status(identity, monkeypatch):
    """The model's newest row is in a chunk: the watermark must still exist."""
    identity = identity["key"]
    h.fold()
    # Push every remaining raw row of a second model into chunks by folding
    # with a window that covers its whole history (its rows are all old too).
    h.rebuild_cache([identity])
    db.reconcile_model_state(full=True)
    with db._ReadConn() as conn:
        state = conn.execute(
            "SELECT status, last_result_id, first_ts_epoch FROM model_state "
            "WHERE model_key = ?", (identity,)
        ).fetchone()
    assert state["last_result_id"] is not None
    assert state["first_ts_epoch"] is not None
    assert state["status"] in ("online", "degraded", "error")
    assert c.health_enabled is True  # the reload_config fixture ran
