"""The read bridge's one snapshot, the fold's per-group commit, and epoch 0.

``_cold_rows()`` used to select the overlapping chunks and then run the
caller's page query as two snapshots, committing the bridge's implicit
transaction in between. A fold that committed in that window deleted the raw
rows of a period whose new chunk was not in the selected list, so a history
page or chart could be short once; the next read was complete. These tests pin
the single-snapshot contract, the per-group transaction boundary that bounds a
writer's wait, and the timestamp fallback's epoch-0 spelling.
"""
import contextlib
import threading
import time

import _cold_helpers as h
import pytest

from backend import cold_db, db
from backend.config import reload_config

KEY = "Snapshot::model"


def _periods(period: float, days: float, count: int) -> list[float]:
    start = float(int((time.time() - days * h.DAY) // period) * period)
    return [start + index * period for index in range(count)]


def _count(conn, source) -> int:
    return conn.execute(
        f"SELECT COUNT(*) FROM {source} WHERE model_key = ?", (KEY,)
    ).fetchone()[0]


@pytest.fixture
def bridge_and_pending(fresh_db, monkeypatch):
    """One folded period plus one still-raw period the fold can commit."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY, period=86_400, batch=8)
    periods = _periods(86_400, 120, 2)
    first, pending = periods
    h.seed({KEY: [h.record(first + 60), h.record(first + 120)]})
    db.reconcile_model_state(full=True)
    assert h.fold()["chunks"] == 1
    h.seed({KEY: [h.record(pending + 60), h.record(pending + 120)]})
    return {"first": first, "pending": pending, "total": 4}


def test_a_fold_committing_mid_read_cannot_shorten_the_page(
        bridge_and_pending, monkeypatch):
    """A deterministic gate between the chunk lookup and the page query.

    The reader blocks after the bridge has chosen its chunks (inside the
    context manager, before its own query). The fold then commits the pending
    period. With one snapshot the page must still see that period's raw rows;
    with two snapshots the rows are gone and its chunk is not in the list.
    """
    reader_entered = threading.Event()
    release_reader = threading.Event()
    seen = {}
    errors = []

    def reader():
        try:
            with db._ReadConn() as conn, cold_db._cold_rows(
                    conn, model_key=KEY) as source:
                reader_entered.set()
                assert release_reader.wait(timeout=20)
                seen["count"] = _count(conn, source)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        assert reader_entered.wait(timeout=20)
        assert h.fold()["chunks"] == 1
    finally:
        release_reader.set()
        thread.join(timeout=20)
    assert not thread.is_alive()
    assert not errors, errors
    assert seen["count"] == bridge_and_pending["total"]


def test_a_concurrent_fold_never_serves_a_short_union(
        fresh_db, monkeypatch):
    """The natural two-thread trial: a reader loop against one commit per group.

    The pre-folded chunks make every bridge decode thousands of rows, so the
    window between the chunk lookup and the page query is wide while the folder
    commits twenty small groups. Every read must see the exact union; a short
    read is the transient defect.
    """
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY, period=86_400, batch=8)
    periods = _periods(86_400, 120, 23)
    folded, pending = periods[:3], periods[3:]
    h.seed({KEY: [h.record(start + 60 * (i + 1), tps=40.0 + i)
                   for start in folded for i in range(1200)]})
    db.reconcile_model_state(full=True)
    assert h.fold()["chunks"] == len(folded)
    h.seed({KEY: [h.record(start + 60 * (i + 1), tps=41.0 + i)
                   for start in pending for i in range(50)]})
    total = 3 * 1200 + len(pending) * 50
    monkeypatch.setattr(h.c, "cold_fold_batch_chunks", 1)

    counts = []
    errors = []
    stop = threading.Event()

    def reader():
        try:
            while not stop.is_set():
                with db._ReadConn() as conn, cold_db._cold_rows(
                        conn, model_key=KEY) as source:
                    counts.append(_count(conn, source))
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        # One commit per group, so the folder keeps landing in the reader's
        # bridge window until every raw period is folded.
        for _ in pending:
            assert h.fold()["chunks"] == 1
    finally:
        stop.set()
        thread.join(timeout=30)
    assert not thread.is_alive()
    assert not errors, errors
    assert counts, "the reader never completed a page"
    assert set(counts) == {total}, sorted(set(counts))


def test_one_transaction_per_folded_group(fresh_db, monkeypatch):
    """The fold's transaction boundary is one group, not the whole batch.

    A writer waiting on ``_write_lock`` can only be released between groups if
    each group commits on its own; counting entries into the transaction owner
    asserts that boundary without a wall-clock race.
    """
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY, period=86_400, batch=8)
    periods = _periods(86_400, 120, 3)
    h.seed({KEY: [h.record(start + 60) for start in periods]})
    boundaries = []
    original = db._write_transaction

    @contextlib.contextmanager
    def counting_transaction():
        with original() as conn:
            yield conn
        boundaries.append(1)

    monkeypatch.setattr(db, "_write_transaction", counting_transaction)
    result = db.fold_cold_once()
    assert result["chunks"] == 3
    assert len(boundaries) == 3


def test_a_failing_group_cannot_roll_back_an_earlier_committed_group(
        fresh_db, monkeypatch):
    """A poisoned second group leaves the first group durable and committed.

    The first group must have left its own transaction before the second one
    starts: its chunk is visible to a separate connection and the transaction
    owner was entered once for group one, then again for the failing group.
    A whole-batch transaction leaves neither trace.
    """
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY, period=86_400, batch=8)
    first, second = _periods(86_400, 120, 2)
    h.seed({KEY: [h.record(first + 60), h.record(second + 60)]})
    original_group = cold_db._fold_group
    original_transaction = db._write_transaction
    calls = {"count": 0}
    boundaries = []

    def poisoned(conn, group, period, codec, level, project):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("poisoned group")
        return original_group(conn, group, period, codec, level, project)

    @contextlib.contextmanager
    def counting_transaction():
        with original_transaction() as conn:
            yield conn
        boundaries.append(1)

    monkeypatch.setattr(cold_db, "_fold_group", poisoned)
    monkeypatch.setattr(db, "_write_transaction", counting_transaction)
    with pytest.raises(RuntimeError):
        db.fold_cold_once()

    assert boundaries == [1], "the first group did not commit on its own"
    with db._ReadConn() as conn:
        starts = [row[0] for row in conn.execute(
            "SELECT period_start FROM cold_chunks WHERE model_key = ?", (KEY,))]
        raw = [row[0] for row in conn.execute(
            "SELECT ts_epoch FROM test_results WHERE model_key = ?", (KEY,))]
    assert starts == [first]
    assert raw == [second + 60]


def test_extract_ts_keeps_epoch_zero(fresh_db):
    """Epoch 0 is a real timestamp, not "missing"."""
    assert db._extract_ts({"_ts_epoch": 0, "ts_epoch": 123}) == 0.0
    assert db._extract_ts({"ts_epoch": 0}) == 0.0
    db.insert_result(KEY, h.record(0))
    db.commit()
    with db._ReadConn() as conn:
        stored = conn.execute(
            "SELECT ts_epoch FROM test_results WHERE model_key = ?", (KEY,)
        ).fetchone()[0]
    assert stored == 0.0


def test_bridge_indexes_serve_the_budget_count_and_the_page_order(
        fresh_db, monkeypatch):
    """The temp indexes exist before the rows, in the shape the queries use.

    The in-loop page-budget count runs with the reader's ``model_key`` and a
    ``ts_epoch`` bound, so it needs ``idx_cold_model_ts`` while the rows are
    still arriving; and the ``ORDER BY ts_epoch, id`` page must be satisfied by
    an index, not a ``TEMP B-TREE`` sort of the union.
    """
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY, period=86_400, batch=8)
    period = _periods(86_400, 120, 1)[0]
    h.seed({KEY: [h.record(period + 60 * index) for index in range(5)]})
    db.reconcile_model_state(full=True)
    assert h.fold()["chunks"] == 1
    with db._ReadConn() as conn, cold_db._cold_rows(
            conn, model_key=KEY) as source:
        count_plan = [row["detail"] for row in conn.execute(
            f"EXPLAIN QUERY PLAN SELECT COUNT(*) FROM {source} "
            "WHERE model_key = ? AND ts_epoch < ?", (KEY, time.time()))]
        page_plan = [row["detail"] for row in conn.execute(
            f"EXPLAIN QUERY PLAN SELECT * FROM {source} "
            "WHERE model_key = ? ORDER BY ts_epoch, id", (KEY,))]
    assert any("idx_cold_model_ts" in detail for detail in count_plan), count_plan
    assert not any("TEMP B-TREE" in detail.upper() for detail in page_plan), page_plan
