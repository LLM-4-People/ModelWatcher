"""Audit test runner - executes third-party compliance test suites.

Runs external CLI tools (currently SynBad) against model API endpoints
and records pass/fail results. Audit results are informational only -
they do not affect model status or trigger notifications.

Each suite is configured under ``suites`` in audits.yaml. The suite
runner is selected by suite name; new suites are added by extending
``_SUITE_RUNNERS`` and ``_SUITE_CHECKS``.

Reasoning evals: skip_reasoning is auto-detected from model_info_cache
(the ``thinking`` field) - models with thinking=true run reasoning
evals, others skip them. Set skip_reasoning explicitly in audits.yaml
to override auto-detection.
"""

import asyncio
import contextlib
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import backend.state as st
from backend.models import get_provider_for
from backend.security import scrub_pii, scrub_urls, single_line
from backend.state import parse_model_key

_SUITE_RUNNERS: dict[str, Callable[[dict, str, str], Awaitable[dict]]] = {}
_SUITE_CHECKS: dict[str, Callable[[], bool]] = {}

_MAX_ERROR_LEN = 300
_MAX_RESPONSE_LEN = 4000

# How long a killed audit child gets to disappear before we stop waiting.
# SIGKILL cannot be ignored, so this only bounds a process stuck in
# uninterruptible sleep; the audit result is already forfeited either way.
_TERMINATE_WAIT_S = 5.0
# Poll interval for observing the exit. Short enough to add no measurable
# shutdown latency, long enough not to spin the event loop.
_TERMINATE_POLL_S = 0.02


def _find_synbad_bin() -> str:
    """Resolve the SynBad binary path.

    Priority:
    1. SYNBAD_BIN environment variable
    2. 'synbad' on PATH (shutil.which)
    3. Local node_modules/.bin/synbad relative to project root
    """
    explicit = os.environ.get("SYNBAD_BIN")
    if explicit:
        return explicit
    import shutil
    on_path = shutil.which("synbad")
    if on_path:
        return on_path
    return str(Path(__file__).resolve().parent.parent / "node_modules" / ".bin" / "synbad")


_SYNBAD_BIN = _find_synbad_bin()

# SynBad CLI output format (stdout/stderr) that _parse_synbad_output parses:
#   stdout: "Running <name>... ✅ passed\n"           (pass, single line)
#   stderr: "Response:\n{...JSON...}\n<ErrorType>: <msg>\n<continuation>\n    at ...\n❌ <name> failed"  (fail)
#   stdout: "✅ All evals passed!"                   (all-pass summary)
#   stdout: "N/M evals passed. Failures:\n- <name>" (partial summary)
_EVAL_PASSED_RE = re.compile(r"Running\s+([\w/\-]+)\.\.\..*✅\s*passed")
_EVAL_FAILED_RE = re.compile(r"❌\s+([\w/\-]+)\s+failed")
_ERR_MSG_RE = re.compile(r"^(\w+Error(?:\s+\[\w+\])?)\s*:\s*(.+)")
_SUMMARY_RE = re.compile(r"(\d+)/(\d+)\s+evals\s+passed")
_RESPONSE_RE = re.compile(r"^Response:\s*$")
_FAILURE_ITEM_RE = re.compile(r"^[-*]\s+([\w/.\-]+)\s*$")

_ERR_BASE = {"suite": "synbad", "passed": 0, "total": 0, "pass_rate": 0.0, "evals": [], "success": False}


def _model_has_thinking(model_key: str) -> bool:
    """Check model_info_cache for reasoning/thinking capability.

    The vocabulary is ``state.normalize_thinking``'s - the same rule that
    persists and renders the value. A second word list here read the rich forms
    ("effort", "budget:4096") as no reasoning, even though the card rendered
    them as Thinking, so the audit ran with --skip-reasoning.
    """
    info = st.model_info_cache.get(model_key)
    if not info:
        return False
    return st.normalize_thinking(info.get("thinking")) is not None


def _synbad_skip_reasoning(model_key: str) -> bool:
    """Decide whether to skip reasoning evals for a model.

    Explicit config override takes priority; otherwise auto-detect from
    model_info. Returns True to skip reasoning evals.
    """
    suite_cfg = st.c.audit_suites.get("synbad", {})
    explicit = suite_cfg.get("skip_reasoning")
    if explicit is not None:
        return explicit
    return not _model_has_thinking(model_key)


def _get_synbad_version() -> str | None:
    """Read synbad version from its package.json.

    Handles both nvm global installs (bin → lib/node_modules/@syntheticlab/synbad/)
    and local node_modules installs. Falls back to the version recorded in
    audits.yaml config if the package.json cannot be located.
    """
    try:
        bin_path = Path(_SYNBAD_BIN).resolve()
        for parent in bin_path.parents:
            pkg = parent / "@syntheticlab" / "synbad" / "package.json"
            if pkg.is_file():
                with open(pkg) as f:
                    return json.load(f).get("version")
        pkg = bin_path.parent.parent / "package.json"
        if pkg.is_file():
            with open(pkg) as f:
                d = json.load(f)
                if d.get("name") == "@syntheticlab/synbad":
                    return d.get("version")
    except Exception:
        st.log_error("Failed to read synbad version from package.json")
    return st.c.audit_suites.get("synbad", {}).get("version")


def _parse_tool_args(response: dict) -> dict:
    """Parse tool_calls.function.arguments from JSON strings to objects.

    Adds explicit None/[] for missing content/tool_calls keys so downstream
    consumers can rely on the fields always being present.
    """
    if "content" not in response:
        response["content"] = None
    tool_calls = response.get("tool_calls")
    if tool_calls is None:
        response["tool_calls"] = []
        return response
    if not isinstance(tool_calls, list):
        return response
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function")
        if not isinstance(fn, dict):
            continue
        args = fn.get("arguments")
        if isinstance(args, str):
            with contextlib.suppress(json.JSONDecodeError, ValueError):
                fn["arguments"] = json.loads(args)
    return response


def _stderr_tail(stderr: str) -> str:
    """Return a bounded, single-line tail of stderr for an unparseable run."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if not lines:
        return ""
    return " | ".join(lines[-3:])[-_MAX_ERROR_LEN:]


def _clean_audit_error(value: str | None) -> str | None:
    """Single-line, PII-scrubbed audit error text.

    The audit error is persisted in ``audit_results.error`` and served by
    /api/audit, so it crosses the same boundary rule as client error reports:
    one bounded line with no control characters (ANSI drives terminals and
    U+2028 forges log lines), API keys and org IDs redacted.
    """
    if not value:
        return value
    # SynBad's stderr can echo the endpoint URL; its path/query is a provider
    # capability, so keep the origin and the non-URL diagnosis. scrub_urls
    # also applies the shared single-line rule and the length bound.
    return scrub_urls(scrub_pii(value), _MAX_ERROR_LEN)


def _parse_failure_names(text: str) -> list[str]:
    """Extract eval names from SynBad's ``Failures:`` list block."""
    names: list[str] = []
    in_block = False
    for line in text.splitlines():
        stripped = line.strip()
        if "failures:" in stripped.lower():
            in_block = True
            continue
        if not in_block:
            continue
        m = _FAILURE_ITEM_RE.match(stripped)
        if m:
            name = m.group(1)
            if name not in names:
                names.append(name)
            continue
        if stripped:
            in_block = False
    return names


def _parse_synbad_output(stdout: str, stderr: str) -> dict:
    evals = []
    passed = 0
    total = 0

    for line in stdout.splitlines():
        m = _EVAL_PASSED_RE.match(line.strip())
        if m:
            evals.append({"name": m.group(1), "passed": True})
            passed += 1
            total += 1

    # Parse failures from stderr. SynBad emits per-failure blocks where a
    # "Response:" marker starts a JSON blob, followed by an error line and
    # optional continuation, then a "❌ <name> failed" terminator.
    current_error = None
    current_response = None
    in_response = False
    in_error_cont = False
    response_brace_depth = 0
    response_buf = []

    for line in stderr.splitlines():
        stripped = line.strip()
        m = _EVAL_FAILED_RE.match(stripped)
        if m:
            in_error_cont = False
            eval_entry = {"name": m.group(1), "passed": False,
                          "error": _clean_audit_error(current_error)}
            if current_response is not None:
                eval_entry["response"] = current_response
            evals.append(eval_entry)
            total += 1
            current_error = None
            current_response = None
            in_response = False
            response_brace_depth = 0
            response_buf = []
            continue
        if _RESPONSE_RE.match(stripped):
            in_error_cont = False
            in_response = True
            response_buf = []
            response_brace_depth = 0
            continue
        if in_response:
            response_buf.append(line)
            response_brace_depth += line.count("{") - line.count("}")
            if response_brace_depth <= 0:
                raw = "\n".join(response_buf)
                try:
                    current_response = _parse_tool_args(json.loads(raw))
                except (json.JSONDecodeError, ValueError):
                    current_response = raw[:_MAX_RESPONSE_LEN]
                in_response = False
                response_buf = []
                response_brace_depth = 0
            continue
        em = _ERR_MSG_RE.match(stripped)
        if em:
            current_error = f"{em.group(1)}: {em.group(2)}"[:_MAX_ERROR_LEN]
            in_error_cont = True
            continue
        if in_error_cont:
            if not stripped:
                continue
            if stripped.startswith("at "):
                in_error_cont = False
                continue
            if current_error and len(current_error) < _MAX_ERROR_LEN - 10:
                current_error = f"{current_error} {stripped}"[:_MAX_ERROR_LEN]

    m = _SUMMARY_RE.search(stdout)
    if m:
        passed = int(m.group(1))
        total = int(m.group(2))

    # SynBad's partial summary names failures in a "Failures:" list without an
    # "❌ ... failed" line, so parse that block too. Without it a 2/3 run had
    # no failed eval and therefore error=None.
    failure_names = _parse_failure_names(stdout)
    for name in _parse_failure_names(stderr):
        if name not in failure_names:
            failure_names.append(name)
    known = {e["name"] for e in evals}
    for name in failure_names:
        if name not in known:
            evals.append({"name": name, "passed": False})
            known.add(name)

    evals.sort(key=lambda e: e["name"])

    failed_names = [e["name"] for e in evals if not e.get("passed")]
    # Every named failure counts toward the denominator. A partial summary can
    # name a failure that has no "❌ ... failed" line, and without this the run
    # reported passed == total with a failure - i.e. a 100% pass rate.
    total = max(total, passed + len(failed_names))
    success = total > 0 and passed == total and not failed_names
    suite_error = None
    if not success:
        if failed_names:
            suite_error = "; ".join(failed_names)
        elif total > passed:
            suite_error = f"{total - passed}/{total} evals failed with no per-eval details"
        else:
            tail = _stderr_tail(stderr)
            suite_error = f"no parseable output: {tail}" if tail else "no parseable output"
        suite_error = _clean_audit_error(suite_error)

    return {
        "suite": "synbad",
        "passed": passed,
        "total": total,
        "pass_rate": round(passed / total, 4) if total > 0 else 0.0,
        "evals": evals,
        "success": success,
        "error": suite_error,
    }


async def _reap_process(proc: asyncio.subprocess.Process) -> None:
    """Kill an audit child and wait until the OS reports it gone.

    The single terminate path for every exit that leaves a child running:
    timeout, cancellation (shutdown), and any error after the child spawned.

    Termination is observed by re-reading ``proc.returncode`` on a bounded
    short sleep, never by awaiting ``proc.wait()`` once. After a cancelled
    ``communicate()`` that wait can park on a transport waiter the already
    scheduled exit callback never resolves, which burned the whole deadline
    and logged a false "not reaped" even though the watcher had reaped the
    child. ``returncode`` is the state the exit callback actually publishes,
    so polling it converges in one event-loop turn after SIGKILL, keeps a
    repeat cancellation (the shutdown drain cancels twice) from abandoning the
    child, and only warns when the deadline is genuinely hit. No waiter task is
    created, so the deadline path cannot leave a cancelled task pending.
    """
    if proc.returncode is not None:
        return
    try:
        proc.kill()
    except ProcessLookupError:
        pass  # exited between the check and the signal; the poll below sees it
    except Exception as e:
        st.log_error(f"Audit: killing child pid {proc.pid} failed", e)
    started = time.monotonic()
    deadline = started + _TERMINATE_WAIT_S
    cancelled = False
    while proc.returncode is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            st.log.warning("Audit: child pid %d not reaped after %.1fs", proc.pid,
                           time.monotonic() - started)
            break
        try:
            await asyncio.sleep(min(_TERMINATE_POLL_S, remaining))
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


# Bounds one child stream (stdout or stderr). ``asyncio.create_subprocess_exec(
# ..., limit=)`` only bounds the StreamReader buffer used by ``readline`` /
# ``readuntil``: ``communicate()`` loops ``read(-1)`` to EOF and returns the
# whole stream, so a `limit` is not a total-byte budget. The readers below stop
# at this cap instead of the heap; the parsed result keeps 4 KB.
_MAX_CHILD_STREAM_BYTES = 4 * 1024 * 1024
_CHILD_READ_CHUNK = 64 * 1024


class _OutputTooLarge(Exception):
    """One child stream exceeded ``_MAX_CHILD_STREAM_BYTES``."""

    def __init__(self, stream: str, cap: int):
        super().__init__(f"{stream} exceeded {cap} bytes")
        self.stream = stream
        self.cap = cap


async def _read_capped(stream: asyncio.StreamReader, label: str) -> bytes:
    """Read one child stream to EOF, refusing a stream over the cap."""
    buf = bytearray()
    while True:
        chunk = await stream.read(_CHILD_READ_CHUNK)
        if not chunk:
            return bytes(buf)
        if len(buf) + len(chunk) > _MAX_CHILD_STREAM_BYTES:
            raise _OutputTooLarge(label, _MAX_CHILD_STREAM_BYTES)
        buf.extend(chunk)


async def _collect_child_output(proc: asyncio.subprocess.Process,
                                timeout: float) -> tuple[bytes, bytes]:
    """Read both child streams under one deadline and one per-stream cap.

    ``FIRST_EXCEPTION`` returns as soon as a reader refuses an oversized
    stream, so an over-cap child is reported as an over-cap run instead of
    waiting for the deadline. The reader tasks are always cancelled and
    gathered here, so none outlives the call; the caller's ``finally`` still
    kills and reaps the child.
    """
    tasks = [
        asyncio.create_task(_read_capped(proc.stdout, "stdout")),
        asyncio.create_task(_read_capped(proc.stderr, "stderr")),
    ]
    try:
        done, pending = await asyncio.wait(
            tasks, timeout=timeout, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            exc = task.exception()
            if exc is not None:
                raise exc
        if pending:
            raise TimeoutError
        return tasks[0].result(), tasks[1].result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _synbad_command(base_url: str, model_id: str, params: dict) -> list[str]:
    """Build the SynBad eval argv from the suite's resolved parameters."""
    cmd = [_SYNBAD_BIN, "eval", "--env-var", "MW_AUDIT_API_KEY",
           "--base-url", base_url, "--model", model_id]
    if params["stream"]:
        cmd.append("--stream")
    if params["skip_reasoning"]:
        cmd.append("--skip-reasoning")
    if params["count"] and params["count"] > 1:
        cmd.extend(["--count", str(params["count"])])
    if params.get("reasoning_effort"):
        cmd.extend(["--reasoning-effort", params["reasoning_effort"]])
    if params.get("only"):
        cmd.extend(["--only", params["only"]])
    return cmd


async def _run_synbad_suite(provider: dict, model_id: str, model_key: str) -> dict:
    """Run SynBad eval suite via CLI subprocess."""
    if not os.path.isfile(_SYNBAD_BIN):
        return {**_ERR_BASE, "error": "synbad not installed"}

    api_key = provider.get("api_key", "")
    api_url = provider.get("api_url", "")
    if "?" in api_url:
        # SynBad appends its own eval paths to ``--base-url`` and has no way to
        # carry a query, so a query-bearing base would silently request the
        # wrong route. The literal test also catches the empty ``?`` spelling
        # (``https://host/v1?``), which urlsplit reports as no query. Skip with
        # one bounded line naming the provider; never echo the URL (its query
        # is a capability).
        provider_label = single_line(str(provider.get("name") or "unknown"), 64)
        st.log.warning(
            "SynBad audit skipped for %s: the audit runner cannot carry a base "
            "query string", provider_label)
        return {**_ERR_BASE, "error": "base url query string is not supported "
                                     "by the audit runner"}
    base_url = api_url.rstrip("/")

    env = {**os.environ, "MW_AUDIT_API_KEY": api_key}

    suite_cfg = st.c.audit_suites.get("synbad", {})
    stream = suite_cfg.get("stream", True)
    skip_reasoning = _synbad_skip_reasoning(model_key)
    count = suite_cfg.get("count", 1)
    reasoning_effort = suite_cfg.get("reasoning_effort")
    only = suite_cfg.get("only")

    params = {
        "stream": stream,
        "skip_reasoning": skip_reasoning,
        "count": count,
    }
    if reasoning_effort:
        params["reasoning_effort"] = reasoning_effort
    if only:
        params["only"] = only

    cmd = _synbad_command(base_url, model_id, params)

    version = _get_synbad_version()

    start = time.monotonic()
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env,
        )
        stdout, stderr = await _collect_child_output(proc, st.c.test_timeout)
    except TimeoutError:
        duration_ms = round((time.monotonic() - start) * 1000)
        return {**_ERR_BASE, "duration_ms": duration_ms, "error": "timeout",
                "suite_version": version, "params": params}
    except _OutputTooLarge as exc:
        duration_ms = round((time.monotonic() - start) * 1000)
        return {**_ERR_BASE, "duration_ms": duration_ms, "error": f"output too large: {exc}",
                "suite_version": version, "params": params}
    except (FileNotFoundError, PermissionError) as exc:
        duration_ms = round((time.monotonic() - start) * 1000)
        return {**_ERR_BASE, "duration_ms": duration_ms, "error": f"synbad: {exc}",
                "suite_version": version, "params": params}
    finally:
        # One terminate path for every exit above: timeout, cancellation, and
        # any error after the child spawned. A child left running would keep
        # spending provider quota after the audit task is gone.
        if proc is not None and proc.returncode is None:
            await _reap_process(proc)

    duration_ms = round((time.monotonic() - start) * 1000)
    result = _parse_synbad_output(
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )
    result["duration_ms"] = duration_ms
    result["suite_version"] = version
    result["params"] = params
    if result["success"]:
        st.log.debug("SynBad %s: %d/%d passed", model_id, result["passed"], result["total"])
    else:
        # Every failure path has a real error string (named evals, summary
        # counts, stderr tail, or "no parseable output"), so this always logs.
        st.log.warning("SynBad %s: audit failed - %s", model_id, result.get("error") or "unknown")
    return result


_SUITE_RUNNERS["synbad"] = _run_synbad_suite


def _synbad_available() -> bool:
    return os.path.isfile(_SYNBAD_BIN)


_SUITE_CHECKS["synbad"] = _synbad_available


_audit_unavailable_logged = 0.0
_audit_no_suites_logged = 0.0


def audit_available() -> bool:
    """Check whether at least one enabled audit suite has its dependency installed.

    Returns False when audit is disabled or no suite runner is ready. Logs a
    warning when audit is enabled but no suite is enabled, and another when a
    suite is enabled but its dependency is missing. Each warning is re-logged at
    most once per hour so a broken install stays visible in the logs without
    flooding them.
    """
    global _audit_no_suites_logged, _audit_unavailable_logged
    if not st.c.audit_enabled:
        return False
    any_enabled = False
    for suite_name, suite_cfg in st.c.audit_suites.items():
        if not suite_cfg.get("enabled", False):
            continue
        any_enabled = True
        _audit_no_suites_logged = 0.0
        check = _SUITE_CHECKS.get(suite_name)
        if check and check():
            # Reset throttling when the suite becomes available again
            _audit_unavailable_logged = 0.0
            return True
    if not any_enabled:
        # Validation requires one enabled suite, so this is defense in depth:
        # a runtime state forced past the validator must still say why nothing
        # dispatches instead of reporting enabled + interval with no work.
        if (time.time() - _audit_no_suites_logged) >= 3600:
            st.log.warning(
                "Audit enabled but no suite is enabled in audits.yaml - audits will NOT run. "
                "Set enabled: true on at least one suite (or audit.enabled: false)."
            )
            _audit_no_suites_logged = time.time()
        return False
    if (time.time() - _audit_unavailable_logged) >= 3600:
        st.log.warning(
            "Audit enabled but synbad binary not found at %s. Audits will NOT run. "
            "Fix: run 'npm install --omit=dev' in the app directory (or set SYNBAD_BIN).",
            _SYNBAD_BIN,
        )
        _audit_unavailable_logged = time.time()
    return False


async def run_audit_test(model_key: str) -> dict | None:
    """Run enabled audit suites for a model. Returns per-suite results or None on error."""
    if not st.c.audit_enabled:
        return None
    provider = get_provider_for(model_key)
    if not provider:
        return None

    _, model_id = parse_model_key(model_key)
    suite_results = []

    for suite_name, suite_cfg in st.c.audit_suites.items():
        if not suite_cfg.get("enabled", False):
            continue
        runner = _SUITE_RUNNERS.get(suite_name)
        if not runner:
            continue
        result = await runner(provider, model_id, model_key)
        if result is None:
            continue
        url = suite_cfg.get("url")
        if url:
            result["url"] = url
        suite_results.append(result)

    if not suite_results:
        return None

    total_passed = 0
    total_count = 0
    errors = []
    for r in suite_results:
        total_passed += r.get("passed", 0)
        total_count += r.get("total", 0)
        if r.get("error"):
            errors.append(r["error"])

    success = all(r.get("success", False) for r in suite_results)
    if not success and not errors:
        # A failed suite always carries an error now; keep the aggregate
        # contract even if a future runner omits one.
        errors.append("audit failed")

    ts_epoch = time.time()
    return {
        "suites": suite_results,
        "passed": total_passed,
        "total": total_count,
        "pass_rate": round(total_passed / total_count, 4) if total_count > 0 else 0.0,
        "success": success,
        "error": "; ".join(errors) if errors else None,
        "duration_ms": sum(r.get("duration_ms", 0) for r in suite_results),
        "ts_epoch": ts_epoch,
    }
