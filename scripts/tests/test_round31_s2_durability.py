"""Round-31 scope-2 durability prevention tests (S2-R31-1 ... S2-R31-5).

Each test targets the mechanism at its owner, not the reported symptom:

* S2-R31-1: a result staged before a retention purge must not resurrect the
  pre-purge trend map when a newer same-model write is staged before its
  commit; the batched and direct sinks share the commit point.
* S2-R31-2: a row the batcher drops for its own values must compensate the
  cache like the direct sink does, including the same-batch shape where the
  earlier good row would otherwise persist the dropped row's counters.
* S2-R31-3: one time-value predicate governs every reader, the chart bounds,
  and retention; a non-finite REAL is invisible, finite rows still win their
  slot, and the poison row is reclaimed.
* S2-R31-4: a refused future-schema boot leaves a restored directory exactly
  as it found it, including a pre-existing half of a WAL pair.
* S2-R31-5: both ``write_seq`` CAS owners use the same type-robust expression
  and repair the stored column.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import shutil
import sqlite3
import time
from pathlib import Path

import _cold_helpers as h
import pytest
from _round29_helpers import DAY
from _round29_helpers import entry as _entry
from _round29_helpers import seed_state as _seed_state

from backend import cold_db, coldstore, db, migrations
from backend import state as st
from backend import stats as stats_mod
from backend.coltypes import TS_EPOCH_MAX
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.streaming import normalize_result


def _configure(monkeypatch, *, uptime_window: float = 7 * DAY) -> None:
    """Disable folding so retention owns the raw delete (the legacy opt-out)."""
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", uptime_window)


def _retry(ts: float, request_id: str, attempt: int) -> dict:
    record = h.record(ts, request_id=request_id, test_type="health")
    record.update({"retry_attempt": attempt, "retry_total": 3})
    return record


def _stale_analysis_fixture(key: str, monkeypatch):
    """Three old finals, one recent final, and a stale durable trend map."""
    _configure(monkeypatch, uptime_window=30 * DAY)
    now = time.time()
    old = [
        h.record(now - days * DAY, request_id=f"old{days}")
        for days in (10, 9, 8)
    ]
    rows = [*old, h.record(now - 60, request_id="recent")]
    h.seed({key: rows})
    stale = {
        "speed_score": {
            "direction": "up", "change": 3.0, "unit": "tps",
            "data_points": 12,
        },
        "since_ts": old[0]["ts_epoch"],
    }
    _seed_state(key, rows, uptime=100.0, extra={
        "trends_json": json.dumps(stale), "reliability_score": 88.0,
    })
    entry = _entry(key, rows, uptime=100.0, trends=dict(stale),
                   reliability=88.0)
    return now, entry, stale


# ── S2-R31-1: the commit point owns the purge-cleared analysis ─────────────


def test_the_batched_commit_point_writes_the_purge_decision(
        fresh_db, monkeypatch):
    """A newer staged row must not resurrect the pre-purge trend map."""
    key = "R31::s2-1-batched"
    now, entry, _stale = _stale_analysis_fixture(key, monkeypatch)
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)

    # A is buffered with the pre-purge map; retention then clears the durable
    # analysis and repairs the served entry while A is still in the buffer.
    asyncio.run(db.record_retry_async(
        key, _retry(now - 30, "A", 1), st.model_cache))
    assert db.delete_old_results(now - DAY, db.cache_stamp()) == 3
    assert entry["trends"] == {}
    assert db.get_all_model_states()[key]["trends_json"] is None

    # B is staged after the purge but before A's batch reaches the writer.
    real_run_write = db.run_write
    staged = []

    async def stage_during_flush(fn, *args, **kwargs):
        if getattr(fn, "__self__", None) is batcher and not staged:
            staged.append(1)
            await db.record_retry_async(
                key, _retry(now - 20, "B", 2), st.model_cache)
        return await real_run_write(fn, *args, **kwargs)

    monkeypatch.setattr(db, "run_write", stage_during_flush)
    assert asyncio.run(batcher.flush()) is True
    assert asyncio.run(batcher.flush()) is True

    final = db.get_all_model_states()[key]
    assert final["trends_json"] is None, (
        "the purge-cleared analysis was resurrected by a stale staged write: "
        f"{final['trends_json']}")
    assert entry["trends"] == {}
    assert final["reliability_score"] == entry["reliability_score"], (
        "the durable analysis must describe the surviving window, not the "
        f"purged one: {final['reliability_score']} != "
        f"{entry['reliability_score']}")


def test_the_direct_sink_commit_point_writes_the_purge_decision(
        fresh_db, monkeypatch):
    """The direct sink shares the same commit-point owner (``live_seq=None``)."""
    key = "R31::s2-1-direct"
    now, entry, _stale = _stale_analysis_fixture(key, monkeypatch)
    monkeypatch.setattr(db, "write_batcher", None)
    # The row's snapshot is stamped before the purge at its own sequence; a
    # newer write then owns the cache, so the commit point cannot refresh the
    # counters and must fall back to the transaction's analysis decision.
    entry["_write_seq"] = 4
    state_kwargs = db._build_state_kwargs(
        entry, entry["status"], entry.get("degraded_source"),
        entry.get("uptime_pct"), entry.get("first_ts_epoch"))
    entry["_write_seq"] = 5
    db._publish_state_projection(entry)
    assert db.delete_old_results(now - DAY, db.cache_stamp()) == 3
    assert entry["trends"] == {}

    assert asyncio.run(db._persist_record(
        key, h.record(now - 30, request_id="direct"), state_kwargs)) is True

    final = db.get_all_model_states()[key]
    assert final["trends_json"] is None, (
        "the direct sink wrote the pre-purge trend map: "
        f"{final['trends_json']}")
    assert final["total_tests"] == 4, (
        "the newer staged write's sequence must keep this row's counters")


# ── S2-R31-2: a dropped row compensates the cache, including same-batch ────


def _dropped_row_fixture(key: str, monkeypatch):
    _configure(monkeypatch)
    now = time.time()
    good = h.record(now - 120, request_id="base")
    db.insert_result(key, good)
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": good["ts_epoch"],
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0,
    })
    db.commit()
    entry = make_cache_entry(
        status="online", first_ts_epoch=good["ts_epoch"], total_tests=1,
        total_success=1, uptime_pct=100.0, recent_history=[])
    entry["_write_seq"] = 1
    st.model_cache[key] = entry
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    return now, entry, batcher


@pytest.mark.parametrize("column", ["retry_count", "retry_total"])
def test_a_dropped_batched_row_does_not_inflate_the_counters(
        fresh_db, monkeypatch, column):
    """The drop must roll the cache back and the next write must not persist it."""
    key = f"R31::s2-2-{column}"
    now, entry, batcher = _dropped_row_fixture(key, monkeypatch)
    poisoned = h.record(now, request_id="POISON")
    poisoned[column] = 10 ** 30  # survives normalize_result, not SQLite
    asyncio.run(db.record_result_async(
        key, poisoned, True, st.model_cache))
    assert entry["total_tests"] == 2

    assert asyncio.run(batcher.flush()) is True
    rows = db.get_model_history(key, 50)
    assert len(rows) == 1
    assert entry["total_tests"] == len(rows), (
        "the dropped row's lifetime increment was left in the cache: "
        f"{entry['total_tests']} != {len(rows)}")
    assert db.get_all_model_states()[key]["total_tests"] == len(rows)

    # The next accepted write persists the compensated counters, not the
    # inflated ones the drop left behind.
    asyncio.run(db.record_result_async(
        key, h.record(now + 1, request_id="next"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    rows = db.get_model_history(key, 50)
    final = db.get_all_model_states()[key]
    assert len(rows) == 2
    assert final["total_tests"] == len(rows), (
        f"durable total {final['total_tests']} != stored rows {len(rows)}")
    assert entry["total_tests"] == len(rows)


def test_a_same_batch_drop_is_not_persisted_by_the_earlier_row(
        fresh_db, monkeypatch):
    """A good row before the poison row must not persist the poison's counters."""
    key = "R31::s2-2-same-batch"
    now, entry, batcher = _dropped_row_fixture(key, monkeypatch)
    asyncio.run(db.record_result_async(
        key, h.record(now - 10, request_id="A"), True, st.model_cache))
    poisoned = h.record(now, request_id="B")
    poisoned["retry_count"] = 10 ** 30
    asyncio.run(db.record_result_async(
        key, poisoned, True, st.model_cache))
    assert batcher.pending_count() == 2

    assert asyncio.run(batcher.flush()) is True
    rows = db.get_model_history(key, 50)
    final = db.get_all_model_states()[key]
    assert len(rows) == 2, [row["request_id"] for row in rows]
    assert final["total_tests"] == len(rows), (
        f"durable total {final['total_tests']} != stored rows {len(rows)}")
    assert entry["total_tests"] == len(rows)


@pytest.mark.parametrize("dropped_first", [True, False],
                         ids=["dropped-first", "good-first"])
def test_a_dropped_row_does_not_contaminate_the_surviving_projection(
        fresh_db, monkeypatch, dropped_first):
    """The commit point persists exactly the window the flush leaves served.

    A row dropped for its own values can be staged before a later surviving row
    of the same model. The later row's staged counters then include the dropped
    increment, and its analysis was computed while the dropped record was still
    in the window. The batch transaction must persist the compensated
    projection, and the post-commit cache must agree with it.
    """
    key = f"R31::s2-2-order-{int(dropped_first)}"
    now, entry, batcher = _dropped_row_fixture(key, monkeypatch)
    poisoned = h.record(now + (1 if dropped_first else 2), request_id="POISON")
    poisoned["retry_count"] = 10 ** 30
    good = h.record(now + (2 if dropped_first else 1), request_id="good")
    for record in ((poisoned, good) if dropped_first else (good, poisoned)):
        asyncio.run(db.record_result_async(
            key, record, True, st.model_cache))
    assert batcher.pending_count() == 2

    assert asyncio.run(batcher.flush()) is True
    rows = db.get_model_history(key, 50)
    served = [row["request_id"] for row in rows]
    assert served == ["good", "base"], served
    final = db.get_all_model_states()[key]
    assert final["total_tests"] == len(rows), (
        f"durable total {final['total_tests']} != stored rows {len(rows)}")
    assert entry["total_tests"] == len(rows)
    assert final["status"] == entry["status"], (
        f"durable status {final['status']} != served {entry['status']}")
    assert final["reliability_score"] == entry["reliability_score"], (
        f"durable R {final['reliability_score']} != served "
        f"{entry['reliability_score']}")
    assert json.loads(final["trends_json"] or "{}") == entry["trends"], (
        f"durable trends {final['trends_json']} != served {entry['trends']}")


@pytest.mark.parametrize(
    "value",
    [float("nan"), float("inf"), float("-inf"), 10 ** 30, "not-a-time"],
    ids=["nan", "inf", "-inf", "overflow-int", "text"],
)
def test_normalize_result_rejects_a_non_finite_timestamp(value):
    """The write-side contract drops every non-finite/unstorable epoch."""
    normalized = normalize_result({"ts_epoch": value})
    assert normalized["ts_epoch"] is None


def test_a_producer_timestamp_cannot_mint_a_non_finite_row(
        fresh_db, monkeypatch):
    """Defense in depth: NaN becomes a missing epoch, then the writer mints now."""
    _configure(monkeypatch)
    monkeypatch.setattr(db, "write_batcher", None)
    key = "R31::s2-2-producer"
    now = time.time()
    st.model_cache[key] = make_cache_entry(status="online")
    record = h.record(now - 10, request_id="nan")
    record["ts_epoch"] = float("nan")
    asyncio.run(db.record_result_async(key, record, True, st.model_cache))

    rows = db.get_model_history(key, 50)
    assert len(rows) == 1
    stored = rows[0]["ts_epoch"]
    assert isinstance(stored, (int, float)) and math.isfinite(stored)
    assert 0 < stored < TS_EPOCH_MAX


# ── S2-R31-3: one time-value predicate for readers and retention ───────────


def test_a_non_finite_ts_is_ignored_by_every_reader_and_reclaimed(
        fresh_db, monkeypatch):
    """A stored REAL Inf must not win the slot, reach the chart, or survive."""
    _configure(monkeypatch)
    key = "R31::s2-3"
    now = time.time()
    good_ts = now - 60
    db.insert_result(key, h.record(good_ts, request_id="ok"))
    poison = h.record(now - 30, request_id="inf")
    poison["ts_epoch"] = float("inf")
    db.insert_result(key, poison)
    db.commit()

    newest = db.load_all_last_results().get(key)
    assert newest is not None and newest["request_id"] == "ok", (
        f"the non-finite row blanked the model's newest slot: {newest}")

    rows = db.get_model_history(key, 50)
    assert [row["request_id"] for row in rows] == ["ok"], rows
    assert all(isinstance(row.get("ts_epoch"), (int, float))
               and math.isfinite(row["ts_epoch"]) for row in rows)

    bounds = db.query_time_range(key, "benchmark", now - 3600)
    assert bounds == (good_ts, good_ts), bounds

    _entry(key, [])
    body = stats_mod.build_chart_response(
        key, now - 3600, 12, "card", "benchmark", "speed")
    assert isinstance(body, dict) and "error" not in body, body
    for bucket in body.get("buckets", ()):
        assert math.isfinite(bucket.get("ts"))

    # The poison row is invisible to the cutoff delete; retention must reclaim
    # it anyway, without touching the legitimate zero-sentinel rule below.
    assert db.delete_old_results(None, db.cache_stamp()) == 1
    with db._ReadConn() as conn:
        left = [row["request_id"] for row in conn.execute(
            "SELECT request_id FROM test_results WHERE model_key = ? "
            "ORDER BY id", (key,))]
    assert left == ["ok"], left


def test_retention_keeps_the_legitimate_zero_ts_sentinel(fresh_db, monkeypatch):
    """The reclamation predicate must not delete the legacy 0 sentinel."""
    _configure(monkeypatch)
    key = "R31::s2-3-zero"
    db.insert_result(key, h.record(0.0, request_id="zero"))
    db.insert_result(key, h.record(time.time(), request_id="real"))
    db.commit()

    assert db.delete_old_results(None, db.cache_stamp()) == 0
    with db._ReadConn() as conn:
        left = [row["request_id"] for row in conn.execute(
            "SELECT request_id FROM test_results WHERE model_key = ? "
            "ORDER BY id", (key,))]
    assert left == ["zero", "real"], left


def test_non_finite_cold_timestamp_metadata_cannot_500_a_chart(
        fresh_db, monkeypatch):
    """A poisoned chunk bound is ignored at decode and does not refuse boot.

    A pre-fix fold could compute ``min_ts``/``max_ts``/``max_success_ts`` from
    a non-finite row before the write-side contract existed. The payload rows
    are finite and remain the truth, so the decode/summary boundary treats the
    poisoned bound as unknown instead of raising through the chart. The boot
    guard decodes the suspicious chunk: the payload is in period, so the
    advisory metadata must not refuse the store (round-33 one-bound contract).
    """
    reload_config()
    cold_db.reset_generation()
    coldstore.clear_cache()
    h.configure(monkeypatch, window=2 * DAY, period=int(DAY))
    key = "R31::s2-3-cold-meta"
    now = time.time()
    start = float(int((now - 10 * DAY) // DAY) * DAY)
    h.seed({key: [
        h.record(start + 60 * index, request_id=f"cold-{index}")
        for index in range(4)
    ]})
    assert h.fold(now=now)["rows"] == 4

    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE cold_chunks SET min_ts = ?, max_ts = ?, "
            "max_success_ts = ? WHERE model_key = ?",
            (float("inf"), float("inf"), float("-inf"), key))
    db._write_conn.commit()
    coldstore.clear_cache()

    _entry(key, [])
    body = stats_mod.build_chart_response(
        key, start - 3600, 12, "card", "benchmark", "speed")
    assert isinstance(body, dict) and "error" not in body, body
    assert len(body["buckets"]) == 4, body["buckets"]
    assert all(math.isfinite(bucket["ts"]) for bucket in body["buckets"])

    with db._ReadConn() as conn:
        db._check_stored_cold_bounds(conn)  # advisory metadata: must not raise


# ── S2-R31-4: the refusal writes nothing into a restored directory ─────────


def _future_db(path: Path) -> None:
    db.init(path)
    db.close()
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO schema_migrations (version, name, applied_at) "
        "VALUES (?, 'from-a-newer-release', ?)", (migrations._LATEST_VERSION + 1, time.time(),))
    conn.commit()
    conn.close()


def _directory_snapshot(directory: Path) -> dict[str, tuple[int, str] | None]:
    snapshot = {}
    for entry in sorted(directory.iterdir()):
        if entry.is_file() and not entry.is_symlink():
            digest = hashlib.sha256(entry.read_bytes()).hexdigest()
            snapshot[entry.name] = (entry.stat().st_size, digest)
        else:
            snapshot[entry.name] = None
    return snapshot


@pytest.mark.parametrize("existing", ["-wal", "-shm"])
def test_a_refused_boot_leaves_a_pre_existing_sidecar_untouched(
        tmp_path, existing):
    """A pre-existing half of the pair is part of the operator's restore."""
    reload_config()
    path = tmp_path / "future.db"
    _future_db(path)
    for suffix in ("-wal", "-shm"):
        (tmp_path / f"future.db{suffix}").unlink(missing_ok=True)
    (tmp_path / f"future.db{existing}").write_bytes(b"")
    before = _directory_snapshot(tmp_path)

    with pytest.raises(RuntimeError):
        db.init(path)

    after = _directory_snapshot(tmp_path)
    assert after == before, (
        f"the refused boot changed the directory next to a pre-existing "
        f"{existing}: {before} -> {after}")


def test_a_refused_boot_with_a_pending_wal_removes_only_its_created_shm(
        tmp_path):
    """A WAL that holds frames forces a read-only open; its new -shm is ours."""
    reload_config()
    source = tmp_path / "source.db"
    _future_db(source)
    writer = sqlite3.connect(source)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) "
            "VALUES (?, 'still-newer', ?)", (migrations._LATEST_VERSION + 2, time.time(),))
        writer.commit()
        wal = source.with_name(source.name + "-wal")
        assert wal.stat().st_size > 0, "the fixture must leave frames in the WAL"
        # A main+WAL copy is a valid pending-WAL restore shape; the ephemeral
        # -shm is deliberately absent.
        path = tmp_path / "restored.db"
        shutil.copy2(source, path)
        shutil.copy2(wal, path.with_name(path.name + "-wal"))
    finally:
        writer.close()
    assert not path.with_name(path.name + "-shm").exists()
    before = _directory_snapshot(tmp_path)

    with pytest.raises(RuntimeError):
        db.init(path)

    after = _directory_snapshot(tmp_path)
    assert after == before, (
        f"the refused boot left a created -shm or rewrote the pending WAL: "
        f"{before} -> {after}")


# ── S2-R31-5: one type-robust write_seq CAS owner ──────────────────────────


def _text_sequence(fresh_db, key: str) -> None:
    db.upsert_model_state(key, {
        "status": "online", "total_tests": 1, "total_success": 1,
        "write_seq": 1,
    })
    db.commit()
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE model_state SET write_seq = 'abc' WHERE model_key = ?",
            (key,))


def _stored_sequence(key: str) -> tuple:
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT write_seq, typeof(write_seq) AS t FROM model_state "
            "WHERE model_key = ?", (key,)).fetchone()
    return row["write_seq"], row["t"]


def test_the_guarded_analysis_persist_is_type_robust(fresh_db):
    """``persist_trends`` must compare the stored sequence numerically."""
    reload_config()
    key = "R31::s2-5-persist"
    _text_sequence(fresh_db, key)

    db.persist_trends(
        {key: json.dumps({"x": 1})}, {key: 42.0}, {key: 0})

    state = db.get_all_model_states()[key]
    assert json.loads(state["trends_json"] or "{}") == {"x": 1}
    assert state["reliability_score"] == 42.0
    assert _stored_sequence(key) == (0, "integer"), (
        "the successful guarded update did not repair the stored sequence")


def test_both_write_seq_owners_repair_a_text_sequence(fresh_db):
    """The upsert's CAS uses the same type-robust expression and repays it."""
    reload_config()
    key = "R31::s2-5-upsert"
    _text_sequence(fresh_db, key)

    db.upsert_model_state(key, {
        "status": "online", "total_tests": 2, "total_success": 2,
        "write_seq": 1,
    })
    db.commit()

    state = db.get_all_model_states()[key]
    assert state["total_tests"] == 2
    assert _stored_sequence(key) == (1, "integer")
