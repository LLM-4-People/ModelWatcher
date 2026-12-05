"""Round-33 S2 prevention: each case must fail on v1.2.8 (72ca887).

One case per finding in ``findings-s2.md`` plus the recheck's adjacent boot
finding (N1/S8-N1). The module uses the repository's cold-tier helpers and the
production writer paths; the pre-fix failures are recorded in the round-33
worktree report.
"""
from __future__ import annotations

import asyncio
import json
import time

import _cold_helpers as h
import pytest
from _round29_helpers import DAY
from _round29_helpers import entry as _entry_factory
from _round29_helpers import seed_state as _seed_state

from backend import cold_db, coldstore, db
from backend import state as st
from backend import stats as stats_mod
from backend.config import reload_config
from backend.metrics import make_cache_entry

MAX = 2 ** 63 - 1


def _configure(monkeypatch, *, window=None):
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", window)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 7 * DAY)


def _fold_fixture(key, monkeypatch, count=4):
    reload_config()
    cold_db.reset_generation()
    coldstore.clear_cache()
    h.configure(monkeypatch, window=2 * DAY, period=int(DAY))
    now = time.time()
    start = float(int((now - 10 * DAY) // DAY) * DAY)
    h.seed({key: [h.record(start + 60 * i, request_id=f"c{i}")
                  for i in range(count)]})
    assert h.fold(now=now)["rows"] == count
    return now, start


def _decoded(key):
    out = []
    with db._ReadConn() as conn:
        cols = cold_db.cold_columns(conn)
        for meta in coldstore.overlapping_chunks(
                conn, cold_db.COLD_KIND, model_key=key, finals_only=False):
            full = coldstore.get_chunk(
                conn, cold_db.COLD_KIND, key, meta["test_type"],
                meta["period_start"])
            out.extend(cold_db._decode_chunk(conn, full, cols))
    return out


def _chunk_count(key):
    with db._ReadConn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM cold_chunks WHERE model_key = ?", (key,)
        ).fetchone()[0]


def _poison(key, column, value):
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            f"UPDATE cold_chunks SET {column} = ? WHERE model_key = ?",
            (value, key))
    coldstore.clear_cache()


def _chunk_of(key):
    with db._ReadConn() as conn:
        return dict(conn.execute(
            "SELECT * FROM cold_chunks WHERE model_key = ?", (key,)
        ).fetchone())


# ── S2-33-01: an out-of-period usable success bound must not prune ─────────


@pytest.mark.parametrize("variant", ["zero", "below-period"])
def test_prune_out_of_period_success_bound_keeps_chunk(
        fresh_db, monkeypatch, variant):
    _configure(monkeypatch)
    key = f"R33::prune-{variant}"
    now, start = _fold_fixture(key, monkeypatch, count=3)
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    db.insert_result(key, h.record(now - 20 * DAY, request_id="old-success"))
    db.commit()
    before = _decoded(key)
    assert len(before) == 3 and all(
        r["available"] and r["success"] for r in before)
    assert _chunk_count(key) == 1
    poison = 0.0 if variant == "zero" else start - 1000
    _poison(key, "max_success_ts", poison)
    db.prune_trailing_failures_and_set_archived({key}, "auto")
    after = _decoded(key)
    print(f"{variant}: chunks={_chunk_count(key)} "
          f"rows={sorted(r['request_id'] for r in after)}")
    assert _chunk_count(key) == 1, "prune deleted the readable chunk"
    assert {r["request_id"] for r in after} == {"c0", "c1", "c2"}


def test_prune_control_intact_and_unknown_bounds(fresh_db, monkeypatch):
    """Intact success chunk still prunes; an unusable bound is skipped."""
    good = "R33::prune-control-good"
    unknown = "R33::prune-control-unknown"
    now, _start = _fold_fixture(good, monkeypatch, count=2)
    _fold_fixture(unknown, monkeypatch, count=2)
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    db.insert_result(good, h.record(now - 20 * DAY, request_id="g-old"))
    db.insert_result(unknown, h.record(now - 20 * DAY, request_id="u-old"))
    db.commit()
    _poison(unknown, "max_success_ts", float("-inf"))
    out = db.prune_trailing_failures_and_set_archived({good, unknown}, "auto")
    assert getattr(out, "skipped", set()) == {unknown}
    assert _chunk_count(good) == 1
    assert _chunk_count(unknown) == 1


# ── S2-33-02: every non-KNOWN reader bound is advisory ─────────────────────


@pytest.mark.parametrize("column,value,label", [
    ("max_ts", 0.0, "max-ts-zero"),
    ("max_ts", -5.0, "max-ts-negative"),
    ("max_ts", "abc", "max-ts-text"),
    ("max_ts", 1e300, "max-ts-overflow"),
    ("min_ts", -1.0, "min-ts-negative"),
])
def test_reader_bounds_are_advisory(
        fresh_db, monkeypatch, column, value, label):
    key = f"R33::reader-{label}"
    _now, start = _fold_fixture(key, monkeypatch, count=4)
    _entry_factory(key, [])
    _poison(key, column, value)
    print(f"{label}: range="
          f"{db.query_time_range(key, 'benchmark', start - 3600)!r}")
    assert db.query_time_range(
        key, "benchmark", start - 3600) == (start, start + 180), label
    body = stats_mod.build_chart_response(
        key, start - 3600, 12, "card", "benchmark", "speed")
    assert len(body.get("buckets", ())) == 4, (label, body)


@pytest.mark.parametrize("value,label", [
    (-5.0, "neg"), ("abc", "text"), (1e300, "overflow"), (0.0, "zero"),
])
def test_last_success_is_advisory(fresh_db, monkeypatch, value, label):
    key = f"R33::last-success-{label}"
    _now, _start = _fold_fixture(key, monkeypatch, count=3)
    _entry_factory(key, [])
    assert db._last_successful_check(key, "benchmark") is not None
    _poison(key, "max_success_ts", value)
    got = db._last_successful_check(key, "benchmark")
    print(f"last-success {label}: {got}")
    assert got is not None, label


# ── S2-33-03: the integer rollover/repair policy ───────────────────────────


def _seq_fixture(key, monkeypatch, *, seq, total=1):
    _configure(monkeypatch)
    now = time.time()
    base = h.record(now - 120, request_id="base")
    db.insert_result(key, base)
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": base["ts_epoch"],
        "total_tests": total, "total_success": total, "write_seq": seq,
        "uptime_pct": 100.0,
    })
    db.commit()
    entry = make_cache_entry(
        status="online", first_ts_epoch=base["ts_epoch"],
        total_tests=total, total_success=total, uptime_pct=100.0,
        recent_history=[])
    entry["_write_seq"] = seq
    st.model_cache[key] = entry
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    return now, entry, batcher


@pytest.mark.parametrize("seq,writes", [(MAX - 1, 1), (MAX - 2, 2)])
def test_sequence_headroom(fresh_db, monkeypatch, seq, writes):
    key = f"R33::seq-{seq}-{writes}"
    now, entry, batcher = _seq_fixture(key, monkeypatch, seq=seq)
    for i in range(writes):
        asyncio.run(db.record_result_async(
            key, h.record(now + i, request_id=f"next{i}"), True,
            st.model_cache))
        assert asyncio.run(batcher.flush()) is True
    state = db.get_all_model_states()[key]
    print(f"seq {seq}: durable total {state['total_tests']} "
          f"seq {state['write_seq']} cache total {entry['total_tests']} "
          f"seq {entry['_write_seq']} pending {batcher.pending_count()}")
    assert batcher.pending_count() == 0
    assert state["total_tests"] == entry["total_tests"]
    # The near-ceiling value must be rebased before the next +1 is produced:
    # no durable or cached sequence may sit in the unorderable last two.
    assert state["write_seq"] <= MAX - 2
    assert entry["_write_seq"] <= MAX - 2


def test_counter_headroom(fresh_db, monkeypatch):
    key = "R33::counter-headroom"
    now, entry, batcher = _seq_fixture(
        key, monkeypatch, seq=2, total=MAX - 1)
    asyncio.run(db.record_result_async(
        key, h.record(now, request_id="next"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    state = db.get_all_model_states()[key]
    print(f"total {MAX-1}: durable {state['total_tests']} "
          f"cache {entry['total_tests']} pending {batcher.pending_count()}")
    assert batcher.pending_count() == 0
    assert state["total_tests"] == entry["total_tests"] == MAX


# ── S2-33-04: a drop must not need the staging cache entry ─────────────────


def _drop_fixture(key, monkeypatch):
    _configure(monkeypatch)
    now = time.time()
    base = h.record(now - 120, request_id="base")
    db.insert_result(key, base)
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": base["ts_epoch"],
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0,
    })
    db.commit()
    entry = make_cache_entry(
        status="online", first_ts_epoch=base["ts_epoch"], total_tests=1,
        total_success=1, uptime_pct=100.0,
        recent_history=[db._history_record(base)])
    entry["_write_seq"] = 1
    st.model_cache[key] = entry
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    return now, entry, batcher


@pytest.mark.parametrize("variant", ["missing", "recreated"])
def test_drop_without_staging_entry(fresh_db, monkeypatch, variant):
    key = f"R33::drop-{variant}"
    now, _entry, batcher = _drop_fixture(key, monkeypatch)
    poison = h.record(now + 1, request_id="poison")
    poison["retry_count"] = 10 ** 30
    asyncio.run(db.record_result_async(key, poison, True, st.model_cache))
    good = h.record(now + 2, request_id="good")
    asyncio.run(db.record_result_async(key, good, True, st.model_cache))
    if variant == "missing":
        st.model_cache.pop(key, None)
    else:
        st.model_cache[key] = make_cache_entry(status="unknown",
                                               recent_history=[])
    assert asyncio.run(batcher.flush()) is True
    rows = db.get_model_history(key, 50)
    state = db.get_all_model_states()[key]
    live = st.model_cache.get(key)
    print(f"{variant}: rows={sorted(r['request_id'] for r in rows)} "
          f"durable total={state['total_tests']} "
          f"success={state['total_success']} status={state['status']!r} "
          f"cache total={None if live is None else live['total_tests']}")
    assert len(rows) == 2
    assert sorted(r["request_id"] for r in rows) == ["base", "good"]
    assert state["total_tests"] == 2
    assert state["total_success"] == 2
    assert state["status"] == "online"
    if variant == "recreated":
        assert live["total_tests"] == 2
        # A later adoption/reload must keep the repaired total.
        assert db.get_persisted_state(key)["total_tests"] == 2


# ── S2-33-05: a retired batch must not touch the replacement cache ─────────


def test_retired_batch_does_not_compensate_replacement(
        fresh_db, tmp_path, monkeypatch):
    _configure(monkeypatch)
    key = "R33::retired-batch"
    now = time.time()
    base = h.record(now - 120, request_id="base")
    db.insert_result(key, base)
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": base["ts_epoch"],
        "total_tests": 5, "total_success": 5, "write_seq": 5,
        "uptime_pct": 100.0,
    })
    db.commit()
    entry = make_cache_entry(
        status="online", first_ts_epoch=base["ts_epoch"], total_tests=5,
        total_success=5, uptime_pct=100.0, recent_history=[])
    entry["_write_seq"] = 5
    st.model_cache[key] = entry
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    poison = h.record(now + 1, request_id="poison")
    poison["retry_count"] = 10 ** 30
    asyncio.run(db.record_result_async(key, poison, True, st.model_cache))

    real_run_write = db.run_write
    replacement = tmp_path / "replacement.db"
    swapped = {"done": False}

    async def gated_run_write(fn, *args, **kwargs):
        result = await real_run_write(fn, *args, **kwargs)
        if (not swapped["done"]
                and getattr(fn, "__func__", None) is db.WriteBatcher._flush_batch):
            swapped["done"] = True
            db.init(replacement)
        return result

    monkeypatch.setattr(db, "run_write", gated_run_write)
    assert asyncio.run(batcher.flush()) is True
    live = st.model_cache[key]
    print(f"after swap+drop: cache={{'total': {live['total_tests']}, "
          f"'success': {live['total_success']}, 'seq': {live['_write_seq']}}}")
    assert live["total_tests"] == 0, "retired drop projection leaked"
    assert live["total_success"] == 0
    asyncio.run(db.record_result_async(
        key, h.record(time.time(), request_id="b-next"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    state_b = db.get_all_model_states()[key]
    print(f"replacement durable after one row: {state_b['total_tests']}")
    assert state_b["total_tests"] == 1


# ── S2-33-06: re-entrant init installs the whole replacement projection ────


def test_reinit_installs_replacement_projection(fresh_db, tmp_path,
                                                monkeypatch):
    from backend import config as config_mod
    _configure(monkeypatch)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    key = "R33::reinit"
    now = time.time()
    b_path = tmp_path / "b.db"
    a_path = tmp_path / "a.db"

    db.init(b_path)
    b_rows = [h.record(now - 120 + i, request_id=f"b{i}",
                       available=(i == 0)) for i in range(8)]
    h.seed({key: b_rows})
    db.upsert_model_state(key, {
        "status": "offline", "uptime_pct": 12.5, "total_tests": 8,
        "total_success": 1, "write_seq": 9,
        "first_ts_epoch": b_rows[0]["ts_epoch"],
    })
    db.commit()

    db.init(a_path)
    a_rows = [h.record(now - 10 * DAY + 60 * i, request_id=f"a{i}")
              for i in range(3)]
    h.seed({key: a_rows})
    trend = {"speed_score": {"direction": "up", "change": 3.0,
                             "unit": "tps", "data_points": 12},
             "since_ts": a_rows[0]["ts_epoch"]}
    db.upsert_model_state(key, {
        "status": "online", "degraded_source": "http",
        "degraded_since": now - 300, "uptime_pct": 100.0,
        "total_tests": 3, "total_success": 3, "write_seq": 3,
        "first_ts_epoch": a_rows[0]["ts_epoch"],
        "trends_json": json.dumps(trend), "reliability_score": 88.0,
    })
    db.commit()
    entry = make_cache_entry(
        status="online", degraded_source="http", degraded_since=now - 300,
        uptime_pct=100.0, total_tests=3, total_success=3,
        first_ts_epoch=a_rows[0]["ts_epoch"], trends=dict(trend),
        reliability_score=88.0,
        recent_history=[db._history_record(r) for r in a_rows],
        last_test=db._history_record(a_rows[-1]),
        last_success_test=db._history_record(a_rows[-1]),
        last_success_epoch=a_rows[-1]["ts_epoch"],
        last_benchmark_epoch=a_rows[-1]["ts_epoch"])
    entry["_write_seq"] = 3
    st.model_cache[key] = entry

    db.init(b_path)
    live = st.model_cache[key]
    print(f"after re-init: status={live['status']!r} "
          f"uptime={live['uptime_pct']!r} trends={live['trends']!r} "
          f"R={live['reliability_score']!r} degraded={live['degraded_source']!r} "
          f"first={live['first_ts_epoch']!r} total={live['total_tests']} "
          f"seq={live['_write_seq']} history={len(live['recent_history'])} "
          f"uptime_calc={db.calc_uptime_pct(key)!r}")
    assert live["status"] == "offline"
    assert live["uptime_pct"] == 12.5
    assert live["trends"] == {}
    assert live["reliability_score"] is None
    assert live["degraded_source"] is None
    assert live["degraded_since"] is None
    assert live["first_ts_epoch"] == b_rows[0]["ts_epoch"]
    assert live["total_tests"] == 8
    assert live["total_success"] == 1
    assert live["_write_seq"] == 9
    assert len(live["recent_history"]) == 8
    assert [r["request_id"] for r in live["recent_history"]] == [
        f"b{i}" for i in range(8)]
    assert live["last_test"]["request_id"] == "b7"
    assert live["last_success_test"]["request_id"] == "b0"
    assert live["last_benchmark_epoch"] == b_rows[-1]["ts_epoch"]
    assert db.calc_uptime_pct(key) == 12.5, "RAM window not reloaded from B"
    trends_map, reliability_map = config_mod._analysis_maps()
    db.persist_trends(trends_map, reliability_map)
    state_b = db.get_all_model_states()[key]
    print(f"durable after reload persist: trends={state_b['trends_json']!r} "
          f"R={state_b['reliability_score']!r}")
    assert state_b["trends_json"] is None
    assert state_b["reliability_score"] is None


# ── S2-33-07: persist_trends cannot prove a purge it did not observe ──────


def _persist_captured(trends_map, reliability_map, epoch=None):
    """Call the production owner, passing the purge epoch when supported."""
    import inspect
    params = inspect.signature(db.persist_trends).parameters
    if epoch is not None and "captured_epoch" in params:
        db.persist_trends(trends_map, reliability_map, captured_epoch=epoch)
    else:
        db.persist_trends(trends_map, reliability_map)


def _analysis_fixture(monkeypatch, key, *, trends):
    from backend import config as config_mod
    _configure(monkeypatch)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    now = time.time()
    old = [h.record(now - days * DAY, request_id=f"old{days}")
           for days in (10, 9, 8)]
    recent = h.record(now - 60, request_id="recent")
    rows = [*old, recent]
    h.seed({key: rows})
    state = {
        "status": "online", "first_ts_epoch": old[0]["ts_epoch"],
        "total_tests": 4, "total_success": 4, "write_seq": 1,
        "uptime_pct": 100.0, "reliability_score": 88.0,
    }
    if trends is not None:
        state["trends_json"] = json.dumps(trends)
    _seed_state(key, rows, uptime=100.0, extra=state)
    entry = _entry_factory(key, rows, uptime=100.0, trends=dict(trends or {}),
                           reliability=88.0)
    entry["first_ts_epoch"] = old[0]["ts_epoch"]
    entry["_write_seq"] = 1
    st.model_cache[key] = entry
    maps = config_mod._analysis_maps()
    return config_mod, key, now, maps, rows


@pytest.mark.parametrize("variant", ["reliability-only", "since-absent",
                                     "since-zero"])
def test_full_purge_persist_clears_both(fresh_db, monkeypatch, variant):
    key = f"R33::full-{variant}"
    if variant == "reliability-only":
        trend = None
    elif variant == "since-absent":
        trend = {"speed_score": {"direction": "up", "change": 3.0,
                                 "unit": "tps", "data_points": 12}}
    else:
        trend = {"speed_score": {"direction": "up", "change": 3.0,
                                 "unit": "tps", "data_points": 12},
                 "since_ts": 0}
    _config_mod, key, now, (trends_map, reliability_map), _rows = \
        _analysis_fixture(monkeypatch, key, trends=trend)
    assert db.delete_old_results(now + 1, db.cache_stamp()) == 4
    state = db.get_all_model_states()[key]
    assert state["trends_json"] is None and state["reliability_score"] is None
    db.persist_trends(trends_map, reliability_map)
    state = db.get_all_model_states()[key]
    print(f"{variant} after persist: trends={state['trends_json']!r} "
          f"R={state['reliability_score']!r}")
    assert state["trends_json"] is None
    assert state["reliability_score"] is None


def test_archive_prune_persist_is_guarded(fresh_db, monkeypatch):
    from backend import config as config_mod
    key = "R33::archive-race"
    now, start = _fold_fixture(key, monkeypatch, count=2)
    failure = h.record(now - DAY, request_id="fail", available=False,
                       success=False)
    db.insert_result(key, failure)
    db.commit()
    trend = {"speed_score": {"direction": "up", "change": 3.0,
                             "unit": "tps", "data_points": 12},
             "since_ts": start}
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": start,
        "total_tests": 3, "total_success": 2, "write_seq": 3,
        "uptime_pct": 100.0, "trends_json": json.dumps(trend),
        "reliability_score": 88.0,
    })
    db.commit()
    entry = make_cache_entry(
        status="online", first_ts_epoch=start, total_tests=3,
        total_success=2, uptime_pct=100.0, trends=dict(trend),
        reliability_score=88.0, recent_history=[])
    entry["_write_seq"] = 3
    st.model_cache[key] = entry
    trends_map, reliability_map = config_mod._analysis_maps()
    epoch = db.history_purge_generation()
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    db.prune_trailing_failures_and_set_archived({key}, "auto")
    state = db.get_all_model_states()[key]
    print(f"after prune: trends={state['trends_json']!r} "
          f"R={state['reliability_score']!r} epoch_moved="
          f"{db.history_purge_generation() != epoch}")
    assert state["trends_json"] is None and state["reliability_score"] is None
    _persist_captured(trends_map, reliability_map, epoch)
    state = db.get_all_model_states()[key]
    print(f"after reload persist: trends={state['trends_json']!r} "
          f"R={state['reliability_score']!r}")
    assert state["trends_json"] is None
    assert state["reliability_score"] is None


def test_partial_purge_since_zero_is_guarded(fresh_db, monkeypatch):
    key = "R33::partial-since-zero"
    trend = {"speed_score": {"direction": "up", "change": 3.0,
                             "unit": "tps", "data_points": 12},
             "since_ts": 0}
    _config_mod, key, now, (trends_map, reliability_map), _rows = \
        _analysis_fixture(monkeypatch, key, trends=trend)
    epoch = db.history_purge_generation()
    assert db.delete_old_results(now - 5 * DAY, db.cache_stamp()) == 3
    state = db.get_all_model_states()[key]
    print(f"after partial purge: trends={state['trends_json']!r} "
          f"R={state['reliability_score']!r} epoch_moved="
          f"{db.history_purge_generation() != epoch}")
    assert state["trends_json"] is None
    _persist_captured(trends_map, reliability_map, epoch)
    state = db.get_all_model_states()[key]
    print(f"after persist: trends={state['trends_json']!r} "
          f"R={state['reliability_score']!r}")
    assert state["trends_json"] is None


# ── Boot (S8-N1 / S2): advisory metadata never refuses boot ────────────────


@pytest.mark.parametrize("variant", ["zero", "below", "text", "negative",
                                     "overflow"])
def test_boot_accepts_advisory_out_of_period_bound(
        fresh_db, tmp_path, monkeypatch, variant):
    """A readable chunk with an advisory bound must still boot.

    The pre-fix guard refused the whole service for the same metadata the
    running readers now treat as UNKNOWN, so the P1 poison also became a boot
    failure. Advisory metadata must not refuse boot: the payload is the truth.
    """
    key = f"R33::boot-advisory-{variant}"
    _now, start = _fold_fixture(key, monkeypatch, count=3)
    poison = {"zero": 0.0, "below": start - 1000, "text": "abc",
              "negative": -5.0, "overflow": 1e300}[variant]
    _poison(key, "max_success_ts", poison)
    db.close()
    db.init(tmp_path / "test.db")  # pre-fix: RuntimeError
    assert _chunk_count(key) == 1
    _entry_factory(key, [])
    assert db.query_time_range(key, "benchmark", start - 3600) == (
        start, start + 120)


def test_boot_accepts_a_readable_period_change_merge(
        fresh_db, tmp_path, monkeypatch):
    """A readable pre-guard merge boots and keeps serving its payload.

    The old guard refused the store because the metadata bounds no longer fit
    the chunk's period. The payload still decodes, so the advisory contract
    treats the bounds as UNKNOWN and the readers decode them; refusing boot
    would turn intact data into a service that cannot start.
    """
    key = "R33::boot-merge"
    _now, start = _fold_fixture(key, monkeypatch, count=3)
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE cold_chunks SET period_start = period_start - ? "
            "WHERE model_key = ?", (DAY, key))
    coldstore.clear_cache()
    db.close()
    db.init(tmp_path / "test.db")  # pre-fix: RuntimeError
    _entry_factory(key, [])
    assert _chunk_count(key) == 1
    assert db.query_time_range(key, "benchmark", start - 3600) == (
        start, start + 120)
    assert len(db.get_model_history(key, 10)) == 3


def test_in_period_lie_still_refused_on_decode(fresh_db, monkeypatch):
    """The advisory rule must not accept a KNOWN in-period bound that lies."""
    key = "R33::in-period-lie"
    _now, start = _fold_fixture(key, monkeypatch, count=4)
    _poison(key, "max_ts", start + 30)
    with pytest.raises(coldstore.ColdChunkCorrupt, match="disagrees"):
        coldstore.decode_chunk(_chunk_of(key), cold_db.cold_columns())
