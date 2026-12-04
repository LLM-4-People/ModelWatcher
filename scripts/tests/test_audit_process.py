"""Audit process lifecycle, result ratio, and error-boundary invariants.

Each test locks a defect observed in review:

* a cancelled audit left the SynBad child running after the server was gone;
* termination waited on ``proc.wait()``, which can park forever after a
  cancelled ``communicate()``, burning the whole deadline and logging a false
  "not reaped" (the new primitive re-reads ``returncode``);
* a partial summary that named a failure but had no "❌ ... failed" line
  reported ``passed == total`` - a 100% pass rate next to a failure;
* raw child output (ANSI escapes, API keys) was persisted verbatim into
  ``audit_results.error`` and served by /api/audit;
* a cancelled or crashed audit erased the last completed audit from the cache
  while ``last_audit_epoch`` (and the DB row) survived.
"""
import asyncio
import contextlib
import logging
import os
import signal
import sys
import time

import pytest

import backend.audit as audit
import backend.model_info as model_info
import backend.scheduler as sch
import backend.state as st
from backend.metrics import make_cache_entry

MODEL = "P::m"
OLD_EPOCH = 111.0
OLD_RESULT = {"passed": 9, "total": 10, "ts_epoch": OLD_EPOCH}
PROVIDER = {"api_key": "k", "api_url": "https://provider.invalid"}


@pytest.fixture(autouse=True)
def _configured():
    """Populate ``c``: the audit runner now reads its configured interval."""
    from backend.config import reload_config

    reload_config()
    sch._DISPATCH_BACKOFF.clear()
    yield
    sch._DISPATCH_BACKOFF.clear()


# ── Audit child process: terminate once, observe the exit ──────────────────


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

    async def scenario():
        task = asyncio.create_task(audit._run_synbad_suite(PROVIDER, "m", MODEL))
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

    async def scenario():
        task = asyncio.create_task(audit._run_synbad_suite(PROVIDER, "m", MODEL))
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

    async def scenario():
        before = asyncio.all_tasks()
        started = time.monotonic()
        result = await audit._run_synbad_suite(PROVIDER, "m", MODEL)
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


def test_child_output_over_the_cap_fails_and_reports_no_passed_eval(
    tmp_path, monkeypatch, caplog,
):
    """Round-12 L4: the child's output had no byte bound.

    ``communicate()`` returns the whole stream, so this child's 2x cap was
    buffered and parsed; the bounded reader must stop at the cap, kill the
    child, and never publish a truncated result as a measurement.
    """
    caplog.set_level(logging.WARNING, logger="modelwatcher")
    pid_file = tmp_path / "child.pid"
    fake = tmp_path / "fake-synbad"
    fake.write_text(
        "#!/bin/sh\n"
        f"echo $$ > '{pid_file}'\n"
        f"exec {sys.executable} -c \"import sys,time; "
        f"sys.stdout.write('x' * {2 * audit._MAX_CHILD_STREAM_BYTES}); "
        "sys.stdout.flush(); time.sleep(60)\"\n"
    )
    fake.chmod(0o755)
    monkeypatch.setattr(audit, "_SYNBAD_BIN", str(fake))
    monkeypatch.setattr(st.c, "test_timeout", 20.0, raising=False)
    monkeypatch.setattr(st.c, "audit_suites", {}, raising=False)

    async def scenario():
        before = asyncio.all_tasks()
        started = time.monotonic()
        result = await audit._run_synbad_suite(PROVIDER, "m", MODEL)
        return result, time.monotonic() - started, asyncio.all_tasks() - before

    result, elapsed, leaked = asyncio.run(scenario())
    pid = int(pid_file.read_text().strip())
    assert result["error"].startswith("output too large"), result
    assert str(audit._MAX_CHILD_STREAM_BYTES) in result["error"], result
    assert result["passed"] == 0, result
    assert result["total"] == 0 and result["evals"] == [], result
    assert result["success"] is False, result
    assert elapsed < 5.0, f"the cap path took {elapsed:.2f}s"
    assert leaked == set(), f"the bounded readers left pending tasks: {leaked}"
    assert not _pid_alive(pid)


def test_child_output_is_collected_and_parsed(tmp_path, monkeypatch):
    """The bounded readers must not change a normal run's result."""
    fake = tmp_path / "fake-synbad"
    fake.write_text(
        "#!/bin/sh\n"
        "echo 'Running evals/a... ✅ passed'\n"
        "echo 'Running evals/b... ✅ passed'\n"
    )
    fake.chmod(0o755)
    monkeypatch.setattr(audit, "_SYNBAD_BIN", str(fake))
    monkeypatch.setattr(st.c, "test_timeout", 10.0, raising=False)
    monkeypatch.setattr(st.c, "audit_suites", {}, raising=False)

    result = asyncio.run(audit._run_synbad_suite(PROVIDER, "m", MODEL))

    assert result["success"] is True, result
    assert (result["passed"], result["total"], result["pass_rate"]) == (2, 2, 1.0)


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


# ── A run that produced no result owns no result ───────────────────────────


def _seed_audited_model(monkeypatch, key=MODEL):
    entry = make_cache_entry(status="online", last_audit_epoch=OLD_EPOCH,
                             last_audit_result=dict(OLD_RESULT))
    monkeypatch.setattr(st, "model_cache", {key: entry})
    monkeypatch.setattr(st, "running_audit", set())
    return key, entry


async def _wait_event(event, what, *, polls=500, delay=0.01):
    """Wait for an event, but fail the test if it never arrives.

    The deleted lifecycle copy used this bounded guard; the inline audit copy
    without it passed even when the audit never started.
    """
    for _ in range(polls):
        if event.is_set():
            return
        await asyncio.sleep(delay)
    raise AssertionError(f"timed out waiting for {what}")


def test_cancelled_audit_preserves_last_completed_result(monkeypatch):
    key, entry = _seed_audited_model(monkeypatch)
    started = asyncio.Event()

    async def hanging(model_key):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(audit, "run_audit_test", hanging)

    async def scenario():
        # Mutant: a never-starting audit must fail the bounded wait instead of
        # reaching cancel-before-start and passing vacuously.
        with pytest.raises(AssertionError, match="the audit to start"):
            await _wait_event(asyncio.Event(), "the audit to start", polls=1, delay=0)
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


# ── Reasoning detection: the audit reads the one thinking vocabulary ───────


@pytest.mark.parametrize("value", ["enabled", "effort", "budget:4096", True, 1])
def test_rich_thinking_values_run_the_reasoning_evals(monkeypatch, value):
    """A value the card renders as Thinking must not become --skip-reasoning.

    ``_model_has_thinking`` kept its own word list (enabled/1/yes/true), so the
    rich forms model_info publishes - "effort" and "budget:N" - were read as no
    reasoning while the model card showed the Thinking badge.
    """
    monkeypatch.setitem(st.model_info_cache, MODEL, {"thinking": value})
    assert audit._model_has_thinking(MODEL) is True
    assert audit._synbad_skip_reasoning(MODEL) is False


@pytest.mark.parametrize("value", [False, None, "0", "disabled", "", 0])
def test_falsey_thinking_values_still_skip_the_reasoning_evals(monkeypatch, value):
    monkeypatch.setitem(st.model_info_cache, MODEL, {"thinking": value})
    assert audit._model_has_thinking(MODEL) is False
    assert audit._synbad_skip_reasoning(MODEL) is True


def test_reasoning_effort_metadata_keeps_the_reasoning_evals(monkeypatch):
    """Declared effort -> "effort" in model_info -> no --skip-reasoning."""
    info = model_info.extract_model_info({"metadata.capabilities.reasoning_effort": True})
    assert info["thinking"] == "effort"
    monkeypatch.setitem(st.model_info_cache, MODEL, info)
    assert audit._synbad_skip_reasoning(MODEL) is False
