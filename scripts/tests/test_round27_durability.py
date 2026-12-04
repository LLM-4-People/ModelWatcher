"""Round-27 durability and cold-reader contracts.

Four independently reproduced defects:

* **A1-1 generation admission.** A write worker that dequeued before a second
  ``db.init()`` re-read the module-global ``_write_conn`` after the swap and
  committed into the *new* database. The executor retires only work it has not
  dequeued, and targets such as ``db_probe.insert_audit_result`` (payload
  sanitisation) and ``db.reconcile_model_state`` (a seconds-long read phase) do
  real work before taking ``_write_lock``. A monotonic generation admitted on
  the worker thread and checked by every transaction helper refuses the write;
  the caller reports failure and compensates its cache snapshot.
* **N1 raw-only window readers.** A period folded under a smaller historical
  raw window stays folded; raising ``recent_history``/``uptime_window``
  afterwards left ``load_recent_history_for_model``/``load_all_recent_history``,
  ``calc_uptime_pct``'s SQL fallback, and ``_recompute_model_state``'s uptime
  query reading ``test_results`` only, silently undercounting.
* **A1-3 archive-prune payload materialisation.** ``_cold_prune_after``
  selected ``*`` and fetched every chunk in the trailing-failure tail under the
  writer lock, only to delete most of them.
* **A1-4 tolerant-reader snapshot.** The metadata lookup and the payload
  hydration of a tolerant scan were two autocommit statements, so a committed
  retention delete quarantined a live chunk and a fold merge paired stale
  metadata with the merged payload.
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
import time

import _cold_helpers as h
import pytest

from backend import cold_db, coldstore, db, db_probe
from backend.config import reload_config

DAY = h.DAY


# ── Shared helpers ──────────────────────────────────────────────────────────


def _run_write_in_thread(target, *args):
    """Start ``db.run_write(target, ...)`` on its own loop/thread."""
    outcome: dict = {}

    def runner():
        try:
            outcome["result"] = asyncio.run(db.run_write(target, *args))
        except BaseException as exc:  # pragma: no cover - reported by the test
            outcome["error"] = exc

    thread = threading.Thread(target=runner, name="round27-run-write")
    thread.start()
    return thread, outcome


def _row_count(model_key: str) -> int:
    with db._ReadConn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM test_results WHERE model_key = ?", (model_key,)
        ).fetchone()[0]


def _audit_count(model_key: str) -> int:
    with db._ReadConn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM audit_results WHERE model_key = ?", (model_key,)
        ).fetchone()[0]


def _state_rows(model_key: str) -> int:
    with db._ReadConn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM model_state WHERE model_key = ?", (model_key,)
        ).fetchone()[0]


def _write_between_metadata_and_hydration(mutate):
    """Patch hydration so ``mutate`` commits right before the payload is read."""
    real = coldstore.hydrate_chunk

    def racing(conn, chunk):
        racing.calls += 1
        mutate()
        return real(conn, chunk)

    racing.calls = 0
    return racing


def _delete_all_chunks(model_key: str):
    with db._write_lock:
        db._write_conn.execute(
            "DELETE FROM cold_chunks WHERE kind = ? AND model_key = ?",
            (cold_db.COLD_KIND, model_key),
        )
        db._write_conn.commit()


# ── A1-1: generation admission ─────────────────────────────────────────────


def test_a_parked_worker_cannot_commit_into_the_next_generation(fresh_db, tmp_path):
    """A worker that dequeued before ``init()`` must not re-read the new writer.

    The target parks before its lock phase (the exact window A1 proved), the
    main thread re-inits on another file, then the worker is released. The
    admitted generation is stale, so the write is refused and the new database
    stays empty; a later write on the new generation still succeeds.
    """
    key = "Stale::worker"
    entered = threading.Event()
    release = threading.Event()

    def stale_write():
        entered.set()
        assert release.wait(timeout=20), "the parked worker was never released"
        with db._write_lock, db._write_transaction():
            db.insert_result(key, h.record(time.time()))
            db.upsert_model_state(key, {"status": "online"})
        return "stale"

    thread, outcome = _run_write_in_thread(stale_write)
    try:
        assert entered.wait(timeout=20), "the worker never reached its pre-lock window"
        db.init(tmp_path / "second.db")
        assert db._write_conn is not None, "the second generation has no writer"
    finally:
        release.set()
        thread.join(timeout=20)

    assert not thread.is_alive()
    assert "error" not in outcome, outcome
    assert outcome["result"] == (False, False), (
        "the stale worker was not refused: " f"{outcome['result']!r}")
    assert _row_count(key) == 0, "a stale worker wrote a row into the new database"

    ok, cancelled = asyncio.run(db.run_write(lambda: "live"))
    assert (ok, cancelled) == ("live", False), (
        "a write on the live generation was refused after the stale one")


def test_a_real_audit_insert_parked_before_its_lock_is_refused(
        fresh_db, tmp_path, monkeypatch):
    """The production audit target has a wide pre-lock window (payload work).

    ``insert_audit_result`` checks ``_write_conn`` and serialises the whole
    ``suites`` payload before it takes the lock, so the parked worker is a real
    call site, not a synthetic closure.
    """
    key = "Stale::audit"
    entered = threading.Event()
    release = threading.Event()
    real_sanitize = db_probe.sanitize_json_text

    def parked_sanitize(value, limit):
        entered.set()
        assert release.wait(timeout=20), "the parked payload work was never released"
        return real_sanitize(value, limit)

    monkeypatch.setattr(db_probe, "sanitize_json_text", parked_sanitize)
    result = {
        "ts_epoch": time.time(), "passed": 1, "total": 1, "pass_rate": 100.0,
        "success": True, "duration_ms": 4,
        "suites": [{"name": "parked", "evals": [{"ok": True}]}],
    }

    thread, outcome = _run_write_in_thread(db_probe.insert_audit_result, key, result)
    try:
        assert entered.wait(timeout=20), "the audit insert never reached its payload work"
        db.init(tmp_path / "second.db")
    finally:
        release.set()
        thread.join(timeout=20)

    assert not thread.is_alive()
    assert "error" not in outcome, outcome
    assert outcome["result"] == (False, False), (
        f"the stale audit insert was not refused: {outcome['result']!r}")
    assert _audit_count(key) == 0, "a stale audit row landed in the new database"


def test_the_reconcile_read_window_cannot_write_into_the_next_generation(
        fresh_db, tmp_path, monkeypatch):
    """``reconcile_model_state`` reads for seconds before its write phase.

    The read phase runs against the checked-out old reader; the write phase
    must be refused by its generation, not applied to the new file.
    """
    key = "Stale::reconcile"
    h.seed({key: [h.record(time.time() - 60)]})
    db.upsert_model_state(key, {"status": "online"})
    db.commit()
    entered = threading.Event()
    release = threading.Event()
    real_read = db._reconcile_read

    def parked_read(conn, full):
        entered.set()
        assert release.wait(timeout=20), "the reconcile read was never released"
        return real_read(conn, full)

    monkeypatch.setattr(db, "_reconcile_read", parked_read)

    thread, outcome = _run_write_in_thread(db.reconcile_model_state)
    try:
        assert entered.wait(timeout=20), "reconcile never reached its read phase"
        db.init(tmp_path / "second.db")
    finally:
        release.set()
        thread.join(timeout=20)

    assert not thread.is_alive()
    assert "error" not in outcome, outcome
    assert outcome["result"] == (False, False), (
        f"the stale reconcile write was not refused: {outcome['result']!r}")
    assert _state_rows(key) == 0, (
        "the reconcile write phase applied the old database's projection to the new one")


def test_a_retired_generation_refuses_every_write_entry_point(fresh_db):
    """The gate covers both transaction helpers, commit, and maintenance."""
    admitted = db._generation
    db._generation += 1
    db._write_admission.generation = admitted
    try:
        with (
            pytest.raises(db._RetiredWriteGeneration),
            db._write_transaction(),
        ):
            pass
        with pytest.raises(db._RetiredWriteGeneration):
            db._execute_write("SELECT 1")
        with pytest.raises(db._RetiredWriteGeneration):
            db.commit()
        with pytest.raises(db._RetiredWriteGeneration):
            db.maintain_storage()
    finally:
        db._write_admission.generation = None
        db._generation = admitted


# ── N1: window readers follow the cold tier ────────────────────────────────


def test_raising_the_windows_reads_rows_that_are_only_in_chunks(
        fresh_db, monkeypatch):
    """Fold under a 3-day window, raise recent/uptime to 6 days, read again.

    The rows are older than the fold frontier that existed when they were
    folded, so they live only in chunks. Every window reader must return the
    same rows/counts the cold bridge does.
    """
    reload_config()
    h.configure(monkeypatch, window=3 * DAY, period=86_400, batch=8)
    monkeypatch.setattr(h.c, "recent_history_seconds", 2 * DAY)
    monkeypatch.setattr(h.c, "uptime_window", DAY)
    key = "Raise::windows"
    periods = [float(int((time.time() - 5 * DAY) // 86_400) * 86_400 + i * 86_400)
               for i in range(2)]
    rows = []
    for index, start in enumerate(periods):
        rows.append(h.record(start + 60, tps=40.0 + index))
        rows.append(h.record(start + 120, test_type="health", ttft_ms=200.0))
        # A reachable failure: it counts in the uptime denominator, not the
        # numerator, so a raw-only aggregate reports "no data" instead of 66.7.
        rows.append(h.record(start + 180, available=False, success=False))
    h.seed({key: rows})
    db.reconcile_model_state(full=True)
    assert h.fold()["chunks"] == len(periods) * 2
    assert h.raw_count(key) == 0

    # The supported config change: both windows now reach past the old
    # frontier, and the raw window is raised with them (validation shape).
    monkeypatch.setattr(h.c, "raw_detail_window_seconds", 7 * DAY)
    monkeypatch.setattr(h.c, "recent_history_seconds", 6 * DAY)
    monkeypatch.setattr(h.c, "uptime_window", 6 * DAY)
    cutoff = time.time() - 6 * DAY

    with db._ReadConn() as conn, cold_db._cold_rows(
            conn, model_key=key, since=cutoff,
            finals_only=False) as source:
        expected_ts = [
            row[0] for row in conn.execute(
                f"SELECT ts_epoch FROM {source} WHERE model_key = ? "
                "AND ts_epoch >= ? ORDER BY ts_epoch ASC, id ASC",
                (key, cutoff))
        ]
        aggregate = conn.execute(
            f"SELECT SUM(available) AS ok, COUNT(*) AS total FROM {source} "
            "WHERE model_key = ? AND ts_epoch > ? AND retry_attempt IS NULL",
            (key, cutoff)).fetchone()
    expected_uptime = round(aggregate["ok"] * 100.0 / aggregate["total"], 1)
    assert len(expected_ts) == 6
    assert expected_uptime == 66.7

    loaded = db.load_recent_history_for_model(key, cutoff=cutoff)
    assert [row["ts_epoch"] for row in loaded] == expected_ts, (
        "load_recent_history_for_model missed rows that only exist in chunks")

    bulk = db.load_all_recent_history()
    assert [row["ts_epoch"] for row in bulk[key]] == expected_ts, (
        "load_all_recent_history missed rows that only exist in chunks")

    with db._ReadConn() as conn:
        assert db.calc_uptime_pct(key, conn=conn) == expected_uptime, (
            "calc_uptime_pct's SQL fallback dropped the chunk-only checks")

    conn = sqlite3.connect(str(db._db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        updated = db._recompute_model_state(key, conn)
        conn.rollback()
    finally:
        conn.close()
    assert updated[4] == expected_uptime, (
        "the recompute uptime aggregate dropped the chunk-only checks")


def test_a_refused_uptime_window_logs_and_falls_back_to_raw_rows(
        fresh_db, monkeypatch, caplog):
    """The row budget is a diagnostic valve, never a startup failure.

    A refusal must name the model and window once, then answer from the raw
    rows (here none, so ``None``) instead of aborting the boot or inventing a
    denominator.
    """
    import logging

    reload_config()
    h.configure(monkeypatch, window=3 * DAY)
    monkeypatch.setattr(h.c, "uptime_window", DAY)
    key = "Raise::budget"
    period = float(int((time.time() - 5 * DAY) // 86_400) * 86_400)
    h.seed({key: [h.record(period + 60)]})
    assert h.fold()["chunks"] == 1
    assert h.raw_count(key) == 0
    # The row is now inside the raised uptime window and only in the chunk.
    monkeypatch.setattr(h.c, "uptime_window", 6 * DAY)
    # The raw fallback cannot see the folded row, which is exactly why the
    # bridge is tried first; the budget must not silently answer 100%.
    monkeypatch.setattr(db, "_cold_uptime_row_budget", lambda window: 0)
    with db._ReadConn() as conn, caplog.at_level(logging.ERROR, logger="modelwatcher"):
        assert db.calc_uptime_pct(key, conn=conn) is None
    messages = [
        record.getMessage() for record in caplog.records
        if "Cold uptime window refused" in record.getMessage()
    ]
    assert len(messages) == 1, [r.getMessage() for r in caplog.records]
    assert key in messages[0] and "window=" in messages[0], messages[0]


def test_an_untouched_raw_window_still_uses_the_plain_table(fresh_db, monkeypatch):
    """No overlapping chunk means the reader's exact raw SQL and plan."""
    reload_config()
    h.configure(monkeypatch, window=30 * DAY)
    monkeypatch.setattr(h.c, "recent_history_seconds", DAY)
    key = "Raise::raw"
    h.seed({key: [h.record(time.time() - 60)]})
    cutoff = time.time() - DAY
    with db._ReadConn() as conn, cold_db._cold_rows(
            conn, model_key=key, since=cutoff, finals_only=False) as source:
        assert source == cold_db.RAW_SOURCE
        plan = [row["detail"] for row in conn.execute(
            f"EXPLAIN QUERY PLAN SELECT * FROM {source} "
            "WHERE model_key = ? AND ts_epoch >= ?", (key, cutoff))]
    assert any("idx_" in detail for detail in plan), plan
    assert db.load_recent_history_for_model(key, cutoff=cutoff)


# ── A1-3: the archive prune hydrates only the straddler ────────────────────


def test_the_archive_prune_reads_payloads_only_for_the_straddler(
        fresh_db, monkeypatch):
    """A 24-period trailing tail deletes 22 whole chunks without payloads.

    The spy on the one payload accessor proves the whole chunks are removed by
    identity; the statement trace proves the tail selection itself is
    metadata-only. Correctness is asserted on the surviving rows.
    """
    reload_config()
    period = 86_400
    h.configure(monkeypatch, window=30 * DAY, period=period, batch=32)
    key = "Prune::tail"
    count = 24
    start = float(int((time.time() - (30 + count + 2) * DAY) // period) * period)
    periods = [start + index * period for index in range(count)]
    h.seed({key: [h.record(period_start + offset)
                  for period_start in periods
                  for offset in (60.0, 120.0, 180.0)]})
    assert h.fold()["chunks"] == count
    assert h.raw_count(key) == 0
    coldstore.clear_cache()

    cutoff = periods[1] + 120.0
    payload_reads: list[tuple] = []
    real_get = coldstore.get_chunk
    real_payload = coldstore.chunk_payload

    def spy_get(conn, kind, model_key, test_type, period_start):
        payload_reads.append((model_key, period_start))
        return real_get(conn, kind, model_key, test_type, period_start)

    def spy_payload(conn, chunk):
        payload_reads.append((chunk["model_key"], chunk["period_start"]))
        return real_payload(conn, chunk)

    monkeypatch.setattr(coldstore, "get_chunk", spy_get)
    monkeypatch.setattr(coldstore, "chunk_payload", spy_payload)
    statements: list[str] = []
    db._write_conn.set_trace_callback(statements.append)
    try:
        with db._write_lock, db._write_transaction():
            removed = cold_db._cold_prune_after(
                db._write_conn, key, cutoff, db._row_to_dict)
    finally:
        db._write_conn.set_trace_callback(None)

    assert removed == (count - 2) * 3 + 1, removed
    assert payload_reads == [(key, periods[1])], (
        "the prune materialised payloads for chunks it only deleted: "
        f"{payload_reads}")
    selections = [text for text in statements
                  if "period_start + period_seconds >" in text]
    assert selections, "the tail selection did not run"
    assert all("SELECT *" not in text for text in selections), (
        "the tail selection still materialised payloads: " f"{selections}")

    with db._ReadConn() as conn, cold_db._cold_rows(
            conn, model_key=key, finals_only=False) as source:
        kept = [row[0] for row in conn.execute(
            f"SELECT ts_epoch FROM {source} WHERE model_key = ? "
            "ORDER BY ts_epoch ASC", (key,))]
        chunks = dict(conn.execute(
            "SELECT period_start, row_count FROM cold_chunks WHERE model_key = ?",
            (key,)).fetchall())
    assert kept == [
        periods[0] + 60, periods[0] + 120, periods[0] + 180,
        periods[1] + 60, periods[1] + 120,
    ], kept
    assert chunks == {periods[0]: 3, periods[1]: 2}, chunks


# ── A1-4: one pinned snapshot per tolerant scan ────────────────────────────


def _fold_one_period(monkeypatch, key: str) -> float:
    reload_config()
    h.configure(monkeypatch, window=30 * DAY)
    period = float(int((time.time() - 120 * DAY) // 86_400) * 86_400)
    h.seed({key: [h.record(period + 60)]})
    db.reconcile_model_state(full=True)
    assert h.fold()["chunks"] == 1
    assert h.raw_count(key) == 0
    coldstore.clear_cache()
    cold_db.reset_generation()
    return period


def test_a_delete_between_metadata_and_hydration_is_not_quarantined(
        fresh_db, monkeypatch):
    """A chunk deleted after the metadata lookup is still readable in-snapshot."""
    key = "Snap::delete"
    period = _fold_one_period(monkeypatch, key)
    racing = _write_between_metadata_and_hydration(
        lambda: _delete_all_chunks(key))
    monkeypatch.setattr(coldstore, "hydrate_chunk", racing)

    last = db.load_all_last_results()
    assert racing.calls >= 1, (
        "the hydration hook never ran; the interleaving was not exercised")
    assert key in last, "the surviving snapshot lost the newest row"
    assert last[key]["ts_epoch"] == period + 60
    assert cold_db.cold_corrupt_chunks() == [], (
        "a deleted chunk was quarantined as corrupt: "
        f"{cold_db.cold_corrupt_chunks()}")


def test_a_merge_between_metadata_and_hydration_keeps_the_snapshot(
        fresh_db, monkeypatch):
    """A merged payload must not be paired with the pre-merge metadata."""
    key = "Snap::merge"
    period = _fold_one_period(monkeypatch, key)
    columns = cold_db.cold_columns()
    codec, level = cold_db.cold_codec()
    with db._ReadConn() as conn:
        stored = coldstore.get_chunk(
            conn, cold_db.COLD_KIND, key, "benchmark", period)
        decoded = coldstore.decode_chunk(stored, columns)
    extra = dict(decoded[0])
    extra["id"] = int(stored["max_id"]) + 1
    extra["ts_epoch"] = period + 120
    extra["timestamp"] = h.stamp(period + 120)
    rebuilt = coldstore.encode_rows(
        [*decoded, extra], key, "benchmark", columns=columns,
        codec=codec, level=level)

    def merge():
        with db._write_lock:
            db._write_conn.execute(
                "UPDATE cold_chunks SET payload = ?, payload_len = ?, "
                "payload_sha256 = ? WHERE kind = ? AND model_key = ? "
                "AND test_type = ? AND period_start = ?",
                (rebuilt["payload"], rebuilt["payload_len"],
                 rebuilt["payload_sha256"], cold_db.COLD_KIND, key,
                 "benchmark", period),
            )
            db._write_conn.commit()

    racing = _write_between_metadata_and_hydration(merge)
    monkeypatch.setattr(coldstore, "hydrate_chunk", racing)

    last = db.load_all_last_results()
    assert racing.calls >= 1, (
        "the hydration hook never ran; the interleaving was not exercised")
    assert key in last, "the merged chunk was paired with stale metadata"
    assert last[key]["ts_epoch"] == period + 60
    assert cold_db.cold_corrupt_chunks() == [], (
        "a mid-scan merge was quarantined as corrupt: "
        f"{cold_db.cold_corrupt_chunks()}")


def test_the_data_start_scan_is_pinned_against_a_delete(fresh_db, monkeypatch):
    """The raw minimum and the oldest-chunk decode share one snapshot."""
    key = "Snap::start"
    period = _fold_one_period(monkeypatch, key)
    racing = _write_between_metadata_and_hydration(
        lambda: _delete_all_chunks(key))
    monkeypatch.setattr(coldstore, "hydrate_chunk", racing)

    with db._ReadConn() as conn:
        start, complete = cold_db._data_start_epoch_state(conn, key)
    assert racing.calls >= 1, (
        "the hydration hook never ran; the interleaving was not exercised")
    assert (start, complete) == (period + 60, True), (start, complete)
    assert cold_db.cold_corrupt_chunks() == [], (
        "the start scan quarantined a chunk deleted behind its snapshot")
