"""Round-29 scope-2 durability tests, part 2 (S2-4..S2-8).

The purge owns the persisted analysis clear, the numeric ``ts_epoch`` contract
is enforced at every state reader, the fold policy is sampled at delete time,
concurrent first writes keep unique sequences and their staged history, and a
stored trend map is contained at the startup and builder boundaries. The
S2-1..S2-3 cases live in ``test_round29_durability.py``; both modules share
``_round29_helpers.py``.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time

import _cold_helpers as h
import pytest
from _round29_helpers import (
    DAY,
)
from _round29_helpers import (
    durable_ids as _durable_ids,
)
from _round29_helpers import (
    entry as _entry,
)
from _round29_helpers import (
    ids as _ids,
)
from _round29_helpers import (
    seed_state as _seed_state,
)

from backend import db, stats
from backend import main as main_mod
from backend import state as st
from backend.config import _analysis_maps, reload_config
from backend.metrics import make_cache_entry

# ── S2-4: persisted trend map follows the purged history ───────────────────


def test_retention_clears_a_fully_purged_model_trend_map(fresh_db, monkeypatch):
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    key = "R29::trends-full"
    now = time.time()
    rows = [h.record(now - 4000 + i, request_id=f"r{i}") for i in range(4)]
    h.seed({key: rows})
    stale = {"reliability_score": {"direction": "up", "change": 1.0,
                                   "unit": "%", "data_points": 4},
             "since_ts": rows[0]["ts_epoch"]}
    _seed_state(key, rows, extra={
        "trends_json": json.dumps(stale), "reliability_score": 97.5,
    })
    entry = _entry(key, rows, trends={"speed": {"direction": "up"}},
                   reliability=97.5)

    deleted = db.delete_old_results(now - 60, db.cache_stamp())
    state = db.get_all_model_states()[key]
    assert deleted == 4
    assert entry["trends"] == {} and entry["reliability_score"] is None
    assert state["trends_json"] is None and state["reliability_score"] is None, (
        "the durable analysis still describes the purged rows")

    # Restart-shaped load + startup analysis must not re-serve/re-persist it.
    st.model_cache.pop(key)
    loaded = make_cache_entry(
        status=state["status"], first_ts_epoch=state["first_ts_epoch"],
        total_tests=state["total_tests"], total_success=state["total_success"],
        recent_history=[], reliability_score=state["reliability_score"],
    )
    if state["trends_json"]:
        loaded["trends"] = json.loads(state["trends_json"])
    st.model_cache[key] = loaded
    asyncio.run(main_mod._persist_startup_analysis())
    restarted = db.get_all_model_states()[key]
    assert restarted["trends_json"] is None
    assert restarted["reliability_score"] is None


def test_retention_clears_a_trend_map_naming_a_deleted_start(
        fresh_db, monkeypatch):
    """A partial purge must not leave a map whose since_ts row is gone."""
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    key = "R29::trends-partial"
    now = time.time()
    old = h.record(now - 7200, request_id="old", available=False)
    rows = [h.record(now - 600 + i, request_id=f"r{i}") for i in range(4)]
    h.seed({key: [old, *rows]})
    stale = {"speed_score": {"direction": "up", "change": 1.0,
                             "unit": "tps", "data_points": 4},
             "since_ts": old["ts_epoch"]}
    _seed_state(key, [old, *rows], extra={
        "trends_json": json.dumps(stale), "reliability_score": 80.0,
    })
    entry = _entry(key, [old, *rows], trends=dict(stale), reliability=80.0)

    deleted = db.delete_old_results(now - 3600, db.cache_stamp())
    state = db.get_all_model_states()[key]
    assert deleted == 1
    assert state["first_ts_epoch"] >= now - 3600
    assert state["trends_json"] is None, (
        f"the durable map still names the deleted start: {state['trends_json']}")
    assert state["reliability_score"] == entry["reliability_score"], (
        "the durable score still describes the pre-purge history")


def test_the_reload_map_owner_expresses_a_clear_as_none(fresh_db):
    """A reload must be able to NULL a removed map, not only rewrite maps."""
    reload_config()
    key = "R29::trends-clear"
    now = time.time()
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": now - 60,
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0, "reliability_score": 97.5,
        "trends_json": json.dumps({"since_ts": now - 60, "speed": {}}),
    })
    db.commit()
    st.model_cache[key] = make_cache_entry(trends={}, reliability_score=None)

    trends, reliability = _analysis_maps()
    assert trends[key] is None
    assert reliability[key] is None
    db.persist_trends(trends, reliability)
    state = db.get_all_model_states()[key]
    assert state["trends_json"] is None
    assert state["reliability_score"] is None


def test_a_cold_only_window_does_not_clear_its_durable_map(fresh_db):
    """An empty RAM window is not proof that a durable map is stale."""
    reload_config()
    key = "R29::trends-cold-window"
    now = time.time()
    stored = {"speed_score": {"direction": "up", "change": 1.0,
                              "unit": "tps", "data_points": 8},
              "since_ts": now - 7200}
    db.insert_result(key, h.record(now - 60, request_id="cold"))
    db.commit()
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": now - 7200,
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0, "reliability_score": 80.0,
        "trends_json": json.dumps(stored),
    })
    db.commit()
    entry = make_cache_entry(
        first_ts_epoch=now - 7200, recent_history=[], _write_seq=1)
    st.model_cache[key] = entry

    db._finish_cached_after_purge(
        key, 0.0, None, keep_newer=True, expected_seq=1,
        persist_analysis=False)

    state = db.get_all_model_states()[key]
    assert json.loads(state["trends_json"]) == stored
    assert state["reliability_score"] == 80.0

    # The reload collector must omit a retained cold-only entry rather than
    # emit an explicit None: the purge deliberately kept the durable map and
    # an empty RAM window is not evidence that it is stale.
    trends, reliability = _analysis_maps()
    db.persist_trends(trends, reliability)
    state = db.get_all_model_states()[key]
    assert json.loads(state["trends_json"]) == stored
    assert state["reliability_score"] == 80.0


def test_startup_analysis_keeps_a_cold_only_map(fresh_db, monkeypatch):
    """An empty recent window is not proof the durable map is stale."""
    reload_config()
    key = "R29::trends-cold"
    now = time.time()
    db.insert_result(key, h.record(now - 60, request_id="cold"))
    db.commit()
    stored = {"speed_score": {"direction": "up", "change": 1.0,
                              "unit": "tps", "data_points": 8},
              "since_ts": now - 7200}
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": now - 7200,
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0, "reliability_score": 42.0,
        "trends_json": json.dumps(stored),
    })
    db.commit()
    entry = make_cache_entry(
        status="online", first_ts_epoch=now - 7200, recent_history=[],
        trends=dict(stored), reliability_score=42.0,
    )
    st.model_cache[key] = entry

    asyncio.run(main_mod._persist_startup_analysis())

    state = db.get_all_model_states()[key]
    assert json.loads(state["trends_json"]) == stored
    assert state["reliability_score"] == 42.0


# ── S2-5: the numeric ts_epoch contract at every state reader ──────────────


def _insert_text_ts(key, ts_value, *, success, ts_id):
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "INSERT INTO test_results (model_key, provider, ts_epoch, timestamp, "
            "available, success, degraded, test_type, request_id) "
            "VALUES (?, 'R29', ?, '2026-01-01T00:00:00Z', ?, ?, 0, "
            "'benchmark', ?)",
            (key, ts_value, int(success), int(success), ts_id),
        )


def test_a_text_ts_cannot_enter_first_ts_or_crash_the_summary(
        fresh_db, monkeypatch):
    reload_config()
    key = "R29::ts-reconcile"
    _insert_text_ts(key, "corrupt-ts", success=True, ts_id="x")
    db.commit()
    db.reconcile_model_state(full=True)
    state = db.get_all_model_states().get(key)
    start = state.get("first_ts_epoch") if state else None
    assert not isinstance(start, str), (
        f"reconcile stored a TEXT first_ts_epoch: {start!r}")
    assert start is None or isinstance(start, (int, float))
    # The startup-loaded cache then drives the collection builder.
    st.model_cache[key] = make_cache_entry(
        status="online", first_ts_epoch=start,
        last_benchmark_epoch=time.time() - 60, uptime_pct=100.0,
    )
    try:
        stats.build_summary_response(include_card_buckets=True)
    finally:
        st.model_cache.pop(key, None)


def test_a_text_ts_cannot_abort_retention(fresh_db, monkeypatch):
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    key = "R29::ts-purge"
    now = time.time()
    h.seed({key: [h.record(now - 7200, request_id="trigger")]})
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": "corrupt-ts",
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0,
    })
    db.commit()
    try:
        deleted = db.delete_old_results(now - 3600, db.cache_stamp())
    except TypeError as e:  # pragma: no cover - the failure being prevented
        raise AssertionError("retention aborted on a TEXT start") from e
    assert deleted == 1
    assert db.get_model_history(key, 10) == []


@pytest.mark.parametrize("bad_ts", ["corrupt-ts", "12oops", "  "])
def test_a_text_ts_cannot_skew_uptime_or_degraded_since(
        fresh_db, monkeypatch, bad_ts):
    reload_config()
    monkeypatch.setattr(st.c, "uptime_window", 7 * DAY)
    key = f"R29::ts-uptime::{bad_ts!r}"
    now = time.time()
    h.seed({key: [h.record(now - 120, request_id="ok")]})
    _insert_text_ts(key, bad_ts, success=False, ts_id="bad")
    db.commit()
    st.model_cache.pop(key, None)
    db.reconcile_model_state(full=True)
    state = db.get_all_model_states()[key]
    assert state["uptime_pct"] == 100.0, "a TEXT ts_epoch was counted in uptime"
    assert state["status"] == "online", "a TEXT row became the newest result"
    assert not isinstance(state["degraded_since"], str), state["degraded_since"]


def test_a_text_start_is_replaced_by_the_next_write(fresh_db):
    """A foreign TEXT ``first_ts_epoch`` heals at the upsert owner."""
    reload_config()
    key = "R29::ts-write-heal"
    now = time.time()
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": "corrupt-ts",
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0,
    })
    db.commit()
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": now,
        "total_tests": 2, "total_success": 2, "write_seq": 2,
        "uptime_pct": 100.0,
    })
    db.commit()
    assert db.get_all_model_states()[key]["first_ts_epoch"] == pytest.approx(now)


# ── S2-6: fold policy is sampled at delete time ─────────────────────────────


def test_fold_policy_is_sampled_under_the_writer_lock(fresh_db, monkeypatch):
    """A purge blocked on the lock must see folding enabled when it deletes."""
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    key = "R29::fold-at-delete"
    now = time.time()
    h.seed({key: [h.record(now - 7200, request_id="a"),
                  h.record(now - 7100, request_id="b")]})
    real_lock = db._write_lock

    class LockProbe:
        def __init__(self):
            self.attempted = threading.Event()

        def __enter__(self):
            self.attempted.set()  # about to block on the held writer lock
            real_lock.acquire()
            return self

        def __exit__(self, *exc):
            real_lock.release()
            return False

        def acquire(self, *a, **kw):
            self.attempted.set()
            return real_lock.acquire(*a, **kw)

        def release(self):
            real_lock.release()

    probe = LockProbe()
    monkeypatch.setattr(db, "_write_lock", probe)
    result = {}

    def run():
        result["deleted"] = db.delete_old_results(now - 3600, db.cache_stamp())

    worker = threading.Thread(target=run)
    with real_lock:
        worker.start()
        assert probe.attempted.wait(10), "the purge never tried the writer lock"
        time.sleep(0.05)  # it is blocked inside acquire now
        # Folding is enabled while the purge waits for the lock.
        monkeypatch.setattr(st.c, "raw_detail_window_seconds", 30 * DAY)
    worker.join(10)
    assert result.get("deleted") == 0, result
    assert len(db.get_model_history(key, 10)) == 2, (
        "retention deleted raw rows a now-enabled fold owns")


# ── S2-7: concurrent first writes keep unique sequences and history ────────


def test_two_first_writes_get_distinct_sequences(fresh_db, monkeypatch):
    reload_config()
    key = "R29::seq-distinct"
    st.model_cache[key] = make_cache_entry()
    real_read = db._read_adoption_snapshot
    both_read = threading.Barrier(2, timeout=10)

    def barrier_read(model_key):
        snap = real_read(model_key)  # empty row: both see no durable state
        with contextlib.suppress(threading.BrokenBarrierError):
            both_read.wait()
        return snap

    monkeypatch.setattr(db, "_read_adoption_snapshot", barrier_read)
    now = time.time()

    async def scenario():
        return await asyncio.gather(
            db.record_result_async(key, h.record(now - 30, request_id="a"),
                                   True, st.model_cache),
            db.record_result_async(key, h.record(now - 20, request_id="b"),
                                   True, st.model_cache),
        )

    asyncio.run(scenario())
    state = db.get_all_model_states()[key]
    rows = db.get_model_history(key, 10)
    assert len(rows) == 2
    assert state["write_seq"] == 2, (
        f"two accepted writes shared one writer sequence: {state['write_seq']}")


def test_a_concurrent_adopter_preserves_a_staged_durable_row(
        fresh_db, monkeypatch):
    """The second adopter must not replace the window the first one built."""
    reload_config()
    key = "R29::adopter-history"
    now = time.time()
    base = [h.record(now - 300, request_id="p0"),
            h.record(now - 200, request_id="p1")]
    h.seed({key: base})
    _seed_state(key, base)
    st.model_cache[key] = make_cache_entry()  # re-added: no marker, no window
    real_read = db._read_adoption_snapshot
    barrier = threading.Barrier(2, timeout=10)

    def barrier_read(model_key):
        snapshot = real_read(model_key)
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()
        return snapshot

    monkeypatch.setattr(db, "_read_adoption_snapshot", barrier_read)

    async def scenario():
        return await asyncio.gather(
            db.record_result_async(key, h.record(now - 30, request_id="r1"),
                                   True, st.model_cache),
            db.record_result_async(key, h.record(now - 20, request_id="r2"),
                                   True, st.model_cache),
        )

    asyncio.run(scenario())
    entry = st.model_cache[key]
    durable = _durable_ids(key)
    state = db.get_all_model_states()[key]
    assert set(_ids(entry)) == {"p0", "p1", "r1", "r2"}, (
        f"the adoption dropped a staged durable row: {_ids(entry)} vs {durable}")
    assert set(durable) == {"p0", "p1", "r1", "r2"}
    assert state["write_seq"] == 4, state["write_seq"]
    assert (state["total_tests"], state["total_success"]) == (4, 4)


def test_two_first_writes_advance_nonempty_lifetime_counters(
        fresh_db, monkeypatch):
    """A durable row's counters are adopted once, then advanced once per write."""
    reload_config()
    key = "R29::adopter-counters"
    now = time.time()
    base = [h.record(now - 300, request_id="p0")]
    h.seed({key: base})
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": base[0]["ts_epoch"],
        "total_tests": 10, "total_success": 9, "write_seq": 5,
        "uptime_pct": 100.0,
    })
    db.commit()
    st.model_cache[key] = make_cache_entry()
    real_read = db._read_adoption_snapshot
    both_read = threading.Barrier(2, timeout=10)

    def barrier_read(model_key):
        snap = real_read(model_key)
        with contextlib.suppress(threading.BrokenBarrierError):
            both_read.wait()
        return snap

    monkeypatch.setattr(db, "_read_adoption_snapshot", barrier_read)

    async def scenario():
        await asyncio.gather(
            db.record_result_async(key, h.record(now - 30, request_id="r1"),
                                   True, st.model_cache),
            db.record_result_async(key, h.record(now - 20, request_id="r2"),
                                   True, st.model_cache),
        )

    asyncio.run(scenario())
    state = db.get_all_model_states()[key]
    assert state["write_seq"] == 7, state["write_seq"]
    assert (state["total_tests"], state["total_success"]) == (12, 11)
    assert set(_ids(st.model_cache[key])) == {"p0", "r1", "r2"}


def test_the_equal_sequence_guard_rejects_the_older_snapshot(fresh_db):
    """The durable ``>=`` guard cannot order duplicate sequences."""
    reload_config()
    key = "R29::seq-guard"
    db.upsert_model_state(key, {"status": "online", "total_tests": 2,
                                "total_success": 2, "write_seq": 2,
                                "first_ts_epoch": 1.0, "uptime_pct": 100.0})
    db.commit()
    db.upsert_model_state(key, {"status": "online", "total_tests": 1,
                                "total_success": 1, "write_seq": 1,
                                "first_ts_epoch": 1.0, "uptime_pct": 50.0})
    db.commit()
    state = db.get_all_model_states()[key]
    assert state["total_tests"] == 2, "an older snapshot overwrote newer counters"


# ── S2-8: a stored trend map is an object ──────────────────────────────────


def test_a_stored_trend_array_cannot_crash_metrics(fresh_db):
    reload_config()
    key = "R29::trend-array"
    now = time.time()
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": now - 3600,
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0, "trends_json": '["deleted"]',
    })
    db.commit()
    state = db.get_all_model_states()[key]
    entry = make_cache_entry(
        status="online", first_ts_epoch=state["first_ts_epoch"],
        last_benchmark_epoch=now - 60, uptime_pct=100.0,
        total_tests=1, total_success=1,
    )
    entry["trends"] = json.loads(state["trends_json"])  # startup load shape
    st.model_cache[key] = entry
    try:
        stats.build_summary_response(include_card_buckets=True)
    finally:
        st.model_cache.pop(key, None)


@pytest.mark.parametrize("stored", [
    "[]",
    '["deleted"]',
    '"x"',
    "1",
    "null",
    '{"since_ts": "not-a-number"}',
    '{"speed_score": ["nested"]}',
    '{"speed_score": {"direction": "improving", "change": "x"}}',
    '{"speed_score": {"direction": "improving", "change": [1]}}',
    '{"speed_score": {"direction": "improving", "change": 1.0, '
    '"data_points": "x"}}',
    '{"speed_score": {"direction": "sideways", "change": 1.0}}',
])
def test_malformed_stored_trend_shapes_are_tolerated(fresh_db, stored):
    """Table-driven: every non-object or malformed trend value is contained."""
    reload_config()
    key = f"R29::trend-shape::{stored}"
    now = time.time()
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": now - 3600,
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0, "trends_json": stored,
    })
    db.commit()
    state = db.get_all_model_states()[key]
    entry = make_cache_entry(
        status="online", first_ts_epoch=state["first_ts_epoch"],
        last_benchmark_epoch=now - 60, uptime_pct=100.0,
        total_tests=1, total_success=1,
    )
    entry["trends"] = json.loads(stored)
    st.model_cache[key] = entry
    try:
        payload = stats.build_summary_response(include_card_buckets=True)
        assert isinstance(payload["providers"], dict)
    finally:
        st.model_cache.pop(key, None)

    # The serializer never writes a non-object back.
    assert db._serialize_trends(entry["trends"]) is None or (
        isinstance(entry["trends"], dict))


_MALFORMED_TREND_VALUES = [
    {"direction": "improving", "change": "5", "data_points": 4},
    {"direction": "improving", "change": True, "data_points": 4},
    {"direction": "improving", "change": 1.0, "data_points": 1.9},
    {"direction": "improving", "change": 1.0, "data_points": True},
    {"direction": "improving", "change": None, "data_points": 4},
    {"direction": "improving", "change": 1.0, "data_points": "4"},
    {"direction": "improving", "change": 1.0, "data_points": 4.0},
]


@pytest.mark.parametrize("bad", _MALFORMED_TREND_VALUES)
def test_a_malformed_trend_value_is_skipped_from_the_provider_aggregate(bad):
    """A bad stored entry must not contribute a count or a direction.

    ``_trend_sample`` used to coerce ``"5"``/``True``/``None`` into a change and
    ``1.9``/``True``/``"4"``/``4.0`` into an integer, so a corrupt entry moved
    the provider's median and sample count instead of being skipped. The
    aggregate must be exactly the valid entry's.
    """
    from backend import stats as stats_mod

    valid = {"direction": "improving", "change": 5.0, "data_points": 4}
    assert stats_mod._trend_sample(bad, "") is None
    expected = {"direction": "improving", "change": 5.0, "unit": "",
                "data_points": 4}
    assert stats_mod._median_trend([valid], signed=True) == expected
    assert stats_mod._median_trend([valid, bad], signed=True) == expected


def test_startup_analysis_normalizes_an_invalid_trend_row(fresh_db):
    """The startup owner clears a bad durable shape once and logs once."""
    reload_config()
    key = "R29::trend-normalize"
    now = time.time()
    db.insert_result(key, h.record(now - 60, request_id="r"))
    db.commit()
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": now - 60,
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0, "trends_json": '["deleted"]',
    })
    db.commit()
    st.model_cache[key] = make_cache_entry(
        status="online", first_ts_epoch=now - 60,
        recent_history=[], total_tests=1, total_success=1,
    )
    asyncio.run(main_mod._persist_startup_analysis(invalid_trends={key}))
    assert db.get_all_model_states()[key]["trends_json"] is None
