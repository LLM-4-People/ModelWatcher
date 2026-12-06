"""Round-33 S1 prevention: one model-read worker, cursor, adoption, grammar.

Every case fails on the v1.2.8 tree for the mechanism named in its docstring
and passes once the round-33 S1 fixes land:

* S1-1/R1: every single-model builder runs on one shared worker whose width is
  ``state.WINDOW_READ_CONCURRENCY``; the accepted-max reserve still prices
  exactly those workers, so pages and charts cannot stack allocator arenas.
* S1-2: a lone ``before`` cursor is strict in the paged bridge, matching SQL.
* S1-3: a re-created entry adopts every last-result slot, and a state-less
  entry adopts the boot replay's all-time start via the reconcile owner.
* S1-4: the streamed decoder enforces the outer-object and rows-array grammar.
* S1-5: the straddler rewrite takes the shared heavy owner.
* S1-6: the decoded-byte estimate is clamped to the decoder's absolute cap.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path

import _cold_helpers as h
import pytest
from fastapi.testclient import TestClient

from backend import cold_db, coldstore, config, config_validation, db, routes, stats
from backend import state as st
from backend.main import app
from backend.metrics import make_cache_entry

ROOT = Path(__file__).resolve().parents[2]
DAY = 86_400.0
BASE = 1_000_000.0


# ── helpers ────────────────────────────────────────────────────────────────


def _models_doc(model_id: str) -> dict:
    return {"providers": [{"name": "Alpha", "api_url": "https://alpha.invalid/v1",
                           "api_key": "test",
                           "models": [{"id": model_id, "name": model_id}]}]}


def _hot_reload(monkeypatch, model_id: str):
    hot = _models_doc(model_id)
    real = config._load_yaml

    def fake_load(name, *, required=True):
        if name == "models.yaml":
            return hot
        return real(name, required=required)

    import backend.model_info as model_info

    async def no_fetch(_keys):
        return None

    monkeypatch.setattr(model_info, "fetch_model_info_for_keys", no_fetch)
    with monkeypatch.context() as scoped:
        scoped.setattr(config, "_load_yaml", fake_load)
        result = config.reload_config()
    return asyncio.run(config.apply_db_changes(result))


def _chunk_rows(key: str, count: int, start: float, *,
                test_type: str = "health", step: float = 60.0) -> list[dict]:
    rows = []
    for index in range(count):
        row = h.record(start + index * step, test_type=test_type)
        row.update(id=index + 1, model_key=key, provider="P")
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
        db._write_conn.execute(coldstore._INSERT_SQL,
                               coldstore._insert_params(chunk))
        db.commit()
    return chunk


def _rebuild_payload(chunk: dict, raw: bytes) -> dict:
    meta = dict(chunk)
    meta["payload"] = zlib.compress(raw, 9)
    meta["payload_len"] = len(meta["payload"])
    meta["payload_sha256"] = hashlib.sha256(raw).digest()
    return meta


def _audit(path: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{ROOT}{os.pathsep}{existing}" if existing else str(ROOT)
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "util" / "verify_cold_store.py"),
         "--audit", "--db", str(path)],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=120,
    )


def _seed_audit_db(path: Path, mutate: str | None) -> None:
    config.reload_config()
    db.close()
    db.init(path)
    try:
        with db._ReadConn() as conn:
            columns = cold_db.cold_columns(conn)
        rows = _chunk_rows("P::audit", 3, BASE, test_type="benchmark",
                           step=1.0)
        chunk = coldstore.encode_rows(
            rows, "P::audit", "benchmark", columns=columns, codec="zlib", level=9)
        chunk["period_start"] = BASE
        chunk["period_seconds"] = 86_400
        if mutate is not None:
            raw = zlib.decompress(chunk["payload"])
            raw = {
                "trailing_garbage": raw + b"garbage",
                "trailing_nul": raw + b"\x00",
                "trailing_comma_rows": raw.replace(b"]}", b",]}", 1),
                "missing_comma_rows": raw.replace(b"],[", b"][", 1),
                "leading_comma_rows": raw.replace(b'"rows":[[', b'"rows":[,[', 1),
            }[mutate]
            chunk = _rebuild_payload(chunk, raw)
        with db._write_lock:
            db._write_conn.execute(coldstore._INSERT_SQL,
                                   coldstore._insert_params(chunk))
            db.commit()
    finally:
        db.close()


# ── S1-1/R1: one shared model-read worker ─────────────────────────────────


def test_the_shared_worker_width_is_the_gate_constant():
    """The executor and the reserve read the same concurrency owner."""
    executor = routes._model_read_executor()
    assert executor._max_workers == st.WINDOW_READ_CONCURRENCY
    assert config_validation._history_reserved_mib(64) == (
        config_validation._HISTORY_BASELINE_MIB
        + config_validation._HISTORY_MAX_CHART_MIB
        + config_validation._HISTORY_MAX_ADOPT_MIB + 64)
    assert config_validation._history_worst_model_limit(720, 64, 512) == 55


def test_a_page_and_a_chart_share_one_worker_and_never_overlap(monkeypatch):
    """One physical worker: page and chart thread ids match and time is disjoint."""
    monkeypatch.setattr(routes, "_window_reads", asyncio.Semaphore(1))
    workers = {}
    events = []

    def page():
        workers["page"] = threading.current_thread().name
        events.append(("page-enter", time.monotonic()))
        time.sleep(0.08)
        events.append(("page-exit", time.monotonic()))
        return {"ok": True}

    def chart():
        workers["chart"] = threading.current_thread().name
        events.append(("chart-enter", time.monotonic()))
        time.sleep(0.08)
        events.append(("chart-exit", time.monotonic()))
        return {"ok": True}

    async def scenario():
        await asyncio.gather(
            routes._run_model_read(page),
            routes._run_window_read(chart),
        )

    asyncio.run(scenario())
    assert workers["page"].startswith("mw-model-read")
    assert workers["page"] == workers["chart"]
    spans = dict(events)
    assert spans["page-exit"] <= spans["chart-enter"] or (
        spans["chart-exit"] <= spans["page-enter"])


def test_route_page_and_wide_chart_use_the_same_worker(monkeypatch):
    """The real /api/metrics dispatch sends both shapes to the shared worker."""
    now = time.time()
    key = "P::route-worker"
    st.model_cache[key] = make_cache_entry(
        first_ts_epoch=now - 3 * DAY,
        recent_history=[{**h.record(now - 60), "model_key": key}],
    )
    seen = {}

    def history(*_args, **_kwargs):
        seen["history"] = threading.current_thread().name
        return {"model_key": key, "history": [], "has_more": False}

    def chart(*_args, **_kwargs):
        seen["chart"] = threading.current_thread().name
        return {"model_key": key, "buckets": []}

    monkeypatch.setattr(routes, "build_history_response", history)
    monkeypatch.setattr(routes, "build_chart_response", chart)
    params = {"model": key}
    with TestClient(app) as client:
        page = client.get("/api/metrics", params={**params, "type": "history",
                                                   "sort": "time"})
        assert page.status_code == 200, page.text
        wide = client.get("/api/metrics", params={
            **params, "type": "modal", "since": now - 3 * DAY})
        assert wide.status_code == 200, wide.text
    assert seen["history"].startswith("mw-model-read")
    assert seen["history"] == seen["chart"]


def test_shutdown_model_reads_is_idempotent_and_recreatable():
    """A second lifespan gets a fresh pool; a repeated stop is harmless."""
    async def scenario():
        first = routes._model_read_executor()
        await routes.shutdown_model_reads()
        await routes.shutdown_model_reads()
        second = routes._model_read_executor()
        assert second is not first
        await routes.shutdown_model_reads()

    asyncio.run(scenario())


# ── S1-2: lone `before` cursor strictness ─────────────────────────────────


def _seed_cursor_chunks() -> None:
    rows = []
    for group in range(4):
        for member in range(3):
            row = h.record(BASE + group * 60.0, test_type="health")
            row.update(id=group * 3 + member + 1, model_key="P::cur",
                       provider="p")
            rows.append(row)
    _store_chunk("P::cur", rows, BASE - DAY, period=2 * DAY)
    zero = []
    for index in range(3):
        row = h.record(BASE + 120.0, test_type="health")
        row.update(id=200 + index, model_key="P::zero", provider="p")
        zero.append(row)
    for index in range(6):
        row = h.record(BASE + 180.0, test_type="health")
        row.update(id=100 + index, model_key="P::zero", provider="p")
        zero.append(row)
    _store_chunk("P::zero", zero, BASE - DAY, period=2 * DAY)
    for key in ("P::cur", "P::zero"):
        st.model_cache[key] = make_cache_entry(
            status="online", first_ts_epoch=BASE, recent_history=[])


def test_lone_before_descending_page_is_full(fresh_db):
    config.reload_config()
    _seed_cursor_chunks()
    rows = db.get_model_history("P::cur", 5, test_type="health",
                                before=BASE + 120.0, before_id=None,
                                sort="-time")
    assert len(rows) == 5
    assert all(row["ts_epoch"] < BASE + 120.0 for row in rows)


def test_lone_before_ascending_page_is_full(fresh_db):
    config.reload_config()
    _seed_cursor_chunks()
    rows = db.get_model_history("P::cur", 5, test_type="health",
                                before=BASE + 60.0, before_id=None,
                                sort="time")
    assert len(rows) == 5
    assert all(row["ts_epoch"] > BASE + 60.0 for row in rows)


def test_lone_before_route_reports_the_remaining_rows(fresh_db):
    config.reload_config()
    _seed_cursor_chunks()
    body = stats.build_history_response(
        "P::cur", before=BASE + 120.0, limit=5, test_type="health",
        sort="-time", before_id=None)
    assert len(body["history"]) == 5
    assert body["has_more"] is True


def test_equal_timestamp_lone_before_does_not_blank_the_page(fresh_db):
    config.reload_config()
    _seed_cursor_chunks()
    body = stats.build_history_response(
        "P::cur", before=BASE + 180.0, limit=5, test_type="health",
        sort="-time", before_id=None)
    assert len(body["history"]) == 5
    assert body["has_more"] is True


def test_equal_timestamp_rows_cannot_evict_older_rows(fresh_db):
    config.reload_config()
    _seed_cursor_chunks()
    body = stats.build_history_response(
        "P::zero", before=BASE + 180.0, limit=5, test_type="health",
        sort="-time", before_id=None)
    assert len(body["history"]) == 3
    assert body["has_more"] is False


def test_composite_cursor_walk_sees_every_row_once(fresh_db):
    config.reload_config()
    _seed_cursor_chunks()
    seen = []
    before = before_id = None
    for _ in range(20):
        rows = db.get_model_history(
            "P::cur", 3, test_type="health", before=before,
            before_id=before_id, sort="-time",
            columns=db._HISTORY_TABLE_COLS)
        if not rows:
            break
        seen.extend((row["ts_epoch"], row["row_id"]) for row in rows)
        before = rows[-1]["ts_epoch"]
        before_id = rows[-1]["row_id"]
    assert len(seen) == 12
    assert len(set(seen)) == 12


# ── S1-3: adoption slots and the boot replay ──────────────────────────────


def test_a_readded_model_adopts_every_last_result_slot(fresh_db, monkeypatch):
    config.reload_config()
    key = "Alpha::readded"
    now = time.time()
    rows = []
    for index in range(5):
        row = h.record(now - (5 - index) * 60, test_type="benchmark")
        rows.append({**row, "model_key": key})
    rows.append({**h.record(now - 240, test_type="health"),
                 "model_key": key, "request_id": "health-ok"})
    rows.append({**h.record(now - 30, test_type="health", available=False,
                            success=False),
                 "model_key": key, "error": "boom", "request_id": "health-bad",
                 "ttft_ms": 12.5})
    h.seed({key: rows})
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": now - 300,
        "uptime_pct": 97.5, "last_result_id": 7, "total_tests": 7,
        "total_success": 6, "write_seq": 5,
    })
    db.commit()
    boot_bench = db.load_all_last_benchmark_results(model_keys={key})[key]
    boot_success = db.load_all_last_successful_benchmarks(model_keys={key})[key]
    boot_health = db.load_all_last_health_results(model_keys={key})[key]
    boot_health_ok = db.load_all_last_successful_health_results(
        model_keys={key})[key]
    try:
        assert _hot_reload(monkeypatch, "readded") is True
        entry = st.model_cache[key]
        assert entry["last_test"] == boot_bench
        assert entry["last_benchmark_epoch"] == boot_bench["ts_epoch"]
        assert entry["last_success_test"] == boot_success
        assert entry["last_success_epoch"] == boot_success["ts_epoch"]
        assert entry["last_health_epoch"] == boot_health["ts_epoch"]
        assert entry["last_health_success"] is False
        assert entry["last_health_error"] == "boom"
        assert entry["last_health_ttft_ms"] == 12.5
        assert entry["last_health_request_id"] == "health-bad"
        assert entry["last_health_success_epoch"] == boot_health_ok["ts_epoch"]
        assert entry["recent_history"], "the retained window was not adopted"
    finally:
        config.reload_config()
        st.model_cache.pop(key, None)


def test_a_no_state_entry_adopts_the_all_time_data_start(fresh_db, monkeypatch):
    config.reload_config()
    key = "Alpha::old-data"
    now = time.time()
    h.seed({key: [h.record(now - (900 - index) * 300, test_type="health")
                  for index in range(900)]})
    with db._ReadConn() as conn:
        true_start = cold_db._data_start_epoch(conn, key)
    try:
        assert _hot_reload(monkeypatch, "old-data") is True
        entry = st.model_cache[key]
        assert entry["first_ts_epoch"] == true_start
        assert len(entry["recent_history"]) < 900
        plan = stats.plan_chart_read(key, None, None, "modal", "benchmark")
        assert plan is not None
        assert abs(plan.since - true_start) < 5
    finally:
        config.reload_config()
        st.model_cache.pop(key, None)


def test_a_no_state_entry_status_matches_the_boot_replay(fresh_db, monkeypatch):
    config.reload_config()
    key = "Alpha::degraded-order"
    now = time.time()
    h.seed({key: [
        h.record(now - 120, test_type="benchmark", degraded=True),
        h.record(now - 60, test_type="health", degraded=False),
    ]})
    with db._ReadConn() as conn:
        boot = db._replay_model_state(conn, key)
    try:
        assert _hot_reload(monkeypatch, "degraded-order") is True
        entry = st.model_cache[key]
        assert (entry["status"], entry["degraded_source"]) == boot[:2]
        assert entry["status"] == "degraded"
        assert entry["degraded_source"] == "benchmark"
        assert entry["total_tests"] == boot[3]
        assert entry["total_success"] == boot[4]
    finally:
        config.reload_config()
        st.model_cache.pop(key, None)


def test_the_one_key_loader_skips_fleet_discovery(fresh_db, monkeypatch):
    config.reload_config()
    key = "Alpha::one-key"
    now = time.time()
    h.seed({key: [h.record(now - 60)]})

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a one-key load ran the fleet discovery scan")

    monkeypatch.setattr(db, "_model_keys_with_results", forbidden)
    row = db.load_all_last_benchmark_results(model_keys={key})[key]
    assert row["model_key"] == key


# ── S1-4: strict outer-object and rows-array grammar ──────────────────────


@pytest.mark.parametrize("mutation", [
    "trailing_garbage", "trailing_nul", "trailing_comma_rows",
    "missing_comma_rows", "leading_comma_rows",
])
def test_the_streamed_decoder_refuses_every_grammar_mutation(fresh_db, mutation):
    config.reload_config()
    with db._ReadConn() as conn:
        columns = cold_db.cold_columns(conn)
    rows = _chunk_rows("P::grammar", 3, BASE, test_type="benchmark", step=1.0)
    chunk = coldstore.encode_rows(
        rows, "P::grammar", "benchmark", columns=columns, codec="zlib", level=9)
    raw = zlib.decompress(chunk["payload"])
    raw = {
        "trailing_garbage": raw + b"garbage",
        "trailing_nul": raw + b"\x00",
        "trailing_comma_rows": raw.replace(b"]}", b",]}", 1),
        "missing_comma_rows": raw.replace(b"],[", b"][", 1),
        "leading_comma_rows": raw.replace(b'"rows":[[', b'"rows":[,[', 1),
    }[mutation]
    assert raw != zlib.decompress(chunk["payload"])
    with pytest.raises(coldstore.ColdChunkCorrupt):
        list(coldstore.decode_chunk_iter(_rebuild_payload(chunk, raw), columns))


def test_the_streamed_decoder_accepts_legal_trailing_whitespace(fresh_db):
    config.reload_config()
    with db._ReadConn() as conn:
        columns = cold_db.cold_columns(conn)
    rows = _chunk_rows("P::grammar-ws", 3, BASE, test_type="benchmark", step=1.0)
    chunk = coldstore.encode_rows(
        rows, "P::grammar-ws", "benchmark", columns=columns, codec="zlib",
        level=9)
    raw = zlib.decompress(chunk["payload"]) + b" \n\t\r"
    decoded = list(coldstore.decode_chunk_iter(
        _rebuild_payload(chunk, raw), columns))
    assert len(decoded) == 3


def test_the_audit_cli_refuses_a_malformed_chunk_and_accepts_a_valid_one(
        tmp_path):
    bad = tmp_path / "bad.db"
    good = tmp_path / "good.db"
    _seed_audit_db(bad, "trailing_garbage")
    _seed_audit_db(good, None)
    failed = _audit(bad)
    assert failed.returncode == 1, (failed.stdout, failed.stderr)
    assert "FAIL" in failed.stdout
    assert "trailing bytes after the outer object" in failed.stdout
    clean = _audit(good)
    assert clean.returncode == 0, (clean.stdout, clean.stderr)
    assert "0 failure(s)" in clean.stdout


# ── S1-5: the straddler rewrite is a heavy operation ──────────────────────


def _seed_straddler(key: str) -> tuple[dict, float]:
    start = float(int((time.time() - 1000) // DAY) * DAY)
    _store_chunk(key, _chunk_rows(key, 40, start + 60), start, period=DAY)
    with db._ReadConn() as conn:
        full = coldstore.get_chunk(conn, cold_db.COLD_KIND, key, "health", start)
    assert full is not None and full["row_count"] == 40
    return full, start


def test_a_straddler_rewrite_takes_the_heavy_owner(fresh_db, monkeypatch):
    config.reload_config()
    key = "Ghost::straddler-owner"
    full, start = _seed_straddler(key)
    acquisitions = []
    real = cold_db.heavy_chunk_operation

    @contextlib.contextmanager
    def spy():
        acquisitions.append(1)
        with real():
            yield

    monkeypatch.setattr(cold_db, "heavy_chunk_operation", spy)
    cutoff = start + 60 + 19 * 60
    with db._write_lock, db._write_transaction():
        removed = cold_db._rewrite_cold_straddler(
            db._write_conn, full, cutoff, keep_le=True, codec="zlib",
            level=1, project=db._row_to_dict, tolerant=False)
    assert removed == 20
    assert acquisitions, "the straddler rewrite never took the heavy owner"


def test_a_chart_waits_for_a_straddler_rewrite(fresh_db, monkeypatch):
    config.reload_config()
    key = "Ghost::straddler-wait"
    full, start = _seed_straddler(key)
    entered = threading.Event()
    release = threading.Event()
    real = coldstore.replace_chunk_rows

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(10), "the rewrite was never released"
        return real(*args, **kwargs)

    monkeypatch.setattr(coldstore, "replace_chunk_rows", blocked)
    outcome = {}

    def rewrite():
        with db._write_lock, db._write_transaction():
            outcome["removed"] = cold_db._rewrite_cold_straddler(
                db._write_conn, full, start + 60 + 19 * 60, keep_le=True,
                codec="zlib", level=1, project=db._row_to_dict,
                tolerant=False)

    rewrite_thread = threading.Thread(target=rewrite)
    rewrite_thread.start()
    try:
        assert entered.wait(10), "the rewrite never reached replace_chunk_rows"
        chart_entered = threading.Event()

        def chart():
            with cold_db.heavy_chunk_operation():
                chart_entered.set()

        chart_thread = threading.Thread(target=chart)
        chart_thread.start()
        time.sleep(0.2)
        assert not chart_entered.is_set(), "a chart overlapped the rewrite"
        release.set()
        rewrite_thread.join(10)
        chart_thread.join(10)
        assert not rewrite_thread.is_alive() and not chart_thread.is_alive()
        assert chart_entered.is_set(), "the chart never observed the release"
        assert outcome["removed"] == 20
    finally:
        release.set()
        rewrite_thread.join(10)


# ── S1-6: the decoded-byte estimate is clamped ────────────────────────────


def test_the_decoded_byte_estimate_never_exceeds_the_absolute_cap():
    assert coldstore.decoded_bytes_for_rows(20_000) == st.MAX_DECODE_BYTES
    assert coldstore.decoded_bytes_for_rows(1_000) == 8_192_000
    assert coldstore.decoded_bytes_for_rows(250_000) == st.MAX_DECODE_BYTES
    assert coldstore.decoded_bytes_for_rows(0) == 0
    assert coldstore.decoded_bytes_for_rows(-1) == 0
