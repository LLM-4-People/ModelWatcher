"""The cold fold loop's four untested rules, driven directly.

``cold_fold_loop`` owns: one selection pass on the default executor followed by
one fold pass on the db write executor, exit before/after a pass once shutdown
starts, ``cleanup_interval`` for a refused or ordinary pass, and the 0.5 s
backlog delay for a full batch. Nothing asserted any of them; the startup smoke
test only executed task creation.

There is no ``_fold_refused`` accessor in this tree, so the refused-pass case
drives the loop's documented refusal shape (a non-dict result) instead of
reading a dedicated accessor.
"""
import asyncio
import time

import _cold_helpers as h
import pytest

from backend import db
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
