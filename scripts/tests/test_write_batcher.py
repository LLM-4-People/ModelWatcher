"""WriteBatcher drain contract, re-queue ordering, and hard capacity bound.

A failed flush must be reportable (so the auto-archive barrier can defer),
must restore each row exactly once, and must keep restored rows ahead of rows
added while the flush was in flight. A final stop() must not pretend a failed
drain succeeded. Capacity is a hard bound: a rejected add() is never buffered,
the producer falls back to a synchronous write, and a persistent failure rolls
the cache back instead of growing memory without limit.
"""
import asyncio
import logging
import time

from backend import db


def _record(ts=1000.0, request_id="r"):
    return {
        "ts_epoch": ts,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": "benchmark",
        "available": True,
        "success": True,
        "degraded": False,
        "tps": 10.0,
        "ttft_ms": 100.0,
        "request_id": request_id,
    }


_STATE = {"status": "online", "total_tests": 1, "total_success": 1}


def _count_rows():
    with db._ReadConn() as conn:
        return conn.execute("SELECT COUNT(*) FROM test_results").fetchone()[0]


def test_empty_flush_returns_true(fresh_db):
    batcher = db.WriteBatcher()
    assert asyncio.run(batcher.flush()) is True


def test_failed_flush_returns_false_and_requeues_once(fresh_db):
    batcher = db.WriteBatcher()
    for i in range(3):
        batcher.add(f"P::old{i}", _record(request_id=f"old{i}"), dict(_STATE))

    batcher._flush_batch = lambda batch: False
    assert asyncio.run(batcher.flush()) is False
    assert batcher.buffered_count() == 3

    # Restore the real writer: the retry commits the same three rows once.
    batcher._flush_batch = db.WriteBatcher._flush_batch.__get__(batcher, db.WriteBatcher)
    assert asyncio.run(batcher.flush()) is True
    assert batcher.buffered_count() == 0
    assert _count_rows() == 3
    assert asyncio.run(batcher.flush()) is True
    assert _count_rows() == 3


def test_successful_flush_returns_true_and_never_replays(fresh_db):
    batcher = db.WriteBatcher()
    batcher.add("P::m", _record(request_id="a"), dict(_STATE))
    batcher.add("P::m", _record(ts=1001.0, request_id="b"), dict(_STATE))
    assert asyncio.run(batcher.flush()) is True
    assert _count_rows() == 2
    assert asyncio.run(batcher.flush()) is True
    assert _count_rows() == 2


def test_requeue_prepends_older_rows_ahead_of_concurrent_adds(fresh_db):
    batcher = db.WriteBatcher()
    for i in range(3):
        batcher.add(f"P::old{i}", _record(request_id=f"old{i}"), dict(_STATE))

    batch = batcher._take_rows()
    batcher.add("P::new0", _record(ts=1001.0, request_id="new0"), dict(_STATE))
    batcher._requeue(batch)

    with batcher._buf_lock:
        order = [row[0] for row in batcher._rows]
    assert order == ["P::old0", "P::old1", "P::old2", "P::new0"]


def test_stop_after_failed_flush_keeps_the_batch(fresh_db, caplog):
    batcher = db.WriteBatcher()
    for i in range(2):
        batcher.add(f"P::m{i}", _record(request_id=f"r{i}"), dict(_STATE))
    batcher._flush_batch = lambda batch: False

    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        asyncio.run(batcher.stop())

    assert batcher.buffered_count() == 2
    assert "final flush failed" in caplog.text
    assert "retained for retry" in caplog.text


def test_row_to_dict_strips_row_number_artifact():
    row = {"rn": 4, "id": 7, "tps": 10.0, "error_trace": "trace", "ttft_ms": None}
    assert db._row_to_dict(row) == {"tps": 10.0}


# ── Hard capacity bound and producer backpressure ──────────────────────────

_STATE = {
    "status": "online",
    "degraded_source": None,
    "degraded_since": None,
    "uptime_pct": 100.0,
    "total_tests": 1,
    "total_success": 1,
    "first_ts_epoch": 1000.0,
    "reliability_score": None,
    "trends_json": None,
}


def test_capacity_rejects_and_record_result_rolls_back(fresh_db, monkeypatch):
    """A persistent write failure must not grow the buffer without bound.

    ``add()`` reports the overflow instead of appending, ``_persist_record``
    falls back to the synchronous write (which fails here), and the cache entry
    is rolled back exactly like any other rejected write. A later successful
    flush persists only the rows that were reported accepted.
    """
    from backend.config import reload_config
    from backend.metrics import make_cache_entry
    from backend.state import model_cache

    reload_config()
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=2, max_pending=5)
    monkeypatch.setattr(db, "write_batcher", batcher)
    batcher._flush_batch = lambda batch: False  # every flush fails

    statuses = []
    for i in range(2):
        statuses.append(batcher.add(f"P::old{i}", _record(ts=1000.0 + i), dict(_STATE)))
    assert statuses == ["buffered", "flush_now"]
    assert asyncio.run(batcher.flush()) is False
    assert batcher.pending_count() == 2  # re-queued rows stay counted

    for i in range(3):
        statuses.append(batcher.add(f"P::old{i + 2}", _record(ts=1002.0 + i), dict(_STATE)))
    assert batcher.pending_count() == 5
    assert batcher.is_saturated() is True

    rejected = [
        batcher.add(f"P::x{i}", _record(ts=1010.0 + i), dict(_STATE)) for i in range(10)
    ]
    assert rejected == ["rejected"] * 10
    assert batcher.pending_count() == 5
    assert batcher.buffered_count() == 5

    # The producer's durable write is rejected too: the result must not be
    # published in the cache. Force the synchronous fallback to fail.
    async def failed_write(fn, *args):
        return False, False

    real_await_write = db._await_write
    key = "P::rejected"
    model_cache.pop(key, None)
    model_cache[key] = make_cache_entry()
    monkeypatch.setattr(db, "_await_write", failed_write)
    try:
        result = asyncio.run(
            db.record_result_async(key, _record(ts=1100.0), True, model_cache)
        )
        entry = model_cache[key]
        assert (entry["total_tests"], entry["total_success"]) == (0, 0)
        assert entry["recent_history"] == []
        assert entry["status"] == "unknown"
        assert entry["first_ts_epoch"] is None
    finally:
        model_cache.pop(key, None)
    assert result == (None, None, None, None)

    # Restore both the real writer and the real await: the accepted rows
    # persist exactly once.
    monkeypatch.setattr(db, "_await_write", real_await_write)
    batcher._flush_batch = db.WriteBatcher._flush_batch.__get__(batcher, db.WriteBatcher)
    assert asyncio.run(batcher.flush()) is True
    assert batcher.pending_count() == 0
    assert _count_rows() == 5
    assert asyncio.run(batcher.flush()) is True
    assert _count_rows() == 5


def test_capacity_defaults_to_the_flush_trigger(fresh_db):
    """The constructor default is a cap, never below one full batch."""
    batcher = db.WriteBatcher(max_buffer=7)
    assert batcher._max_pending == 7
    assert db.WriteBatcher(max_buffer=7, max_pending=2)._max_pending == 7
