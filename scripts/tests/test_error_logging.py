"""Test: no silent exception swallows in backend.

Catches bug family #8: audit.py:116 had `except Exception: pass` that
silently swallowed any error from reading package.json. model_info.py then
repeated it with narrow tuples (`except (ValueError, TypeError): pass`),
which escaped a gate that only looked at broad exception types.

The gate now flags a handler whose body discards the exception entirely
(`pass` / `...`) with no logging call and no re-raise, regardless of the
exception tuple (`except ValueError:`, `except (TypeError, KeyError):`, bare
`except:`). A handler that returns or assigns a deliberate fallback is
explicit handling, not a swallow.
"""
import ast
import pathlib

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[2] / "backend"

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
