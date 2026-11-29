"""Lifecycle and shutdown invariants for the batchers and the audit runner.

Each test locks a defect observed in review:

* a shutdown cancellation landing inside ``BroadcastBatcher.flush`` dropped the
  batch it had already taken (so an offline result's notifications and
  ``result_batch`` message vanished), and a cancellation after dispatch must
  not replay it;
* cancelling an audit left the SynBad child process running after the server
  was gone;
* a cancelled or crashed audit erased the last completed audit from the cache
  while ``last_audit_epoch`` (and the DB row) survived.
"""
import asyncio
import contextlib
import os
import signal
import time

import pytest

import backend.audit as audit
import backend.scheduler as sch
import backend.state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry

MODEL = "P::m"
OLD_EPOCH = 111.0
OLD_RESULT = {"passed": 9, "total": 10, "ts_epoch": OLD_EPOCH}


def _result(key=MODEL):
    return {
        "type": "result",
        "model": key,
        "record": {"test_type": "benchmark", "success": False},
        "uptime_pct": 0.0,
    }


def _offline_degradation():
    return {"prev_status": "online", "new_status": "error"}


def _spy_broadcast(monkeypatch, block_first=False):
    """Record completed broadcasts; optionally park the first one until cancelled."""
    sent = []
    calls = {"n": 0}
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fake(msg, filter_fn=None):
        calls["n"] += 1
        if block_first and calls["n"] == 1:
            entered.set()
            await release.wait()
        sent.append(msg)

    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake)
    return sent, calls, entered


def _spy_notifications(monkeypatch, block_first=False):
    """Record dispatched batches; optionally park the first one until cancelled."""
    dispatched = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fake(batch):
        dispatched.append(list(batch))
        if block_first and len(dispatched) == 1:
            entered.set()
            await release.wait()

    monkeypatch.setattr(sch, "_dispatch_notifications", fake)
    return dispatched, entered


async def _wait_event(event, what):
    for _ in range(500):
        if event.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


# ── BroadcastBatcher: a flush owns its snapshot until it delivers ──────────


def test_flush_dispatches_once_and_empty_flush_is_noop(monkeypatch):
    sent, calls, _ = _spy_broadcast(monkeypatch)
    dispatched, _ = _spy_notifications(monkeypatch)
    batcher = sch.BroadcastBatcher(flush_interval=3600)
    batcher.add(MODEL, _result(), changed="offline", degradation=_offline_degradation())

    async def scenario():
        await batcher.flush()
        await batcher.flush()  # empty: must not broadcast or notify again

    asyncio.run(scenario())
    assert calls["n"] == 1
    assert len(sent) == 1
    assert dispatched == [[MODEL]]
    assert batcher._pending == {}


def test_stop_cancelled_flush_restores_batch_and_delivers_once(monkeypatch):
    """The shutdown path: stop() cancels an in-flight broadcast. The batch it
    took must go back so stop()'s own flush still delivers it - exactly once."""
    sent, calls, entered = _spy_broadcast(monkeypatch, block_first=True)
    dispatched, _ = _spy_notifications(monkeypatch)
    batcher = sch.BroadcastBatcher(flush_interval=0.01)
    batcher.add(MODEL, _result(), changed="offline", degradation=_offline_degradation())

    async def scenario():
        batcher.start()
        await _wait_event(entered, "the in-flight broadcast")
        assert batcher._pending == {}  # the flush owns it right now
        await asyncio.wait_for(batcher.stop(), timeout=5)

    asyncio.run(scenario())
    assert calls["n"] == 2  # one cancelled attempt, one delivered flush
    assert len(sent) == 1
    assert dispatched == [[MODEL]]
    assert batcher._pending == {}


def test_cancel_after_dispatch_does_not_replay_notifications(monkeypatch):
    """Once the broadcast is out the snapshot is committed. Cancelling during
    notification dispatch must propagate without re-queuing (at-most-once)."""
    sent, calls, _ = _spy_broadcast(monkeypatch)
    dispatched, entered = _spy_notifications(monkeypatch, block_first=True)
    batcher = sch.BroadcastBatcher(flush_interval=0.01)
    batcher.add(MODEL, _result(), changed="offline", degradation=_offline_degradation())

    async def scenario():
        batcher.start()
        await _wait_event(entered, "the in-flight notification dispatch")
        await asyncio.wait_for(batcher.stop(), timeout=5)

    asyncio.run(scenario())
    assert calls["n"] == 1
    assert len(sent) == 1
    assert dispatched == [[MODEL]]
    assert batcher._pending == {}


def test_cancelled_standalone_flush_leaves_batch_for_next_flush(monkeypatch):
    sent, _calls, entered = _spy_broadcast(monkeypatch, block_first=True)
    dispatched, _ = _spy_notifications(monkeypatch)
    batcher = sch.BroadcastBatcher(flush_interval=3600)
    batcher.add(MODEL, _result(), changed="offline", degradation=_offline_degradation())

    async def scenario():
        task = asyncio.create_task(batcher.flush())
        await _wait_event(entered, "the in-flight broadcast")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert batcher._pending
        await batcher.flush()

    asyncio.run(scenario())
    assert len(sent) == 1
    assert dispatched == [[MODEL]]
    assert batcher._pending == {}


# ── Audit: cancelled runs must reap their child and keep prior results ─────


async def _wait_pid_file(path, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = path.read_text().strip()
        except FileNotFoundError:
            text = ""
        if text:
            return int(text)
        await asyncio.sleep(0.01)
    raise AssertionError("fake audit child never started")


async def _assert_pid_gone(pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"audit child {pid} still running after cancellation")


def test_cancelled_audit_reaps_child_process(tmp_path, monkeypatch):
    reload_config()  # st.c is unpopulated when the suite imports backend modules only
    pid_file = tmp_path / "child.pid"
    fake = tmp_path / "fake-synbad"
    fake.write_text(f"#!/bin/sh\necho $$ > '{pid_file}'\nexec sleep 60\n")
    fake.chmod(0o755)
    monkeypatch.setattr(audit, "_SYNBAD_BIN", str(fake))
    provider = {"api_key": "k", "api_url": "https://provider.invalid"}

    async def scenario():
        task = asyncio.create_task(audit._run_synbad_suite(provider, "m", MODEL))
        pid = await _wait_pid_file(pid_file)
        os.kill(pid, 0)  # alive
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        try:
            await _assert_pid_gone(pid)
        finally:
            # Never leak our own fake child if the invariant regresses.
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    asyncio.run(scenario())


def _seed_audited_model(monkeypatch, key=MODEL):
    entry = make_cache_entry(status="online", last_audit_epoch=OLD_EPOCH,
                             last_audit_result=dict(OLD_RESULT))
    monkeypatch.setattr(st, "model_cache", {key: entry})
    monkeypatch.setattr(st, "running_audit", set())
    return key, entry


def test_cancelled_audit_preserves_last_completed_result(monkeypatch):
    key, entry = _seed_audited_model(monkeypatch)
    started = asyncio.Event()

    async def hanging(model_key):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(audit, "run_audit_test", hanging)

    async def scenario():
        task = asyncio.create_task(sch._run_audit_managed(key))
        await _wait_event(started, "the audit to start")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert entry["last_audit_epoch"] == OLD_EPOCH
    assert entry["last_audit_result"] == OLD_RESULT
    assert entry["testing_audit"] is False
    assert key not in st.running_audit


def test_crashed_audit_preserves_last_completed_result(monkeypatch):
    key, entry = _seed_audited_model(monkeypatch)

    async def boom(model_key):
        raise RuntimeError("audit runner exploded")

    monkeypatch.setattr(audit, "run_audit_test", boom)
    asyncio.run(sch._run_audit_managed(key))
    assert entry["last_audit_epoch"] == OLD_EPOCH
    assert entry["last_audit_result"] == OLD_RESULT
    assert entry["testing_audit"] is False
    assert key not in st.running_audit


def test_no_result_audit_preserves_last_completed_result(monkeypatch):
    key, entry = _seed_audited_model(monkeypatch)

    async def no_result(model_key):
        return None

    monkeypatch.setattr(audit, "run_audit_test", no_result)
    asyncio.run(sch._run_audit_managed(key))
    assert entry["last_audit_epoch"] == OLD_EPOCH
    assert entry["last_audit_result"] == OLD_RESULT


def test_successful_audit_updates_epoch_and_result(fresh_db, monkeypatch):
    key, entry = _seed_audited_model(monkeypatch)

    async def ok(model_key):
        return {"passed": 4, "total": 5, "pass_rate": 0.8, "success": True, "duration_ms": 1.0}

    monkeypatch.setattr(audit, "run_audit_test", ok)
    asyncio.run(sch._run_audit_managed(key))
    assert entry["last_audit_epoch"] > OLD_EPOCH
    assert entry["last_audit_result"]["passed"] == 4
    assert entry["last_audit_result"]["pass_rate"] == 0.8
    assert entry["testing_audit"] is False
    assert key not in st.running_audit
