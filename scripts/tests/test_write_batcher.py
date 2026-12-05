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
import threading
import time

import pytest

from backend import db


def _record(ts=1000.0, request_id="r", *, available=True, success=True):
    return {
        "ts_epoch": ts,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": "benchmark",
        "available": available,
        "success": success,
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
        assert asyncio.run(batcher.stop()) is False

    assert batcher.buffered_count() == 2
    assert "final flush failed" in caplog.text
    assert "remain buffered" in caplog.text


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

    real_run_write = db.run_write
    key = "P::rejected"
    model_cache.pop(key, None)
    model_cache[key] = make_cache_entry()
    monkeypatch.setattr(db, "run_write", failed_write)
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
    monkeypatch.setattr(db, "run_write", real_run_write)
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


# ── One in-flight flush: snapshot order equals commit order ────────────────

def _state_for(kind, total):
    return {
        "status": kind,
        "degraded_source": None,
        "degraded_since": None,
        "uptime_pct": 100.0,
        "total_tests": total,
        "total_success": total,
        "first_ts_epoch": 1000.0,
        "reliability_score": None,
        "trends_json": None,
    }


def test_overlapping_flushes_cannot_commit_out_of_order(fresh_db):
    """A waiting flush takes its snapshot only after the in-flight one ends.

    Regression: flush() took its rows before its first await with no in-flight
    lock, so the older batch could reach its (lock-serialized) transaction last
    and overwrite model_state with pre-flush counters/status.
    """
    key = "P::order"
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    real_flush = db.WriteBatcher._flush_batch.__get__(batcher, db.WriteBatcher)
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def blocking_flush(batch):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            release.wait(10)
        return real_flush(batch)

    batcher._flush_batch = blocking_flush

    async def scenario():
        batcher.add(key, _record(1000.0), _state_for("online", 1))
        first = asyncio.create_task(batcher.flush())
        await asyncio.to_thread(entered.wait, 5)
        assert entered.is_set(), "flush #1 never reached its transaction"

        batcher.add(key, _record(1001.0), _state_for("error", 2))
        second = asyncio.create_task(batcher.flush())
        # Give #2 every chance to take its snapshot. Under serialization it is
        # still waiting on the in-flight lock, so the newer row stays buffered.
        for _ in range(100):
            await asyncio.sleep(0.001)
        assert calls["n"] == 1, "the second flush entered its transaction concurrently"
        assert batcher.buffered_count() == 1, "the second flush claimed rows out of order"
        release.set()
        return await asyncio.gather(first, second)

    try:
        assert asyncio.run(scenario()) == [True, True]
    finally:
        release.set()

    assert _count_rows() == 2
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT status, total_tests FROM model_state WHERE model_key = ?", (key,)
        ).fetchone()
    assert (row["status"], row["total_tests"]) == ("error", 2), \
        "the older flush overwrote the newer model_state"


# ── The capacity fallback is ordered by write_seq, not commit order ─────────


def _ordered_state(key):
    with db._ReadConn() as conn:
        return dict(conn.execute(
            "SELECT status, total_tests, total_success, write_seq FROM model_state "
            "WHERE model_key = ?", (key,)
        ).fetchone())


@pytest.mark.parametrize("gate", [True, False])
def test_fourteen_records_keep_the_newest_state(fresh_db, monkeypatch, caplog, gate):
    """13 accepted rows (many taken batches) + 1 rejected sync write.

    The rejected producer writes synchronously while an older batch is still
    in flight. Whichever transaction reaches SQLite last, the winning snapshot
    must be the newest record's: ``write_seq`` 14, totals 14, error.

    The gated variant parks the first flush *before* it submits to the single
    write executor, so the synchronous 14th write commits first and the older
    batch commits after it. An ``asyncio.Event`` orders the two writes; no
    wall-clock wait is used, and no assertion runs on the executor thread (a
    worker-thread assertion would be swallowed by ``run_write``). The ungated
    variant proves normal flushing is unaffected. The current single-executor
    FIFO order does not produce this interleaving in production; the seam pins
    the SQL ``write_seq`` guard deterministically for a future fallback that
    can race.
    """
    from backend.config import reload_config
    from backend.metrics import make_cache_entry
    from backend.state import model_cache

    reload_config()
    key = f"P::fourteen-{int(gate)}"
    model_cache[key] = make_cache_entry()
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=5, max_pending=13)
    monkeypatch.setattr(db, "write_batcher", batcher)
    real_run_write = db.run_write
    parked, release = asyncio.Event(), asyncio.Event()
    flushes = {"n": 0}

    async def gated_run_write(fn, *args, **kwargs):
        if (gate and flushes["n"] == 0
                and getattr(fn, "__func__", None) is db.WriteBatcher._flush_batch):
            flushes["n"] = 1
            parked.set()
            await release.wait()  # parks before the executor submission
        return await real_run_write(fn, *args, **kwargs)

    monkeypatch.setattr(db, "run_write", gated_run_write)

    async def scenario():
        with caplog.at_level(logging.ERROR, logger="modelwatcher"):
            for i in range(13):
                await db.record_result_async(key, _record(1000.0 + i), True, model_cache)
            if gate:
                await asyncio.wait_for(parked.wait(), 5)
                assert batcher.pending_count() == 13
            out = await db.record_result_async(
                key, _record(2000.0, available=False, success=False), False, model_cache)
            assert out[1] == "offline"
            if gate:
                # The synchronous 14th write is durable while the older batch is
                # still parked before submission: the guard, not commit order,
                # must own the visible snapshot.
                assert _count_rows() == 1
                assert _ordered_state(key) == {
                    "status": "error",
                    "total_tests": 14,
                    "total_success": 13,
                    "write_seq": 14,
                }
            release.set()
            await asyncio.wait_for(batcher.flush(), 10)
            assert batcher.pending_count() == 0

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        model_cache.pop(key, None)

    assert _count_rows() == 14
    stored = _ordered_state(key)
    assert (stored["total_tests"], stored["total_success"], stored["status"]) == (14, 13, "error")
    assert stored["write_seq"] == 14, "the newest accepted record must own the sequence"
    assert "Write failed" not in caplog.text
    assert "flush failed" not in caplog.text
    # Startup reconcile preserves the lifetime counters it finds.
    fresh_db.reconcile_model_state()
    reconc = _ordered_state(key)
    assert (reconc["total_tests"], reconc["status"]) == (14, "error")


def test_shutdown_reference_flip_cannot_invert_the_final_flush(fresh_db, monkeypatch, caplog):
    """A finishing test after ``db.write_batcher`` is cleared (main shutdown).

    ``_stop_write_batcher`` clears the module reference before ``stop()`` so a
    late result takes the synchronous path while the final flush is in flight.
    That path must not be overtaken by the older batch's snapshot. The flush is
    parked before submission and released by the test thread; no wall-clock
    wait orders the writes and no assertion runs on the executor.
    """
    from backend.config import reload_config
    from backend.metrics import make_cache_entry
    from backend.state import model_cache

    reload_config()
    key = "P::shutdown-order"
    model_cache[key] = make_cache_entry()
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=5)
    monkeypatch.setattr(db, "write_batcher", batcher)
    real_run_write = db.run_write
    parked, release = asyncio.Event(), asyncio.Event()
    flushes = {"n": 0}

    async def gated_run_write(fn, *args, **kwargs):
        if (flushes["n"] == 0
                and getattr(fn, "__func__", None) is db.WriteBatcher._flush_batch):
            flushes["n"] = 1
            parked.set()
            await release.wait()  # parks before the executor submission
        return await real_run_write(fn, *args, **kwargs)

    monkeypatch.setattr(db, "run_write", gated_run_write)

    async def scenario():
        with caplog.at_level(logging.ERROR, logger="modelwatcher"):
            for i in range(5):
                await db.record_result_async(key, _record(1000.0 + i), True, model_cache)
            await asyncio.wait_for(parked.wait(), 5)
            # main._stop_write_batcher: drop the reference, then the final flush
            # completes while a finishing test records through the immediate path.
            monkeypatch.setattr(db, "write_batcher", None)
            out = await db.record_result_async(
                key, _record(2000.0, available=False, success=False), False, model_cache)
            assert out[1] == "offline"
            assert _count_rows() == 1
            assert _ordered_state(key)["write_seq"] == 6
            release.set()
            await asyncio.wait_for(batcher.flush(), 10)
            assert batcher.pending_count() == 0

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        model_cache.pop(key, None)

    assert _count_rows() == 6
    stored = _ordered_state(key)
    assert (stored["total_tests"], stored["status"]) == (6, "error"), \
        "the in-flight flush overwrote the later synchronous write"
    assert stored["write_seq"] == 6
    assert "Write failed" not in caplog.text
    assert "flush failed" not in caplog.text


def test_writer_sequence_is_seeded_from_the_persisted_row(fresh_db):
    """A restart must not restart the per-model sequence at 0.

    The startup loader stamps ``_write_seq`` from ``model_state`` when it
    builds each entry; an entry built without the marker (this test) adopts the
    durable row on its first write. The first post-restart result then writes
    ``persisted + 1`` and passes the ordering guard instead of being silently
    discarded.
    """
    from backend.config import reload_config
    from backend.metrics import make_cache_entry
    from backend.state import model_cache

    reload_config()
    key = "P::seed"
    db.insert_result(key, _record(1000.0))
    db.upsert_model_state(key, {
        "status": "online", "degraded_source": None, "degraded_since": None,
        "uptime_pct": 100.0, "total_tests": 0, "total_success": 0,
        "first_ts_epoch": 1000.0, "reliability_score": None, "trends_json": None,
        "write_seq": 7,
    })
    db.commit()
    assert db.get_all_model_states()[key]["write_seq"] == 7

    model_cache[key] = make_cache_entry()
    try:
        asyncio.run(db.record_result_async(key, _record(1001.0), True, model_cache))
        assert model_cache[key]["total_tests"] == 1
        assert model_cache[key]["_write_seq"] == 8
    finally:
        model_cache.pop(key, None)

    stored = _ordered_state(key)
    assert (stored["write_seq"], stored["total_tests"], stored["status"]) == (8, 1, "online"), \
        "the first post-restart write was rejected by the ordering guard"


def test_failed_write_restores_the_writer_sequence(fresh_db, monkeypatch):
    """A rolled-back record must not consume a sequence number."""
    from backend.config import reload_config
    from backend.metrics import make_cache_entry
    from backend.state import model_cache

    reload_config()
    key = "P::seq-rollback"
    model_cache[key] = make_cache_entry()
    real_run_write = db.run_write

    async def failed_write(fn, *args):
        return False, False

    try:
        monkeypatch.setattr(db, "run_write", failed_write)
        result = asyncio.run(
            db.record_result_async(key, _record(1000.0), True, model_cache)
        )
        assert result == (None, None, None, None)
        assert model_cache[key]["_write_seq"] == 0
        assert _count_rows() == 0

        monkeypatch.setattr(db, "run_write", real_run_write)
        asyncio.run(db.record_result_async(key, _record(1001.0), True, model_cache))
        assert model_cache[key]["_write_seq"] == 1
    finally:
        monkeypatch.setattr(db, "run_write", real_run_write)
        model_cache.pop(key, None)
    assert _ordered_state(key)["write_seq"] == 1


# ── A1-1: a poisoned row must not wedge the writer or the broadcaster ──────


def test_add_rejects_a_row_that_cannot_be_converted(fresh_db):
    """``_record_to_row`` raising must not propagate after the cache publish."""
    batcher = db.WriteBatcher()
    poison = _record()
    poison["critical_metrics"] = {"unserialisable": object()}
    assert batcher.add("P::poison", poison, dict(_STATE)) == "rejected"
    assert batcher.buffered_count() == 0


def test_one_unstorable_row_does_not_block_healthy_rows(fresh_db, monkeypatch):
    """2500-char provider integer: the healthy row persists, poison is dropped."""
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    batcher.add("P::healthy", _record(request_id="healthy"), dict(_STATE))
    poison = _record(request_id="poison")
    poison["reasoning_tokens"] = 10 ** 30   # outside int64: sqlite refuses it
    batcher.add("P::poison", poison, dict(_STATE))
    assert batcher.buffered_count() == 2

    assert asyncio.run(batcher.flush()) is True
    assert batcher.buffered_count() == 0
    with db._ReadConn() as conn:
        rows = conn.execute(
            "SELECT model_key FROM test_results ORDER BY id"
        ).fetchall()
    assert [row[0] for row in rows] == ["P::healthy"]
    # The healthy model's state row exists; the dropped row did not wedge the
    # transaction or leave it open.
    assert fresh_db._write_conn.in_transaction is False
    assert db.get_persisted_state("P::healthy") is not None


def test_operational_error_still_requeues_the_whole_batch(fresh_db, monkeypatch):
    """A connection-level failure is not row isolation: retry everything."""
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    for i in range(3):
        batcher.add(f"P::m{i}", _record(request_id=f"r{i}"), dict(_STATE))

    def _boom():
        raise __import__("sqlite3").OperationalError("disk I/O error")

    monkeypatch.setattr(db, "_execute_write", lambda *a, **k: _boom())
    # _execute_write is not on the insert path inside the batch (it calls the
    # connection directly), so make the transaction itself fail instead.
    monkeypatch.setattr(db, "_write_transaction", lambda: (_ for _ in ()).throw(
        __import__("sqlite3").OperationalError("disk I/O error")
    ))
    assert asyncio.run(batcher.flush()) is False
    assert batcher.buffered_count() == 3


def test_poisoned_result_does_not_wedge_the_broadcast(fresh_db):
    """One unserialisable result must not stop every model's result_batch."""
    from backend import scheduler

    sent = []

    class _WS:
        async def broadcast(self, msg):
            import orjson
            orjson.dumps(msg)  # what the real socket does
            sent.append(msg)

    batcher = scheduler.BroadcastBatcher()
    batcher.add("P::healthy", {"type": "result", "model": "P::healthy", "record": {}})
    batcher.add("P::poison", {"type": "result", "model": "P::poison",
                              "record": {"bad": object()}})
    original = scheduler.ws_mgr
    scheduler.ws_mgr = _WS()
    try:
        asyncio.run(batcher.flush())
    finally:
        scheduler.ws_mgr = original
    assert len(sent) == 1
    assert set(sent[0]["results"]) == {"P::healthy"}
    assert batcher._pending == {}, "the poison was restored and will retry forever"


def test_record_result_normalizes_before_the_cache_publish(fresh_db, monkeypatch):
    """A 10**30 provider token count must not poison the cache or /api/metrics."""
    import orjson

    from backend import stats
    from backend.metrics import make_cache_entry
    from backend.state import model_cache

    healthy, poison = "A1::healthy", "A1::poison"
    model_cache[healthy] = make_cache_entry()
    model_cache[poison] = make_cache_entry()
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    monkeypatch.setattr(db, "write_batcher", batcher)
    try:
        asyncio.run(db.record_result_async(healthy, _record(), True, model_cache))
        bad = _record(request_id="bad")
        bad["reasoning_tokens"] = 10 ** 30   # outside int64: sqlite refuses it
        asyncio.run(db.record_result_async(poison, bad, True, model_cache))

        assert batcher.is_saturated() is False
        # The collection body is built from the cache and serialised exactly
        # like /api/metrics; before normalization this raised on the poison.
        orjson.dumps(stats.build_summary_response())
        assert asyncio.run(batcher.flush()) is True
        with db._ReadConn() as conn:
            rows = {row[0] for row in conn.execute("SELECT model_key FROM test_results")}
        assert rows == {healthy, poison}
        served = model_cache[poison]["last_test"].get("reasoning_tokens")
        assert served != 10 ** 30
    finally:
        model_cache.pop(healthy, None)
        model_cache.pop(poison, None)


def test_retry_record_is_normalized_before_the_batch(fresh_db, monkeypatch):
    """The retry path shares the same normalization contract as finals."""
    import orjson

    from backend import stats
    from backend.metrics import make_cache_entry
    from backend.state import model_cache

    key = "A1::retry"
    model_cache[key] = make_cache_entry()
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    monkeypatch.setattr(db, "write_batcher", batcher)
    try:
        bad = _record(request_id="retry")
        bad["retry_attempt"] = 0
        bad["retry_total"] = 3
        bad["reasoning_tokens"] = 10 ** 30
        asyncio.run(db.record_retry_async(key, bad, model_cache))
        orjson.dumps(stats.build_summary_response())
        assert asyncio.run(batcher.flush()) is True
        with db._ReadConn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM test_results").fetchone()[0] == 1
    finally:
        model_cache.pop(key, None)
