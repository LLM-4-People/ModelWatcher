"""Test: no silent exception swallows, backend (Python) or frontend (JS).

Catches bug family #8: audit.py:116 had `except Exception: pass` that
silently swallowed any error from reading package.json. model_info.py then
repeated it with narrow tuples (`except (ValueError, TypeError): pass`),
which escaped a gate that only looked at broad exception types.

The Python gate flags a handler whose body discards the exception entirely
(`pass` / `...`) with no logging call and no re-raise, regardless of the
exception tuple (`except ValueError:`, `except (TypeError, KeyError):`, bare
`except:`). A handler that returns or assigns a deliberate fallback is
explicit handling, not a swallow.

The JS gate covers the same failure family in `frontend/sw.js` and
`frontend/js/*.js`: a `catch (e) {}` block or a `.catch(() => {})` handler
that discards the error (including comment-only bodies) fails the gate. A
handler that returns a deliberate fallback expression is explicit handling.
"""
import ast
import pathlib
import re

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[2] / "backend"
FRONTEND = pathlib.Path(__file__).resolve().parents[2] / "frontend"

# Logging calls that satisfy the gate. Matched on a log-ish receiver so
# `log.error(...)`, `st.log_error(...)`, and `logger.warning(...)` all count.
_LOG_METHODS = frozenset({
    "debug", "info", "warning", "warn", "error", "exception", "critical", "log",
})

# Known-acceptable silent-discard handlers (matched by file name + nearby
# context). Only documented process-teardown sites belong here: after the child
# is already dead there is nothing left to log or recover.
KNOWN_OK_CONTEXTS = [
    ("audit.py", "proc.kill"),    # proc.kill() cleanup after a kill race
    ("audit.py", "proc.wait"),    # same
    ("migrations.py", "ALTER TABLE"),  # idempotent migration pattern
]

_DISCARD_STATEMENTS = (ast.Pass,)


def _has_log_call(handler: ast.ExceptHandler) -> bool:
    """Whether the handler body calls a logging method."""
    for node in ast.walk(handler):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and "log" in func.id:
            return True
        if isinstance(func, ast.Attribute) and func.attr in _LOG_METHODS:
            receiver = func.value
            while isinstance(receiver, ast.Attribute):
                receiver = receiver.value
            if isinstance(receiver, ast.Name) and "log" in receiver.id:
                return True
    return False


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
    """Find handlers that discard the exception with no log and no re-raise."""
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
            if _has_log_call(node):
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
            if body is not None and body.strip(" \t\r\n;") == "":
                violations.append((f.name, line, "empty catch handler"))
    return violations


def test_no_silent_exception_handlers():
    """No handler may discard an exception without logging or re-raising."""
    violations = _find_silent_handlers()
    if violations:
        msgs = [f"{f}:{line} ({exc_type})" for f, line, exc_type in violations]
        pytest.fail(f"Exception silently swallowed (no logging/re-raise): {msgs}")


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


def test_audit_get_synbad_version_logs_errors():
    """audit.py _get_synbad_version should log errors, not silently pass."""
    src = (BACKEND / "audit.py").read_text()
    # The old code was `except Exception: pass` - now it should log_error
    import re
    match = re.search(r"def _get_synbad_version", src)
    if not match:
        return  # function may have been renamed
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
