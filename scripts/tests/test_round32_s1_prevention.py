"""Round-32 S1 prevention: heavy reads, reconcile scope, cold-state adoption.

Every case here fails on the round-31 tree for the mechanism it names and
passes once the round-32 fixes land:

* S1-1: the container reserve prices exactly the gate's admitted chart count
  (one), so a second wide read answers the shared 503 instead of holding a
  second unpriced decode.
* S1-2: a timeline page streams its chunk through the one decoder, inserts at
  most the page limit into the temp table, and a page whose chunk advertises a
  byte-cap decode takes the shared heavy-operation owner.
* S1-3/N1: a normal boot reconcile does not decode retained unserved models and
  keeps their durable row unchanged; a served model's persisted uptime survives
  a cold-window refusal while a genuinely empty model still clears.
* S1-4: the hot refill reads and merges one model at a time.
* S1-5: an add-only reload adopts the retained state/history before the entry
  is served.
* S1-6: one legal 20k fold encode/verify fits the single-chart term, including
  in the same database as the accepted-max history and cache.
* S8-F1/F2: the startup call sites and all five last-result loaders are scoped
  to the served registry.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import _cold_helpers as h
import pytest
from _registry_fixtures import register_models
from test_history_budget_rss import _worst_record, memory_test

from backend import cold_db, coldstore, config, config_validation, db
from backend import state as st
from backend.metrics import make_cache_entry

ROOT = Path(__file__).resolve().parents[2]
DAY = 86_400.0
CONTAINER_MIB = 512


# ── fixtures/helpers ────────────────────────────────────────────────────────


def _models_doc(model_id: str, provider: str = "Alpha") -> dict:
    return {
        "providers": [{
            "name": provider,
            "api_url": "https://alpha.invalid/v1",
            "api_key": "test",
            "models": [{"id": model_id, "name": model_id}],
        }],
    }


def _chunk_rows(key: str, count: int, start: float, *,
                test_type: str = "health", text: bool = False,
                step: float = 60.0) -> list[dict]:
    rows = []
    for index in range(count):
        row = h.record(start + index * step, test_type=test_type)
        row.update(id=index + 1, model_key=key, provider="P")
        if text:
            row["error"] = "\U0001f600" * 128   # 512 UTF-8 bytes
            row["request_id"] = "\U0001f600" * 64  # 256 UTF-8 bytes
        rows.append(row)
    return rows


def _store_chunk(key: str, rows: list[dict], start: float, *,
                 test_type: str | None = None, period: int = 86_400,
                 codec: str = "zlib") -> dict:
    test_type = test_type or rows[0]["test_type"]
    with db._ReadConn() as conn:
        columns = cold_db.cold_columns(conn)
    chunk = coldstore.encode_rows(
        rows, key, test_type, columns=columns, codec=codec, level=1)
    chunk["period_start"] = start
    chunk["period_seconds"] = period
    with db._write_lock:
        db._write_conn.execute(coldstore._INSERT_SQL, coldstore._insert_params(chunk))
        db.commit()
    return chunk


def _state_row(key: str, **fields) -> dict:
    row = {
        "status": "online",
        "degraded_source": None,
        "uptime_pct": 99.9,
        "first_ts_epoch": 1_700_000_000.0,
        "last_result_id": 1,
        "total_tests": 1,
        "total_success": 1,
        "write_seq": 1,
    }
    row.update(fields)
    db.upsert_model_state(key, row)
    db.commit()
    return row


def _stored_state(key: str) -> dict:
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT status, degraded_source, uptime_pct, first_ts_epoch, "
            "last_result_id, total_tests, total_success FROM model_state "
            "WHERE model_key = ?", (key,),
        ).fetchone()
    return dict(row) if row is not None else {}


class _DecodeSpy:
    def __init__(self, monkeypatch):
        self.models: list[str] = []
        self.calls = 0
        real = coldstore.decode_chunk_iter

        def spy(meta, columns):
            self.calls += 1
            self.models.append(meta["model_key"])
            return real(meta, columns)

        monkeypatch.setattr(coldstore, "decode_chunk_iter", spy)


# ── S1-1: one reserve, one admitted chart ──────────────────────────────────


def test_the_chart_reserve_is_derived_from_the_gate_constant(monkeypatch):
    """The reservation multiplies the gate's own concurrency, not a copy."""
    assert st.WINDOW_READ_CONCURRENCY == 1
    assert config_validation._history_reserved_mib(64) == (
        config_validation._HISTORY_BASELINE_MIB
        + config_validation._HISTORY_MAX_CHART_MIB
        + config_validation._HISTORY_MAX_ADOPT_MIB + 64)
    cap = 720
    assert config_validation._history_worst_model_limit(cap, 64, 512) == 55
    assert config_validation._history_worst_model_limit(cap, 64, 1024) == 310

    # Two admitted charts must lower the same bound; if the term were a copied
    # literal, monkeypatching the gate would not move it.
    monkeypatch.setattr(st, "WINDOW_READ_CONCURRENCY", 2)
    assert config_validation._history_reserved_mib(64) == (
        176 + 2 * 89 + config_validation._HISTORY_MAX_ADOPT_MIB + 64)
    assert config_validation._history_worst_model_limit(cap, 64, 512) == 11


def test_the_accepted_max_prices_every_admitted_chart():
    """The shipped 55-model document still fits one chart, not two."""
    cap = 720
    fits = config_validation._history_worst_model_limit(cap, 64, 512)
    reserved = (
        config_validation._history_reserved_mib(64)
        + fits * cap * config_validation._HISTORY_WORST_RECORD_BYTES / 2**20)
    assert reserved <= 512, reserved
    second_chart = reserved + config_validation._HISTORY_MAX_CHART_MIB
    assert second_chart > 512, (
        "the gate's own reserve must be the only chart term; a second chart "
        f"would reserve {second_chart:.2f} MiB")


# ── S1-2: paged reads stream, page-limit, and take the heavy owner ────────


def test_a_paged_read_streams_the_chunk_instead_of_materializing_it(
        fresh_db, monkeypatch):
    config.reload_config()
    key, start = "Ghost::page", float(int(time.time()) - 10_000)
    _store_chunk(key, _chunk_rows(key, 200, start), start)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a paged read used the whole-chunk list decoder")

    monkeypatch.setattr(coldstore, "decode_chunk", forbidden)
    page = db.get_model_history(key, 50, sort="-time")
    assert len(page) == 50
    assert [row["ts_epoch"] for row in page] == sorted(
        (row["ts_epoch"] for row in page), reverse=True)


def test_the_paged_insert_stops_at_the_page_limit(fresh_db):
    """A 50-row page writes 50 temp rows, not the whole 200-row chunk."""
    config.reload_config()
    key, start = "Ghost::page-rows", float(int(time.time()) - 10_000)
    _store_chunk(key, _chunk_rows(key, 200, start), start)
    until = start + 20_000
    with db._ReadConn() as conn:
        chunks = coldstore.overlapping_chunks(conn, cold_db.COLD_KIND,
                                              model_key=key)
        where = "model_key = ? AND ts_epoch <= ?"
        params = (key, until)
        assert cold_db._fill_cold_rows(
            conn, chunks, (where, params, 50), oldest_first=False,
            window_until=until, finals_only=True)
        held = conn.execute(
            "SELECT COUNT(*) FROM temp.cold_rows").fetchone()[0]
    assert held == 50, f"a 50-row page inserted {held} temp rows"


def test_a_byte_cap_page_takes_the_heavy_operation_owner(
        fresh_db, monkeypatch):
    """A page over state.MAX_PAGE_DECODE_BYTES serializes with the cold fold.

    The shared single model-read worker already serializes pages with each
    other and with charts; only a byte-cap page additionally takes the fold
    and chart owner, so its large decode cannot stack with a fold transient.
    """
    config.reload_config()
    heavy_key, small_key = "Ghost::heavy-page", "Ghost::small-page"
    now = time.time()
    heavy_start = float(int((now - 200_000) // DAY) * DAY)
    small_start = float(int((now - 5_000) // DAY) * DAY)
    _store_chunk(heavy_key,
                 _chunk_rows(heavy_key, 2_000, heavy_start + 60, step=40.0),
                 heavy_start, period=DAY)
    _store_chunk(small_key, _chunk_rows(small_key, 40, small_start + 60),
                 small_start, period=DAY)

    acquisitions: list[str] = []

    class _Recorder:
        def __init__(self, key):
            self.key = key

        def __enter__(self):
            acquisitions.append(self.key)

        def __exit__(self, *exc):
            return False

    real = cold_db.heavy_chunk_operation
    monkeypatch.setattr(
        cold_db, "heavy_chunk_operation", lambda: _Recorder("page"))
    try:
        assert len(db.get_model_history(heavy_key, 10, sort="-time")) == 10
        assert acquisitions, "the byte-cap page never took the heavy owner"
        acquisitions.clear()
        assert len(db.get_model_history(small_key, 10, sort="-time")) == 10
        assert acquisitions == [], (
            "the shared single model-read worker already serializes a small "
            "daily page; it must not also take the fold/chart owner")
    finally:
        monkeypatch.setattr(cold_db, "heavy_chunk_operation", real)


def test_the_page_plan_uses_the_decoded_ceiling_not_the_compressed_size():
    heavy = {"row_count": 20_000, "decode_row_cap": 20_000,
             "min_ts": 0.0, "max_ts": 1.0}
    small = {"row_count": 100, "decode_row_cap": 100,
             "min_ts": 0.0, "max_ts": 1.0}
    assert cold_db._chunk_needs_heavy_admission(heavy)
    assert not cold_db._chunk_needs_heavy_admission(small)


def test_the_cold_fold_takes_the_shared_heavy_operation(fresh_db, monkeypatch):
    config.reload_config()
    h.configure(monkeypatch, window=30 * DAY, batch=4)
    start = float(int((time.time() - 40 * DAY) // DAY) * DAY)
    h.seed({"Ghost::fold-gate": [h.record(start + 60 * i) for i in range(5)]})
    acquisitions: list[int] = []
    real = cold_db.heavy_chunk_operation

    class _Recorder:
        def __enter__(self):
            acquisitions.append(1)

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cold_db, "heavy_chunk_operation", lambda: _Recorder())
    try:
        assert h.fold()["rows"] == 5
    finally:
        monkeypatch.setattr(cold_db, "heavy_chunk_operation", real)
    assert acquisitions, "the fold encoded without the heavy owner"


# ── S1-3/N1: reconcile scope and persisted uptime ─────────────────────────


def test_reconcile_does_not_decode_unregistered_models(fresh_db, monkeypatch):
    """A removed model's retained row is not re-derived, but repair still works."""
    config.reload_config()
    key = "Ghost::gone"
    start = float(int((time.time() - 40 * DAY) // DAY) * DAY)
    _store_chunk(key, _chunk_rows(key, 20, start), start)
    before = _state_row(key, status="degraded", degraded_source="benchmark",
                        uptime_pct=88.8, first_ts_epoch=start,
                        last_result_id=20, total_tests=20, total_success=19)
    spy = _DecodeSpy(monkeypatch)
    db.reconcile_model_state()
    assert key not in spy.models, (
        f"normal reconcile decoded retained {key}: {sorted(set(spy.models))}")
    assert _stored_state(key) == {
        field: before[field] for field in (
            "status", "degraded_source", "uptime_pct", "first_ts_epoch",
            "last_result_id", "total_tests", "total_success")
    }, "a retained row must survive the normal reconcile byte-for-byte"

    # Scoping must not turn the documented state-less repair case into a skip:
    # a served key with results but no row is still created by the same pass.
    served = "Served::repair"
    register_models(served)
    now = time.time()
    for index in range(3):
        db.insert_result(served, db._normalized_record(dict(
            h.record(now - 180 + index * 60), model_key=served)))
    db.commit()
    db.reconcile_model_state()
    state = _stored_state(served)
    assert state["status"] == "online", state
    assert state["total_tests"] == 3, state

    # full=True remains the operator repair that walks every retained key.
    db.reconcile_model_state(full=True)
    assert key in spy.models, "full=True must remain the operator repair"


def test_a_refused_uptime_window_keeps_the_persisted_value(
        fresh_db, monkeypatch):
    """N1: a legal near-cap chunk is refused, not "no rows"."""
    config.reload_config()
    key = "Served::uptime"
    register_models(key)
    now = time.time()
    start = float(int(now // DAY) * DAY)
    rows = _chunk_rows(key, 6_000, start + 60, step=0.4)
    _store_chunk(key, rows, start, period=DAY)
    before = _state_row(key, uptime_pct=99.9, first_ts_epoch=rows[0]["ts_epoch"],
                        last_result_id=6_000, total_tests=6_000,
                        total_success=6_000)
    with db._ReadConn() as conn:
        value, refused = db._uptime_pct_state(key, conn=conn)
    assert refused is True, "the legal near-cap window was not refused"
    assert value is None, "the raw fallback should undercount to no rows"
    db.reconcile_model_state()
    after = _stored_state(key)
    assert after["uptime_pct"] == before["uptime_pct"], (
        "reconcile cleared a served model's persisted uptime on a refusal")
    assert after["status"] == before["status"]

    # "No rows" is still a clear: the refusal signal must not keep a stale
    # value forever on a genuinely empty model.
    empty = "Served::empty"
    register_models(empty)
    _state_row(empty, uptime_pct=99.9, first_ts_epoch=1_700_000_000.0,
               last_result_id=1)
    db.reconcile_model_state()
    assert _stored_state(empty)["uptime_pct"] is None


# ── S1-4: per-model refill ─────────────────────────────────────────────────


def test_the_refill_does_not_hold_the_fleet_snapshot(fresh_db, monkeypatch):
    """Only one model's new window may be live before its merge."""
    config.reload_config()
    now = time.time()
    st.model_cache.clear()
    keys = [f"P::refill-{index}" for index in range(3)]
    for key in keys:
        entry = make_cache_entry(status="online", first_ts_epoch=now - 3 * DAY)
        entry["recent_history"] = [
            {"ts_epoch": now - (720 - i) * 240, "test_type": "benchmark",
             "available": True, "success": True, "degraded": False,
             "tps": 50.0, "ttft_ms": 100.0}
            for i in range(720)]
        st.model_cache[key] = entry

    live = {"records": 0, "peak": 0}
    calls: list[str] = []

    def loader(model_key):
        calls.append(model_key)
        records = [
            {"ts_epoch": now - (1080 - i) * 200, "test_type": "benchmark",
             "available": True, "success": True, "degraded": False,
             "tps": 60.0, "ttft_ms": 90.0}
            for i in range(1080)]
        live["records"] += len(records)
        live["peak"] = max(live["peak"], live["records"])
        return records

    real_merge = db.merge_recent_history

    def merge(entry, records):
        live["records"] -= len(records)
        return real_merge(entry, records)

    monkeypatch.setattr(db, "load_recent_history_for_model", loader)
    monkeypatch.setattr(db, "merge_recent_history", merge)
    monkeypatch.setattr(st.c, "recent_history_seconds", 3 * DAY)
    try:
        assert asyncio.run(config._refill_cached_history()) is not None
    finally:
        monkeypatch.setattr(db, "merge_recent_history", real_merge)
    assert sorted(calls) == sorted(keys), calls
    assert live["records"] == 0, "the merge did not release the new window"
    assert live["peak"] <= 1080, (
        f"the refill held {live['peak']} new records before merging one model")


def test_the_refill_keeps_the_retry_none_contract(fresh_db, monkeypatch):
    """A read failure still returns None instead of a partial cache."""
    config.reload_config()
    st.model_cache.clear()
    st.model_cache["P::one"] = make_cache_entry(status="online")

    def boom(_key):
        raise sqlite3.OperationalError("database is busy")

    monkeypatch.setattr(db, "load_recent_history_for_model", boom)
    assert asyncio.run(config._refill_cached_history()) is None


# ── S1-5: a hot-added model adopts its durable projection ────────────────


def test_a_hot_added_model_adopts_its_retained_history(fresh_db, monkeypatch):
    config.reload_config()
    key = "Alpha::readded"
    now = time.time()
    for index in range(5):
        db.insert_result(key, db._normalized_record(dict(
            h.record(now - (5 - index) * 60), model_key=key)))
    db.commit()
    _state_row(key, status="online", first_ts_epoch=now - 300,
               uptime_pct=97.5, last_result_id=5, total_tests=5,
               total_success=5, write_seq=5)

    hot_models = _models_doc("readded")
    real_load = config._load_yaml

    def fake_load(name, *, required=True):
        if name == "models.yaml":
            return copy.deepcopy(hot_models)
        return real_load(name, required=required)

    import backend.model_info as model_info

    async def no_fetch(_keys):
        return None

    monkeypatch.setattr(model_info, "fetch_model_info_for_keys", no_fetch)
    with monkeypatch.context() as scoped:
        scoped.setattr(config, "_load_yaml", fake_load)
        result = config.reload_config()
    try:
        assert key in result["added"], result
        assert asyncio.run(config.apply_db_changes(result)) is True
        entry = st.model_cache[key]
        assert len(entry["recent_history"]) == 5, (
            "a hot-added model displays no retained history until its first write")
        assert entry["first_ts_epoch"] is not None
        assert entry["status"] == "online"
        assert entry["uptime_pct"] == 97.5
    finally:
        config.reload_config()
        st.model_cache.pop(key, None)


def test_a_hot_added_model_without_state_still_loads_history(
        fresh_db, monkeypatch):
    """The retained window is adopted even when the state row is absent."""
    config.reload_config()
    key = "Alpha::no-state"
    now = time.time()
    for index in range(4):
        db.insert_result(key, db._normalized_record(dict(
            h.record(now - 240 + index * 60), model_key=key)))
    db.commit()

    hot_models = _models_doc("no-state")
    real_load = config._load_yaml

    def fake_load(name, *, required=True):
        if name == "models.yaml":
            return copy.deepcopy(hot_models)
        return real_load(name, required=required)

    import backend.model_info as model_info

    async def no_fetch(_keys):
        return None

    monkeypatch.setattr(model_info, "fetch_model_info_for_keys", no_fetch)
    with monkeypatch.context() as scoped:
        scoped.setattr(config, "_load_yaml", fake_load)
        result = config.reload_config()
    try:
        assert asyncio.run(config.apply_db_changes(result)) is True
        assert len(st.model_cache[key]["recent_history"]) == 4
    finally:
        config.reload_config()
        st.model_cache.pop(key, None)


# ── S1-6: the fold transient fits the single-chart term ───────────────────


def _run_child(script: str, *args: str) -> dict:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{ROOT}{os.pathsep}{existing}" if existing else str(ROOT)
    result = subprocess.run(
        [sys.executable, str(Path(__file__).with_name(script)), *args],
        capture_output=True, text=True, env=env, timeout=300,
    )
    assert result.returncode == 0, (
        f"{script} failed:\n{result.stdout}\n{result.stderr}")
    for line in result.stdout.splitlines():
        if line.startswith(("FOLD ", "SAMEDB ")):
            return json.loads(line.split(" ", 1)[1])
    raise AssertionError(f"{script} printed no measurement:\n{result.stdout}")


@memory_test
def test_one_fold_encode_fits_the_per_operation_reserve(tmp_path):
    measured = _run_child("_s1_fold_child.py", str(tmp_path / "fold.db"))
    assert measured["rows"] == 20_000
    assert measured["delta_mib"] <= config_validation._HISTORY_MAX_CHART_MIB, (
        f"one fold encode added {measured['delta_mib']} MiB VmHWM over the "
        f"{config_validation._HISTORY_MAX_CHART_MIB} MiB per-operation reserve")


def _seed_same_db(path: Path) -> None:
    """93 x 704 worst-text history plus one legal 20k raw fold source."""
    config.reload_config()
    db.init(path)
    now = time.time()
    try:
        with db._write_lock, db._write_transaction():
            for model in range(93):
                key = f"P::hist-{model:03d}"
                for index in range(704):
                    record = _worst_record(index, model, 704, now)
                    record["model_key"] = key
                    record["ts_epoch"] = now - (704 - index) * 240.0
                    db.insert_result(key, db._normalized_record(record))
            start = float(int((now - 40 * DAY) // DAY) * DAY)
            for index in range(20_000):
                record = _worst_record(index, 0, 20_000, now)
                record["model_key"] = "P::foldlive"
                record["ts_epoch"] = start + index * 4
                db.insert_result("P::foldlive", db._normalized_record(record))
        db.commit()
    finally:
        db.close()


@pytest.fixture(scope="module")
def same_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("s1-same-db") / "same.db"
    _seed_same_db(path)
    return path


@memory_test
def test_the_same_database_fold_fits_the_container(same_db):
    """Accepted-max history + 64 MiB cache + one legal fold in one file."""
    measured = _run_child("_s1_fold_same_db_child.py", str(same_db))
    assert measured["history_records"] >= 93 * 700
    assert measured["cache_mib"] >= 60
    assert measured["fold_rows"] == 20_000
    assert measured["peak_mib"] <= CONTAINER_MIB, measured
    assert measured["delta_mib"] <= config_validation._HISTORY_MAX_CHART_MIB, (
        measured)


# ── S8-F1/F2: startup wiring and every sibling loader is scoped ───────────

_SERVED_LOADERS = (
    "load_all_last_results",
    "load_all_last_benchmark_results",
    "load_all_last_successful_benchmarks",
    "load_all_last_health_results",
    "load_all_last_successful_health_results",
)


@pytest.mark.parametrize("loader_name", _SERVED_LOADERS)
def test_every_last_result_loader_reads_only_served_models(
        fresh_db, loader_name):
    config.reload_config()
    live = "Served::live"
    gone = [f"Served::gone-{index}" for index in range(3)]
    now = time.time()
    for key in [live, *gone]:
        for index, test_type in enumerate(("benchmark", "health")):
            db.insert_result(key, db._normalized_record(dict(
                h.record(now - 120 + index * 60, test_type=test_type),
                model_key=key)))
    db.commit()
    loader = getattr(db, loader_name)
    result = loader(model_keys={live})
    assert set(result) == {live}, sorted(result)


def test_the_startup_call_sites_scope_every_loader(fresh_db, monkeypatch):
    """A one-line unscoped boot must fail this test, not pass 84 others."""
    import backend.main as main
    import backend.model_info as model_info

    config.reload_config()
    served_keys = {entry["id"] for entry in st.model_registry if entry.get("id")}
    assert served_keys, "the tracked config must serve at least one model"
    live = sorted(served_keys)[0]
    ghost = "Ghost::retained-startup"
    now = time.time()
    for key in (live, ghost):
        for index in range(4):
            db.insert_result(key, db._normalized_record(dict(
                h.record(now - 240 + index * 60), model_key=key)))
        db.upsert_model_state(key, {
            "status": "online", "uptime_pct": 99.0,
            "first_ts_epoch": now - 300, "last_result_id": 4,
            "total_tests": 4, "total_success": 4, "write_seq": 4,
        })
    db.commit()
    path = db._db_path
    db.close()
    monkeypatch.setattr(db, "SQLITE_PATH", path)

    calls: dict[str, object] = {}
    returned: dict[str, set] = {}
    for name in (*_SERVED_LOADERS, "load_all_recent_history"):
        real = getattr(db, name)

        def spy(*args, __real=real, __name=name, **kwargs):
            calls[__name] = kwargs.get("model_keys")
            result = __real(*args, **kwargs)
            returned[__name] = set(result)
            return result

        monkeypatch.setattr(db, name, spy)

    async def no_fetch(_keys):
        return None

    monkeypatch.setattr(model_info, "fetch_model_info_for_keys", no_fetch)

    async def run():
        await main._startup()
        try:
            assert set(st.model_cache) == served_keys, (
                "startup published a retained key into model_cache")
            assert ghost not in st.model_cache
        finally:
            await main._shutdown()

    asyncio.run(run())
    for name in (*_SERVED_LOADERS, "load_all_recent_history"):
        assert calls.get(name) == served_keys, (
            f"{name} was called with {calls.get(name)!r}, not the served set")
        assert returned[name] <= served_keys, (
            f"{name} returned retained keys: {sorted(returned[name] - served_keys)}")
