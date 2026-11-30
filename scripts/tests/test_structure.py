"""Structure ratchet: freeze existing size debt and reject new monoliths.

Caps are deliberately blunt: a production file may not exceed 900 lines, a test
file 700, and a production function 80 (measured as
``end_lineno - lineno + 1``, decorators excluded). Every violation that exists
today is recorded in the allowlists below with its exact measurement, so the
debt is frozen rather than hidden: a new violation, an allowed one that grows,
or an allowed one that was fixed without deleting its entry all fail here.

The rationale and the review policy for this debt live in ``docs/QUALITY.md``.
This test parses with ``ast`` only - it imports no backend module and takes
milliseconds.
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
    "backend/config.py": 1154,
    "backend/db.py": 2402,
    "backend/model_info.py": 1651,
    "backend/scheduler.py": 1275,
    "backend/stats.py": 2033,
    "backend/streaming.py": 1547,
    "scripts/tests/test_contract_gates.py": 1230,
    "scripts/tests/test_db_integrity.py": 1508,
    "scripts/tests/test_design_tokens.py": 916,
    "scripts/tests/test_frontend_runtime.py": 887,
    "scripts/tests/test_frontend_ui_contract.py": 1517,
    "scripts/tests/test_lifecycle.py": 1112,
    "scripts/tests/test_measurement_units.py": 733,
    "scripts/tests/test_probe_metadata.py": 1121,
    "scripts/tests/test_security_boundaries.py": 1005,
}

# Current production-function violations: (relative_path, qualified_name) ->
# measured lines. Qualified names use dots (``Class.method``, ``outer.inner``).
FUNCTION_ALLOWLIST: dict[tuple[str, str], int] = {
    ("backend/audit.py", "_parse_synbad_output"): 118,
    ("backend/audit.py", "_run_synbad_suite"): 85,
    ("backend/config.py", "_validate_config"): 307,
    ("backend/config.py", "apply_db_changes"): 87,
    ("backend/config.py", "reload_config"): 349,
    ("backend/db.py", "query_bucketed_history"): 106,
    ("backend/db.py", "reconcile_model_state"): 105,
    ("backend/db.py", "record_result_async"): 93,
    ("backend/main.py", "_shutdown"): 89,
    ("backend/main.py", "_startup"): 202,
    ("backend/model_info.py", "_fetch_hf_model"): 150,
    ("backend/model_info.py", "_share_hf_descriptions"): 87,
    ("backend/model_info.py", "extract_model_info"): 85,
    ("backend/model_info.py", "fetch_model_info_for_keys"): 94,
    ("backend/model_info.py", "fetch_provider_models"): 159,
    ("backend/notifications.py", "_check_metric_degradation"): 87,
    ("backend/probe.py", "run_probe_test"): 154,
    ("backend/push_service.py", "_send_push_sync"): 91,
    ("backend/routes.py", "get_metrics"): 136,
    ("backend/routes.py", "index"): 91,
    ("backend/scheduler.py", "_dispatch_due"): 97,
    ("backend/scheduler.py", "apply_auto_archive"): 112,
    ("backend/scheduler.py", "run_test"): 184,
    ("backend/scheduler.py", "scheduler"): 116,
    ("backend/stats.py", "_attach_cross_ttft"): 89,
    ("backend/stats.py", "build_chart_response"): 148,
    ("backend/stats.py", "compute_bucketed_history"): 83,
    ("backend/stats.py", "compute_provider_summaries"): 87,
    ("backend/stats.py", "compute_trends"): 107,
    ("backend/streaming.py", "_build_stream_request"): 85,
    ("backend/streaming.py", "_compute_itl_statistics"): 204,
    ("backend/streaming.py", "aiter_sse_events"): 88,
    ("backend/streaming.py", "compute_stream_metrics"): 183,
    ("backend/streaming.py", "stream_test"): 225,
    ("scripts/util/_check_imports.py", "main"): 101,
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


def _check_files() -> None:
    caps: dict[str, int] = {}
    existing: dict[str, int] = {}
    for path in _production_paths():
        rel = str(path.relative_to(ROOT))
        existing[rel] = _line_count(path)
        caps[rel] = PRODUCTION_FILE_CAP
    for path in _test_paths():
        rel = str(path.relative_to(ROOT))
        existing[rel] = _line_count(path)
        caps[rel] = TEST_FILE_CAP
    over = {name: size for name, size in existing.items() if size > caps[name]}
    problems: list[str] = []
    for name, size in sorted(over.items()):
        recorded = FILE_ALLOWLIST.get(name)
        if recorded is None:
            problems.append(f"new file over {caps[name]} lines: {name} ({size})")
        elif size > recorded:
            problems.append(f"file grew: {name} ({size} > recorded {recorded})")
    for name, _recorded in sorted(FILE_ALLOWLIST.items()):
        size = existing.get(name)
        if size is None:
            problems.append(f"stale entry: {name} no longer exists")
        elif size <= caps[name]:
            problems.append(
                f"stale entry: {name} is {size} lines, within the "
                f"{caps[name]}-line cap; delete its allowlist entry"
            )
    if problems:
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


def test_production_functions_stay_within_the_size_cap():
    _check_functions()
