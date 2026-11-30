"""WriteBatcher drain contract and re-queue ordering.

A failed flush must be reportable (so the auto-archive barrier can defer),
must restore each row exactly once, and must keep restored rows ahead of rows
added while the flush was in flight. A final stop() must not pretend a failed
drain succeeded.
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
