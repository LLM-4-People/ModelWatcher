"""Structure ratchet: freeze existing size debt and reject new monoliths.

Caps are deliberately blunt: a production file (Python or JavaScript under
``frontend/``) may not exceed 900 lines, a test file 700, and a production
Python function 80 (measured as ``end_lineno - lineno + 1``, decorators
excluded). Every violation that exists today is recorded in the allowlists
below with its exact measurement, so the debt is frozen rather than hidden: a
new violation, an allowed one that grows, or an allowed one that was fixed
without deleting its entry all fail here.

JavaScript has no function-size entry: it is parsed by this module's ``ast``
pass only for Python, so the ratchet covers JS file size (every
``frontend/js/*.js`` module except ``vendor/``, plus ``frontend/sw.js``) rather
than inventing a second parser.

The rationale and the review policy for this debt live in ``docs/QUALITY.md``.
This test parses Python with ``ast`` only - it imports no backend module and
takes milliseconds.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_FILE_CAP = 900
TEST_FILE_CAP = 700
FUNCTION_CAP = 80

# Current file violations: relative_path -> measured lines. Generated from the
# tree; each entry must stay above its cap or be removed.
FILE_ALLOWLIST: dict[str, int] = {
    "backend/config.py": 1185,
    "backend/db.py": 2535,
    "backend/model_info.py": 1709,
    "backend/scheduler.py": 1276,
    "backend/stats.py": 2089,
    "backend/streaming.py": 1547,
    "frontend/js/dom.js": 923,
    "frontend/js/filter.js": 921,
    "frontend/js/notifications.js": 1301,
    "scripts/tests/test_chart_pipeline.py": 898,
    "scripts/tests/test_contract_gates.py": 1420,
    "scripts/tests/test_db_integrity.py": 1888,
    "scripts/tests/test_design_tokens.py": 1036,
    "scripts/tests/test_frontend_runtime.py": 1077,
    "scripts/tests/test_frontend_ui_contract.py": 1936,
    "scripts/tests/test_lifecycle.py": 1115,
    "scripts/tests/test_measurement_units.py": 737,
    "scripts/tests/test_probe_metadata.py": 1264,
    "scripts/tests/test_scheduler_lifecycle.py": 768,
    "scripts/tests/test_security_boundaries.py": 1154,
}

# Current production-function violations: (relative_path, qualified_name) ->
# measured lines. Qualified names use dots (``Class.method``, ``outer.inner``).
FUNCTION_ALLOWLIST: dict[tuple[str, str], int] = {
    ("backend/audit.py", "_parse_synbad_output"): 118,
    ("backend/audit.py", "_run_synbad_suite"): 85,
    ("backend/config.py", "_validate_config"): 317,
    ("backend/config.py", "apply_db_changes"): 93,
    ("backend/config.py", "reload_config"): 349,
    ("backend/db.py", "query_bucketed_history"): 110,
    ("backend/db.py", "reconcile_model_state"): 105,
    ("backend/db.py", "record_result_async"): 93,
    ("backend/main.py", "_shutdown"): 89,
    ("backend/main.py", "_startup"): 202,
    ("backend/model_info.py", "_fetch_hf_model"): 150,
    ("backend/model_info.py", "_share_hf_descriptions"): 87,
    ("backend/model_info.py", "extract_model_info"): 89,
    ("backend/model_info.py", "fetch_model_info_for_keys"): 94,
    ("backend/model_info.py", "fetch_provider_models"): 159,
    ("backend/notifications.py", "_check_metric_degradation"): 87,
    ("backend/probe.py", "run_probe_test"): 154,
    ("backend/push_service.py", "_send_push_sync"): 91,
    ("backend/routes.py", "get_metrics"): 144,
    ("backend/routes.py", "index"): 91,
    ("backend/scheduler.py", "_dispatch_due"): 97,
    ("backend/scheduler.py", "apply_auto_archive"): 94,
    ("backend/scheduler.py", "run_test"): 184,
    ("backend/scheduler.py", "scheduler"): 116,
    ("backend/stats.py", "_attach_cross_ttft"): 90,
    ("backend/stats.py", "build_chart_response"): 149,
    ("backend/stats.py", "compute_bucketed_history"): 88,
    ("backend/stats.py", "compute_provider_summaries"): 87,
    ("backend/stats.py", "compute_trends"): 107,
    ("backend/streaming.py", "_build_stream_request"): 85,
    ("backend/streaming.py", "_compute_itl_statistics"): 204,
    ("backend/streaming.py", "aiter_sse_events"): 88,
    ("backend/streaming.py", "compute_stream_metrics"): 183,
    ("backend/streaming.py", "stream_test"): 225,
    ("scripts/util/_check_imports.py", "main"): 110,
    ("scripts/util/scale_test_db.py", "main"): 276,
}


def _production_paths() -> list[Path]:
    paths = list((ROOT / "backend").glob("*.py"))
    paths += [
        p for p in (ROOT / "scripts").rglob("*.py")
        if "tests" not in p.relative_to(ROOT).parts
    ]
    return sorted(set(paths))


def _test_paths() -> list[Path]:
    return sorted((ROOT / "scripts" / "tests").rglob("*.py"))


def _js_paths() -> list[Path]:
    # Shipped browser code. `frontend/js/vendor/` is third-party and therefore
    # outside the ratchet; a top-level `frontend/js/*.js` glob cannot reach it.
    return sorted([*(ROOT / "frontend" / "js").glob("*.js"), ROOT / "frontend" / "sw.js"])


def _file_paths() -> list[tuple[Path, int]]:
    """(path, cap) for every file the size rule covers.

    Python production and test files share the rule with the shipped browser
    modules, so a growing JS monolith fails exactly like a Python one. Only the
    Python half feeds the function rule: it is parsed with `ast`, and inventing
    a second parser for JS functions would be a different gate.
    """
    return (
        [(p, PRODUCTION_FILE_CAP) for p in _production_paths()]
        + [(p, TEST_FILE_CAP) for p in _test_paths()]
        + [(p, PRODUCTION_FILE_CAP) for p in _js_paths()]
    )


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _iter_functions(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[str, int]] = []

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}{child.name}"
                found.append((name, child.end_lineno - child.lineno + 1))
                walk(child, name + ".")
            elif isinstance(child, ast.ClassDef):
                walk(child, f"{prefix}{child.name}.")
            else:
                walk(child, prefix)

    walk(tree, "")
    return found


def _function_table(paths: list[Path]) -> dict[tuple[str, str], int]:
    table: dict[tuple[str, str], int] = {}
    for path in paths:
        rel = str(path.relative_to(ROOT))
        for name, size in _iter_functions(path):
            table[(rel, name)] = size
    return table


def _format_table(rows: list[str]) -> str:
    return "measured violations:\n" + "\n".join(sorted(rows))


def _file_size_problems(
    existing: dict[str, int],
    caps: dict[str, int],
    allowlist: dict[str, int],
) -> list[str]:
    """Pure rule: allowed files stay frozen above their cap.

    Kept free of the filesystem so the negative cases (new / grew / stale) can
    be proven without creating 900-line fixtures.
    """
    problems: list[str] = []
    over = {name: size for name, size in existing.items() if size > caps[name]}
    for name, size in sorted(over.items()):
        recorded = allowlist.get(name)
        if recorded is None:
            problems.append(f"new file over {caps[name]} lines: {name} ({size})")
        elif size > recorded:
            problems.append(f"file grew: {name} ({size} > recorded {recorded})")
        elif size < recorded:
            problems.append(
                f"ledger is stale: {name} shrank to {size} "
                f"(recorded {recorded}); re-record the exact measurement"
            )
    for name, _recorded in sorted(allowlist.items()):
        size = existing.get(name)
        if size is None:
            problems.append(f"stale entry: {name} no longer exists")
        elif size <= caps[name]:
            problems.append(
                f"stale entry: {name} is {size} lines, within the "
                f"{caps[name]}-line cap; delete its allowlist entry"
            )
    return problems


def _check_files() -> None:
    caps: dict[str, int] = {}
    existing: dict[str, int] = {}
    for path, cap in _file_paths():
        rel = str(path.relative_to(ROOT))
        existing[rel] = _line_count(path)
        caps[rel] = cap
    problems = _file_size_problems(existing, caps, FILE_ALLOWLIST)
    if problems:
        over = {name: size for name, size in existing.items() if size > caps[name]}
        raise AssertionError(
            "\n".join(problems) + "\n" + _format_table(
                [f"{name}  {size}" for name, size in over.items()]
            )
        )


def _check_functions() -> None:
    existing = _function_table(_production_paths())
    over = {key: size for key, size in existing.items() if size > FUNCTION_CAP}
    problems: list[str] = []
    for key, size in sorted(over.items()):
        recorded = FUNCTION_ALLOWLIST.get(key)
        if recorded is None:
            problems.append(f"new function over {FUNCTION_CAP} lines: {key[0]}:{key[1]} ({size})")
        elif size > recorded:
            problems.append(
                f"function grew: {key[0]}:{key[1]} ({size} > recorded {recorded})"
            )
        elif size < recorded:
            problems.append(
                f"ledger is stale: {key[0]}:{key[1]} shrank to {size} "
                f"(recorded {recorded}); re-record the exact measurement"
            )
    for key, _recorded in sorted(FUNCTION_ALLOWLIST.items()):
        size = existing.get(key)
        if size is None:
            problems.append(f"stale entry: {key[0]}:{key[1]} no longer exists")
        elif size <= FUNCTION_CAP:
            problems.append(
                f"stale entry: {key[0]}:{key[1]} is {size} lines, within the "
                f"{FUNCTION_CAP}-line cap; delete its allowlist entry"
            )
    if problems:
        raise AssertionError(
            "\n".join(problems) + "\n" + _format_table(
                [f"{key[0]}:{key[1]}  {size}" for key, size in over.items()]
            )
        )


def test_production_and_test_files_stay_within_the_size_cap():
    _check_files()


# ── Shipped browser modules are inside the same ratchet ─────────────────────
# Regression: the size rule globbed `backend/*.py` and `scripts/**/*.py` only,
# so `frontend/js/notifications.js` could keep growing past 900 lines with no
# gate. The file scan now covers every top-level module and sw.js, while the
# function scan deliberately stays Python-only (this module has one parser).

def test_javascript_modules_are_covered_by_the_file_ratchet():
    covered = {str(p.relative_to(ROOT)) for p, _cap in _file_paths()}
    assert "frontend/js/notifications.js" in covered
    assert "frontend/js/dom.js" in covered
    assert "frontend/js/filter.js" in covered
    assert "frontend/sw.js" in covered
    assert not any("/vendor/" in name for name in covered), (
        "third-party vendor code must stay outside the ratchet"
    )
    js_caps = {str(p.relative_to(ROOT)): cap for p, cap in _file_paths() if p.suffix == ".js"}
    assert js_caps["frontend/js/notifications.js"] == PRODUCTION_FILE_CAP
    assert js_caps["frontend/sw.js"] == PRODUCTION_FILE_CAP
    for name in ("frontend/js/notifications.js", "frontend/js/dom.js", "frontend/js/filter.js"):
        assert _line_count(ROOT / name) > PRODUCTION_FILE_CAP
        assert name in FILE_ALLOWLIST


def test_file_size_rule_rejects_new_growth_and_stale_entries():
    caps = {"a.js": 900, "b.js": 900, "c.js": 700}
    allowlist = {"a.js": 950, "c.js": 720}

    # A brand-new JS file over the cap is a violation (the old scan never saw it).
    problems = _file_size_problems({"a.js": 950, "b.js": 901, "c.js": 720}, caps, allowlist)
    assert "new file over 900 lines: b.js (901)" in problems

    # An allowed file may not grow beyond its frozen measurement.
    problems = _file_size_problems({"a.js": 951, "c.js": 720}, caps, allowlist)
    assert "file grew: a.js (951 > recorded 950)" in problems

    # A shrunken allowed file must re-record, or the slack hides future growth.
    problems = _file_size_problems({"a.js": 949, "c.js": 720}, caps, allowlist)
    assert any(p.startswith("ledger is stale: a.js shrank to 949") for p in problems)

    # A file that dropped under the cap must lose its entry.
    problems = _file_size_problems({"a.js": 950, "c.js": 699}, caps, allowlist)
    assert any(p.startswith("stale entry: c.js is 699 lines") for p in problems)

    # A deleted allowed file must lose its entry too.
    problems = _file_size_problems({"c.js": 720}, caps, allowlist)
    assert "stale entry: a.js no longer exists" in problems

    # And the frozen tree itself is clean.
    assert _file_size_problems({"a.js": 950, "c.js": 720}, caps, allowlist) == []


def test_production_functions_stay_within_the_size_cap():
    _check_functions()
