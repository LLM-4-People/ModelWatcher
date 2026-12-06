"""Round-11 durability prevention tests (R11 findings P2-1/P2-2/P2-3/P3-1..P3-4, A1).

Every behavioral case fails on the pre-fix tree (``5f70d1b``); the one
direction-preservation case (``test_p21_archive_prune_must_still_lower_a_slot``)
passes on both trees because it pins the archive prune's retained behavior, so
the retention guard cannot be widened into a global "never lower" rule. Each
case pins the owner-level fix:

* P2-1 - retention's post-commit projection refreshed the last-run slots from
  durable rows only, so a result still buffered in ``WriteBatcher`` was wiped;
* A1   - the retention cutoff was chosen from the post-commit archive flag, so
  a model archived during the sync window (with ``archived_retention_days:
  null``) kept a phantom ``last_test`` forever;
* P2-2 - ``retry_deferred_archives()`` published archived state but sent no WS
  ``archive`` message, unlike ``apply_auto_archive()``;
* P2-3 - an in-flight retry archived a model after a reload applied
  ``archived: false`` (lost operator intent until another reload/restart);
* P3-1 - a failed/refused ``db.init()`` left ``_closed`` false, so a later read
  opened (and could create) a database the writer never accepted;
* P3-2 - the future-schema refusal ran after ``converge_layout``, which had
  already VACUUMed the newer database into this build's page size;
* P3-3 - ``delete_old_results`` iterated the live ``model_cache`` from a worker
  thread, so a concurrent insert aborted the whole cleanup cycle;
* P3-4 - ``refresh_audit_projection``/``refresh_probe_projection`` installed an
  older durable row over a just-completed cached slot and cleared a completion
  the snapshot predated.

The deploy preflight for the P1-1 config-document migration is owned by the
deploy fixer (``scripts/deploy/*``) and intentionally not tested here.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import sqlite3
import threading
import time

import pytest
from _config_helpers import loaded_config as _loaded_config  # noqa: F401 - pytest fixture
from _record_fixture import benchmark_record as _record

from backend import config, db, db_probe, scheduler
from backend import state as st
from backend.metrics import make_cache_entry

DAY = 86400.0


@pytest.fixture(autouse=True)
def _isolate_cache():
    """Undo the cache/archive-map entries each case adds to the process globals."""
    saved_archived = dict(st._archived_model_keys)
    saved_keys = set(st.model_cache)
    yield
    for key in set(st.model_cache) - saved_keys:
        st.model_cache.pop(key, None)
    st._archived_model_keys.clear()
    st._archived_model_keys.update(saved_archived)


def _install_single_model_registry(model_key: str, *, archived: bool | None):
    from backend import models

    st.model_registry.clear()
    st.model_registry.append({
        "id": model_key,
        "provider": "Round11",
        "model_id": "m",
        "name": "m",
        "archived": archived,
    })
    st.models_cfg.clear()
    st.models_cfg.update({
        "providers": [{
            "name": "Round11",
            "api_url": "https://round11.example/v1",
            "models": [{"id": "m"}],
        }],
    })
    models._rebuild_registry_index()


def _install_multi_model_registry(model_keys, *, archived: bool | None = True):
    """One provider, one model entry per key, so a batch has several models."""
    from backend import models

    st.model_registry.clear()
    for key in model_keys:
        st.model_registry.append({
            "id": key,
            "provider": "Round11",
            "model_id": key.split("::", 1)[1],
            "name": key,
            "archived": archived,
        })
    st.models_cfg.clear()
    st.models_cfg.update({
        "providers": [{
            "name": "Round11",
            "api_url": "https://round11.example/v1",
            "models": [{"id": key.split("::", 1)[1]} for key in model_keys],
        }],
    })
    models._rebuild_registry_index()


def _stamp() -> dict:
    """The pre-purge CAS token; absent on a tree that still captures it itself."""
    fn = getattr(db, "cache_stamp", None)
    return fn() if fn is not None else {}


def _purge(cutoff: float, stamp: dict):
    """Call the retention owner with the stamp its contract requires.

    The signature check lets the *behavioral* assertion run on a tree that
    predates the required ``cache_stamp`` parameter (there the owner captured
    its own racy stamp inside the worker).
    """
    if "cache_stamp" in inspect.signature(db.delete_old_results).parameters:
        return db.delete_old_results(cutoff, stamp)
    return db.delete_old_results(cutoff)


def _refresh(kind: str, cutoff: float, model_keys):
    """Call the projection with the cutoff its contract requires (see _purge)."""
    fn = db.refresh_audit_projection if kind == "audit" else db.refresh_probe_projection
    if "cutoff_epoch" in inspect.signature(fn).parameters:
        return fn(cutoff, model_keys)
    return fn(model_keys)


def _seed_entry(model_key, records):
    st.model_cache[model_key] = make_cache_entry(
        status="online",
        first_ts_epoch=records[0]["ts_epoch"],
        recent_history=[db._history_record(r) for r in records],
        last_test=records[-1],
        last_benchmark_epoch=records[-1]["ts_epoch"],
        last_success_test=records[-1],
        last_success_epoch=records[-1]["ts_epoch"],
    )


# ── P2-1: a buffered writer's last-run slots survive the retention sync ───


def test_p21_retention_sync_must_keep_a_buffered_writer_slot(fresh_db, monkeypatch):
    """The purge cannot see a row still in ``WriteBatcher``; the cache owns it."""
    # Raw age deletion is the documented folding-disabled opt-out.
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    model = "R11::buffered"
    now = time.time()
    old = now - 200 * DAY
    db.insert_result(model, _record(old, request_id="old"))
    db.upsert_model_state(model, {
        "status": "online",
        "first_ts_epoch": old,
        "total_tests": 1,
        "total_success": 1,
    })
    db.commit()
    _seed_entry(model, [_record(old, request_id="old")])

    # A real batcher, deliberately not started: the write stages the cache and
    # is buffered (the production path), so the purge's DB read cannot see it.
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    asyncio.run(db.record_result_async(
        model, _record(now, request_id="new"), True, st.model_cache
    ))
    entry = st.model_cache[model]
    assert batcher.pending_count() == 1
    assert entry["last_test"]["request_id"] == "new"

    deleted = _purge(now - 90 * DAY, _stamp())

    assert deleted == 1
    # Before the flush commits: the cache still names the buffered result and
    # its start is not cleared to "no data" while that row exists in memory.
    assert entry["last_test"]["request_id"] == "new"
    assert entry["last_benchmark_epoch"] == pytest.approx(now, abs=2)
    assert entry["first_ts_epoch"] is not None

    assert asyncio.run(batcher.flush()) is True
    assert entry["last_test"]["request_id"] == "new"
    assert entry["last_benchmark_epoch"] == pytest.approx(now, abs=2)
    assert [r["request_id"] for r in db.get_model_history(model, 5)] == ["new"]


def test_p21_delete_old_results_requires_the_event_loop_stamp():
    """The stamp is a required parameter, so no worker-thread iteration remains."""
    params = inspect.signature(db.delete_old_results).parameters
    stamp = params.get("cache_stamp")
    assert stamp is not None, "delete_old_results no longer takes the CAS stamp"
    assert stamp.default is inspect.Parameter.empty, (
        "the retention stamp must be required at every call site"
    )


def test_p21_archive_prune_must_still_lower_a_slot(fresh_db, monkeypatch):
    """The retention guard is direction-scoped: the prune keeps its rule."""
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    model = "R11::prune-direction"
    now = time.time()
    db.insert_result(model, _record(now - 100, request_id="ok"))
    db.insert_result(model, _record(now - 50, request_id="bad", available=False))
    db.upsert_model_state(model, {
        "status": "error",
        "first_ts_epoch": now - 100,
        "total_tests": 2,
        "total_success": 1,
    })
    db.commit()
    st.model_cache[model] = make_cache_entry(
        status="error",
        first_ts_epoch=now - 100,
        last_test=_record(now - 50, request_id="bad", available=False),
        last_benchmark_epoch=now - 50,
        last_success_test=_record(now - 100, request_id="ok"),
        last_success_epoch=now - 100,
    )

    assert asyncio.run(db.archive_models({model}, "manual")) == {model}
    entry = st.model_cache[model]
    # The prune deleted the trailing failure; the slot must drop to the
    # surviving success, not stay pinned by a global "never lower" rule.
    assert entry["last_test"]["request_id"] == "ok"
    assert entry["last_benchmark_epoch"] == pytest.approx(now - 100, abs=2)
    assert db.load_all_archived() == {model: "manual"}


# ── A1: a concurrent archive cannot keep a purged slot forever ─────────────


def test_a1_archive_during_the_retention_window_clears_the_slot(
    fresh_db, monkeypatch
):
    """The cutoff comes from the purge transaction, not the post-commit flag."""
    # Raw age deletion is the documented folding-disabled opt-out.
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    model = "R11::archive"
    now = time.time()
    old = now - 200 * DAY
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    db.insert_result(model, _record(old, request_id="old"))
    db.upsert_model_state(model, {
        "status": "online",
        "first_ts_epoch": old,
        "total_tests": 1,
        "total_success": 1,
    })
    db.commit()
    _seed_entry(model, [_record(old, request_id="old")])

    reached = threading.Event()
    release = threading.Event()
    real_sync = db._sync_after_retention

    def gated_sync(*args, **kwargs):
        reached.set()
        assert release.wait(10), "the test never released the retention sync"
        return real_sync(*args, **kwargs)

    monkeypatch.setattr(db, "_sync_after_retention", gated_sync)
    outcome = {}

    def purge():
        outcome["deleted"] = _purge(now - 90 * DAY, _stamp())

    worker = threading.Thread(target=purge)
    worker.start()
    try:
        assert reached.wait(10), "delete_old_results never reached the cache sync"
        # The archive sequence runs after the purge committed (the model was
        # live when the DELETEs chose the live cutoff) but before the sync.
        archived = asyncio.run(db.archive_models({model}, "manual"))
        assert archived == {model}
    finally:
        release.set()
        worker.join(10)

    assert not worker.is_alive()
    assert outcome["deleted"] == 1
    entry = st.model_cache[model]
    assert db.load_all_archived() == {model: "manual"}
    assert db.get_model_history(model, 5) == []
    # No durable row survives, so no cached slot may describe one - even though
    # archived_retention_days is null (which is not the cutoff this purge used).
    assert entry["last_test"] is None
    assert entry["last_benchmark_epoch"] is None
    assert entry["first_ts_epoch"] is None

    # It must stay cleared on later passes, not just this one.
    _purge(time.time() - 90 * DAY, _stamp())
    assert st.model_cache[model]["last_test"] is None


# ── P2-2: the deferred retry announces the one archive shape ───────────────


class _Recorder:
    def __init__(self):
        self.messages = []

    async def broadcast(self, message):
        self.messages.append(message)


@pytest.mark.parametrize("source", ["manual", "auto"])
def test_p22_retry_archives_return_sources_and_announce_one_shape(
    fresh_db, monkeypatch, source
):
    model = f"R11::retry-{source}"
    config.reload_config()
    try:
        _install_single_model_registry(model, archived=True)
        recorder = _Recorder()
        monkeypatch.setattr(scheduler, "ws_mgr", recorder)
        db.defer_archives({model}, source)

        archived = asyncio.run(db.retry_deferred_archives())
        assert archived == {model: source}
        assert db.load_all_archived() == {model: source}

        asyncio.run(scheduler._announce_archived(archived))
        assert len(recorder.messages) == 1
        message = recorder.messages[0]
        assert message["type"] == "archive"
        assert message["models"] == {model: source}
        assert isinstance(message["_ts_epoch"], (int, float))
    finally:
        st._archived_model_keys.pop(model, None)
        db.clear_deferred_archives()
        config.reload_config()


def test_p22_retry_announces_one_batch_with_each_keys_own_source(
    fresh_db, monkeypatch
):
    """A multi-key retry is one message, and every key keeps its own source.

    `retry_deferred_archives()` groups the pending map by source, runs one
    shared archive sequence per source, and returns the merged `{key: source}`
    map. A per-key broadcast (or one that collapsed the batch to a single
    source) must fail this.
    """
    config.reload_config()
    sources = {
        "R11::retry-manual": "manual",
        "R11::retry-auto-a": "auto",
        "R11::retry-auto-b": "auto",
    }
    try:
        _install_multi_model_registry(list(sources))
        recorder = _Recorder()
        monkeypatch.setattr(scheduler, "ws_mgr", recorder)
        for key, source in sources.items():
            db.defer_archives({key}, source)

        archived = asyncio.run(db.retry_deferred_archives())
        assert archived == sources
        assert db.load_all_archived() == sources

        asyncio.run(scheduler._announce_archived(archived))
        assert len(recorder.messages) == 1
        message = recorder.messages[0]
        assert message["type"] == "archive"
        assert message["models"] == sources
        assert isinstance(message["_ts_epoch"], (int, float))
    finally:
        for key in sources:
            st._archived_model_keys.pop(key, None)
        db.clear_deferred_archives()
        config.reload_config()


def test_p22_both_archive_owners_use_the_shared_announcement():
    """Auto-archive and the retry cannot drift to a second message shape."""
    auto_src = inspect.getsource(scheduler.apply_auto_archive)
    loop_src = inspect.getsource(scheduler.scheduler)
    assert "_announce_archived" in auto_src
    assert "_announce_archived(await db.retry_deferred_archives())" in loop_src
    assert '"type": "archive"' not in auto_src


# ── P2-3: a reload's archived: false wins over an in-flight retry ─────────


def test_p23_reload_unarchive_cannot_lose_to_an_in_flight_retry(
    fresh_db, monkeypatch
):
    model = "R11::race"
    config.reload_config()
    try:
        _install_single_model_registry(model, archived=True)
        st.model_cache[model] = make_cache_entry(status="error")
        st.running_tests.add(model)
        assert asyncio.run(config.apply_db_changes({"added": [], "removed": []}))
        assert db._deferred_archives.get(model) == "manual"
        st.running_tests.discard(model)

        # The operator removes archived: true while the retry is in flight.
        _install_single_model_registry(model, archived=False)

        reached = threading.Event()
        release = threading.Event()
        real_prune = db.prune_trailing_failures_and_set_archived

        def gated_prune(keys, source):
            reached.set()
            assert release.wait(10), "the test never released the archive prune"
            return real_prune(keys, source)

        monkeypatch.setattr(db, "prune_trailing_failures_and_set_archived", gated_prune)

        async def race():
            retry_task = asyncio.create_task(db.retry_deferred_archives())
            # The retry holds the intent lock and is parked inside the prune.
            assert await asyncio.to_thread(reached.wait, 10), (
                "the retry never reached the prune"
            )
            reload_task = asyncio.create_task(
                config.apply_db_changes({"added": [], "removed": []})
            )
            # Give the reload time to reach the serialization point, then let
            # the retry commit; the reload's unarchive must be the last word.
            await asyncio.sleep(0.25)
            release.set()
            return await retry_task, await reload_task

        retried, reloaded = asyncio.run(race())

        assert reloaded is True
        assert retried == {model: "manual"}
        assert db.load_all_archived() == {}
        assert model not in st._archived_model_keys
        assert model not in db._deferred_archives
    finally:
        st.running_tests.discard(model)
        st._archived_model_keys.pop(model, None)
        db.clear_deferred_archives()
        config.reload_config()


def test_p23_generation_change_drops_instead_of_re_deferring(
    fresh_db, monkeypatch
):
    """A withdrawn intent is dropped even when the retry's prune failed."""
    model = "R11::withdrawn"
    config.reload_config()
    try:
        _install_single_model_registry(model, archived=True)
        db.defer_archives({model}, "manual")

        reached = threading.Event()
        release = threading.Event()

        def failing_prune(keys, source):
            reached.set()
            assert release.wait(10), "the test never released the archive prune"
            raise sqlite3.OperationalError("prune failed for the test")

        monkeypatch.setattr(db, "prune_trailing_failures_and_set_archived", failing_prune)
        outcome = {}

        def retry():
            outcome["retried"] = asyncio.run(db.retry_deferred_archives())

        worker = threading.Thread(target=retry)
        worker.start()
        assert reached.wait(10), "the retry never reached the prune"
        # A clear outside the intent lock: the retry must drop its keys, not
        # re-defer the directive the clear just withdrew.
        db.clear_deferred_archives()
        release.set()
        worker.join(10)

        assert not worker.is_alive()
        assert outcome["retried"] == {}
        assert db.load_all_archived() == {}
        assert model not in db._deferred_archives
        assert model not in st._archived_model_keys
    finally:
        st._archived_model_keys.pop(model, None)
        db.clear_deferred_archives()
        config.reload_config()


# ── P3-1: a failed init closes the lifecycle ──────────────────────────────


def test_p31_failed_init_must_close_the_lifecycle(tmp_path):
    path = tmp_path / "refused.db"
    db.close()
    db.init(path)
    db.close()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) "
            "VALUES (999, 'from-a-newer-release', 0)"
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="999"):
        db.init(path)

    assert db._closed is True, "a refused boot left the lifecycle flag open"
    assert db._write_conn is None
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        db._read_conn()
    assert path.exists()

    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            (tmp_path / f"refused.db{suffix}").unlink()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        db.get_model_history("R11::gone", 5)
    assert not path.exists(), "a read after a refused init recreated the database"
    db.close()


# ── P3-2: future-schema refusal happens before any layout rewrite ─────────


def test_p32_future_schema_refusal_must_not_rewrite_the_layout(tmp_path):
    path = tmp_path / "future-layout.db"
    db.close()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA page_size = 4096")
        conn.execute("PRAGMA auto_vacuum = 0")
        conn.execute(
            "CREATE TABLE schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT, applied_at REAL)"
        )
        conn.execute(
            "INSERT INTO schema_migrations VALUES (999, 'from-a-newer-release', 0)"
        )
        conn.commit()
        assert conn.execute("PRAGMA page_size").fetchone()[0] == 4096
    finally:
        conn.close()

    with pytest.raises(RuntimeError) as excinfo:
        db.init(path)
    message = str(excinfo.value)
    assert "999" in message and "newer release" in message
    assert "not a usable SQLite" not in message and "moved or removed" not in message
    assert db._write_conn is None

    conn = sqlite3.connect(str(path))
    try:
        # The newer database was refused untouched: the pre-fix boot VACUUMed
        # it to this build's 16384/INCREMENTAL layout first.
        assert conn.execute("PRAGMA page_size").fetchone()[0] == 4096
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    finally:
        conn.close()
    db.close()


# ── P3-3: cleanup's cache snapshot must hold the history lock ─────────────


def test_p33_delete_old_results_snapshots_under_the_history_lock(
        fresh_db, monkeypatch):
    class Guarded(dict):
        """Record whether the purge iterates this mapping under the lock.

        The scheduler's queue-time stamp is still taken on the event loop, but
        a queued purge also snapshots the cache after its commit so a late
        cache-only adoption is reconciled (A-NEW-2/A-NEW-3). That worker-side
        copy is the only allowed traversal, and it must hold
        ``_cache_history_lock``.
        """

        def items(self):
            seen["locked"] = db._cache_history_lock.locked()
            return super().items()

    plain = {f"R11::m{i}": make_cache_entry(status="online") for i in range(10)}
    stamp = {mk: (entry.get("first_ts_epoch"), entry.get("_write_seq"))
             for mk, entry in plain.items()}
    seen: dict[str, bool] = {}
    monkeypatch.setattr(db, "model_cache", Guarded(plain))
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    now = time.time()
    db.insert_result("R11::m0", _record(now - 100, request_id="snapshot-old"))
    db.commit()

    assert _purge(now, stamp) == 1
    assert seen == {"locked": True}, seen


# ── P3-4: a completion newer than the purge snapshot is not lost ─────────


@pytest.mark.parametrize("kind", ["audit", "probe"])
def test_p34_a_completion_after_the_snapshot_survives(fresh_db, monkeypatch, kind):
    model = f"R11::{kind}"
    is_audit = kind == "audit"
    result_key = "last_audit_result" if is_audit else "last_probe_result"
    epoch_key = "last_audit_epoch" if is_audit else "last_probe_epoch"
    latest_fn = "get_latest_audit_results" if is_audit else "get_latest_probe_results"
    now = time.time()
    real_latest = getattr(db_probe, latest_fn)
    ready = threading.Event()
    release = threading.Event()

    def gated_latest():
        snapshot = real_latest()
        ready.set()
        assert release.wait(10), "the test never released the projection read"
        return snapshot

    monkeypatch.setattr(db_probe, latest_fn, gated_latest)
    st.model_cache[model] = make_cache_entry(**{
        result_key: {"ts_epoch": now - 100, "request_id": "old"},
        epoch_key: now - 100,
    })
    outcome = {}

    def run():
        outcome["changed"] = _refresh(kind, now - 50, {model})

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert ready.wait(10), "the projection never read the durable snapshot"
        # The run completes on the event loop after the snapshot was read.
        entry = st.model_cache[model]
        entry[result_key] = {"ts_epoch": now, "request_id": "just-finished"}
        entry[epoch_key] = now
    finally:
        release.set()
        worker.join(10)

    assert not worker.is_alive()
    assert outcome["changed"] is False
    assert entry[result_key]["request_id"] == "just-finished"
    assert entry[epoch_key] == pytest.approx(now, abs=1)


@pytest.mark.parametrize("kind", ["audit", "probe"])
def test_p34_projection_branches(fresh_db, monkeypatch, kind):
    """The one rule's four outcomes, including the ``row is None`` branch."""
    now = time.time()
    is_audit = kind == "audit"
    result_key = "last_audit_result" if is_audit else "last_probe_result"
    epoch_key = "last_audit_epoch" if is_audit else "last_probe_epoch"
    latest_fn = "get_latest_audit_results" if is_audit else "get_latest_probe_results"
    model = f"R11::{kind}"
    cutoff = now - 50

    cases = [
        # (name, latest row ts, cached ts, expected request id)
        ("older durable row must not replace a newer cached run",
         now - 10, now, "cached"),
        ("newer durable row is adopted", now - 10, now - 100, f"r{now - 10}"),
        ("a completion after a purge that left no row survives",
         None, now, "cached"),
        ("a cached slot older than the cutoff is cleared", None, now - 100, None),
    ]
    for name, row_ts, cached_ts, expected in cases:
        row = (
            None if row_ts is None
            else {"ts_epoch": row_ts, "request_id": f"r{row_ts}"}
        )
        monkeypatch.setattr(db_probe, latest_fn, lambda row=row: (
            {} if row is None else {model: row}
        ))
        st.model_cache[model] = make_cache_entry(**{
            result_key: {"ts_epoch": cached_ts, "request_id": "cached"},
            epoch_key: cached_ts,
        })
        _refresh(kind, cutoff, {model})
        entry = st.model_cache[model]
        value = entry[result_key]
        actual = value.get("request_id") if value else None
        assert actual == expected, f"{kind}: {name} -> {actual!r}, want {expected!r}"
        assert (entry[epoch_key] is None) == (expected is None)
