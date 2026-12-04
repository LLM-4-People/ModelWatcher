"""Round-30 scope-2 durability tests, part 1 (S2-1, S2-3, S2-4).

The two P2s and the two deleter/staged-row P3s:

* S2-1: a result staged *before* a retention/archive stamp must keep its own
  lifetime increment in the purge's post-delete projection, and the commit
  point must persist the repaired live projection rather than the pre-purge
  staging snapshot.
* S2-3: the archive prune owns the same post-delete analysis repair as
  retention, inside its transaction.
* S2-4: the purge cutoff keeps a staged record (it is durable a moment later),
  and a failed write after the filter removes/unstages it.

S2-2, S2-5, S2-6, and S2-7 live in ``test_round30_projection.py``.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import _cold_helpers as h
import pytest
from _round29_helpers import (
    DAY,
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

from backend import db
from backend import main as main_mod
from backend import state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry


def _lifetime_fixture(key, monkeypatch):
    """Four durable rows (3 old failures + 1 recent success), state 4/1."""
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 7 * DAY)
    now = time.time()
    old = [
        h.record(now - days * DAY, request_id=f"old{int(days)}",
                 available=False, success=False)
        for days in (2, 3, 4)
    ]
    recent = h.record(now - 3600, request_id="recent")
    rows = [*old, recent]
    h.seed({key: rows})
    _seed_state(key, rows, uptime=25.0)
    entry = _entry(key, rows, uptime=25.0)
    return now, entry


def _staged_fixture(key, monkeypatch):
    now, entry = _lifetime_fixture(key, monkeypatch)
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    return now, entry, batcher


def _assert_analysis_describes_survivors(state, entry, now):
    """The durable analysis must not still describe the purged window."""
    start = state["first_ts_epoch"]
    assert start is not None and start >= now - DAY, (
        f"the persisted start names the purged rows: {start}")
    trend_map = json.loads(state["trends_json"] or "{}")
    since = trend_map.get("since_ts")
    assert since is None or since >= now - DAY, (
        f"the persisted trend map names the purged window: {since}")
    assert entry["uptime_pct"] == state["uptime_pct"], (
        f"served uptime {entry['uptime_pct']} != durable "
        f"{state['uptime_pct']}")
    assert entry["total_tests"] == state["total_tests"]
    assert entry["total_success"] == state["total_success"]


@pytest.mark.parametrize(
    ("staged_availability", "label"),
    [
        ((True,), "one staged success"),
        ((False,), "one staged failure"),
        ((True, False), "two staged rows (success then failure)"),
        ((False, False), "two staged failures"),
    ],
)
def test_a_write_staged_before_the_retention_stamp_keeps_its_increment(
        fresh_db, monkeypatch, staged_availability, label):
    """The purge projection must add the staged rows, not overwrite them."""
    key = "R30::s2-1-batcher"
    now, entry, batcher = _staged_fixture(key, monkeypatch)
    for index, available in enumerate(staged_availability):
        asyncio.run(db.record_result_async(
            key,
            h.record(now - 30 + index, request_id=f"staged{index}",
                     available=available),
            available, st.model_cache))
    assert batcher.pending_count() == len(staged_availability)

    successes = 1 + sum(1 for available in staged_availability if available)
    staged_total = 4 + len(staged_availability)
    # The write path itself publishes the staged-inclusive counters.
    assert (entry["total_tests"], entry["total_success"]) == (
        staged_total, successes)

    deleted = db.delete_old_results(now - DAY, db.cache_stamp())
    assert deleted == 3
    assert (entry["total_tests"], entry["total_success"]) == (
        staged_total, successes), (
        f"{label}: the purge discarded the staged increment")

    assert asyncio.run(batcher.flush()) is True
    state = db.get_all_model_states()[key]
    assert state["total_tests"] == staged_total, (
        f"{label}: durable total {state['total_tests']} != {staged_total}")
    assert state["total_success"] == successes
    assert state["uptime_pct"] == entry["uptime_pct"], (
        f"{label}: the flush re-persisted the pre-purge uptime")
    # The surviving window is the recent success plus the staged rows (whose
    # durability the flush just established): the persisted rate must describe
    # exactly those rows.
    surviving = [True, *staged_availability]
    expected_uptime = round(100.0 * sum(surviving) / len(surviving), 1)
    assert state["uptime_pct"] == expected_uptime, (
        f"{label}: durable uptime {state['uptime_pct']} != "
        f"{expected_uptime}")
    _assert_analysis_describes_survivors(state, entry, now)

    # A following accepted write must advance the durable lifetime total by
    # exactly one and leave cache and durable equal.
    before = state["total_tests"]
    asyncio.run(db.record_result_async(
        key, h.record(now - 10, request_id="next"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    final = db.get_all_model_states()[key]
    assert final["total_tests"] == before + 1, (
        f"{label}: next durable write {before} -> {final['total_tests']} "
        "lost its increment")
    assert final["total_success"] == successes + 1
    assert entry["total_tests"] == final["total_tests"]
    assert entry["total_success"] == final["total_success"]


def test_the_direct_sink_persists_the_purge_repaired_projection(
        fresh_db, monkeypatch):
    """The synchronous sink has the same race when the purge lands mid-await."""
    key = "R30::s2-1-direct"
    now, entry = _lifetime_fixture(key, monkeypatch)
    monkeypatch.setattr(db, "write_batcher", None)

    real_run_write = db.run_write
    purged = []

    async def purge_then_write(fn, *args, **kwargs):
        # The purge commits while the result write is blocked on its sink.
        purged.append(db.delete_old_results(now - DAY, db.cache_stamp()))
        return await real_run_write(fn, *args, **kwargs)

    monkeypatch.setattr(db, "run_write", purge_then_write)
    asyncio.run(db.record_result_async(
        key, h.record(now - 30, request_id="staged"), True, st.model_cache))

    assert purged == [3]
    state = db.get_all_model_states()[key]
    assert entry["total_tests"] == 5, (
        "the purge dropped the in-flight lifetime increment")
    assert state["total_tests"] == 5, (
        "the direct commit wrote the pre-purge counters")
    assert state["total_success"] == 2
    assert state["uptime_pct"] == 100.0, (
        "the direct commit wrote the pre-purge uptime")
    _assert_analysis_describes_survivors(state, entry, now)

    asyncio.run(db.record_result_async(
        key, h.record(now - 10, request_id="next"), True, st.model_cache))
    final = db.get_all_model_states()[key]
    assert final["total_tests"] == 6, "the following write lost its increment"
    assert entry["total_tests"] == final["total_tests"]


# ── S2-4: the purge filter keeps a staged record ────────────────────────────


@pytest.mark.parametrize(
    ("keep_newer", "cutoff", "expected"),
    [
        (True, 1000.0, ["recent", "late"]),
        (False, 1000.0, ["older", "late"]),
    ],
)
def test_the_purge_filter_keeps_a_staged_record_in_either_direction(
        fresh_db, keep_newer, cutoff, expected):
    """The cutoff must never drop a record whose insert is only buffered."""
    key = "R30::s2-4-filter"
    entry = make_cache_entry(recent_history=[])
    older = db._history_record(h.record(500.0, request_id="older"))
    recent = db._history_record(h.record(1500.0, request_id="recent"))
    late = db._history_record(h.record(750.0, request_id="late"))
    entry["recent_history"] = [older, recent, late]
    db._stage_history_record(entry, late)
    st.model_cache[key] = entry

    db._filter_cached_history(key, cutoff, keep_newer=keep_newer)

    assert _ids(entry) == expected, _ids(entry)
    assert db._STAGED_HISTORY_KEY in entry


def test_a_staged_row_below_the_cutoff_commits_into_the_served_window(
        fresh_db, monkeypatch):
    """A row filtered from RAM before its commit was missing until restart."""
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 7 * DAY)
    key = "R30::s2-4-commit"
    now = time.time()
    rows = [h.record(now - 300, request_id="A"),
            h.record(now - 60, request_id="B"),
            h.record(now - 7200, request_id="OLD")]
    h.seed({key: rows})
    _seed_state(key, rows)
    entry = _entry(key, rows)

    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    late = h.record(now - 7300, request_id="STAGED")
    appended = db._append_history(entry, late)
    batcher.add(key, late, {
        "status": "online", "uptime_pct": 100.0, "total_tests": 4,
        "total_success": 4, "first_ts_epoch": late["ts_epoch"],
        "trends_json": None, "reliability_score": 100.0, "write_seq": 4,
    }, db._generation, appended)

    assert db.delete_old_results(now - 3600, db.cache_stamp()) == 1
    assert "STAGED" in _ids(entry), (
        "the purge filter dropped a record that was still buffered")
    assert asyncio.run(batcher.flush()) is True
    durable = {row["request_id"] for row in db.get_model_history(key, 50)}
    assert "STAGED" in durable, durable
    assert "STAGED" in _ids(entry), (
        f"a durable row committed after the purge is missing from the served "
        f"window: cached={set(_ids(entry))} durable={durable}")


def test_a_failed_write_after_the_filter_removes_and_unstages_the_row(
        fresh_db, monkeypatch):
    """A filter-kept staged row must not survive its write's failure."""
    key = "R30::s2-4-failure"
    now, entry = _lifetime_fixture(key, monkeypatch)
    monkeypatch.setattr(db, "write_batcher", None)

    real_run_write = db.run_write

    async def purge_then_fail(fn, *args, **kwargs):
        db.delete_old_results(now - DAY, db.cache_stamp())
        return await real_run_write(fn, *args, **kwargs)

    def failing_insert(model_key, record):
        raise sqlite3.OperationalError("simulated disk failure")

    monkeypatch.setattr(db, "run_write", purge_then_fail)
    monkeypatch.setattr(db, "insert_result", failing_insert)
    out = asyncio.run(db.record_result_async(
        key, h.record(now - 30, request_id="staged-fail"), True,
        st.model_cache))

    assert out == (None, None, None, None)
    assert "staged-fail" not in _ids(entry), _ids(entry)
    assert db._STAGED_HISTORY_KEY not in entry
    state = db.get_all_model_states()[key]
    assert state["total_tests"] == 4, (
        f"the failed write left its increment in the durable row: "
        f"{state['total_tests']}")


# ── S2-3: the archive prune owns the analysis repair ────────────────────────


def _prune_fixture(key, monkeypatch, *, history):
    reload_config()
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    now = time.time()
    successes = [h.record(now - 4 * DAY + i, request_id=f"s{i}")
                 for i in range(10)]
    failures = [h.record(now - 3 * DAY + i, request_id=f"f{i}",
                         available=False, success=False)
                for i in range(10)]
    h.seed({key: [*successes, *failures]})
    stale = {
        "reliability_score": {"direction": "degrading", "change": 30.0,
                              "unit": "pts", "data_points": 20},
        "since_ts": successes[0]["ts_epoch"],
    }
    _seed_state(key, [*successes, *failures], uptime=50.0, status="error",
                extra={"trends_json": json.dumps(stale),
                       "reliability_score": 40.0})
    entry = make_cache_entry(
        status="error",
        first_ts_epoch=successes[0]["ts_epoch"],
        total_tests=20, total_success=10,
        recent_history=([db._history_record(dict(row))
                         for row in [*successes, *failures]] if history else []),
        trends=dict(stale), reliability_score=40.0, _write_seq=20,
    )
    st.model_cache[key] = entry
    return entry, stale


def test_a_cold_only_prune_clears_the_durable_analysis(fresh_db, monkeypatch):
    """A trailing prune must not leave a map/score over the deleted rows."""
    key = "R30::s2-3-cold"
    entry, stale = _prune_fixture(key, monkeypatch, history=False)

    outcome = db.prune_trailing_failures_and_set_archived({key}, "auto")
    assert dict(outcome)[key] == 10
    state = db.get_all_model_states()[key]
    assert state["trends_json"] is None, (
        f"the durable map still describes the pruned rows: "
        f"{state['trends_json']}")
    assert state["reliability_score"] is None, (
        f"the durable score still describes the pruned rows: "
        f"{state['reliability_score']}")
    assert entry["trends"] == {} and entry["reliability_score"] is None, (
        "the served entry disagrees with the cleared durable analysis")

    # A restart reloads the durable columns; the startup analysis must not
    # re-persist the map computed over rows the prune deleted.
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
    assert stale["since_ts"] is not None  # the fixture did seed a stale map


def test_a_live_window_prune_persists_a_fresh_map(fresh_db, monkeypatch):
    """A surviving RAM window gives the prune a complete fresh projection."""
    key = "R30::s2-3-live"
    entry, _stale = _prune_fixture(key, monkeypatch, history=True)

    outcome = db.prune_trailing_failures_and_set_archived({key}, "auto")
    assert dict(outcome)[key] == 10
    state = db.get_all_model_states()[key]
    served = entry["trends"]
    if served:
        assert json.loads(state["trends_json"]) == served, (
            f"the served map {served} != durable {state['trends_json']}")
    else:
        assert state["trends_json"] is None
    durable_points = (
        json.loads(state["trends_json"] or "{}")
        .get("reliability_score", {}).get("data_points")
    )
    assert durable_points != 20, (
        "the durable map still reports the pruned data points")
    assert state["reliability_score"] == 100.0, (
        f"the durable score over the 10 surviving successes is "
        f"{state['reliability_score']}")
    assert entry["reliability_score"] == state["reliability_score"]
