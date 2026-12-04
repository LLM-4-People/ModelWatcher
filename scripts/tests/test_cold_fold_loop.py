"""The cold fold loop's rules, driven directly.

``cold_fold_loop`` owns: one selection pass on the default executor followed by
one fold pass on the db write executor, exit before/after a pass once shutdown
starts, ``cleanup_interval`` for a refused or ordinary pass, the 0.5 s backlog
delay for a full batch, and the rotation delay for a full window that folded
nothing. The selection cursor owns the poisoned-prefix guarantee: the refusal
registry is capped, so the scan must resume after the last window to reach
groups hidden behind it, and wrap when a window is short.

There is no ``_fold_refused`` accessor in this tree, so the refused-pass case
drives the loop's documented refusal shape (a non-dict result) instead of
reading a dedicated accessor.
"""
import asyncio
import math
import time

import _cold_helpers as h
import pytest

from backend import cold_db, coldstore, db
from backend import state as st
from backend.config import reload_config


def _period(now: float, days_ago: float, period: int = 86_400) -> float:
    return float(int((now - days_ago * h.DAY) // period) * period)


@pytest.fixture
def foldable(fresh_db, monkeypatch):
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY, batch=8)
    return _period(time.time(), 41)


def _recording_sleep(delays, *, stop):
    """A stand-in for ``asyncio.sleep`` that records the loop's chosen delay."""

    async def sleep(delay):
        delays.append(delay)
        await stop()

    return sleep


def test_one_pass_folds_a_due_period_then_exits_on_shutdown(foldable, monkeypatch):
    key = "Loop::fold"
    h.seed({key: [h.record(foldable + 60 * i) for i in range(4)]})
    delays = []

    async def stop():
        # The pass has committed by the time the loop asks how long to wait.
        assert h.chunk_count() == 1
        assert h.raw_count(key) == 0
        st._shutting_down = True

    sleep = _recording_sleep(delays, stop=stop)
    monkeypatch.setattr(db.asyncio, "sleep", sleep)
    try:
        asyncio.run(db.cold_fold_loop())
    finally:
        st._shutting_down = False

    assert delays == [st.c.cleanup_interval]


def _selects_once(calls):
    def selection(now=None):
        calls.append(now)
        return {"enabled": True, "groups": [], "now": 0.0}
    return selection


def test_a_refused_pass_waits_for_the_cleanup_interval(foldable, monkeypatch):
    """A non-dict fold result is a refusal; cleanup cadence is not a spin."""
    delays = []
    calls = []

    monkeypatch.setattr(db, "select_cold_fold_groups", _selects_once(calls))
    monkeypatch.setattr(db, "fold_cold_groups", lambda _selection: None)

    async def stop():
        st._shutting_down = True

    sleep = _recording_sleep(delays, stop=stop)
    monkeypatch.setattr(db.asyncio, "sleep", sleep)
    try:
        asyncio.run(db.cold_fold_loop())
    finally:
        st._shutting_down = False

    assert len(calls) == 1
    assert delays == [st.c.cleanup_interval]
    assert delays[0] > 0


def test_a_full_batch_uses_the_short_backlog_delay(foldable, monkeypatch):
    delays = []

    monkeypatch.setattr(db, "select_cold_fold_groups", _selects_once([]))
    monkeypatch.setattr(
        db, "fold_cold_groups",
        lambda _selection: {"enabled": True,
                            "chunks": st.c.cold_fold_batch_chunks,
                            "rows": 1, "merged": 0})

    async def stop():
        st._shutting_down = True

    sleep = _recording_sleep(delays, stop=stop)
    monkeypatch.setattr(db.asyncio, "sleep", sleep)
    try:
        asyncio.run(db.cold_fold_loop())
    finally:
        st._shutting_down = False

    assert delays == [db._COLD_FOLD_BACKLOG_DELAY]


def test_a_cancelled_pass_exits_without_an_unhandled_exception(foldable, monkeypatch):
    entered = asyncio.Event()
    real_sleep = asyncio.sleep

    async def parked(delay):
        entered.set()
        await real_sleep(30)

    monkeypatch.setattr(db.asyncio, "sleep", parked)

    async def scenario():
        task = asyncio.create_task(db.cold_fold_loop())
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_shutdown_before_the_first_pass_never_runs_one(foldable, monkeypatch):
    calls = []

    monkeypatch.setattr(db, "select_cold_fold_groups", _selects_once(calls))
    monkeypatch.setattr(
        db, "fold_cold_groups",
        lambda _selection: calls.append("fold") or {"enabled": True})
    st._shutting_down = True
    try:
        asyncio.run(db.cold_fold_loop())
    finally:
        st._shutting_down = False
    assert calls == []


def test_refused_groups_older_than_a_foldable_one_cannot_starve_the_fold(
        foldable, monkeypatch):
    """The over-selection must cover the whole refusal registry, not one batch.

    With ``batch = 8``, 20 backed-off groups older than the one foldable group
    filled every capped ``batch + min(refusals, batch) = 16``-group window, so
    the foldable period was never selected: the fold stopped for *every* model
    while the poisoned raw rows stayed (A8R-1). Selecting
    ``batch + refusal_count()`` reaches the foldable group on the next pass.
    """
    monkeypatch.setattr(h.c, "cold_fold_batch_chunks", 8)
    now = time.time()
    key = "Loop::starved"
    poison_periods = [_period(now, days_ago) for days_ago in range(60, 40, -1)]
    good_period = _period(now, 38)
    assert len(poison_periods) == 20
    h.seed({key: [h.record(period + 60, tps=float("inf"))
                  for period in poison_periods]})
    h.seed({key: [h.record(good_period + 60 * index, tps=42.0 + index)
                  for index in range(3)]})

    # What an earlier pass leaves behind: every poisoned group refused once,
    # inside its 60 s backoff. They are all older than the foldable period, so
    # a capped selection window sees only these.
    for period in poison_periods:
        cold_db._record_cold_fold_refusal(
            (key, "benchmark", period),
            coldstore.ColdEncodingError("non-finite float in column tps"),
            now, None,
        )
    assert cold_db.refusal_count() == 20

    folded = db.fold_cold_once(now)
    assert folded["chunks"] == 1, (
        "the foldable group was starved by 2.5 x batch refused groups")
    assert folded["rows"] == 3
    assert h.raw_count(key) == 20, "a backed-off poison group was retried/folded"
    assert h.chunk_count() == 1
    with db._ReadConn() as conn:
        chunk = conn.execute(
            "SELECT row_count, encoding_version FROM cold_chunks "
            "WHERE model_key = ?", (key,)).fetchone()
    assert (chunk["row_count"], chunk["encoding_version"]) == (3, 2)

    # No double delete and no phantom chunk: the next pass selects the still
    # backed-off poison groups only and commits nothing.
    again = db.fold_cold_once(now + 1)
    assert again["chunks"] == 0 and again["rows"] == 0
    assert h.raw_count(key) == 20
    assert h.chunk_count() == 1
    assert cold_db.refusal_count() == 20, "an active backoff was retried early"


# ── The refusal registry is capped, so the scan must rotate ────────────────


def _group_periods(selection) -> list[float]:
    return [float(group["period_start"]) for group in selection["groups"]]


def test_a_poisoned_prefix_longer_than_the_refusal_cap_still_rotates(
        foldable, monkeypatch):
    """300 refused groups hide a foldable one beyond the 264-group window.

    ``limit = batch + refusal_count()`` is bounded by ``_MAX_REFUSALS`` (256),
    so the oldest window can be entirely poisoned no matter how many refusals
    exist. Without a cursor every pass reselected the same prefix; with the
    rotating scan the second window reaches the group behind it.
    """
    key = "Loop::cap300"
    now = time.time()
    poison_periods = [_period(now, days_ago) for days_ago in range(340, 40, -1)]
    good_period = _period(now, 38)
    assert len(poison_periods) == 300
    h.seed({key: [h.record(period + 60, tps=float("inf"))
                  for period in poison_periods]})
    h.seed({key: [h.record(good_period + 60 * index, tps=42.0 + index)
                  for index in range(3)]})
    for period in poison_periods:
        cold_db._record_cold_fold_refusal(
            (key, "benchmark", period),
            coldstore.ColdEncodingError("non-finite float in column tps"),
            now, None,
        )
    assert cold_db.refusal_count() == cold_db._MAX_REFUSALS == 256
    limit = st.c.cold_fold_batch_chunks + cold_db.refusal_count()
    due = len(poison_periods) + 1
    bound = math.ceil(due / limit) + 1

    selections = []
    for _ in range(bound):
        selection = db.select_cold_fold_groups(now)
        selections.append(selection)
        if good_period in _group_periods(selection):
            break
    else:
        pytest.fail(
            f"the foldable group was never selected in {len(selections)} "
            f"pass(es) of {len(selection['groups'])} group(s); limit={limit}")

    assert len(selections[0]["groups"]) == limit, "first window must be full"
    found = selections[-1]
    assert len(found["groups"]) == due - limit, (
        "the wrapped window should hold the remainder of the due set")

    folded = db.fold_cold_groups(found)
    assert folded["chunks"] == 1, "the foldable group behind the prefix folded"
    assert folded["rows"] == 3
    assert cold_db.refusal_count() == cold_db._MAX_REFUSALS, (
        "a still-backed-off poison group was retried inside the found window")
    assert h.raw_count(key) == 300, "backed-off poison rows must stay raw"
    assert h.chunk_count() == 1
    with db._ReadConn() as conn:
        chunk = conn.execute(
            "SELECT row_count, min_ts FROM cold_chunks").fetchone()
    assert (chunk["row_count"], chunk["min_ts"]) == (3, good_period)


def test_a_short_selection_wraps_to_the_oldest_group(foldable):
    """A window shorter than the limit ends the walk; the next pass restarts."""
    key = "Loop::wrap"
    now = time.time()
    periods = [_period(now, days_ago) for days_ago in (45, 44, 43)]
    h.seed({key: [h.record(period + 60) for period in periods]})

    first = db.select_cold_fold_groups(now)
    assert _group_periods(first) == periods
    assert len(first["groups"]) < st.c.cold_fold_batch_chunks

    second = db.select_cold_fold_groups(now)
    assert _group_periods(second) == periods, (
        "a short window did not wrap the cursor back to the start")


def test_an_empty_due_window_wraps_the_cursor_to_the_oldest_group(foldable):
    """Zero due groups reset the cursor too; the walk must not stay at the end."""
    key = "Loop::empty"
    now = time.time()
    periods = [_period(now, days_ago) for days_ago in range(60, 40, -1)]
    h.seed({key: [h.record(period + 60) for period in periods]})
    limit = st.c.cold_fold_batch_chunks

    first = db.select_cold_fold_groups(now)
    assert len(first["groups"]) == limit, "the cursor did not start a full window"

    # Move the frontier back: the rows are no longer complete periods, so the
    # due set is empty even though the cursor sits after the first window.
    empty = db.select_cold_fold_groups(now - 40 * h.DAY)
    assert empty["groups"] == [], "the fixture did not empty the due window"

    third = db.select_cold_fold_groups(now)
    assert _group_periods(third) == periods[:limit], (
        "an empty due window left the cursor at the post-wrap position; the "
        "later window did not restart from the oldest group")


def test_the_cursor_orders_ties_by_model_and_type(foldable, monkeypatch):
    """A shared period_start is split by the two tie-breakers, not repeated."""
    monkeypatch.setattr(h.c, "cold_fold_batch_chunks", 2)
    now = time.time()
    period = _period(now, 50)
    h.seed({
        "Tie::a": [h.record(period + 60)],
        "Tie::b": [h.record(period + 60, test_type="health")],
        "Tie::c": [h.record(period + 60)],
    })

    first = db.select_cold_fold_groups(now)
    assert [(g["model_key"], g["test_type"]) for g in first["groups"]] == [
        ("Tie::a", "benchmark"), ("Tie::b", "health")]
    second = db.select_cold_fold_groups(now)
    assert [(g["model_key"], g["test_type"]) for g in second["groups"]] == [
        ("Tie::c", "benchmark")], "a same-period tie was skipped or repeated"


def test_reset_generation_clears_the_rotation_cursor(foldable):
    """The cursor names one database file and must not cross a generation."""
    key = "Loop::reset"
    now = time.time()
    periods = [_period(now, days_ago) for days_ago in range(60, 40, -1)]
    h.seed({key: [h.record(period + 60) for period in periods]})

    first = db.select_cold_fold_groups(now)
    limit = st.c.cold_fold_batch_chunks
    assert len(first["groups"]) == limit
    second = db.select_cold_fold_groups(now)
    assert _group_periods(second) == periods[limit:2 * limit]

    cold_db.reset_generation()

    third = db.select_cold_fold_groups(now)
    assert _group_periods(third) == periods[:limit], (
        "reset_generation did not clear the fold scan cursor")


def test_a_full_selection_with_no_folded_chunks_uses_the_rotation_delay(
        foldable, monkeypatch):
    """A full poisoned window must not wait the cleanup interval to rotate."""
    delays = []
    limit = st.c.cold_fold_batch_chunks
    selection = {
        "enabled": True,
        "now": 0.0,
        "limit": limit,
        "groups": [
            {"model_key": "Pace::m", "test_type": "benchmark",
             "period_start": float(index)}
            for index in range(limit)
        ],
    }
    monkeypatch.setattr(db, "select_cold_fold_groups",
                        lambda now=None: selection)
    monkeypatch.setattr(
        db, "fold_cold_groups",
        lambda _selection: {"enabled": True, "chunks": 0, "rows": 0,
                            "merged": 0})

    async def stop():
        st._shutting_down = True

    sleep = _recording_sleep(delays, stop=stop)
    monkeypatch.setattr(db.asyncio, "sleep", sleep)
    try:
        asyncio.run(db.cold_fold_loop())
    finally:
        st._shutting_down = False

    assert delays == [db._COLD_FOLD_ROTATE_DELAY]
    assert st.c.cleanup_interval > db._COLD_FOLD_ROTATE_DELAY
