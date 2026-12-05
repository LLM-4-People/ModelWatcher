"""Fold mechanics: bounded, idempotent, resumable, one transaction per pass.

The fold is the only writer that deletes raw history, so its contract is
narrow: a pass takes the oldest complete periods up to the configured batch,
moves them inside one transaction that includes the verified chunk write, and
leaves everything untouched if anything goes wrong. A re-run must be a no-op.
"""
import asyncio
import logging
import time

import _cold_helpers as h
import pytest
from _registry_fixtures import register_models

from backend import cold_db, coldstore, db
from backend import state as st
from backend.config import reload_config

KEY = "Fold::model"


def _period(now: float, days_ago: float, period: int = 86_400) -> float:
    return float(int((now - days_ago * h.DAY) // period) * period)


@pytest.fixture
def foldable(fresh_db, monkeypatch):
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY, batch=8)
    now = time.time()
    return {"now": now, "p1": _period(now, 41), "p2": _period(now, 40),
            "p3": _period(now, 39), "p4": _period(now, 38)}


def test_fold_is_idempotent(foldable):
    start = foldable["p1"]
    h.seed({KEY: [h.record(start + 60 * i, tps=20.0 + i) for i in range(5)]})
    first = h.fold()
    assert first == {"enabled": True, "chunks": 1, "rows": 5, "merged": 0}
    with db._ReadConn() as conn:
        before = conn.execute(
            "SELECT payload_sha256, row_count FROM cold_chunks").fetchall()
    second = h.fold()
    assert second == {"enabled": True, "chunks": 0, "rows": 0, "merged": 0}
    with db._ReadConn() as conn:
        after = conn.execute(
            "SELECT payload_sha256, row_count FROM cold_chunks").fetchall()
    assert [tuple(row) for row in after] == [tuple(row) for row in before]
    assert h.raw_count(KEY) == 0


def test_batch_bound_is_respected(foldable, monkeypatch):
    monkeypatch.setattr(h.c, "cold_fold_batch_chunks", 2)
    rows = []
    for start in (foldable["p1"], foldable["p2"], foldable["p3"]):
        rows.extend(h.record(start + 60 * i) for i in range(3))
    h.seed({KEY: rows})
    assert h.fold()["chunks"] == 2
    assert h.chunk_count() == 2
    assert h.raw_count(KEY) == 3
    assert h.fold()["chunks"] == 1
    assert h.raw_count(KEY) == 0


def test_disabled_window_folds_nothing(foldable, monkeypatch):
    start = foldable["p1"]
    h.seed({KEY: [h.record(start + 60 * i) for i in range(3)]})
    monkeypatch.setattr(h.c, "raw_detail_window_seconds", None)
    result = h.fold()
    assert result == {"enabled": False, "chunks": 0, "rows": 0, "merged": 0}
    assert h.chunk_count() == 0
    assert h.raw_count(KEY) == 3


def test_only_complete_periods_are_folded(fresh_db, monkeypatch):
    reload_config()
    period = 3_600
    boundary = coldstore.period_start(time.time(), period)
    now = boundary + 1_800  # mid-period, so "now" is not itself a boundary
    # 9000 s window from mid-period: the period that ended 7200 s back is
    # complete; the newer ones (and the current one) are not.
    h.configure(monkeypatch, window=9_000, period=period)
    h.seed({KEY: [
        h.record(boundary - 3 * period + 60),   # complete: folds
        h.record(boundary - 2 * period + 60),   # newer: stays raw
        h.record(boundary + 60),                # current: stays raw
    ]})
    result = h.fold(now=now)
    assert result["chunks"] == 1
    assert h.raw_count(KEY) == 2
    with db._ReadConn() as conn:
        start = conn.execute("SELECT period_start FROM cold_chunks").fetchone()[0]
    assert start == boundary - 3 * period


def test_stray_rows_merge_into_an_existing_chunk(foldable, caplog):
    start = foldable["p1"]
    h.seed({KEY: [h.record(start + 60 * i) for i in range(4)]})
    assert h.fold()["chunks"] == 1
    # Rows for the same period arrive after it was folded (an interrupted older
    # pass, or a manual import): the next pass must merge, not duplicate.
    h.seed({KEY: [h.record(start + 600 + 60 * i) for i in range(2)]})
    with caplog.at_level("WARNING", logger="modelwatcher"):
        result = h.fold()
    assert result["merged"] == 1
    assert "already held rows" in caplog.text
    with db._ReadConn() as conn:
        count, distinct = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT model_key) FROM cold_chunks"
        ).fetchone()
        rows = conn.execute(
            "SELECT row_count FROM cold_chunks WHERE model_key = ?", (KEY,)
        ).fetchone()[0]
    assert (count, distinct) == (1, 1)
    assert rows == 6


def test_merge_is_verified_too(foldable, monkeypatch):
    start = foldable["p1"]
    h.seed({KEY: [h.record(start + 60 * i) for i in range(3)]})
    h.fold()
    h.seed({KEY: [h.record(start + 600)]})
    calls = []
    original = coldstore.encode_verified

    def checked(rows, model_key, test_type, **kwargs):
        calls.append((len(rows), type(rows)))
        return original(rows, model_key, test_type, **kwargs)

    monkeypatch.setattr(coldstore, "encode_verified", checked)
    h.fold()
    # The stray batch is verified (1 row) and the merged chunk is re-encoded
    # and re-verified (4 rows): the verification wraps the merge, not just the
    # first insert. Both are re-openable sources: the merge stages its rows in
    # a temp table instead of passing a Python list beside the parse.
    assert [count for count, _kind in calls] == [1, 4]
    assert all(kind is coldstore.ChunkRowSource for _count, kind in calls)
    assert h.raw_count(KEY) == 0
    with db._ReadConn() as conn:
        assert conn.execute("SELECT row_count FROM cold_chunks").fetchone()[0] == 4


def test_a_stray_row_with_an_older_stamp_merges_in_ts_id_order(foldable):
    """A raw row can arrive with a newer id but an older timestamp.

    ``encode_verified`` requires nondecreasing ``(ts_epoch, id)``; sorting the
    merge by id alone put that row last, so every merge of it raised
    ``ColdVerifyError`` and the group backed off forever while the raw row
    stayed beside its chunk.
    """
    start = foldable["p1"]
    h.seed({KEY: [h.record(start + 100), h.record(start + 200)]})
    assert h.fold()["chunks"] == 1
    h.seed({KEY: [h.record(start + 50)]})  # newer id, older ts_epoch

    result = h.fold()

    assert result["merged"] == 1
    assert h.raw_count(KEY) == 0
    codec, level = cold_db.cold_codec()
    with db._ReadConn() as conn:
        columns = cold_db.cold_columns(conn)
        chunk = coldstore.get_chunk(
            conn, coldstore.KIND_TEST_RESULT, KEY, "benchmark", start)
        assert chunk is not None
        decoded = coldstore.decode_chunk(chunk, columns)
        assert [row["ts_epoch"] for row in decoded] == [
            start + 50, start + 100, start + 200,
        ]
        # The same rule the merge writer must satisfy, checked on the decoded
        # rows so an id-only sort cannot hide behind a timestamp-only check.
        coldstore.encode_verified(
            decoded, KEY, "benchmark", columns=columns, codec=codec, level=level,
        )


def test_a_period_change_that_shares_a_start_is_refused_not_mixed(
    foldable, monkeypatch,
):
    """A shorter period can land on an old chunk's start; never rewrite it.

    Mixing the rows would store a chunk whose ``max_ts`` lies outside its
    declared ``period_seconds``, so every reader quarantines it. The refusal
    keeps the raw rows and the old chunk intact.
    """
    start = foldable["p1"]
    # The day chunk already holds a row far past the first hour, so a merge
    # under a 1-hour period would write a chunk whose max_ts is outside it.
    h.seed({KEY: [h.record(start + 60), h.record(start + 70_000)]})
    assert h.fold()["chunks"] == 1

    h.configure(monkeypatch, window=30 * h.DAY, period=3_600)
    h.seed({KEY: [h.record(start + 120)]})  # same period_start, 1-hour period
    result = h.fold()

    assert result["chunks"] == 0
    assert result["merged"] == 0
    assert h.raw_count(KEY) == 1, "the refused stray row must stay raw"
    refusals = cold_db.cold_fold_refusals()
    assert len(refusals) == 1
    assert "86400s chunk" in refusals[0]["last_error"]
    assert "new period is 3600s" in refusals[0]["last_error"]
    assert "rebuilt cold tier" in refusals[0]["last_error"]
    with db._ReadConn() as conn:
        chunk = coldstore.get_chunk(
            conn, coldstore.KIND_TEST_RESULT, KEY, "benchmark", start)
        assert chunk["period_seconds"] == 86_400
        assert chunk["row_count"] == 2
        assert len(coldstore.decode_chunk(chunk, cold_db.cold_columns(conn))) == 2


def test_a_failure_in_a_later_group_does_not_roll_back_the_first(foldable, monkeypatch):
    """One poison period is isolated: the others fold, it stays raw and backs off."""
    rows = []
    for start in (foldable["p1"], foldable["p2"]):
        rows.extend(h.record(start + 60 * i) for i in range(2))
    h.seed({KEY: rows})
    original = coldstore.encode_verified
    seen = {"n": 0}

    def flaky(rows, model_key, test_type, **kwargs):
        seen["n"] += 1
        if seen["n"] == 2:
            raise coldstore.ColdVerifyError("second group fails")
        return original(rows, model_key, test_type, **kwargs)

    monkeypatch.setattr(coldstore, "encode_verified", flaky)
    assert h.fold()["chunks"] == 1
    assert h.chunk_count() == 1
    assert h.raw_count(KEY) == 2, "the refused group keeps every raw row"
    refusals = cold_db.cold_fold_refusals()
    assert [(r["test_type"], r["attempts"]) for r in refusals] == [("benchmark", 1)]
    assert "second group fails" in refusals[0]["last_error"]


def test_a_post_write_refusal_removes_the_chunk(foldable, monkeypatch):
    """The per-group SAVEPOINT must undo a write that already happened.

    Every other refusal test raises before ``insert_or_merge_chunk`` writes
    (``encode_verified`` decodes and re-encodes first), so deleting the
    SAVEPOINT/ROLLBACK pair left the whole cold-tier suite green although the
    docs promise "that group only" rolls back. This control refuses *after* the
    earlier period has committed its chunk and the refused period's chunk row
    exists: the committed group must survive and the refused one must return to
    raw only. A chunk left beside its raw rows would make every union reader
    count the period twice.
    """
    p1, p2 = foldable["p1"], foldable["p2"]
    h.seed({KEY: [h.record(p1 + 60 * i) for i in range(2)]
                 + [h.record(p2 + 60 * i) for i in range(3)]})
    real = coldstore.insert_or_merge_chunk

    def write_then_fail(conn, chunk, rows, **kwargs):
        action = real(conn, chunk, rows, **kwargs)
        if float(chunk["period_start"]) == p2:
            raise coldstore.ColdVerifyError("refused after the write")
        return action

    monkeypatch.setattr(coldstore, "insert_or_merge_chunk", write_then_fail)
    assert h.fold()["chunks"] == 1
    assert h.chunk_count() == 1, "the refused group's chunk survived the refusal"
    with db._ReadConn() as conn:
        surviving = conn.execute("SELECT period_start FROM cold_chunks").fetchone()[0]
    assert float(surviving) == p1, "the earlier group's committed chunk was lost"
    assert h.raw_count(KEY) == 3, "the refused group's raw rows must stay and only those"
    refusals = cold_db.cold_fold_refusals()
    assert [(r["test_type"], r["attempts"]) for r in refusals] == [("benchmark", 1)]
    assert "refused after the write" in refusals[0]["last_error"]


def test_a_data_shaped_encode_failure_is_one_group_refusal(foldable):
    """A BLOB in a folded column refuses only its period, not the whole pass.

    ``orjson`` raises ``TypeError`` for bytes, and the fold used to catch only
    ``ColdStoreError``, so one imported/restored poison row aborted the pass
    before every later healthy group. The encode contract now converts that
    data-shaped failure to ``ColdEncodingError``.
    """
    p1, p2 = foldable["p1"], foldable["p2"]
    h.seed({KEY: [h.record(p1 + 60), h.record(p1 + 120)]})
    h.seed({KEY: [h.record(p2 + 60, tps=43.0), h.record(p2 + 120, tps=44.0)]})
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE test_results SET ttft_ms = X'00' "
            "WHERE model_key = ? AND ts_epoch < ?", (KEY, p1 + 86_400))
        db._write_conn.commit()

    result = h.fold()

    assert result == {"enabled": True, "chunks": 1, "rows": 2, "merged": 0}
    assert h.chunk_count() == 1, "the healthy later period did not fold"
    assert h.raw_count(KEY) == 2, "the poison period must keep every raw row"
    refusals = cold_db.cold_fold_refusals()
    assert len(refusals) == 1
    assert refusals[0]["period_start"] == p1
    assert refusals[0]["attempts"] == 1
    assert "cannot be encoded" in refusals[0]["last_error"]
    delay = refusals[0]["next_retry_epoch"] - time.time()
    assert 0 < delay <= cold_db._REFUSAL_BASE_DELAY + 1

    # Removing the poison lets the retry (past its backoff) fold the period.
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE test_results SET ttft_ms = 100.0 "
            "WHERE model_key = ? AND ts_epoch < ?", (KEY, p1 + 86_400))
        db._write_conn.commit()
    retry_at = refusals[0]["next_retry_epoch"] + 1
    assert h.fold(now=retry_at)["chunks"] == 1
    assert h.raw_count(KEY) == 0
    assert cold_db.cold_fold_refusals() == []


def test_maintenance_runs_once_per_pass_with_counts(foldable, monkeypatch):
    start = foldable["p1"]
    h.seed({KEY: [h.record(start + 60 * i) for i in range(3)]})
    calls = []
    monkeypatch.setattr(db, "maintain_storage", lambda deleted=None: calls.append(deleted))
    h.fold()
    assert calls == [{"test_results": 3, "cold_chunks": 1}]


def test_boundary_rows_land_in_their_own_periods(foldable):
    p1, p2 = foldable["p1"], foldable["p2"]
    h.seed({KEY: [
        h.record(p1),
        h.record(p1 + 86_400 - 0.001),
        h.record(p2),
        h.record(p2 + 120),
    ]})
    assert h.fold()["chunks"] == 2
    with db._ReadConn() as conn:
        counts = dict(conn.execute(
            "SELECT period_start, row_count FROM cold_chunks").fetchall())
    assert counts[p1] == 2
    assert counts[p2] == 2


def test_retry_only_period_advertises_no_final_bounds(fresh_db, monkeypatch):
    reload_config()
    start = _period(time.time(), 40)
    h.configure(monkeypatch, window=30 * h.DAY)
    h.seed({KEY: [h.record(start + 60 * i, retry_attempt=1, retry_total=3,
                           available=True, success=True) for i in range(3)]})
    h.fold()
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT row_count, min_ts, max_ts, max_success_ts FROM cold_chunks"
        ).fetchone()
    assert row["row_count"] == 3
    assert row["min_ts"] is None and row["max_ts"] is None
    assert row["max_success_ts"] is not None


def test_cache_is_invalidated_by_a_rewrite(foldable):
    start = foldable["p1"]
    h.seed({KEY: [h.record(start + 60 * i) for i in range(3)]})
    h.fold()
    coldstore.cache().clear()
    with db._ReadConn() as conn:
        chunk = conn.execute("SELECT * FROM cold_chunks").fetchone()
        first = coldstore.decode_cached(chunk, cold_db.cold_columns())
    assert first is not None
    assert coldstore.cache().usage()[0] == 1
    with db._write_lock:
        coldstore.replace_chunk_rows(
            db._write_conn, chunk, first[:1], columns=cold_db.cold_columns(),
            codec="zlib", level=9, project=db._row_to_dict,
        )
        db._write_conn.commit()
    # The digest makes the old entry unreachable, but only invalidation frees
    # its bytes: a stale decode otherwise sits in the bounded cache until LRU.
    assert coldstore.cache().usage() == (0, 0)
    with db._ReadConn() as conn:
        updated = conn.execute("SELECT * FROM cold_chunks").fetchone()
        assert updated["row_count"] == 1
        assert coldstore.decode_cached(updated, cold_db.cold_columns()) != first


def test_the_decoded_cache_key_includes_the_payload_digest(foldable):
    """Same period and same metadata, different rows: the digest separates them.

    A key without the digest would serve the first decode for the second
    chunk, which is how a payload rewrite with unchanged bounds (same count,
    timestamps, and ids) silently returns stale measurements.
    """
    columns = cold_db.cold_columns(db._write_conn)
    stamps = [foldable["p1"] + 60, foldable["p1"] + 120]
    rows_a = [dict(h.record(stamps[0]), id=1, tps=10.0),
              dict(h.record(stamps[1]), id=2, tps=11.0)]
    rows_b = [dict(h.record(stamps[0]), id=1, tps=20.0),
              dict(h.record(stamps[1]), id=2, tps=21.0)]
    chunk_a = coldstore.encode_rows(
        rows_a, KEY, "benchmark", columns=columns, codec="zlib", level=9,
    )
    chunk_b = coldstore.encode_rows(
        rows_b, KEY, "benchmark", columns=columns, codec="zlib", level=9,
    )
    for field in ("row_count", "min_ts", "max_ts", "min_id", "max_id",
                  "max_success_ts"):
        assert chunk_a[field] == chunk_b[field], field
    assert chunk_a["payload_sha256"] != chunk_b["payload_sha256"]

    coldstore.cache().clear()
    first = coldstore.decode_cached(chunk_a, columns)
    second = coldstore.decode_cached(chunk_b, columns)
    assert [row["tps"] for row in first] == [10.0, 11.0]
    assert [row["tps"] for row in second] == [20.0, 21.0]


def test_a_poison_group_does_not_block_the_rest_and_recovers(fresh_db, monkeypatch):
    """One unencodable period is refused alone, backed off, and retried later."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY, batch=1)
    good, bad = "Fold::good", "Fold::bad"
    p1, p2 = float(int((time.time() - 120 * h.DAY) // 86_400) * 86_400), \
        float(int((time.time() - 119 * h.DAY) // 86_400) * 86_400)
    h.seed({bad: [h.record(p1 + 60, tps=float("inf"))],
            good: [h.record(p2 + 60)]})

    def census():
        with db._ReadConn() as conn:
            return (conn.execute("SELECT COUNT(*) FROM cold_chunks").fetchone()[0],
                    h.raw_count(good), h.raw_count(bad))

    assert h.fold() == {"enabled": True, "chunks": 0, "rows": 0, "merged": 0}
    assert census() == (0, 1, 1), "the healthy group is a later period"
    refusals = cold_db.cold_fold_refusals()
    assert [(r["model_key"], r["attempts"]) for r in refusals] == [(bad, 1)]
    assert "non-finite" in refusals[0]["last_error"]

    # Over-selection: the backed-off group must not occupy the only batch slot.
    assert h.fold()["chunks"] == 1
    assert census() == (1, 0, 1)
    assert [r["attempts"] for r in cold_db.cold_fold_refusals()] == [1], "no retry yet"

    # After the backoff expires it is retried, and the fixed row folds.
    later = time.time() + 2 * 3600
    assert db.fold_cold_once(now=later)["chunks"] == 0
    assert [r["attempts"] for r in cold_db.cold_fold_refusals()] == [2]
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE test_results SET tps = 42.0 WHERE model_key = ?", (bad,))
        db._write_conn.commit()
    assert db.fold_cold_once(now=later + 8 * 3600)["chunks"] == 1
    assert census() == (2, 0, 0)
    assert cold_db.cold_fold_refusals() == []

# ── Corrupt chunks are quarantined, not fatal (round 12) ──────────────────
#
# The policy is per-path: exactness reads (a history page, a chart range) keep
# raising, while aggregate/startup/retention paths skip the damaged chunk, keep
# the persisted start, and report it through ``cold_db.cold_corrupt_chunks()``.

DAY = 86_400.0
QKEY = "Quarantine::oldest"


@pytest.fixture
def quarantine(fresh_db, monkeypatch):
    reload_config()
    h.configure(monkeypatch, window=30 * DAY, batch=8)
    return time.time()


def _corrupt(period_start: float, key: str) -> None:
    """Damage one stored payload the way bit rot would, then drop its decode."""
    with db._write_lock, db._write_transaction():
        changed = db._write_conn.execute(
            "UPDATE cold_chunks SET payload = X'00' "
            "WHERE model_key = ? AND period_start = ?",
            (key, period_start),
        ).rowcount
    assert changed == 1
    coldstore.clear_cache()


def _fold_two_periods(now: float, key: str, rows_old, rows_new):
    p1, p2 = _period(now, 41), _period(now, 40)
    h.seed({key: rows_old(p1) + rows_new(p2)})
    assert h.fold()["chunks"] == 2
    return p1, p2


def test_a_corrupt_oldest_chunk_keeps_the_stored_start_and_reconciles(quarantine, caplog):
    p1, _p2 = _fold_two_periods(
        quarantine, QKEY,
        lambda p: [h.record(p + 60 * i) for i in range(2)],
        lambda p: [h.record(p + 60 * i) for i in range(3)],
    )
    register_models(QKEY)
    db.reconcile_model_state()
    stored = db.get_all_model_states()[QKEY]
    assert stored["first_ts_epoch"] == p1
    _corrupt(p1, QKEY)

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        first, cancelled = asyncio.run(db.run_write(db.reconcile_model_state))
        second, again = asyncio.run(db.run_write(db.reconcile_model_state))

    assert (first, cancelled, second, again) == (None, False, None, False), (
        "a corrupt oldest chunk must not refuse startup reconciliation"
    )
    state = db.get_all_model_states()[QKEY]
    assert state["first_ts_epoch"] == p1, "the exact stored start must survive"
    assert state["status"] == stored["status"]
    quarantined = cold_db.cold_corrupt_chunks()
    assert [
        (entry["model_key"], entry["test_type"], entry["period_start"])
        for entry in quarantined
    ] == [(QKEY, "benchmark", p1)]
    assert quarantined[0]["skipped"] == 2, "the view counts tolerant passes"
    errors = [
        record.getMessage() for record in caplog.records
        if record.levelno == logging.ERROR and "quarantined" in record.getMessage()
    ]
    assert len(errors) == 1, "one ERROR per damaged chunk per generation"
    assert QKEY in errors[0]
    assert "benchmark" in errors[0]
    assert "payload" in errors[0], "the cause must name the damaged payload"


def test_a_corrupt_retry_only_newest_chunk_is_trusted_not_fatal(quarantine):
    """The newest chunk can hold only retries, so metadata cannot bound it.

    ``max_ts`` is NULL for such a chunk and ``_cold_last_row`` decodes the
    period. A damaged payload there used to abort the boot as well.
    """
    key = "Quarantine::retry"
    p1, p2 = _fold_two_periods(
        quarantine, key,
        lambda p: [h.record(p + 60 * i) for i in range(2)],
        lambda p: [h.record(p + 60 * i, retry_attempt=0, retry_total=1)
                   for i in range(2)],
    )
    register_models(key)
    db.reconcile_model_state()
    stored = db.get_all_model_states()[key]
    _corrupt(p2, key)

    result, cancelled = asyncio.run(db.run_write(db.reconcile_model_state))

    assert (result, cancelled) == (None, False)
    state = db.get_all_model_states()[key]
    assert state["first_ts_epoch"] == p1 == stored["first_ts_epoch"]
    assert state["status"] == stored["status"], "the persisted status is trusted"
    assert [entry["period_start"] for entry in cold_db.cold_corrupt_chunks()] == [p2]


def test_startup_reaches_ready_with_a_corrupt_chunk(monkeypatch):
    """The exact startup call that used to raise ``FATAL`` on every restart."""
    import backend.main as main

    db.close()
    db.init()
    try:
        reload_config()
        h.configure(monkeypatch, window=30 * DAY, batch=8)
        p1, _p2 = _fold_two_periods(
            time.time(), QKEY,
            lambda p: [h.record(p + 60 * i) for i in range(2)],
            lambda p: [h.record(p + 60 * i) for i in range(3)],
        )
        # Full discovery: the configured test database is shared with the
        # other startup tests, so a foreign watermark must not hide this key.
        db.reconcile_model_state(full=True)
        stored = db.get_all_model_states()[QKEY]
        _corrupt(p1, QKEY)

        async def keep_registry(result):
            # The seeded model is not in the tracked test config; register it
            # after the reload so startup's scoped reconcile treats it as served
            # (a removed model's corrupt chunk is intentionally not probed).
            register_models(QKEY)
            return True

        monkeypatch.setattr(main, "apply_db_changes", keep_registry)
        monkeypatch.setattr(st, "_shutting_down", False)

        asyncio.run(main._startup())

        assert db._write_conn is not None and db._closed is False
        state = db.get_all_model_states()[QKEY]
        assert state["first_ts_epoch"] == stored["first_ts_epoch"] == p1
        assert cold_db.cold_corrupt_chunks()
    finally:
        asyncio.run(main._shutdown())
        db.close()


# A model whose ``model_state`` row is gone is the documented "results but no
# state row" repair case. Once the newest row can only live in a quarantined
# chunk, the tolerant read must still produce a shape the created-row branch can
# consume: a state-less model with no readable row is skipped, and one with
# readable rows is repaired from those rows instead of refusing the boot.

SLKEY = "Quarantine::state-less"


def _drop_state(key: str) -> None:
    with db._write_lock, db._write_transaction():
        db._write_conn.execute("DELETE FROM model_state WHERE model_key = ?", (key,))


def test_a_state_less_model_without_readable_rows_is_skipped(quarantine):
    """No state row, no raw row, one damaged period: nothing to create."""
    key = f"{SLKEY}::empty"
    p1 = _period(quarantine, 41)
    h.seed({key: [h.record(p1 + 60 * i) for i in range(2)]})
    assert h.fold()["chunks"] == 1
    _drop_state(key)
    _corrupt(p1, key)
    register_models(key)

    result, cancelled = asyncio.run(db.run_write(db.reconcile_model_state))
    second, again = asyncio.run(db.run_write(db.reconcile_model_state))

    assert (result, cancelled, second, again) == (None, False, None, False), (
        "a state-less model whose every row is quarantined must not refuse boot"
    )
    assert db.get_all_model_states().get(key) is None, "there is nothing to create"
    assert [entry["period_start"] for entry in cold_db.cold_corrupt_chunks()] == [p1]


def test_a_state_less_model_with_readable_rows_is_repaired(quarantine):
    """The folded period is unreadable; the surviving raw row is the truth."""
    key = f"{SLKEY}::raw"
    p1 = _period(quarantine, 41)
    raw_ts = quarantine - 120
    h.seed({key: [h.record(p1 + 60 * i) for i in range(2)]})
    assert h.fold()["chunks"] == 1
    h.seed({key: [h.record(raw_ts)]})
    _drop_state(key)
    _corrupt(p1, key)
    register_models(key)

    result, cancelled = asyncio.run(db.run_write(db.reconcile_model_state))

    assert (result, cancelled) == (None, False)
    state = db.get_all_model_states()[key]
    assert state is not None, "the readable raw row must still get a state row"
    assert state["status"] == "online"
    assert state["total_tests"] == 1, "counters count the rows that are readable"
    assert state["total_success"] == 1
    assert state["first_ts_epoch"] == raw_ts
    assert state["degraded_since"] is None


def test_a_healthy_state_less_model_still_creates_its_row(quarantine):
    """The tolerant path must not change the ordinary repair case."""
    key = f"{SLKEY}::healthy"
    p1 = _period(quarantine, 41)
    stamps = [p1 + 60 * i for i in range(3)]
    h.seed({key: [h.record(ts) for ts in stamps]})
    assert h.fold()["chunks"] == 1
    _drop_state(key)
    register_models(key)

    result, cancelled = asyncio.run(db.run_write(db.reconcile_model_state))

    assert (result, cancelled) == (None, False)
    state = db.get_all_model_states()[key]
    assert state["status"] == "online"
    assert state["total_tests"] == 3
    assert state["total_success"] == 3
    assert state["first_ts_epoch"] == stamps[0]
    assert cold_db.cold_corrupt_chunks() == [], "a healthy chunk is never quarantined"


def test_a_quarantined_chunk_still_refuses_an_exact_history_page(quarantine):
    """The tolerance is per-path: a served page may not silently lose rows."""
    key = f"{SLKEY}::exact"
    p1 = _period(quarantine, 41)
    h.seed({key: [h.record(p1 + 60 * i) for i in range(2)]})
    assert h.fold()["chunks"] == 1
    _corrupt(p1, key)

    with pytest.raises(coldstore.ColdStoreError):
        db.get_model_history(key, 10)


def test_startup_reaches_ready_for_a_state_less_corrupt_model(monkeypatch):
    """The exact startup call: no state row, one damaged period, no raw rows."""
    import backend.main as main

    key = f"{SLKEY}::startup"
    db.close()
    db.init()
    try:
        reload_config()
        h.configure(monkeypatch, window=30 * DAY, batch=8)
        p1 = _period(time.time(), 41)
        h.seed({key: [h.record(p1 + 60 * i) for i in range(2)]})
        assert h.fold()["chunks"] == 1
        _drop_state(key)
        _corrupt(p1, key)

        async def keep_registry(result):
            register_models(key)
            return True

        monkeypatch.setattr(main, "apply_db_changes", keep_registry)
        monkeypatch.setattr(st, "_shutting_down", False)

        asyncio.run(main._startup())

        assert db._write_conn is not None and db._closed is False
        assert db.get_all_model_states().get(key) is None
        assert cold_db.cold_corrupt_chunks()
    finally:
        asyncio.run(main._shutdown())
        db.close()


# ── Retention and the archive batch ───────────────────────────────────────


def _fold_chunk_with_straddling_cutoff(key: str, cutoff: float, period: float):
    """One folded period with a row either side of ``cutoff`` (same period)."""
    h.seed({key: [h.record(period + 600),
                  h.record(cutoff + 600)]})
    assert h.fold()["chunks"] == 1
    return period


def test_a_corrupt_chunk_at_the_cutoff_does_not_stop_other_purges(quarantine, caplog):
    """Retention commits every clean-chunk delete around the damaged one."""
    bad, healthy = "Quarantine::retention-bad", "Quarantine::retention-ok"
    period = _period(quarantine, 36)
    cutoff = period + 3600
    _fold_chunk_with_straddling_cutoff(bad, cutoff, period)
    # A healthy folded period wholly before the cutoff: its chunk is deleted by
    # identity, proving the damaged chunk did not abort the pass. A raw row on
    # another model is seeded after the fold and must survive: with folding
    # enabled the fold - not retention - owns raw deletion.
    healthy_period = period - 2 * DAY
    h.seed({healthy: [h.record(healthy_period + 60)]})
    assert h.fold()["chunks"] == 1
    h.seed({"Quarantine::raw": [h.record(cutoff - 100)]})
    _corrupt(period, bad)

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        first = db.delete_old_results(cutoff, db.cache_stamp())
        second = db.delete_old_results(cutoff, db.cache_stamp())

    assert first >= 1 and second == 0
    assert h.raw_count("Quarantine::raw") == 1, (
        "retention must not delete a raw row the fold never encoded")
    with db._ReadConn() as conn:
        healthy_left = conn.execute(
            "SELECT COUNT(*) FROM cold_chunks WHERE model_key = ?", (healthy,)
        ).fetchone()[0]
    assert healthy_left == 0, "the healthy expired chunk must be deleted"
    with db._ReadConn() as conn:
        rows = conn.execute(
            "SELECT row_count FROM cold_chunks WHERE model_key = ?", (bad,)
        ).fetchone()[0]
    assert rows == 2, "the quarantined chunk keeps its rows until repaired"
    assert [entry["model_key"] for entry in cold_db.cold_corrupt_chunks()] == [bad]
    errors = [
        record.getMessage() for record in caplog.records
        if record.levelno == logging.ERROR and "quarantined" in record.getMessage()
    ]
    assert len(errors) == 1, "one ERROR per damaged chunk per generation"


def test_a_corrupt_archive_candidate_is_skipped_and_the_batch_continues(
        quarantine, monkeypatch):
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    bad, good = "Quarantine::archive-bad", "Quarantine::archive-ok"
    period = _period(quarantine, 41)
    h.seed({bad: [h.record(period, available=True, success=True),
                  h.record(period + 60, available=True, success=False)]})
    assert h.fold()["chunks"] == 1
    h.seed({good: [h.record(quarantine - 120, available=True, success=True),
                   h.record(quarantine - 60, available=True, success=False)]})
    _corrupt(period, bad)

    outcome = db.prune_trailing_failures_and_set_archived({bad, good}, "auto")

    assert outcome == {good: 1}, "the healthy candidate's prune committed"
    assert outcome.skipped == {bad}, "the corrupt candidate is reported skipped"
    states = db.get_all_model_states()
    assert states[good]["archived"] == 1
    assert bad not in states or not states[bad]["archived"]
    assert h.raw_count(good) == 1, "the healthy trailing failure was pruned"
    with db._ReadConn() as conn:
        rows = conn.execute(
            "SELECT row_count FROM cold_chunks WHERE model_key = ?", (bad,)
        ).fetchone()[0]
    assert rows == 2, "the skipped candidate keeps both chunk rows"
    assert [entry["model_key"] for entry in cold_db.cold_corrupt_chunks()] == [bad]


def test_a_refused_archive_prune_restores_its_raw_delete(quarantine, monkeypatch):
    """The per-model savepoint restores a DELETE that already ran.

    ``_prune_one_model_locked`` runs the raw ``DELETE`` *before*
    ``_cold_prune_after`` decodes the chunk that straddles the cutoff, so a
    corrupt chunk raises with the deletion already applied. Only the savepoint
    puts the refused model's raw rows back. Seeding both rows cold (the test
    above) hides the loss; this case keeps one trailing failure raw.
    """
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    bad, good = "Quarantine::prune-bad", "Quarantine::prune-ok"
    period = _period(quarantine, 41)
    h.seed({bad: [h.record(period, available=True, success=True),
                  h.record(period + 60, available=True, success=False)]})
    assert h.fold()["chunks"] == 1
    # Seeded after the fold (stays raw) and after the last success (the prune
    # must delete it), so the refused model has a raw row to lose.
    h.seed({bad: [h.record(period + 7_200, available=False, success=False)]})
    h.seed({good: [h.record(quarantine - 120, available=True, success=True),
                   h.record(quarantine - 60, available=True, success=False)]})
    _corrupt(period, bad)
    assert h.raw_count(bad) == 1

    outcome = db.prune_trailing_failures_and_set_archived({bad, good}, "auto")

    assert outcome == {good: 1}, "the healthy candidate's prune committed"
    assert outcome.skipped == {bad}, "the corrupt candidate is reported skipped"
    assert h.raw_count(bad) == 1, (
        "the refused model's raw trailing failure must survive the rollback")
    assert not db.get_all_model_states().get(bad, {}).get("archived")

    # The operator repairs the unreadable period: the chunk is unrecoverable,
    # so it is dropped and the last success it held is restored raw. The model
    # keeps a cutoff, and the deferred prune can now run.
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "DELETE FROM cold_chunks WHERE model_key = ?", (bad,))
    coldstore.clear_cache()
    h.seed({bad: [h.record(period, available=True, success=True)]})

    later = db.prune_trailing_failures_and_set_archived({bad}, "auto")

    assert later == {bad: 1}, "the repaired candidate's prune now commits"
    with db._ReadConn() as conn:
        survivors = conn.execute(
            "SELECT ts_epoch FROM test_results WHERE model_key = ?", (bad,)
        ).fetchall()
    assert [row[0] for row in survivors] == [period], (
        "the preserved trailing failure is what the repaired prune deletes")
    assert db.get_all_model_states()[bad]["archived"] == 1


def test_a_deferred_archive_retry_succeeds_after_the_chunk_is_repaired(
        quarantine, monkeypatch):
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    key = "Quarantine::archive-retry"
    period = _period(quarantine, 41)
    h.seed({key: [h.record(period, available=True, success=True),
                  h.record(period + 60, available=True, success=False)]})
    assert h.fold()["chunks"] == 1
    _corrupt(period, key)
    # retry_deferred_archives drops keys the registry no longer names.
    monkeypatch.setattr(db, "model_registry", [{"id": key}])

    assert asyncio.run(db.archive_models({key}, "auto")) == set()
    assert key not in st._archived_model_keys
    assert db._deferred_archives.get(key) == "auto"

    # Operator repair: remove the unreadable period (its rows are unrecoverable).
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "DELETE FROM cold_chunks WHERE model_key = ?", (key,))

    archived = asyncio.run(db.retry_deferred_archives())

    assert archived == {key: "auto"}
    assert st._archived_model_keys.get(key) == "auto"
    assert db.get_all_model_states()[key]["archived"] == 1
