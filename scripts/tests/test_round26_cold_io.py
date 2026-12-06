"""Round-26 cold-tier I/O contracts: metadata-only selection, fold lock scope,
and the hot-reload/fold cap barrier.

Three independently reproduced defects:

* ``coldstore.overlapping_chunks`` was ``SELECT *``, so every selected chunk's
  payload was materialised before the whole-window budget could refuse the
  window or the page budget could stop. A refused 200-chunk window (3.55 MiB of
  payload) peaked at ~16 MiB, and a one-row unbounded history page at ~4 MiB.
  Selection is metadata only now (:data:`coldstore.METADATA_COLUMNS`) and a
  payload is fetched through ``hydrate_chunk()`` immediately before a decode.
* The fold pass ran ``cold_db._fold_due_groups`` under ``_write_lock`` on the
  single-thread write executor. On a 1.98M-row raw backlog the GROUP BY/ORDER
  BY scan held the writer for 1.6-2.0 s and queued every result write behind it
  on the executor. Selection now runs on a read snapshot on the default
  executor, outside both the writer lock and the write executor; each group is
  still re-read and committed under the lock and its own transaction.
* The hot-reload cold-cap guard read ``db.max_cold_chunk_row_count()`` on a
  worker thread and applied the candidate on the loop with no barrier, so a
  fold committing a chunk between the two was invisible and the reload accepted
  a live cap below the stored chunk. ``db.cold_cap_lock`` is that barrier: the
  fold takes it before ``_write_lock`` (the one lock order, cap -> write), and
  the watcher holds it across the store read and the whole reload.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import threading
import time

import _cold_helpers as h
import pytest

from backend import cold_db, coldstore, config, db
from backend import state as st
from backend.config import reload_config

PERIOD = 86_400


def _seed_one_row_periods(key: str, count: int, monkeypatch) -> float:
    """Fold ``count`` one-row benchmark periods through the production path.

    Every period ends before the configured 30-day raw window, so one pass
    folds all of them and the store holds ``count`` real, verified chunks.
    """
    now = time.time()
    start = float(int((now - (30 + count + 2) * h.DAY) // PERIOD) * PERIOD)
    h.seed({key: [
        h.record(start + index * PERIOD + 60.0, tps=40.0 + index)
        for index in range(count)
    ]})
    h.configure(monkeypatch, window=30 * h.DAY, period=PERIOD, batch=count)
    result = h.fold(now)
    assert result["chunks"] == count, result
    assert h.raw_count(key) == 0
    return start


def _count_payload_fetches(monkeypatch) -> list:
    """Record every payload read through the one payload accessor."""
    fetched: list[tuple] = []
    real = coldstore.chunk_payload

    def spy(conn, chunk):
        fetched.append((chunk["model_key"], chunk["period_start"]))
        return real(conn, chunk)

    monkeypatch.setattr(coldstore, "chunk_payload", spy)
    return fetched


def _cold_chunk_statements(conn) -> list[str]:
    """Every statement the conn executes, for the selection-cost assertions."""
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    return statements


def _payload_statements(statements: list[str]) -> list[str]:
    """Chunk-table reads that materialise the payload column itself."""
    return [
        text for text in statements
        if "FROM cold_chunks" in text and (
            "SELECT * FROM cold_chunks" in text
            or "SELECT payload FROM cold_chunks" in text)
    ]


def _hydrations(statements: list[str]) -> list[str]:
    """The single-payload reads ``hydrate_chunk`` issues."""
    return [
        text for text in statements
        if "SELECT payload FROM cold_chunks" in text
    ]


# ── A1-3: selection is metadata, payload is fetched only to decode ─────────


def test_the_metadata_column_tuple_is_the_table_minus_payload(fresh_db):
    """A column added to the DDL can never silently drop out of selection."""
    with db._ReadConn() as conn:
        table = tuple(
            row[1] for row in conn.execute("PRAGMA table_info(cold_chunks)"))
    assert "payload" in table
    assert tuple(
        column for column in table if column != "payload"
    ) == coldstore.METADATA_COLUMNS


def test_overlapping_chunks_selects_metadata_and_hydrates_on_demand(
        fresh_db, monkeypatch):
    key = "ColdIo::meta"
    _seed_one_row_periods(key, 3, monkeypatch)

    with db._ReadConn() as conn:
        chunks = coldstore.overlapping_chunks(
            conn, cold_db.COLD_KIND, model_key=key)
        assert len(chunks) == 3
        for chunk in chunks:
            assert "payload" not in dict(chunk), (
                "overlapping_chunks materialised a payload during selection")

        full = coldstore.get_chunk(
            conn, cold_db.COLD_KIND, key, "benchmark",
            chunks[0]["period_start"])
        hydrated = coldstore.hydrate_chunk(conn, chunks[0])
        assert hydrated["payload"] == full["payload"]
        assert coldstore.hydrate_chunk(conn, full) is full, (
            "a full row must pass through hydrate_chunk unchanged")


def test_a_refused_window_reads_no_chunk_payload(fresh_db, monkeypatch):
    """The whole-window budget decides on metadata; a refusal costs no bytes."""
    key = "ColdIo::refused"
    _seed_one_row_periods(key, 60, monkeypatch)
    coldstore.clear_cache()
    fetched = _count_payload_fetches(monkeypatch)

    with db._ReadConn() as conn:
        statements = _cold_chunk_statements(conn)
        try:
            with (
                pytest.raises(cold_db.ColdWindowTooLarge) as info,
                cold_db._cold_rows(conn, model_key=key, row_budget=10),
            ):
                pass
        finally:
            conn.set_trace_callback(None)

    assert info.value.rows == 60
    assert info.value.limit == 10
    assert fetched == [], (
        f"a refused window read {len(fetched)} chunk payload(s)")
    assert _payload_statements(statements) == [], (
        "the refusal materialised a chunk payload: "
        f"{_payload_statements(statements)}")


def test_a_one_row_page_reads_one_chunk_payload(fresh_db, monkeypatch):
    """The page budget stops before the rest of the window is hydrated."""
    key = "ColdIo::page"
    _seed_one_row_periods(key, 40, monkeypatch)
    coldstore.clear_cache()
    fetched = _count_payload_fetches(monkeypatch)
    where = "model_key = ? AND ts_epoch < ?"
    params = (key, time.time())

    with db._ReadConn() as conn:
        statements = _cold_chunk_statements(conn)
        try:
            with cold_db._cold_rows(
                    conn, model_key=key, page=(where, params, 1)) as source:
                rows = conn.execute(
                    f"SELECT * FROM {source} WHERE {where} "
                    "ORDER BY ts_epoch DESC, id DESC LIMIT 1", params,
                ).fetchall()
        finally:
            conn.set_trace_callback(None)

    assert len(rows) == 1
    assert len(fetched) == 1, (
        f"a 1-row page fetched {len(fetched)} chunk payload(s): {fetched}")
    hydrated = _hydrations(statements)
    assert len(hydrated) == 1, (
        "a 1-row page must hydrate exactly the chunk it decodes: "
        f"{_payload_statements(statements)}")
    assert _payload_statements(statements) == hydrated, (
        "the page selection materialised payloads: "
        f"{_payload_statements(statements)}")

    # The public reader takes the same bridge; one row still costs one decode.
    coldstore.clear_cache()
    fetched.clear()
    rows = db.get_model_history(key, 1, test_type="benchmark")
    assert len(rows) == 1
    assert len(fetched) == 1, (
        "get_model_history(limit=1) fetched "
        f"{len(fetched)} chunk payload(s): {fetched}")

    # A warm decoded-chunk cache is reused without a payload read. The paged
    # bridge and the point loaders stream and do not fill the cache, so warm it
    # through the cache owner directly.
    coldstore.clear_cache()
    with db._ReadConn() as conn:
        columns = cold_db.cold_columns(conn)
        chunk = coldstore.hydrate_chunk(conn, dict(conn.execute(
            "SELECT * FROM cold_chunks WHERE model_key = ? "
            "ORDER BY period_start DESC LIMIT 1",
            (key,)).fetchone()))
    assert coldstore.decode_cached(chunk, columns)
    fetched.clear()
    rows = db.get_model_history(key, 1, test_type="benchmark")
    assert len(rows) == 1
    assert not fetched, (
        "a warm decoded chunk fetched its payload again: " f"{fetched}")


# ── A8-P2: the fold's due-group scan runs outside the writer ───────────────


def test_the_due_group_scan_runs_outside_the_writer_lock(fresh_db, monkeypatch):
    """A direct ``_write_lock`` user must not wait for the backlog scan.

    The pre-fix fold held ``_write_lock`` while ``_fold_due_groups`` ran, so a
    writer's 1 s acquire timed out for the whole scan (1.6-2.0 s on a 1.98M-row
    backlog). The scan is parked here to make that wait deterministic.
    """
    reload_config()
    reached = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []
    real_scan = cold_db._fold_due_groups

    def parked(conn, window_start, period, limit, after=None):
        reached.set()
        assert release.wait(timeout=20)
        return real_scan(conn, window_start, period, limit, after=after)

    monkeypatch.setattr(cold_db, "_fold_due_groups", parked)

    def folder():
        try:
            db.fold_cold_once()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    thread = threading.Thread(target=folder)
    thread.start()
    try:
        assert reached.wait(timeout=20), "the fold never reached its scan"
        acquired = db._write_lock.acquire(timeout=1.0)
        assert acquired, (
            "the fold held the writer lock during its due-group scan")
        if acquired:
            db._write_lock.release()
    finally:
        release.set()
        thread.join(timeout=20)
    assert not thread.is_alive()
    assert not errors, errors


def test_the_fold_scan_leaves_the_write_executor_free(fresh_db, monkeypatch):
    """A result write must run while the backlog scan is in flight.

    Moving the scan outside ``_write_lock`` is not enough: the whole pass used
    to be submitted to the single-thread write executor, so every ``run_write``
    still queued behind the scan. The loop now scans on the default executor
    and submits only the per-group transactions; this parks the scan and proves
    a real ``run_write`` completes before it is released.
    """
    reload_config()
    reached = threading.Event()
    release = threading.Event()

    def parked(now=None):
        reached.set()
        assert release.wait(timeout=20), "the parked scan was never released"
        return {"enabled": True, "groups": [], "now": 0.0}

    monkeypatch.setattr(db, "select_cold_fold_groups", parked)

    async def scenario():
        loop_task = asyncio.create_task(db.cold_fold_loop())
        try:
            assert await asyncio.to_thread(reached.wait, 20), (
                "the fold loop never reached its scan")
            result, cancelled = await asyncio.wait_for(
                db.run_write(lambda: "result-write"), timeout=2.0)
            assert result == "result-write" and not cancelled, (
                "a result write did not run while the fold scan was parked")
        finally:
            release.set()
            loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(loop_task, timeout=5.0)

    asyncio.run(scenario())


# ── A1-4: the fold/reload cap barrier and its one lock order ───────────────


def test_a_zero_epoch_selection_stays_zero(fresh_db, monkeypatch):
    """Epoch 0 is a real timestamp, never an "absent" sentinel.

    The selection carries the pass clock so refusal backoff uses one timestamp
    for the whole pass. ``selection.get("now") or time.time()`` would replace an
    explicit 0.0 with wall clock, the same falsy-vs-None defect the route
    bounds already avoid.
    """
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    seen: list[float] = []
    monkeypatch.setattr(
        cold_db, "_fold_one_group",
        lambda conn, group, period, codec, level, now_ts, **_kw:
            seen.append(now_ts))
    selection = {
        "enabled": True, "now": 0.0,
        "groups": [{"model_key": "Epoch::m", "test_type": "benchmark",
                    "period_start": 0.0}],
    }
    result = db.fold_cold_groups(selection)
    assert seen == [0.0], f"the epoch-0 selection became wall clock: {seen}"
    assert result["chunks"] == 0 and result["rows"] == 0


def test_the_fold_takes_the_cap_lock_before_the_writer_lock(fresh_db):
    """The order is cap -> write; nothing may wait for cap under write."""
    source = inspect.getsource(db.fold_cold_groups)
    acquisitions = [
        line.strip() for line in source.splitlines()
        if line.strip().startswith("with") and "cold_cap_lock" in line
    ]
    assert acquisitions == [
        "with cold_cap_lock, _write_lock, _write_transaction():"
    ], acquisitions


def test_a_parked_group_holds_the_cap_lock_before_the_writer_lock(
        fresh_db, monkeypatch):
    reload_config()
    reached = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def parked_group(conn, group, *args, **kwargs):
        reached.set()
        assert release.wait(timeout=20)
        return None

    monkeypatch.setattr(cold_db, "_fold_one_group", parked_group)
    monkeypatch.setattr(
        cold_db, "_fold_due_groups",
        lambda conn, window_start, period, limit, after=None: [
            {"model_key": "Locks::m", "test_type": "benchmark",
             "period_start": 0.0}])

    def folder():
        try:
            db.fold_cold_once()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    thread = threading.Thread(target=folder)
    thread.start()
    try:
        if not reached.wait(timeout=20):
            pytest.fail(f"the fold never reached its group; errors={errors!r}")
        assert db.cold_cap_lock.locked(), (
            "the fold entered a group without the cold-cap lock")
        writer_free = db._write_lock.acquire(blocking=False)
        assert not writer_free, (
            "the fold entered a group without the writer lock")
        if writer_free:
            db._write_lock.release()
    finally:
        release.set()
        thread.join(timeout=20)
    assert not thread.is_alive()
    assert not errors, errors


def _run_watcher_once(monkeypatch, *, applied: threading.Event) -> None:
    """Drive one change through the real watcher and stop after the apply."""

    async def fake_awatch(*_args, **_kwargs):
        yield {(1, "app.yaml")}
        await asyncio.sleep(30)

    async def fake_apply(_result):
        applied.set()
        return True

    async def fake_broadcast(_payload):
        return None

    monkeypatch.setattr(config, "awatch", fake_awatch)
    monkeypatch.setattr(config, "apply_db_changes", fake_apply)
    monkeypatch.setattr(config.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr("backend.favicons.start_favicon_fetch", lambda: None)
    monkeypatch.setattr(
        "backend.model_info.start_model_info_fetch", lambda: None)


def _park_one_fold_group(monkeypatch) -> tuple[threading.Event, threading.Event]:
    """Start a fold thread parked inside one group (holding cap + write)."""
    entered = threading.Event()
    release = threading.Event()

    def parked_group(conn, group, *args, **kwargs):
        entered.set()
        assert release.wait(timeout=20)
        return None

    monkeypatch.setattr(cold_db, "_fold_one_group", parked_group)
    monkeypatch.setattr(
        cold_db, "_fold_due_groups",
        lambda conn, window_start, period, limit, after=None: [
            {"model_key": "Watcher::m", "test_type": "benchmark",
             "period_start": 0.0}])
    return entered, release


def test_the_watcher_cap_read_waits_for_an_in_flight_fold(
        fresh_db, monkeypatch):
    """The store read must happen after the fold releases the cap barrier."""
    reload_config()
    entered, release = _park_one_fold_group(monkeypatch)
    read_after_release: list[bool] = []
    real_max = db.max_cold_chunk_row_count

    def recording_max():
        read_after_release.append(release.is_set())
        return real_max()

    monkeypatch.setattr(db, "max_cold_chunk_row_count", recording_max)
    monkeypatch.setattr(st, "COLD_CAP_LOCK_TIMEOUT_SECONDS", 5.0)
    errors: list[BaseException] = []

    def folder():
        try:
            db.fold_cold_once()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    fold_thread = threading.Thread(target=folder)
    fold_thread.start()
    try:
        assert entered.wait(timeout=20), "the fold never reached its group"
        applied = threading.Event()
        _run_watcher_once(monkeypatch, applied=applied)

        async def run():
            task = asyncio.create_task(config.config_watcher())
            try:
                # The parked group holds the cap, so the watcher cannot read
                # the store yet. Give it time to reach (and wait on) the lock.
                await asyncio.sleep(0.3)
                assert read_after_release == [], (
                    "the watcher read the cold store while a fold held the "
                    f"cap barrier: {read_after_release}")
                assert not applied.is_set(), "the reload applied before the fold"
                release.set()
                for _ in range(500):
                    if applied.is_set():
                        break
                    await asyncio.sleep(0.02)
                assert applied.is_set(), (
                    "the watcher never applied after the fold released the cap")
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        asyncio.run(run())
    finally:
        release.set()
        fold_thread.join(timeout=20)

    assert not fold_thread.is_alive()
    assert not errors, errors
    assert read_after_release == [True], (
        "the stored count must be read only after the fold released the cap: "
        f"{read_after_release}")


def test_cancelling_the_cap_wait_never_leaks_the_barrier(fresh_db, monkeypatch):
    """A cancelled watcher must not leave the fold/reload lock held forever."""
    reload_config()
    entered, release = _park_one_fold_group(monkeypatch)
    monkeypatch.setattr(st, "COLD_CAP_LOCK_TIMEOUT_SECONDS", 10.0)
    errors: list[BaseException] = []

    def folder():
        try:
            db.fold_cold_once()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    fold_thread = threading.Thread(target=folder)
    fold_thread.start()
    try:
        assert entered.wait(timeout=20), "the fold never reached its group"

        async def run():
            task = asyncio.create_task(config._reload_with_cold_cap_guard())
            await asyncio.sleep(0.2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(run())
    finally:
        release.set()
        fold_thread.join(timeout=20)

    assert not fold_thread.is_alive()
    assert not errors, errors
    deadline = time.monotonic() + 5
    while db.cold_cap_lock.locked() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not db.cold_cap_lock.locked(), (
        "a cancelled cap wait leaked the barrier; every later fold and "
        "guarded reload would block")


def test_a_fold_that_keeps_the_cap_skips_the_guard_with_one_warning(
        fresh_db, monkeypatch, caplog):
    """A wedged fold bounds the wait; the reload proceeds unguarded."""
    import logging

    reload_config()
    entered, release = _park_one_fold_group(monkeypatch)
    reloaded: list[object] = []
    real_reload = config.reload_config

    def recording_reload(**kwargs):
        reloaded.append(kwargs.get("cold_store_max_rows", "absent"))
        return real_reload(**kwargs)

    monkeypatch.setattr(config, "reload_config", recording_reload)
    monkeypatch.setattr(st, "COLD_CAP_LOCK_TIMEOUT_SECONDS", 0.2)
    errors: list[BaseException] = []

    def folder():
        try:
            db.fold_cold_once()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    fold_thread = threading.Thread(target=folder)
    fold_thread.start()
    try:
        assert entered.wait(timeout=20), "the fold never reached its group"
        applied = threading.Event()
        _run_watcher_once(monkeypatch, applied=applied)

        async def run():
            task = asyncio.create_task(config.config_watcher())
            try:
                for _ in range(500):
                    if applied.is_set():
                        break
                    await asyncio.sleep(0.02)
                assert applied.is_set(), "the timed-out guard blocked the reload"
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="modelwatcher"):
            asyncio.run(run())
    finally:
        release.set()
        fold_thread.join(timeout=20)

    assert not fold_thread.is_alive()
    assert not errors, errors
    assert reloaded == [None], (
        "the unguarded reload must pass no stored count, got "
        f"{reloaded}")
    warnings = [
        record.getMessage() for record in caplog.records
        if "skipping the cold-cap guard" in record.getMessage()
    ]
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
    assert "held the cold-cap lock" in warnings[0], warnings[0]


def test_the_archive_prune_selection_is_metadata_only(fresh_db, monkeypatch):
    """The prune's tail selection must not materialise whole-chunk payloads.

    The archive prune runs under the writer lock inside the caller's
    transaction; a long trailing-failure tail would hold every selected
    payload while it deletes them by identity. Only the straddler's row (a
    single ``get_chunk``) may be read, never the ``SELECT *`` tail.
    """
    key = "ColdIo::prune"
    start = _seed_one_row_periods(key, 6, monkeypatch)
    coldstore.clear_cache()
    fetched = _count_payload_fetches(monkeypatch)
    statements: list[str] = []
    db._write_conn.set_trace_callback(statements.append)
    try:
        with db._write_lock, db._write_transaction():
            removed = cold_db._cold_prune_after(
                db._write_conn, key, start + 3 * PERIOD, db._row_to_dict)
    finally:
        db._write_conn.set_trace_callback(None)

    assert removed == 3
    selections = [
        text for text in statements
        if "period_start + period_seconds >" in text
    ]
    assert selections, "the prune selection did not run"
    assert all("SELECT *" not in text for text in selections), selections
    payloads = _payload_statements(statements)
    assert len(payloads) == 1, (
        "the prune read more than the straddler's row: " f"{payloads}")
    assert "period_start = " in payloads[0], payloads[0]
    assert fetched == [], "the prune hydrated a whole-chunk payload"
