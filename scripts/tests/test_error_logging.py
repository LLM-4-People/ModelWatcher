"""Test: no silent exception swallows, backend (Python) or frontend (JS).

Catches bug family #8: audit.py:116 had `except Exception: pass` that
silently swallowed any error from reading package.json. model_info.py then
repeated it with narrow tuples (`except (ValueError, TypeError): pass`),
which escaped a gate that only looked at broad exception types.

The Python gate flags a handler whose body discards the exception entirely
(`pass` / `...`) with no logging call and no re-raise, regardless of the
exception tuple (`except ValueError:`, `except (TypeError, KeyError):`, bare
`except:`). A handler that returns or assigns a deliberate fallback is
explicit handling, not a swallow - unless its only log call is `debug`, which
the shipped INFO level suppresses; those sites are either promoted or named in
`DEBUG_ONLY_ALLOWLIST` with a reason.

The JS gate covers the same failure family in `frontend/sw.js` and
`frontend/js/*.js`: a `catch (e) {}` block or a `.catch(() => {})` handler
that discards the error (including comment-only bodies) fails the gate. A
handler that returns a deliberate fallback expression is explicit handling.
"""
import ast
import logging
import pathlib
import re

import pytest
from _frontend_harness import run_node_script, write_real_module

BACKEND = pathlib.Path(__file__).resolve().parents[2] / "backend"
FRONTEND = pathlib.Path(__file__).resolve().parents[2] / "frontend"

# Logging calls that count as handling. A handler that only logs at debug is
# invisible at the shipped INFO level (``state.py`` calls
# ``logging.basicConfig(level=logging.INFO)``), so it is treated as a discard
# unless the site is deliberately allowlisted below. The JS gate has the same
# rule (``_JS_ANY_LOG`` without ``_JS_LOG_CALL``).
_VISIBLE_LOG_METHODS = frozenset({
    "info", "warning", "warn", "error", "exception", "critical", "log",
})
_DEBUG_LOG_METHODS = frozenset({"debug"})
_LOG_METHODS = _VISIBLE_LOG_METHODS | _DEBUG_LOG_METHODS

# Known-acceptable silent-discard handlers (matched by file name + nearby
# context). Only documented process-teardown sites belong here: after the child
# is already dead there is nothing left to log or recover.
KNOWN_OK_CONTEXTS = [
    ("audit.py", "proc.kill"),    # proc.kill() cleanup after a kill race
    ("audit.py", "proc.wait"),    # same
    ("migrations.py", "ALTER TABLE"),  # idempotent migration pattern
]

# Debug-only handlers are deliberate per-item fallbacks: the handler returns or
# assigns a safe value and the debug line is diagnostic detail, but at INFO the
# failure reaches no operator. Each site is named explicitly (file + a stable
# substring of the handler source) so a new silent failure cannot hide at debug.
DEBUG_ONLY_ALLOWLIST: dict[tuple[str, str], str] = {
    ("db_probe.py", "Corrupt response_meta JSON"):
        "a corrupt cached metadata JSON is treated as absent",
    ("db_push.py", "Push prefs: unusable created_at"):
        "an unusable created_at leaves the preference's enabled_at unset",
    ("favicons.py", "malformed icon sizes attribute"):
        "a malformed sizes attribute only skips one candidate href",
    ("favicons.py", "connection to {address} failed"):
        "a per-address connection failure falls through to the next candidate",
    ("middleware.py", "Ignoring malformed Content-Length header"):
        "a malformed Content-Length is ignored, then the request is framed normally",
    ("model_info.py", "parameter_size %r is not numeric"):
        "a non-numeric parameter_size is kept verbatim as provider metadata",
    ("model_info.py", "parameter_size %r overflows a float"):
        "an unrepresentable parameter_size is dropped from the parsed field",
    ("model_info.py", "HF candidate budget"):
        "the Hugging Face candidate budget is a soft per-request stop",
    ("model_info.py", "createdAt %r is not ISO 8601"):
        "an unparsable createdAt leaves the created timestamp unset",
    ("notifications.py", "invalid subscription created_at"):
        "an invalid push-subscription created_at is treated as absent",
    ("notifications.py", "unparsable timestamp"):
        "an unparsable history timestamp is skipped",
    ("push_service.py", "Push endpoint URL parse failed"):
        "an unparsable endpoint returns the ERR_ENDPOINT_URL fallback",
    ("push_service.py", "Push endpoint port invalid"):
        "an invalid endpoint port returns the ERR_ENDPOINT_PORT fallback",
    ("push_service.py", "Invalid pref_tier"):
        "an invalid tier preference falls back to notifying",
    ("push_service.py", "Recovery grounding: invalid enabled_at"):
        "an invalid recovery grounding timestamp disables the grounding check",
    ("routes.py", "CSS artifact stat skipped"):
        "a CSS artifact that vanishes during the scan is skipped",
    ("routes.py", "Asset fingerprint skipped"):
        "an asset that vanishes during fingerprinting is skipped",
    ("routes.py", "CSS source stat skipped"):
        "a CSS source that vanishes during the scan is skipped",
    ("scheduler.py", "Scheduler wait timed out"):
        "the scheduler sleep is bounded by the configured interval",
    ("security.py", "Unparseable API error body"):
        "an unparsable upstream error body is not used for classification",
    ("validation.py", "P-256 curve validation rejected"):
        "an invalid client key returns False instead of raising",
    ("validation.py", "Invalid base64 in"):
        "invalid base64 returns the labelled validation error",
}

_DISCARD_STATEMENTS = (ast.Pass,)


_LOG_RECEIVER_NAMES = frozenset({"log", "logger"})


def _is_log_receiver(value: ast.AST) -> bool:
    """Whether the receiver's final component is a logger name.

    ``log``, ``logger``, ``self.log``, ``self.logger``, ``st.log``, and
    ``audit_log`` count; ``catalog`` and ``login`` do not. Matching the final
    dotted component avoids the old substring rule that accepted any receiver
    containing "log".
    """
    final = ast.unparse(value).rsplit(".", 1)[-1]
    return final in _LOG_RECEIVER_NAMES or final.endswith("_log")


def _log_level(call: ast.Call) -> str | None:
    """``debug``/``visible`` for a logging call, else ``None``.

    Recognizes ``log.error``, ``st.log.warning``, ``self.log.debug``,
    ``log_error``, and ``st.log_error``. A standard level method requires a
    logger receiver; a ``log_*`` helper name is itself enough because it is an
    explicit logging API (``st.log_error``, ``push_service.log_push_error``).
    """
    func = call.func
    if isinstance(func, ast.Name):
        if (func.id == "log" or func.id.startswith("log_")
                or func.id.endswith(("_log", "_log_error"))):
            return "debug" if "debug" in func.id else "visible"
        return None
    if not isinstance(func, ast.Attribute):
        return None
    method = func.attr
    if method.startswith("log_") or method.endswith(("_log", "_log_error")):
        return "debug" if "debug" in method else "visible"
    if method not in _LOG_METHODS:
        return None
    if not _is_log_receiver(func.value):
        return None
    return "debug" if method == "debug" else "visible"


def _log_levels(handler: ast.ExceptHandler) -> list[str]:
    return [
        level
        for node in ast.walk(handler)
        if isinstance(node, ast.Call)
        if (level := _log_level(node)) is not None
    ]


def _handler_source(handler: ast.ExceptHandler, src: str) -> str:
    lines = src.splitlines()
    return "\n".join(lines[handler.lineno - 1:handler.end_lineno])


def _debug_only_allowed(file_name: str, handler: ast.ExceptHandler, src: str) -> bool:
    segment = _handler_source(handler, src)
    return any(
        allow_file == file_name and marker in segment
        for allow_file, marker in DEBUG_ONLY_ALLOWLIST
    )


def _discards_exception(handler: ast.ExceptHandler) -> bool:
    """Whether the body ignores the exception instead of handling it.

    `pass`, `...`, and bare constant expressions discard it. Any return,
    assignment, or control-flow statement is a deliberate fallback and the
    surrounding code consumes it, so it is not a silent swallow.
    """
    for stmt in handler.body:
        if isinstance(stmt, _DISCARD_STATEMENTS):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        return False
    return True


def _find_silent_handlers(root: pathlib.Path = BACKEND) -> list[tuple[str, int, str]]:
    """Find handlers that discard the exception with no visible log or re-raise."""
    violations = []
    for f in sorted(pathlib.Path(root).glob("*.py")):
        src = f.read_text()
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        lines = src.splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            if any(isinstance(x, ast.Raise) for x in ast.walk(node)):
                continue
            levels = _log_levels(node)
            if "visible" in levels:
                continue
            if levels:
                if _debug_only_allowed(f.name, node, src):
                    continue
                violations.append((
                    f.name, node.lineno,
                    ast.unparse(node.type) if node.type is not None else "bare except",
                ))
                continue
            if not _discards_exception(node):
                continue
            nearby = "\n".join(lines[max(0, node.lineno - 3):node.lineno + 3])
            if any(kf == f.name and ctx in nearby for kf, ctx in KNOWN_OK_CONTEXTS):
                continue
            exc_type = ast.unparse(node.type) if node.type is not None else "bare except"
            violations.append((f.name, node.lineno, exc_type))
    return violations


# ── Frontend (JS) gate ─────────────────────────────────────────────────────
#
# Same failure family, different language: an empty `catch {}` block or an
# empty `.catch(() => {})` handler discards the error with nothing logged and
# nothing rethrown. A handler that returns a fallback expression (`() => false`)
# is deliberate handling and is not flagged, mirroring the Python rule.

_JS_CATCH = re.compile(r"\bcatch\b")

# A catch that only calls logDebug is invisible at the shipped log level (info):
# debug lines are suppressed, so the failure reached no one. The push-state sites
# (a malformed 200 subscribe response, a failed DELETE) were exactly that, and
# one of them destroyed a valid browser subscription with no trace. Any
# non-debug log call or a rethrow counts.
_JS_ANY_LOG = re.compile(
    r"\b(?:logError|logWarn|logInfo|logDebug|reportChartLoadFailure|reportClientError)\s*\("
    r"|console\.(?:error|warn|log|debug)\s*\("
)
_JS_LOG_CALL = re.compile(
    r"\b(?:logError|logWarn|logInfo|reportChartLoadFailure|reportClientError)\s*\("
    r"|console\.(?:error|warn|log)\s*\(|\bthrow\b"
)


def _skip_js_comments_and_strings(src: str) -> str:
    """Blank comments and string/template literals, preserving newlines.

    Brace and paren matching must not see delimiters that live inside a string
    or a comment, and line numbers must stay exact for the failure report.
    """
    out: list[str] = []
    i, n = 0, len(src)
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            while i < n and src[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i < n and not (src[i] == "*" and i + 1 < n and src[i + 1] == "/"):
                out.append("\n" if src[i] == "\n" else " ")
                i += 1
            if i < n:
                out.append("  ")
                i += 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(" ")
            i += 1
            while i < n:
                c = src[i]
                if c == "\\" and i + 1 < n:
                    out.append("\n" if src[i + 1] == "\n" else " ")
                    out.append(" ")
                    i += 2
                    continue
                out.append("\n" if c == "\n" else " ")
                i += 1
                if c == quote:
                    break
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _match_delimiter(src: str, start: int, opening: str, closing: str) -> int:
    """Index of the delimiter closing the one at `start`, or -1 when unbalanced."""
    depth = 0
    for i in range(start, len(src)):
        if src[i] == opening:
            depth += 1
        elif src[i] == closing:
            depth -= 1
            if depth == 0:
                return i
    return -1


def _js_handler_block(arg: str) -> str | None:
    """Body of an arrow/function handler argument, or None for an expression body."""
    arrow = arg.find("=>")
    if arrow >= 0:
        i = arrow + 2
        while i < len(arg) and arg[i].isspace():
            i += 1
        if i < len(arg) and arg[i] == "{":
            end = _match_delimiter(arg, i, "{", "}")
            return arg[i + 1:end] if end >= 0 else None
        return None
    fn = re.search(r"\bfunction\b", arg)
    if fn:
        i = arg.find("{", fn.end())
        if i >= 0:
            end = _match_delimiter(arg, i, "{", "}")
            return arg[i + 1:end] if end >= 0 else None
    return None


def _find_silent_js_handlers(root: pathlib.Path = FRONTEND) -> list[tuple[str, int, str]]:
    """Find `catch` handlers that discard the error and log/rethrow nothing."""
    violations = []
    for f in sorted(pathlib.Path(root).rglob("*.js")):
        rel = f.relative_to(root)
        if "vendor" in rel.parts:
            continue
        src = _skip_js_comments_and_strings(f.read_text())
        for match in _JS_CATCH.finditer(src):
            line = src[:match.start()].count("\n") + 1
            before = match.start() - 1
            while before >= 0 and src[before].isspace():
                before -= 1
            i = match.end()
            while i < len(src) and src[i].isspace():
                i += 1
            if before >= 0 and src[before] == ".":
                # Promise chain: .catch(handler)
                if i >= len(src) or src[i] != "(":
                    continue
                close = _match_delimiter(src, i, "(", ")")
                if close < 0:
                    continue
                body = _js_handler_block(src[i + 1:close])
            else:
                # try/catch statement, with or without a binding
                if i < len(src) and src[i] == "(":
                    close = _match_delimiter(src, i, "(", ")")
                    if close < 0:
                        continue
                    i = close + 1
                    while i < len(src) and src[i].isspace():
                        i += 1
                if i >= len(src) or src[i] != "{":
                    continue
                end = _match_delimiter(src, i, "{", "}")
                body = src[i + 1:end] if end >= 0 else None
            if body is None:
                continue
            if body.strip(" \t\r\n;") == "":
                violations.append((f.name, line, "empty catch handler"))
            elif _JS_ANY_LOG.search(body) and not _JS_LOG_CALL.search(body):
                # The handler logs, but only through a suppressed level: at the
                # shipped info level the failure reached no one.
                violations.append((f.name, line, "debug-only catch handler"))
    return violations


def test_no_silent_exception_handlers():
    """No handler may discard an exception without visible logging or re-raising."""
    violations = _find_silent_handlers()
    if violations:
        msgs = [f"{f}:{line} ({exc_type})" for f, line, exc_type in violations]
        pytest.fail(
            "Exception silently swallowed or hidden at debug (no visible "
            f"logging/re-raise): {msgs}"
        )


def test_gate_catches_a_narrow_silent_handler(tmp_path):
    """`except ValueError: pass` must fail, not only `except Exception: pass`."""
    (tmp_path / "fabricated.py").write_text(
        "def f(v):\n"
        "    try:\n"
        "        return int(v)\n"
        "    except ValueError:\n"
        "        pass\n"
    )

    assert _find_silent_handlers(tmp_path) == [("fabricated.py", 4, "ValueError")]


def test_gate_catches_a_tuple_and_a_bare_except(tmp_path):
    (tmp_path / "fabricated.py").write_text(
        "def f(v, k):\n"
        "    try:\n"
        "        return v[k]\n"
        "    except (TypeError, KeyError):\n"
        "        ...\n"
        "    try:\n"
        "        return v[k]\n"
        "    except:\n"
        "        pass\n"
    )

    found = [(line, exc_type) for _, line, exc_type in _find_silent_handlers(tmp_path)]
    assert found == [(4, "(TypeError, KeyError)"), (8, "bare except")]


def test_gate_accepts_a_logged_or_re_raised_handler(tmp_path):
    (tmp_path / "fabricated.py").write_text(
        "def f(v):\n"
        "    try:\n"
        "        return int(v)\n"
        "    except ValueError:\n"
        "        log.error('bad value')\n"
        "        return None\n"
        "    except TypeError:\n"
        "        raise\n"
        "    except KeyError:\n"
        "        return None\n"
    )

    assert _find_silent_handlers(tmp_path) == []


def test_gate_catches_debug_only_handlers_even_with_a_fallback(tmp_path):
    """Debug lines are invisible at INFO; a bare call or a fallback both count.

    The old gate accepted every call as handling, so removing ``debug`` from
    the method set alone still returned no violation. This case covers the
    recognized ``log.*`` receiver, the previously invisible ``st.log.*`` and
    ``self.log.*`` receivers, a debug-only body that also returns, and an
    unrelated ``catalog.error`` receiver that must not mask the debug call.
    """
    (tmp_path / "fabricated.py").write_text(
        "def f(v):\n"
        "    try:\n"
        "        return int(v)\n"
        "    except ValueError:\n"
        "        log.debug('conversion failed')\n"
        "    try:\n"
        "        return v.x\n"
        "    except OSError:\n"
        "        st.log.debug('read failed')\n"
        "        return None\n"
        "    try:\n"
        "        return v.y\n"
        "    except TypeError:\n"
        "        self.log.debug('shape failed')\n"
        "        return None\n"
        "    try:\n"
        "        return v.z\n"
        "    except LookupError:\n"
        "        catalog.error('not a logger')\n"
        "        st.log.debug('still invisible')\n"
        "        return None\n"
    )

    found = [(line, exc_type) for _, line, exc_type
             in _find_silent_handlers(tmp_path)]
    assert found == [
        (4, "ValueError"), (8, "OSError"), (13, "TypeError"), (18, "LookupError"),
    ]

    # Receiver matching is by final dotted component, not a substring.
    def level(source):
        return _log_level(ast.parse(source, mode="eval").body)

    assert level("catalog.error('not a logger')") is None
    assert level("login.error('not a logger')") is None
    assert level("st.log.error('real')") == "visible"
    assert level("self.logger.warning('real')") == "visible"
    assert level("audit_log.error('real')") == "visible"
    assert level("st.log_error('real')") == "visible"
    assert level("log_push_error('real')") == "visible"


def _backend_debug_only_handlers() -> list[tuple[str, str]]:
    """(file, source) for every backend handler whose only logs are debug."""
    handlers = []
    for f in sorted(BACKEND.glob("*.py")):
        src = f.read_text()
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            if any(isinstance(x, ast.Raise) for x in ast.walk(node)):
                continue
            levels = _log_levels(node)
            if levels and "visible" not in levels:
                handlers.append((f.name, _handler_source(node, src)))
    return handlers


def test_debug_only_allowlist_entries_are_live():
    """Every justified debug-only handler still exists; no stale exemption."""
    used = set()
    for file_name, segment in _backend_debug_only_handlers():
        for allow_file, marker in DEBUG_ONLY_ALLOWLIST:
            if allow_file == file_name and marker in segment:
                used.add((allow_file, marker))
    stale = sorted(set(DEBUG_ONLY_ALLOWLIST) - used)
    assert not stale, f"remove the stale debug-only allowlist entries: {stale}"


def test_audit_get_synbad_version_logs_errors():
    """audit.py _get_synbad_version should log errors, not silently pass."""
    src = (BACKEND / "audit.py").read_text()
    # The old code was `except Exception: pass` - now it should log_error
    match = re.search(r"def _get_synbad_version", src)
    assert match, (
        "_get_synbad_version is missing from backend/audit.py; if it was "
        "renamed, update this regression deliberately instead of skipping it"
    )
    func_body = src[match.start():src.find("def ", match.start() + 1)]
    assert "log_error" in func_body, \
        "_get_synbad_version should call log_error in its except block"


def test_no_silent_frontend_catch_handlers():
    """No empty catch block or empty `.catch()` handler in shipped frontend JS."""
    violations = _find_silent_js_handlers()
    if violations:
        msgs = [f"{f}:{line} ({kind})" for f, line, kind in violations]
        pytest.fail(f"Frontend error silently swallowed (no logging/rethrow): {msgs}")


def test_js_gate_catches_an_empty_catch_block(tmp_path):
    (tmp_path / "fabricated.js").write_text(
        "function f(v) {\n"
        "  try {\n"
        "    return JSON.parse(v);\n"
        "  } catch (e) {\n"
        "  }\n"
        "}\n"
    )

    assert _find_silent_js_handlers(tmp_path) == [("fabricated.js", 4, "empty catch handler")]


def test_js_gate_catches_an_empty_promise_catch_and_comment_only_body(tmp_path):
    (tmp_path / "fabricated.js").write_text(
        "fetch('/a').catch(() => {});\n"
        "fetch('/b').catch(e => {\n"
        "  // best effort\n"
        "});\n"
        "try { go(); } catch {\n"
        "}\n"
    )

    found = [(line, kind) for _, line, kind in _find_silent_js_handlers(tmp_path)]
    assert found == [(1, "empty catch handler"), (2, "empty catch handler"), (5, "empty catch handler")]


def test_js_gate_catches_a_debug_only_catch_block(tmp_path):
    """Regression: five push-state catches logged only `logDebug`, which is
    suppressed at the shipped info level. A malformed 200 subscribe response
    then unsubscribed a valid browser subscription with no trace."""
    (tmp_path / "fabricated.js").write_text(
        "try { go(); } catch { logDebug('x', e); }\n"
        "fetch('/a').catch(e => { logDebug('a', e); return null; });\n"
        "try { go(); } catch (e) { logDebug('y'); return e; }\n",
        encoding="utf-8",
    )

    found = [(line, kind) for _, line, kind in _find_silent_js_handlers(tmp_path)]
    assert found == [
        (1, "debug-only catch handler"),
        (2, "debug-only catch handler"),
        (3, "debug-only catch handler"),
    ]


def test_js_gate_accepts_logged_rethrown_and_fallback_handlers(tmp_path):
    (tmp_path / "fabricated.js").write_text(
        "fetch('/a').catch(e => logError('fetch', e));\n"
        "fetch('/b').catch(e => { logWarn('fetch', e); return null; });\n"
        "fetch('/c').catch(() => false);\n"
        "fetch('/d').catch(function (e) { console.error('fetch', e); });\n"
        "try { go(); } catch (e) { throw e; }\n"
        "try { go(); } catch (e) { report(e); }\n"
        "fetch('/e').catch(handleError);\n"
    )

    assert _find_silent_js_handlers(tmp_path) == []


def test_js_gate_ignores_comments_and_strings(tmp_path):
    """`catch` in a comment or string is not a handler."""
    (tmp_path / "fabricated.js").write_text(
        "// try/catch (e) {} is the pattern we forbid\n"
        "const msg = 'catch (e) {} .catch(() => {})';\n"
        "fetch('/a').catch(e => logError(msg, e));\n"
    )

    assert _find_silent_js_handlers(tmp_path) == []


# ── A8-04: a malformed 2xx must not destroy a valid push subscription ───────
# Regression: `_requestPushPermission` parsed the subscribe response with a
# catch that only called `logDebug` (suppressed at the shipped info level), left
# `saveRes` null, and the next line unsubscribed the browser subscription and
# cleared `window._pushSub`. A 2xx means the server stored it; an unreadable body
# is a lost diagnostic, not a dead subscription.

# The notifications harness rewrites each ``./x.js`` import to a hand-written
# ``./stubs/x.mjs``. When frontend code starts importing a new helper, Node's
# failure is a loader SyntaxError ("does not provide an export named ...") that
# reads like a product bug. These two patterns let the harness name the stub
# and the missing exports before Node runs.
_STUB_IMPORT_RE = re.compile(
    r"import\s*\{([^}]*)\}\s*from\s*['\"]\./(?P<module>[A-Za-z0-9_-]+)\.js['\"]")
_STUB_EXPORT_RE = re.compile(
    r"export\s+(?:async\s+)?(?:const|let|var|function|class)\s+([A-Za-z_$][\w$]*)")


def _assert_stub_exports(source: str, stubs: dict[str, str]) -> None:
    """Fail with the missing names when a stub lacks a named import.

    Covers the modules this harness rewrites; an import from a module with no
    stub is left to the caller's rewrite list.
    """
    for match in _STUB_IMPORT_RE.finditer(source):
        stub = stubs.get(f"{match.group('module')}.mjs")
        if stub is None:
            continue
        exported = set(_STUB_EXPORT_RE.findall(stub))
        wanted = {
            name
            for part in match.group(1).split(",")
            if (name := part.strip().split(" as ", 1)[0].strip()) and name != "default"
        }
        missing = sorted(wanted - exported)
        assert not missing, (
            f"the stub stubs/{match.group('module')}.mjs is missing the named "
            f"exports ./{match.group('module')}.js requires: {missing}")


_NOTIF_STUBS = {
    "state.mjs": """
export const state = {
  metrics: {}, _modelMap: {},
  _notifSettings: { enabled: true, popups: true, providers: [] },
  _notifUnread: 0, _notifyLocal: false, _pushExpired: false, _notifHistory: [],
  _notifServerConfig: null, _notifPushInited: false, _notifEnabledAt: null,
  timeRanges: [], timeRangeDefaults: {}, colorThresholds: { tiers: [] },
};
export const _NOTIF_OPTS = [];
export const LS = {
  CLIENT_ID: 'mw_client_id', NOTIF_SETTINGS: 'mw_notif_settings',
  NOTIF_HISTORY: 'mw_notif_history', NOTIF_READ_IDS: 'mw_notif_read_ids',
  NOTIF_ENABLED_AT: 'mw_notif_enabled_at', NOTIF_LOCAL: 'mw_notif_local',
  NOTIF_ENABLED_ONCE: 'mw_notif_enabled_once', SW_CLEANUP: 'mw_sw_cleanup_done',
  PUSH_OPT_OUT: 'mw_push_opt_out',
};
export function storageGet(key) {
  try {
    const store = globalThis.localStorage;
    return store ? store.getItem(key) : null;
  } catch (e) { return null; }
}
export function storageSet(key, value) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.setItem(key, String(value));
    return true;
  } catch (e) { return false; }
}
export function storageRemove(key) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.removeItem(key);
    return true;
  } catch (e) { return false; }
}
""",
    "utils.mjs": """
export const esc = (v) => String(v ?? '');
export const plainText = (v) => String(v ?? '').replace(/<[^>]+>/g, ' ').replace(/\\s+/g, ' ').trim();
export const fmtSeconds = (s) => String(s);
export const topModalDialog = () => null;
export const setDialogProjection = () => {};
export const clearDialogProjection = () => {};
export const logs = [];
export const logError = (tag, err) => logs.push(['error', String(tag), String(err && err.message || err)]);
export const logWarn = (tag, err) => logs.push(['warn', String(tag), String(err && err.message || err)]);
export const logInfo = (tag) => logs.push(['info', String(tag)]);
export const logDebug = (tag) => logs.push(['debug', String(tag)]);
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const cap = (s) => String(s ?? '');
export const parseModelKey = (k) => ({ provider: '', model: String(k) });
export const focusIfRendered = () => false;
export const initSheetDrag = () => {};
export const BP_SM = 640;
export const isMobileViewport = () => globalThis.window.innerWidth < BP_SM;
// Mirrors utils.popoverPlacement: this harness replaces the real module's
// loggers, so the placement helper is restated here rather than imported. The
// notification panel reads top/maxHeight/right from the returned object.
export const popoverPlacement = (triggerRect, viewport, panelHeight, { gap = 8, margin = 8, flip = false } = {}) => {
  const rect = triggerRect || {};
  const vw = Math.max(0, Number(viewport?.width) || 0);
  const vh = Math.max(0, Number(viewport?.height) || 0);
  const height = Math.max(0, Number(panelHeight) || 0);
  const rectTop = Number(rect.top) || 0;
  const rectBottom = Number.isFinite(rect.bottom) ? Number(rect.bottom) : rectTop;
  const rectRight = Number.isFinite(rect.right) ? Number(rect.right) : 0;
  let top = rectBottom + gap;
  if (flip && height > 0 && top + height > vh - margin) top = rectTop - height - gap;
  top = Math.max(margin, height > 0 ? Math.min(top, vh - height - margin) : top);
  return {
    top,
    maxHeight: Math.max(0, vh - top - margin),
    right: Math.max(margin, vw - rectRight),
  };
};
export const watchBreakpoint = () => () => {};
export const setBodyLock = () => {};
export const restoreFocusIfInside = () => false;
// Mirrors utils.restoreDialogFocus: the harness replaces the real module's
// loggers and DOM owners, so the shared close-focus rule is restated with the
// same order (release the projection, run beforeFocus, gate onlyInside).
export const restoreDialogFocus = (dialog, target, { onlyInside = false, beforeFocus = null } = {}) => {
  const doc = typeof document !== 'undefined' ? document : null;
  const active = doc ? doc.activeElement : null;
  const focusWentNowhere = !!doc && (active === doc.body || active === doc.documentElement);
  const inside = !!(dialog && active && typeof dialog.contains === 'function' && dialog.contains(active));
  clearDialogProjection(dialog);
  if (beforeFocus) beforeFocus();
  if (onlyInside && !focusWentNowhere && !inside) return false;
  const canFocus = (el) => !!el && el.isConnected !== false && typeof el.focus === 'function'
    && !(typeof el.closest === 'function' && el.closest('[inert]'));
  if (canFocus(target)) { target.focus({ preventScroll: true }); return true; }
  return false;
};
export const withPreservedFocus = (root, render) => {
  const active = typeof document !== 'undefined' ? document.activeElement : null;
  const key = active && root && typeof root.contains === 'function' && root.contains(active)
    ? active.getAttribute('data-focus-key')
    : null;
  render();
  if (!key || !root || typeof root.querySelectorAll !== 'function') return;
  if (active && active.isConnected && root.contains(active)) return;
  const next = [...root.querySelectorAll('[data-focus-key]')]
    .find((el) => el.getAttribute('data-focus-key') === key);
  if (next && typeof next.focus === 'function') next.focus();
};
export const setText = () => {};
export const setHTML = () => {};
export const collapsibleHTML = () => '';
export const toggleCollapsible = () => true;
export const trapTabIn = () => false;
""",
    "api.mjs": """
export const api = (url) => Promise.resolve(globalThis.__apiResponse(url));
export const pushValidateAction = (outcome) => (outcome === 'invalid' ? 'unsubscribe' : 'resync');
export const validatePushSubscription = () => Promise.resolve('valid');
""",
    "cache.mjs": "export const cacheGet = async () => null;\nexport const cacheSet = () => {};\n",
    "modal-loader.mjs": "export const openModal = () => {};\n",
    "prefs.mjs": "export const buildNotifPrefs = () => ({});\nexport const syncWSPrefs = () => {};\n",
}


def _write_notifications_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _NOTIF_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    # The production formatter surface: a hand-kept export list lagged
    # notifications.js's fmtLatency import and failed this unrelated logging
    # contract with a Node SyntaxError. format.js is DOM-free, so run the real
    # module against the same state/utils stubs.
    write_real_module("format", stubs / "format.mjs", redirects={
        "./state.js": "./state.mjs", "./utils.js": "./utils.mjs",
    })
    src = (FRONTEND / "js" / "notifications.js").read_text(encoding="utf-8")
    _assert_stub_exports(src, _NOTIF_STUBS)
    for target in ("state", "utils", "format", "api", "cache", "modal-loader", "prefs"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "notifications.mjs").write_text(src, encoding="utf-8")


def test_notifications_harness_names_missing_stub_exports():
    """A stub that lags a new frontend import fails with the names, not a SyntaxError."""
    stubs = dict(_NOTIF_STUBS)
    stubs["utils.mjs"] = stubs["utils.mjs"].replace(
        "export const withPreservedFocus", "const withPreservedFocus")
    with pytest.raises(AssertionError) as caught:
        _assert_stub_exports(
            "import { esc, withPreservedFocus } from './utils.js';", stubs)
    assert "stubs/utils.mjs" in str(caught.value)
    assert "['withPreservedFocus']" in str(caught.value)


def test_malformed_200_keeps_the_push_subscription_and_logs(tmp_path):
    _write_notifications_harness(tmp_path)
    (tmp_path / "run.mjs").write_text(r"""
import assert from 'node:assert/strict';
const store = new Map([['mw_notif_local', '1']]);
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
const elements = new Map();
const el = (id) => {
  if (!elements.has(id)) elements.set(id, {
    id, style: {}, dataset: {},
    attrs: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    getAttribute(n) { return this.attrs[n] ?? null; },
    setAttribute(n, v) { this.attrs[n] = String(v); },
    addEventListener() {}, removeEventListener() {}, querySelector: () => null,
    querySelectorAll: () => [], appendChild() {},
  });
  return elements.get(id);
};
globalThis.document = {
  addEventListener() {}, removeEventListener() {},
  getElementById: (id) => el(id),
  querySelector: () => null, querySelectorAll: () => [],
  createElement: () => el('created'),
  body: { appendChild() {} },
  documentElement: { classList: { add() {}, remove() {} } },
};
globalThis.window = { innerWidth: 1280, PushManager: function PushManager() {}, addEventListener() {} };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.Notification = { permission: 'granted', requestPermission: async () => 'granted' };
let unsubscribes = 0;
const subscription = {
  endpoint: 'https://push.example/abc',
  toJSON: () => ({ endpoint: 'https://push.example/abc', keys: { p256dh: 'k', auth: 'a' } }),
  unsubscribe: async () => { unsubscribes += 1; return true; },
};
const registration = {
  pushManager: { getSubscription: async () => null, subscribe: async () => subscription },
};
Object.defineProperty(navigator, 'serviceWorker', {
  configurable: true,
  value: {
    register: async () => registration,
    ready: Promise.resolve(),
    getRegistrations: async () => [],
  },
});
globalThis.__apiResponse = (url) => (url === '/api/vapid-key' ? { public_key: 'AQAB' } : null);
globalThis.fetch = async (url) => {
  if (String(url).endsWith('/api/push/subscribe')) {
    // A 2xx whose body is not JSON: the server stored the subscription.
    return { ok: true, status: 200, json: async () => { throw new SyntaxError('Unexpected token <'); } };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};
const U = await import('./stubs/utils.mjs');
const N = await import('./notifications.mjs');

await N.initPush();
assert.equal(navigator.serviceWorker ? true : true, true);
const request = window._requestPushPermission;
assert.equal(typeof request, 'function', 'initPush did not expose the permission request');
U.logs.length = 0;
const ok = await request();
assert.equal(unsubscribes, 0, 'a malformed 200 destroyed a valid browser subscription');
assert.equal(ok, true, 'the permission request reported failure for a stored subscription');
assert.equal(window._pushSub, subscription, 'the subscription was dropped from the page');
assert.ok(U.logs.some(l => l[0] === 'error'), 'the parse failure was not logged above debug: ' + JSON.stringify(U.logs));
console.log('push parse ok');
""", encoding="utf-8")
    stdout = run_node_script(tmp_path / "run.mjs", cwd=tmp_path)
    assert "push parse ok" in stdout


def test_log_error_false_suppresses_exception_context():
    """``False`` is the explicit no-context form; the default captures ``except``."""
    from backend import state as st

    class _Capture(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records = []

        def emit(self, record):
            self.records.append(record)

    handler = _Capture()
    st.log.addHandler(handler)
    try:
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            st.log_error("with context")
            st.log_error("without context", False)
    finally:
        st.log.removeHandler(handler)

    by_message = {record.getMessage(): record for record in handler.records}
    assert by_message["with context"].exc_info is not None
    assert by_message["without context"].exc_info is None
