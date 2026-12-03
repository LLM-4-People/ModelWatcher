"""Prevention: a replaced WAL/SHM pair must not poison the read pool.

Reproduced live (2026-11-30, 09:42 local): an out-of-process SQLite client
(the audit probe, over a FUSE mount) opened the deployment database read/write
and closed it, which renamed ``metrics.db-wal``/``metrics.db-shm`` out of the
way while the server had them open. SQLite keeps one WAL-index node per
database file per process and frees it only when the last connection closes.
The server's existing connection kept reading the orphaned 13.4 MB WAL, while
every NEW connection opened the new empty WAL through the stale shm header and
short-read: ``sqlite3.OperationalError: disk I/O error``. One pooled connection
survived, so every burst of N concurrent per-model GETs returned one 200 and
N-1 500s forever (269 logged occurrences; collection endpoints are cache-only
and stayed healthy).

This test performs the same replacement deterministically and then requires a
read to recover: the writer's checkpoint flushes the orphaned WAL, every
connection is reopened, and the rows written after the replacement are still
returned. It fails on the pre-fix code with ``disk I/O error``.
"""
import logging
import os
import re
import sqlite3
import threading
import time

import pytest

from backend import db, db_probe

MODEL = "Provider::model"


def _record(ts, request_id):
    return {
        "ts_epoch": float(ts),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": "health",
        "available": True,
        "success": True,
        "degraded": False,
        "ttft_ms": 100.0,
        "tps": 50.0,
        "provider": "Provider",
        "request_id": request_id,
    }


def _empty_pool():
    with db._read_pool_lock:
        while db._read_pool:
            db._read_pool.pop().close()


def test_reads_recover_when_wal_is_replaced_under_the_process(fresh_db, tmp_path, caplog):
    db_path = str(tmp_path / "test.db")
    now = time.time()

    for i in range(3):
        db.insert_result(MODEL, _record(now - 30 + i, f"before-{i}"))
        db.commit()
    assert os.path.exists(db_path + "-wal")
    assert os.path.exists(db_path + "-shm")

    # Warm the pool, then hand one pre-incident connection back: it is the
    # connection that keeps the orphaned WAL open (the live "one winner").
    survivor = db._read_conn()
    db._return_read_conn(survivor, gen=db._pool_generation)

    # What the out-of-process client did: move the open -wal/-shm aside.
    os.rename(db_path + "-wal", db_path + "-wal.hidden")
    os.rename(db_path + "-shm", db_path + "-shm.hidden")

    # The writer keeps committing to the now-orphaned WAL, as the scheduler did.
    for i in range(3):
        db.insert_result(MODEL, _record(now + i, f"after-{i}"))
        db.commit()

    # Force new connections: the old pooled ones are idle and never checked
    # out again. On the pre-fix code the first read here raises disk I/O error.
    _empty_pool()

    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        rows = db.get_model_history(MODEL, 100)
    assert len(rows) == 6, "the checkpoint must recover rows written to the orphaned WAL"
    assert {r["request_id"] for r in rows} == {
        "before-0", "before-1", "before-2", "after-0", "after-1", "after-2",
    }
    recovery_logs = [
        record for record in caplog.records
        if "DB WAL/SHM files were replaced" in record.getMessage()
    ]
    assert len(recovery_logs) == 1, "the replacement must be reported once at ERROR"
    assert "reopened every connection" in recovery_logs[0].getMessage()

    # The same generation serves db_probe readers and further reads.
    assert db_probe.get_audit_history(MODEL, 10, None) == []
    assert len(db.get_model_history(MODEL, 100)) == 6
    _empty_pool()


def test_a_reader_at_the_end_of_the_wal_keeps_the_writer_open(
    fresh_db, tmp_path, caplog,
):
    """busy=1 with every frame copied is still an incomplete checkpoint.

    The partial-checkpoint test covers ``checkpointed < log``. A reader whose
    mark is already at the END lets the checkpoint copy every frame, but
    SQLite still cannot reset the WAL: the triple is ``busy=1, checkpointed ==
    log``. Only the busy arm defers here; closing on this triple discards the
    WAL view the reader is still using.
    """
    db_path = str(tmp_path / "test.db")
    now = time.time()
    db.insert_result(MODEL, _record(now, "end-of-wal"))
    db.commit()
    assert os.path.exists(db_path + "-wal")

    reader = sqlite3.connect(db_path, isolation_level=None)
    reader.execute("BEGIN")
    assert reader.execute("SELECT COUNT(*) FROM test_results").fetchone()[0] == 1
    identity, generation = fresh_db._wal_identity, fresh_db._pool_generation
    try:
        os.rename(db_path + "-wal", db_path + "-wal.hidden")
        os.rename(db_path + "-shm", db_path + "-shm.hidden")
        # The busy classification is the subject, not a 5 s lock wait.
        fresh_db._write_conn.execute("PRAGMA busy_timeout = 50")
        with caplog.at_level(logging.ERROR, logger="modelwatcher"):
            assert fresh_db._reopen_after_wal_replacement() is False
    finally:
        reader.execute("COMMIT")
        reader.close()
        if fresh_db._write_conn is not None:
            fresh_db._write_conn.execute("PRAGMA busy_timeout = 5000")

    lines = [
        record.getMessage() for record in caplog.records
        if "incomplete" in record.getMessage()
    ]
    assert len(lines) == 1, lines
    match = re.search(
        r"incomplete \(busy=1, log=(\d+), checkpointed=(\d+)\)", lines[0])
    assert match, lines[0]
    log_frames, checkpointed = (int(group) for group in match.groups())
    assert log_frames > 0, lines[0]
    assert checkpointed == log_frames, lines[0]
    assert fresh_db._wal_identity == identity, "the deferred identity must retry"
    assert fresh_db._pool_generation == generation, "the writer must stay open"


def test_read_conn_exit_recovers_after_a_disk_io_error(fresh_db, tmp_path):
    """A replacement between checkout and query heals on the failed read's exit.

    The checkout guard cannot see a rename that lands while the connection is
    already checked out. The query then reports ``disk I/O error``; the context
    exit triggers recovery so the next request is coherent instead of requiring
    a restart.
    """
    db_path = str(tmp_path / "test.db")
    now = time.time()
    db.insert_result(MODEL, _record(now, "survivor"))
    db.commit()
    assert os.path.exists(db_path + "-wal")

    generation = db._pool_generation
    with (
        pytest.raises(sqlite3.OperationalError, match="disk I/O error"),
        db._ReadConn(),
    ):
        os.rename(db_path + "-wal", db_path + "-wal.hidden")
        os.rename(db_path + "-shm", db_path + "-shm.hidden")
        raise sqlite3.OperationalError("disk I/O error")

    assert db._pool_generation == generation + 1, "the failed read did not recover"
    assert db._wal_identity is None, "the reopened generation must re-adopt its files"
    assert len(db.get_model_history(MODEL, 10)) == 1
    _empty_pool()


def test_a_checkout_cannot_slip_past_a_concurrent_drain(fresh_db, monkeypatch):
    """The drain must see a checkout before the connection leaves the pool.

    ``_read_conn`` used to return the connection first and ``_ReadConn``
    registered it afterwards under a second lock acquisition. A drain running
    in that window saw zero active readers, closed the pool, and reported a
    coherent generation while a connection was already checked out. The
    checkout now registers under the same pool lock that the drain holds.
    """
    real_read = db._read_conn
    paused = threading.Event()
    release = threading.Event()
    waited = threading.Event()
    results = []

    def gated(*args, **kwargs):
        # The production checkout (including its registration) has completed
        # when this returns; pausing here is the old post-checkout window.
        conn = real_read(*args, **kwargs)
        paused.set()
        assert release.wait(10), "test release timed out"
        return conn

    real_wait = db._read_idle.wait

    def recording_wait(timeout=None):
        waited.set()
        return real_wait(timeout)

    monkeypatch.setattr(db, "_read_conn", gated)
    monkeypatch.setattr(db._read_idle, "wait", recording_wait)

    def reader():
        with db._ReadConn() as conn:
            conn.execute("SELECT 1").fetchone()

    thread = threading.Thread(target=reader)
    thread.start()
    assert paused.wait(10), "the reader never checked out"
    drainer = threading.Thread(target=lambda: results.append(db._drain_readers()))
    drainer.start()
    drain_waited = waited.wait(5)
    release.set()
    thread.join(10)
    drainer.join(10)
    assert drain_waited, \
        "the drain returned while a connection was checked out but unregistered"
    assert results == [True]
    assert db._read_active == 0


def test_a_late_return_cannot_pool_a_replaced_generation(fresh_db, tmp_path, monkeypatch):
    """A return that lands after a completed recovery must close its connection.

    ``_ReadConn.__exit__`` used to compare the generation before
    ``_return_read_conn`` re-acquired the pool lock. A recovery completing in
    that window bumped ``_pool_generation`` after the comparison, so the stale
    connection was pooled with its old tag: the next checkout's ``SELECT 1``
    passed without touching the pager and the first real query raised
    ``disk I/O error``. The comparison now runs once, inside the pool lock.
    """
    db_path = str(tmp_path / "test.db")
    now = time.time()
    db.insert_result(MODEL, _record(now, "before"))
    db.commit()
    assert os.path.exists(db_path + "-wal")
    generation = db._pool_generation

    real_return = db._return_read_conn
    paused = threading.Event()
    release = threading.Event()
    errors = []

    def gated(conn, *, discard=False, gen):
        # The exit's bookkeeping (``_read_active`` decrement) is already done;
        # this is exactly the window where a recovery can complete before the
        # pool's generation check.
        paused.set()
        assert release.wait(10), "test release timed out"
        return real_return(conn, discard=discard, gen=gen)

    monkeypatch.setattr(db, "_return_read_conn", gated)

    def reader():
        try:
            with db._ReadConn() as conn:
                # A SELECT 1-only reader does not bind the pager and would not
                # expose the poisoned pool this test is about.
                count = conn.execute("SELECT COUNT(*) FROM test_results").fetchone()[0]
                assert count == 1
        except BaseException as exc:  # surfaced on the main thread below
            errors.append(exc)

    thread = threading.Thread(target=reader)
    thread.start()
    assert paused.wait(10), f"the reader never reached its return: {errors!r}"
    assert db._read_active == 0, \
        "the return window must be past the exit's active-reader accounting"

    os.rename(db_path + "-wal", db_path + "-wal.hidden")
    os.rename(db_path + "-shm", db_path + "-shm.hidden")
    assert db._recover_if_wal_replaced() is True
    assert db._pool_generation == generation + 1, "the recovery did not advance the generation"

    release.set()
    thread.join(10)
    assert not thread.is_alive(), "the reader did not finish"
    assert not errors, f"the paused reader failed: {errors!r}"

    with db._read_pool_lock:
        pooled = list(db._read_pool)
    assert pooled == [], \
        "a connection from the replaced generation must be closed, not pooled"

    db.insert_result(MODEL, _record(now + 1, "after"))
    db.commit()
    rows = db.get_model_history(MODEL, 10)
    assert {row["request_id"] for row in rows} == {"before", "after"}
    _empty_pool()
