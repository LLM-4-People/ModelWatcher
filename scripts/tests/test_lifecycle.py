"""Lifecycle and shutdown invariants for the batchers, the audit runner, and
the scheduler's concurrency gates.

Each test locks a defect observed in review:

* a shutdown cancellation landing inside ``BroadcastBatcher.flush`` dropped the
  batch it had already taken (so an offline result's notifications and
  ``result_batch`` message vanished), and a cancellation after dispatch must
  not replay it;
* cancelling an audit left the SynBad child process running after the server
  was gone;
* a cancelled or crashed audit erased the last completed audit from the cache
  while ``last_audit_epoch`` (and the DB row) survived;
* a config reload replaced the scheduler's global and per-provider semaphores
  while tests held permits, so the next acquire saw a fresh, full permit set
  and two tests ran under a limit of one. Reload now changes the limit of the
  existing gates in place (see ``backend/gate.py``).
"""
import asyncio
import contextlib
import logging
import os
import re
import signal
import time
from pathlib import Path

import pytest
import yaml

import backend.audit as audit
import backend.scheduler as sch
import backend.state as st
from backend.config import reload_config
from backend.gate import ConcurrencyGate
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


def test_restore_pending_keeps_transition_when_newer_result_has_none(monkeypatch):
    """F3: a plain result added while a failed flush is in flight must not
    erase the buffered one-shot transition.

    Before the fix ``_restore_pending`` did ``{**batch, **self._pending}``, so
    the newer ``(msg, changed=None)`` replaced the whole entry: the restored
    buffer held ``{"m1": (None, newer)}`` and the offline alert was never sent.
    """
    sent = []
    entered = asyncio.Event()
    proceed = asyncio.Event()
    calls = {"n": 0}
    dispatched = []

    async def flaky(msg, filter_fn=None):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            await proceed.wait()
            raise RuntimeError("broadcast failed")
        sent.append(msg)

    async def record(batch):
        dispatched.append({k: (v["changed"], v["degradation"]) for k, v in batch.items()})

    monkeypatch.setattr(sch.ws_mgr, "broadcast", flaky)
    monkeypatch.setattr(sch, "_dispatch_notifications", record)
    batcher = sch.BroadcastBatcher(flush_interval=3600)
    first = {"marker": "first"}
    second = {"marker": "second"}
    batcher.add(MODEL, first, changed="offline", degradation=_offline_degradation())

    async def scenario():
        task = asyncio.create_task(batcher.flush())
        await _wait_event(entered, "the failing broadcast")
        batcher.add(MODEL, second, changed=None)  # plain result mid-flush
        proceed.set()
        with pytest.raises(RuntimeError):
            await task

        assert batcher._pending[MODEL]["msg"] is second  # newer payload wins
        assert batcher._pending[MODEL]["changed"] == "offline"  # alert survives
        assert batcher._pending[MODEL]["degradation"] == _offline_degradation()
        assert dispatched == []  # nothing notified for an undelivered batch

        await batcher.flush()

    asyncio.run(scenario())
    assert len(sent) == 1
    assert dispatched == [{MODEL: ("offline", _offline_degradation())}]


def test_stop_logs_broadcast_failure_and_keeps_batch(monkeypatch):
    """F2a: a shutdown broadcast failure is logged, never raised, and the
    snapshot already returned the batch so nothing is lost."""
    errors = []

    async def failing(msg, filter_fn=None):
        raise RuntimeError("broadcast down")

    monkeypatch.setattr(sch.ws_mgr, "broadcast", failing)
    monkeypatch.setattr(sch.st, "log_error", lambda msg, exc=None: errors.append((msg, exc)))
    batcher = sch.BroadcastBatcher(flush_interval=3600)
    batcher.add(MODEL, _result(), changed="offline", degradation=_offline_degradation())

    asyncio.run(batcher.stop())  # must not propagate: cleanup continues

    assert batcher._pending  # retained for a later flush
    assert len(errors) == 1
    assert "BroadcastBatcher" in errors[0][0]
    assert isinstance(errors[0][1], RuntimeError)


def test_cancel_mid_broadcast_redelivers_but_never_notifies_early(monkeypatch):
    """F4: the delivery contract is mechanical, not aspirational.

    A cancellation during the broadcast's concurrent fan-out leaves one
    connection already served and the snapshot restored, so the successful
    re-flush serves it again (at-least-once, safe for an idempotent
    result_batch). Notification dispatch sits after the commit, so the restored
    batch notifies nobody until that re-flush succeeds (at-most-once).
    """
    delivered = []
    entered = asyncio.Event()
    calls = {"n": 0}
    dispatched = []

    async def fan_out(msg, filter_fn=None):
        calls["n"] += 1
        delivered.append("conn1")
        if calls["n"] == 1:
            entered.set()
            await asyncio.Event().wait()  # parked mid-fan-out, then cancelled

    async def record(batch):
        dispatched.append(sorted(batch))

    monkeypatch.setattr(sch.ws_mgr, "broadcast", fan_out)
    monkeypatch.setattr(sch, "_dispatch_notifications", record)
    batcher = sch.BroadcastBatcher(flush_interval=3600)
    batcher.add(MODEL, _result(), changed="offline", degradation=_offline_degradation())

    async def scenario():
        task = asyncio.create_task(batcher.flush())
        await _wait_event(entered, "the partial fan-out")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert delivered == ["conn1"]  # partially delivered ...
        assert dispatched == []  # ... and never notified before a commit
        assert batcher._pending  # the snapshot was restored

        await batcher.flush()

    asyncio.run(scenario())
    assert delivered == ["conn1", "conn1"]  # at-least-once re-delivery
    assert dispatched == [[MODEL]]  # at-most-once notification, after commit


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


def _fake_synbad(tmp_path, monkeypatch, timeout=5.0):
    """Install a fake SynBad binary that records its pid and sleeps.

    Also pins the two ``st.c`` values ``_run_synbad_suite`` reads, so the test
    does not depend on a config reload.
    """
    pid_file = tmp_path / "child.pid"
    fake = tmp_path / "fake-synbad"
    fake.write_text(f"#!/bin/sh\necho $$ > '{pid_file}'\nexec sleep 60\n")
    fake.chmod(0o755)
    monkeypatch.setattr(audit, "_SYNBAD_BIN", str(fake))
    monkeypatch.setattr(st.c, "test_timeout", timeout, raising=False)
    monkeypatch.setattr(st.c, "audit_suites", {}, raising=False)
    return pid_file


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_cancelled_audit_reaps_child_process(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="modelwatcher")
    pid_file = _fake_synbad(tmp_path, monkeypatch)
    provider = {"api_key": "k", "api_url": "https://provider.invalid"}

    async def scenario():
        task = asyncio.create_task(audit._run_synbad_suite(provider, "m", MODEL))
        pid = await _wait_pid_file(pid_file)
        os.kill(pid, 0)  # alive
        started = time.monotonic()
        task.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
            await _assert_pid_gone(pid)
        finally:
            # Never leak our own fake child if the invariant regresses.
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        return time.monotonic() - started

    elapsed = asyncio.run(scenario())
    assert elapsed < 1.0, f"termination took {elapsed:.2f}s"
    assert "not reaped" not in caplog.text


def test_double_cancelled_audit_still_reaps_child(tmp_path, monkeypatch):
    pid_file = _fake_synbad(tmp_path, monkeypatch)
    provider = {"api_key": "k", "api_url": "https://provider.invalid"}

    async def scenario():
        task = asyncio.create_task(audit._run_synbad_suite(provider, "m", MODEL))
        pid = await _wait_pid_file(pid_file)
        task.cancel()
        task.cancel()  # second delivery lands inside the reap loop
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
            await _assert_pid_gone(pid)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    asyncio.run(scenario())


def test_audit_timeout_reaps_quickly_without_false_warning(tmp_path, monkeypatch, caplog):
    """The timeout path must not spend the 5 s reap deadline: the exit is
    observable from ``returncode`` one event-loop turn after SIGKILL."""
    caplog.set_level(logging.WARNING, logger="modelwatcher")
    pid_file = _fake_synbad(tmp_path, monkeypatch, timeout=0.05)
    provider = {"api_key": "k", "api_url": "https://provider.invalid"}

    async def scenario():
        before = asyncio.all_tasks()
        started = time.monotonic()
        result = await audit._run_synbad_suite(provider, "m", MODEL)
        return result, time.monotonic() - started, asyncio.all_tasks() - before

    result, elapsed, leaked = asyncio.run(scenario())
    pid = int(pid_file.read_text().strip())
    assert result["error"] == "timeout"
    assert elapsed < 0.5, f"timeout path took {elapsed:.2f}s (deadline burn)"
    assert not _pid_alive(pid)
    assert leaked == set(), f"termination left pending tasks: {leaked}"
    assert "not reaped" not in caplog.text


def test_reap_observes_returncode_not_a_stuck_wait(caplog):
    """Round-4 primitive defect: after a cancelled ``communicate()``,
    ``Process.wait()`` can await a transport waiter the scheduled exit callback
    never resolves. Reaping must re-read ``returncode``, not park on that wait."""
    caplog.set_level(logging.WARNING, logger="modelwatcher")

    class StuckWaitProc:
        pid = 4321
        returncode = None

        def kill(self):
            self.returncode = -9

        async def wait(self):  # the primitive that can hang; must not be awaited
            await asyncio.Event().wait()

    async def scenario():
        started = time.monotonic()
        await asyncio.wait_for(audit._reap_process(StuckWaitProc()), timeout=1.0)
        return time.monotonic() - started

    elapsed = asyncio.run(scenario())
    assert elapsed < 0.5
    assert "not reaped" not in caplog.text


def test_reap_deadline_warns_once_and_leaves_no_task(monkeypatch, caplog):
    """F6: the deadline path must not strand a cancelled wait task. This
    primitive creates no waiter at all, so nothing can survive it."""
    caplog.set_level(logging.WARNING, logger="modelwatcher")
    monkeypatch.setattr(audit, "_TERMINATE_WAIT_S", 0.15)
    monkeypatch.setattr(audit, "_TERMINATE_POLL_S", 0.02)

    class NeverExits:
        pid = 555
        returncode = None

        def kill(self):
            pass

        async def wait(self):  # would park forever; must never be created
            await asyncio.Event().wait()

    async def scenario():
        before = asyncio.all_tasks()
        started = time.monotonic()
        await audit._reap_process(NeverExits())
        return time.monotonic() - started, asyncio.all_tasks() - before

    elapsed, leaked = asyncio.run(scenario())
    assert 0.1 <= elapsed < 0.6
    assert leaked == set(), f"reap left pending tasks: {leaked}"
    warnings = [r.getMessage() for r in caplog.records
                if r.name == "modelwatcher" and r.levelno == logging.WARNING]
    assert len(warnings) == 1, warnings
    assert "555" in warnings[0]
    assert "not reaped" in warnings[0]


def test_reap_already_exited_child_returns_immediately(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="modelwatcher")
    quick = tmp_path / "quick"
    quick.write_text("#!/bin/sh\nexit 0\n")
    quick.chmod(0o755)

    async def scenario():
        proc = await asyncio.create_subprocess_exec(str(quick))
        await proc.wait()
        started = time.monotonic()
        await audit._reap_process(proc)
        return time.monotonic() - started

    elapsed = asyncio.run(scenario())
    assert elapsed < 0.1
    assert [r for r in caplog.records if r.name == "modelwatcher"] == []


# ── Audit results: honest ratio and a sanitized error boundary ─────────────

_PARTIAL_FAILURE_STDOUT = (
    "Running evals/a... ✅ passed\n"
    "Running evals/b... ✅ passed\n"
    "Failures:\n"
    "- evals/c\n"
)


def test_partial_failure_never_reports_a_full_pass_rate():
    """A1: the "Failures:" list named an eval no "❌" line counted, so the run
    reported 2/2 = 100% next to a failure."""
    result = audit._parse_synbad_output(_PARTIAL_FAILURE_STDOUT, "")
    assert result["success"] is False
    assert (result["passed"], result["total"]) == (2, 3)
    assert result["pass_rate"] == pytest.approx(2 / 3, abs=1e-4)
    assert result["error"] == "evals/c"
    assert [e["name"] for e in result["evals"] if not e["passed"]] == ["evals/c"]


def test_all_pass_output_reports_a_full_pass_rate():
    result = audit._parse_synbad_output(
        "Running evals/a... ✅ passed\nRunning evals/b... ✅ passed\n", "")
    assert result["success"] is True
    assert (result["passed"], result["total"], result["pass_rate"]) == (2, 2, 1.0)
    assert result["error"] is None


def test_mixed_output_counts_every_failure_and_cleans_the_eval_error():
    stderr = (
        'Response:\n{"ok": true}\n'
        "AssertionError: \x1b[31mwrong answer\x1b[0m\n"
        "❌ evals/b failed\n"
    )
    result = audit._parse_synbad_output("Running evals/a... ✅ passed\n", stderr)
    assert (result["passed"], result["total"], result["pass_rate"]) == (1, 2, 0.5)
    assert result["success"] is False
    assert result["error"] == "evals/b"
    failed = [e for e in result["evals"] if not e["passed"]]
    assert len(failed) == 1
    assert "\x1b" not in failed[0]["error"]


def test_audit_error_is_single_line_pii_scrubbed_and_bounded():
    """A2: raw child output (ANSI, keys) reached audit_results.error and
    /api/audit; it must cross the same boundary as client error reports."""
    stderr = "boom \x1b[31mSegmentation fault\x1b[0m sk-ant-SECRETSECRET\n"
    error = audit._parse_synbad_output("", stderr)["error"]
    assert error
    assert "\x1b" not in error
    assert "\n" not in error
    assert "SECRETSECRET" not in error
    assert "sk-ant-****" in error
    assert "Segmentation fault" in error
    assert len(error) <= audit._MAX_ERROR_LEN

    long_error = audit._parse_synbad_output("", ("y" * 2000) + "\n")["error"]
    assert long_error.startswith("no parseable output: ")
    assert len(long_error) <= audit._MAX_ERROR_LEN


def _seed_audited_model(monkeypatch, key=MODEL):
    entry = make_cache_entry(status="online", last_audit_epoch=OLD_EPOCH,
                             last_audit_result=dict(OLD_RESULT))
    monkeypatch.setattr(st, "model_cache", {key: entry})
    monkeypatch.setattr(st, "running_audit", set())
    # _run_audit_managed() records a no-progress backoff through the config-owned
    # interval. This module does not import backend.main, so seed the one field
    # the audit schedule reads instead of depending on another test's import.
    monkeypatch.setattr(st.c, "audit_interval", 3600, raising=False)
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


# ── Auto-archive: persistence, in-flight tests, and the write barrier ──────


class _FakeWriteBatcher:
    """Stands in for db.WriteBatcher: flush() reports success per the contract."""

    def __init__(self, result=True, on_flush=None):
        self.result = result
        self.on_flush = on_flush
        self.calls = 0

    async def flush(self):
        self.calls += 1
        if self.on_flush is not None:
            self.on_flush()
        return self.result


def _seed_offline_model(monkeypatch, key="P::m"):
    """One offline, non-archived model, with the archive map owned by the test."""
    if not hasattr(st.c, "auto_archive_enabled"):
        reload_config()
    monkeypatch.setattr(st, "model_registry", [{"id": key, "provider": "P", "model_id": "m", "name": "m"}])
    monkeypatch.setattr(st, "_archived_model_keys", {})
    monkeypatch.setattr(st, "model_cache", {
        key: make_cache_entry(status="error", degraded_since=time.time() - 10_000),
    })
    for name in ("running_tests", "running_health", "running_audit", "running_probe"):
        monkeypatch.setattr(st, name, set())
    monkeypatch.setattr(st.c, "auto_archive_enabled", True, raising=False)
    monkeypatch.setattr(st.c, "auto_archive_offline_duration", 1, raising=False)
    return key


def _record_archive_calls(monkeypatch):
    """Record the one durable archive call and the cache invalidations."""
    calls = {"archived": [], "invalidated": 0}
    real_archive = sch.db.prune_trailing_failures_and_set_archived

    def archive(keys, source):
        calls["archived"].append((set(keys), source))
        return real_archive(keys, source)

    def invalidate():
        calls["invalidated"] += 1

    monkeypatch.setattr(sch.db, "prune_trailing_failures_and_set_archived", archive)
    monkeypatch.setattr(st, "invalidate_metrics_cache", invalidate)
    monkeypatch.setattr(st, "invalidate_providers_cache", lambda: None)
    return calls


def test_auto_archive_defers_when_barrier_flush_fails(monkeypatch):
    """DBA1b: a failed barrier flush must archive nothing this cycle.

    Before the fix the result was ignored, so the archive+prune ran over
    pre-prune rows and the requeued failure landed afterwards - cache
    total=1/online against DB total=3/error with two rows still present.
    """
    _seed_offline_model(monkeypatch)
    calls = _record_archive_calls(monkeypatch)
    warnings = []
    monkeypatch.setattr(st.log, "warning", lambda msg, *a, **k: warnings.append(msg % a if a else msg))
    batcher = _FakeWriteBatcher(result=False)
    monkeypatch.setattr(sch.db, "write_batcher", batcher)

    asyncio.run(sch.apply_auto_archive())

    assert batcher.calls == 1
    assert calls["archived"] == []  # no archive sequence
    assert st._archived_model_keys == {}  # no in-memory archive
    assert calls["invalidated"] == 0
    assert len(warnings) == 1
    assert "auto-archive deferred" in warnings[0]


def test_auto_archive_skips_model_with_test_in_flight(fresh_db, monkeypatch):
    """DBA2b: a model whose test can still land must not be archived/pruned."""
    key = _seed_offline_model(monkeypatch)
    calls = _record_archive_calls(monkeypatch)
    monkeypatch.setattr(sch.db, "write_batcher", _FakeWriteBatcher())
    st.running_health.add(key)

    asyncio.run(sch.apply_auto_archive())
    assert st._archived_model_keys == {}
    assert calls["archived"] == []

    # The next cycle, with nothing running, archives it.
    st.running_health.discard(key)
    asyncio.run(sch.apply_auto_archive())
    assert st._archived_model_keys == {key: "auto"}
    assert calls["archived"] == [({key}, "auto")]


def test_auto_archive_rechecks_inflight_after_barrier(monkeypatch):
    """A test dispatched while the barrier flush is awaited also defers."""
    key = _seed_offline_model(monkeypatch)
    calls = _record_archive_calls(monkeypatch)
    batcher = _FakeWriteBatcher(on_flush=lambda: st.running_health.add(key))
    monkeypatch.setattr(sch.db, "write_batcher", batcher)

    asyncio.run(sch.apply_auto_archive())

    assert batcher.calls == 1
    assert calls["archived"] == []
    assert st._archived_model_keys == {}


def test_auto_archive_leaves_memory_untouched_when_persist_fails(fresh_db, monkeypatch):
    """DBA3: memory follows the DB; a rejected archive changes nothing.

    The prune and the archived flag are one transaction, so a failed persist
    also leaves the trailing history in place. Pre-fix the prune had already
    committed when the flag write raised.
    """
    key = _seed_offline_model(monkeypatch)
    calls = _record_archive_calls(monkeypatch)
    errors = []
    monkeypatch.setattr(st, "log_error", lambda msg, exc=None: errors.append((msg, exc)))
    monkeypatch.setattr(sch.db, "write_batcher", _FakeWriteBatcher())

    def boom(*_args, **_kwargs):
        raise RuntimeError("archived-state persist failed")

    monkeypatch.setattr(sch.db, "_set_archived_locked", boom)
    asyncio.run(sch.apply_auto_archive())

    assert st._archived_model_keys == {}
    assert calls["archived"] == [({key}, "auto")], "the sequence was not attempted"
    assert calls["invalidated"] == 0
    assert len(errors) == 1
    assert "nothing archived" in errors[0][0]


def test_auto_archive_healthy_path_archives_prunes_and_invalidates(fresh_db, monkeypatch):
    key = _seed_offline_model(monkeypatch)
    calls = _record_archive_calls(monkeypatch)
    batcher = _FakeWriteBatcher()
    monkeypatch.setattr(sch.db, "write_batcher", batcher)

    asyncio.run(sch.apply_auto_archive())

    assert batcher.calls == 1  # the barrier ran before the mutation
    assert calls["archived"] == [({key}, "auto")]
    assert st._archived_model_keys == {key: "auto"}
    assert calls["invalidated"] == 1


# ── Concurrency gates: a reload changes the limit, never the gate ──────────


async def _wait_until(predicate, what):
    """Poll to a bounded deadline for an async side effect to land."""
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture
def reload_limits(tmp_path, monkeypatch):
    """Drive the real ``reload_config`` with explicit concurrency limits.

    Writes temporary copies of the tracked config templates with the limit
    overridden, points the env overrides at them, and reloads - the same code
    path the watcher runs on a YAML edit. On teardown the original config is
    reloaded so gate limits do not leak into later tests.
    """
    original = {name: os.environ[name] for name in ("MW_APP_YAML", "MW_MODELS_YAML")}

    def apply(*, max_concurrent, provider_concurrency):
        app_path = tmp_path / f"app-{max_concurrent}-{provider_concurrency}.yaml"
        app_text = Path(original["MW_APP_YAML"]).read_text()
        app_path.write_text(re.sub(
            r"(?m)^(\s*)max_concurrent_tests:.*$",
            rf"\g<1>max_concurrent_tests: {max_concurrent}",
            app_text,
            count=1,
        ))
        models_path = tmp_path / f"models-{max_concurrent}-{provider_concurrency}.yaml"
        models_cfg = yaml.safe_load(Path(original["MW_MODELS_YAML"]).read_text())
        for provider in models_cfg["providers"]:
            provider["concurrent_models"] = provider_concurrency
        models_path.write_text(yaml.safe_dump(models_cfg))
        monkeypatch.setenv("MW_APP_YAML", str(app_path))
        monkeypatch.setenv("MW_MODELS_YAML", str(models_path))
        reload_config()
        assert st.c.max_concurrent_tests == max_concurrent

    yield apply

    for name, value in original.items():
        os.environ[name] = value
    reload_config()


def test_reload_while_busy_never_oversubscribes(reload_limits):
    """The reported defect: one in-flight test plus one after reload ran two
    concurrent under a limit of one. The gates must survive the reload."""
    reload_limits(max_concurrent=1, provider_concurrency=1)
    provider = sch.get_provider_for(st.model_registry[0]["id"])["name"]

    async def scenario():
        global_gate = sch._get_global_gate()
        provider_gate = sch._get_provider_gate(provider)
        await global_gate.acquire()
        await provider_gate.acquire()

        reload_limits(max_concurrent=1, provider_concurrency=1)

        # Same gate objects, same holders, same ceiling - not a fresh permit set.
        assert sch._get_global_gate() is global_gate
        assert sch._get_provider_gate(provider) is provider_gate
        assert (global_gate.active, provider_gate.active) == (1, 1)
        assert (global_gate.limit, provider_gate.limit) == (1, 1)

        next_global = asyncio.create_task(global_gate.acquire())
        next_provider = asyncio.create_task(provider_gate.acquire())
        await _wait_until(lambda: global_gate.waiters == 1 and provider_gate.waiters == 1,
                          "both post-reload acquires to queue")
        assert (global_gate.active, provider_gate.active) == (1, 1)
        assert not next_global.done()
        assert not next_provider.done()

        # After the holders release, the reloaded limit (1) is what is enforced:
        # exactly one successor is admitted per gate, never two.
        global_gate.release()
        provider_gate.release()
        await asyncio.wait_for(asyncio.gather(next_global, next_provider), timeout=5)
        assert (global_gate.active, provider_gate.active) == (1, 1)

        third = asyncio.create_task(global_gate.acquire())
        await _wait_until(lambda: global_gate.waiters == 1, "a third acquire to queue")
        assert not third.done()
        third.cancel()
        with pytest.raises(asyncio.CancelledError):
            await third

        global_gate.release()
        provider_gate.release()
        assert (global_gate.active, provider_gate.active) == (0, 0)

    asyncio.run(scenario())


def test_reload_to_higher_limit_wakes_waiter_immediately(reload_limits):
    """A raised ceiling admits queued work without waiting for a release."""
    reload_limits(max_concurrent=1, provider_concurrency=1)

    async def scenario():
        gate = sch._get_global_gate()
        await gate.acquire()
        waiter = asyncio.create_task(gate.acquire())
        await _wait_until(lambda: gate.waiters == 1, "the waiter to queue")
        assert not waiter.done()

        reload_limits(max_concurrent=3, provider_concurrency=1)

        await asyncio.wait_for(waiter, timeout=5)  # no release happened
        assert gate.limit == 3
        assert gate.active == 2
        gate.release()
        gate.release()
        assert gate.active == 0

    asyncio.run(scenario())


def test_reload_to_lower_limit_keeps_inflight_and_drains(reload_limits):
    """A reduced ceiling never kills a running test: it waits for holders."""
    reload_limits(max_concurrent=3, provider_concurrency=3)

    async def scenario():
        gate = sch._get_global_gate()
        for _ in range(3):
            await gate.acquire()
        waiter = asyncio.create_task(gate.acquire())
        await _wait_until(lambda: gate.waiters == 1, "the fourth acquire to queue")

        reload_limits(max_concurrent=1, provider_concurrency=3)

        assert gate.limit == 1
        assert gate.active == 3  # in-flight holders keep their permits
        assert not waiter.done()  # nothing new is granted above the new ceiling

        gate.release()
        assert (gate.active, waiter.done()) == (2, False)
        gate.release()
        assert (gate.active, waiter.done()) == (1, False)
        gate.release()
        await asyncio.wait_for(waiter, timeout=5)
        assert (gate.active, gate.limit) == (1, 1)
        gate.release()
        assert gate.active == 0

    asyncio.run(scenario())


def test_cancelled_waiter_does_not_consume_a_permit(reload_limits):
    reload_limits(max_concurrent=1, provider_concurrency=1)

    async def scenario():
        gate = sch._get_global_gate()
        await gate.acquire()
        waiter = asyncio.create_task(gate.acquire())
        await _wait_until(lambda: gate.waiters == 1, "the waiter to queue")

        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert (gate.waiters, gate.active) == (0, 1)  # slot freed, no permit taken

        gate.release()
        await asyncio.wait_for(gate.acquire(), timeout=5)
        assert gate.active == 1
        gate.release()
        assert gate.active == 0

    asyncio.run(scenario())


def test_waiter_cancelled_after_grant_hands_permit_on(reload_limits):
    """A permit granted to a waiter that dies before resuming must not leak."""
    reload_limits(max_concurrent=1, provider_concurrency=1)

    async def scenario():
        gate = sch._get_global_gate()
        await gate.acquire()
        waiter = asyncio.create_task(gate.acquire())
        await _wait_until(lambda: gate.waiters == 1, "the waiter to queue")

        gate.release()  # grants the permit to the waiter's future
        waiter.cancel()  # ...which dies before it can claim it
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert gate.active == 0

        await asyncio.wait_for(gate.acquire(), timeout=5)
        assert gate.active == 1
        gate.release()
        assert gate.active == 0

    asyncio.run(scenario())


def test_removed_provider_gate_dropped_only_when_idle(reload_limits):
    reload_limits(max_concurrent=1, provider_concurrency=1)
    gate = ConcurrencyGate(1, name="provider:Ghost")
    sch._provider_gates["Ghost"] = gate
    try:
        async def scenario():
            await gate.acquire()
            sch.apply_concurrency_limits()
            assert sch._provider_gates["Ghost"] is gate  # busy: never yanked
            gate.release()
            sch.apply_concurrency_limits()
            assert "Ghost" not in sch._provider_gates

        asyncio.run(scenario())
    finally:
        sch._provider_gates.pop("Ghost", None)


def test_run_test_respects_reload_limits(reload_limits, monkeypatch):
    """End-to-end through the defensive ``run_test`` path: a queued test stays
    queued at the old limit and starts as soon as the reload raises it."""
    reload_limits(max_concurrent=1, provider_concurrency=1)
    provider = "Example OpenAI-Compatible"
    keys = [entry["id"] for entry in st.model_registry if entry["provider"] == provider]
    assert len(keys) >= 2
    key_a, key_b = keys[:2]

    entered = []
    in_flight = {"now": 0, "peak": 0}
    release_stream = asyncio.Event()

    async def fake_stream(provider_cfg, prompt, test_type="benchmark"):
        in_flight["now"] += 1
        in_flight["peak"] = max(in_flight["peak"], in_flight["now"])
        entered.append(provider_cfg["model_id"])
        await release_stream.wait()
        in_flight["now"] -= 1
        # Enough output to avoid the insufficient-output retry path.
        return {
            "success": True,
            "available": True,
            "test_type": test_type,
            "completion_tokens": st.c.benchmark_min_tokens + 1,
            "token_count": st.c.benchmark_min_chunks + 1,
        }

    async def fake_record_result(model_key, record, available, cache):
        return (100.0, None, None, None)

    async def fake_noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(sch, "stream_test", fake_stream)
    monkeypatch.setattr(sch.db, "get_resume_attempt", lambda *_a, **_k: 0)
    monkeypatch.setattr(sch.db, "record_result_async", fake_record_result)
    monkeypatch.setattr(sch, "_broadcast_result", fake_noop)
    monkeypatch.setattr(sch, "check_tps_degradation", lambda *_a, **_k: None)
    monkeypatch.setattr(sch, "check_ttft_degradation", lambda *_a, **_k: None)
    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_noop)
    monkeypatch.setattr(st, "running_tests", set())
    monkeypatch.setattr(st, "running_health", set())

    async def scenario():
        task_a = asyncio.create_task(sch.run_test(key_a))
        await _wait_until(lambda: len(entered) == 1, "the first test to stream")

        task_b = asyncio.create_task(sch.run_test(key_b))
        await _wait_until(lambda: sch._get_global_gate().waiters == 1, "the second test to queue")
        assert len(entered) == 1  # still one: the limit is 1 on both gates
        assert sch._get_provider_gate(provider).waiters == 0
        assert in_flight["peak"] == 1

        reload_limits(max_concurrent=2, provider_concurrency=2)

        await _wait_until(lambda: len(entered) == 2, "the queued test to start after the raise")
        assert in_flight["peak"] == 2

        release_stream.set()
        await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=5)
        assert sch._get_global_gate().active == 0
        assert sch._get_provider_gate(provider).active == 0

    try:
        asyncio.run(scenario())
    finally:
        st.model_cache.pop(key_a, None)
        st.model_cache.pop(key_b, None)



# ── Lifespan re-entry and shutdown isolation ─────────────────────────────


def test_startup_aborts_when_the_registry_sync_fails(monkeypatch, caplog):
    """A boot-time sync failure must not serve a registry SQLite disagrees with.

    ``apply_db_changes()`` logs the cause and returns False. Startup adds the
    decision only (one cause-free ERROR) and raises before any scheduler or
    batcher task starts, so uvicorn exits nonzero instead of publishing
    providers/models the durable store does not know about.
    """
    import backend.main as main

    sync_results = []

    async def fail_sync(result):
        sync_results.append(result)
        return False

    monkeypatch.setattr(main, "reload_config", dict)
    monkeypatch.setattr(main, "apply_db_changes", fail_sync)
    monkeypatch.setattr(main.db, "init", lambda: None)
    monkeypatch.setattr(
        main.db, "reconcile_model_state",
        lambda: pytest.fail("startup continued past the failed registry sync"),
    )
    monkeypatch.setattr(
        st, "create_task",
        lambda *a, **k: pytest.fail("a background task started before the sync gate"),
    )
    monkeypatch.setattr(
        main.db, "WriteBatcher",
        lambda *a, **k: pytest.fail("the write batcher started before the sync gate"),
    )
    monkeypatch.setattr(
        sch, "BroadcastBatcher",
        lambda *a, **k: pytest.fail("the broadcast batcher started before the sync gate"),
    )
    close_calls = []
    monkeypatch.setattr(main.db, "close", lambda: close_calls.append(1))

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"), \
            pytest.raises(SystemExit) as excinfo:
        asyncio.run(main._startup())

    assert str(excinfo.value) == "FATAL: database registry sync failed at startup"
    assert [record.getMessage() for record in caplog.records
            if record.levelno == logging.ERROR] == [
        "FATAL: database registry sync failed at startup - refusing to serve a "
        "registry that disagrees with SQLite",
    ]
    assert sync_results == [{}]
    assert len(close_calls) <= 1, "the DB was closed more than once"


def test_second_startup_after_shutdown_can_create_a_client_and_serve(monkeypatch):
    """_shutting_down was never reset, so a second lifespan raised forever."""
    import httpx

    import backend.main as main

    monkeypatch.setattr(st, "_shutting_down", False)

    async def scenario():
        await main._startup()
        await main._shutdown()
        assert st._shutting_down is True
        try:
            await main._startup()
            assert st._shutting_down is False
            client = st.get_http_client()  # raised RuntimeError before the fix
            assert not client.is_closed
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as probe:
                resp = await probe.get("/livez")
            assert resp.status_code == 200
            assert resp.json() == {"status": "alive"}
        finally:
            await main._shutdown()

    asyncio.run(scenario())


def test_shutdown_closes_the_db_even_when_a_batcher_stop_raises(fresh_db, monkeypatch):
    """One failing stop used to skip every remaining step, including db.close()."""
    import backend.main as main

    class _RaisingBatcher:
        async def stop(self):
            raise RuntimeError("stop failed")

    monkeypatch.setattr(main.st, "_shutting_down", False)
    monkeypatch.setattr(main.st, "_scheduler_task", None)
    monkeypatch.setattr(main.st, "_config_watcher_task", None)
    monkeypatch.setattr(main.db, "write_batcher", _RaisingBatcher())
    monkeypatch.setattr(sch, "broadcast_batcher", _RaisingBatcher())

    asyncio.run(main._shutdown())  # must not raise

    assert main.db._write_conn is None, "db.close was skipped after a stop failure"


def test_shutdown_drains_durable_work_before_closing_websockets(fresh_db, monkeypatch):
    """Durability owns the first part of the grace period, not the WS close.

    A stalled ``close_all`` used to run before the write batcher stopped, so
    the only rows that exist nowhere else could be SIGKILLed with the buffer
    still resident. The new order is notify -> producers cancelled -> both
    batchers drained -> close_all; a close that parks for a whole budget
    cannot move the batchers.
    """
    import backend.main as main

    order: list[str] = []

    class _RecordingBatcher:
        def __init__(self, label):
            self.label = label

        async def stop(self):
            order.append(self.label)

        def buffered_count(self):
            return 0

    async def _notify(reason="restart"):
        order.append("notify")

    async def _close_all(code=1001, reason="server restarting"):
        order.append("close_all_start")
        await asyncio.sleep(0.3)  # a parked peer spending its budget
        order.append("close_all_end")

    monkeypatch.setattr(main.st, "_shutting_down", False)
    monkeypatch.setattr(main.st, "_scheduler_task", None)
    monkeypatch.setattr(main.st, "_config_watcher_task", None)
    monkeypatch.setattr(main.db, "write_batcher", _RecordingBatcher("write_stop"))
    monkeypatch.setattr(sch, "broadcast_batcher", _RecordingBatcher("broadcast_stop"))
    monkeypatch.setattr(main.ws_mgr, "shutdown_notify", _notify)
    monkeypatch.setattr(main.ws_mgr, "close_all", _close_all)

    asyncio.run(main._shutdown())

    assert order == [
        "notify", "write_stop", "broadcast_stop", "close_all_start", "close_all_end",
    ], order
    assert main.db._write_conn is None, "db.close was skipped after the WS close"


def test_shutdown_closes_the_db_even_when_close_all_raises(fresh_db, monkeypatch):
    """The WS close is a best-effort step; a raise must not skip the DB close."""
    import backend.main as main

    async def _close_all(code=1001, reason="server restarting"):
        raise RuntimeError("close_all failed")

    monkeypatch.setattr(main.st, "_shutting_down", False)
    monkeypatch.setattr(main.st, "_scheduler_task", None)
    monkeypatch.setattr(main.st, "_config_watcher_task", None)
    monkeypatch.setattr(main.db, "write_batcher", None)
    monkeypatch.setattr(sch, "broadcast_batcher", None)
    monkeypatch.setattr(main.ws_mgr, "close_all", _close_all)

    asyncio.run(main._shutdown())  # must not raise
    assert main.db._write_conn is None


def test_final_flush_webhook_uses_the_open_client_during_shutdown(fresh_db, monkeypatch):
    """A2-6: ``_shutting_down`` must refuse only CREATING an HTTP client.

    ``_shutdown`` sets the flag before the batcher stops, and the client is
    closed after that drain. Refusing the already-open client dropped every
    webhook the final flush dispatched.
    """
    import httpx

    import backend.main as main
    from backend import notifications

    monkeypatch.setattr(st, "_shutting_down", False)
    monkeypatch.setattr(st, "_scheduler_task", None)
    monkeypatch.setattr(st, "_config_watcher_task", None)
    monkeypatch.setattr(main.db, "write_batcher", None)
    sent: list[str] = []

    def handler(request):
        sent.append(str(request.url))
        return httpx.Response(200, text="ok")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(st, "_http_client", client)

    class _FlushWebhookBatcher:
        async def stop(self):
            assert st._shutting_down is True
            assert st.get_http_client() is client, \
                "the open client was refused during shutdown"
            await notifications.send_webhook(
                {"name": "flush", "url": "https://example.invalid/flush"}, {"x": 1}
            )

    monkeypatch.setattr(sch, "broadcast_batcher", _FlushWebhookBatcher())
    try:
        asyncio.run(main._shutdown())
    finally:
        st._http_client = None

    assert sent == ["https://example.invalid/flush"], \
        "the final flush webhook never reached the transport"
    assert client.is_closed, "shutdown must close the client after the drain"
    with pytest.raises(RuntimeError):
        st.get_http_client()
