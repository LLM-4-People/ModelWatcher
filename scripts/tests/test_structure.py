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

``scripts/util/pin_structure.py`` is the generator that re-pins both dicts from
the tree. It imports ``measure_file_violations`` / ``measure_function_violations``
from this module, so the caps and the counters have one owner and a pin can only
ever be written as the exact measurement this test enforces.
"""
from __future__ import annotations

import ast
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PIN_GENERATOR = ROOT / "scripts" / "util" / "pin_structure.py"
PRODUCTION_FILE_CAP = 900
TEST_FILE_CAP = 700
FUNCTION_CAP = 80

# Current file violations: relative_path -> measured lines. Generated from the
# tree; each entry must stay above its cap or be removed.
FILE_ALLOWLIST: dict[str, int] = {
    "backend/cold_db.py": 1741,
    "backend/coldstore.py": 2176,
    "backend/config.py": 1662,
    "backend/config_validation.py": 2323,
    "backend/db.py": 9150,
    "backend/main.py": 1467,
    "backend/migrations.py": 1033,
    "backend/model_info.py": 2328,
    "backend/routes.py": 1349,
    "backend/scheduler.py": 1913,
    "backend/state.py": 1418,
    "backend/stats.py": 2959,
    "backend/streaming.py": 2123,
    "frontend/js/dom.js": 1504,
    "frontend/js/filter.js": 1079,
    "frontend/js/modal-history.js": 1314,
    "frontend/js/modal.js": 1062,
    "frontend/js/notifications.js": 1516,
    "frontend/js/utils.js": 1062,
    "scripts/tests/_deploy_harness.py": 707,
    "scripts/tests/_workflow_invocations.py": 1254,
    "scripts/tests/test_api_errors.py": 836,
    "scripts/tests/test_chart_pipeline.py": 1618,
    "scripts/tests/test_coldstore_fold.py": 874,
    "scripts/tests/test_coldstore_hardening.py": 1312,
    "scripts/tests/test_coldstore_readers.py": 748,
    "scripts/tests/test_config_reload_safety.py": 2302,
    "scripts/tests/test_config_validation.py": 1984,
    "scripts/tests/test_contract_gates.py": 1619,
    "scripts/tests/test_db_integrity.py": 3379,
    "scripts/tests/test_deploy_install.py": 1490,
    "scripts/tests/test_deploy_update.py": 2725,
    "scripts/tests/test_design_tokens.py": 2475,
    "scripts/tests/test_docs_config_contract.py": 869,
    "scripts/tests/test_docs_contract.py": 1229,
    "scripts/tests/test_docs_round28_contract.py": 722,
    "scripts/tests/test_error_logging.py": 908,
    "scripts/tests/test_frontend_api_contract.py": 1754,
    "scripts/tests/test_frontend_layout_contract.py": 1521,
    "scripts/tests/test_frontend_liveness.py": 737,
    "scripts/tests/test_frontend_runtime.py": 6325,
    "scripts/tests/test_frontend_ui_contract.py": 7117,
    "scripts/tests/test_history_budget_rss.py": 1261,
    "scripts/tests/test_http_contract.py": 1470,
    "scripts/tests/test_lifecycle.py": 942,
    "scripts/tests/test_measurement_parity.py": 1196,
    "scripts/tests/test_measurement_units.py": 1273,
    "scripts/tests/test_probe_metadata.py": 2293,
    "scripts/tests/test_pytest_config.py": 1363,
    "scripts/tests/test_release_tooling.py": 788,
    "scripts/tests/test_release_upgrade_notes.py": 860,
    "scripts/tests/test_round32_s2_prevention.py": 829,
    "scripts/tests/test_round34_s5_prevention.py": 997,
    "scripts/tests/test_round35_s2_prevention.py": 1126,
    "scripts/tests/test_round9_measurement.py": 765,
    "scripts/tests/test_scheduler_lifecycle.py": 1547,
    "scripts/tests/test_security_boundaries.py": 2147,
    "scripts/tests/test_webhook_log_redaction.py": 848,
    "scripts/tests/test_workflow_contracts_round27.py": 863,
    "scripts/tests/test_workflow_pipelines.py": 993,
    "scripts/tests/test_ws_broadcast_bounds.py": 1011,
}

# Current production-function violations: (relative_path, qualified_name) ->
# measured lines. Qualified names use dots (``Class.method``, ``outer.inner``).
FUNCTION_ALLOWLIST: dict[tuple[str, str], int] = {
    ("backend/audit.py", "_parse_synbad_output"): 118,
    ("backend/audit.py", "_run_synbad_suite"): 87,
    ("backend/cold_db.py", "_cold_edge"): 88,
    ("backend/cold_db.py", "_cold_scan_best"): 140,
    ("backend/coldstore.py", "_decode_row"): 81,
    ("backend/coldstore.py", "overlapping_chunks"): 90,
    ("backend/config.py", "_reset_epoch_directive_spans"): 136,
    ("backend/config.py", "reload_config"): 434,
    ("backend/config_validation.py", "_validate_cold_storage_section"): 90,
    ("backend/db.py", "_adoption_repair_task"): 141,
    ("backend/db.py", "_reconcile_model_read"): 121,
    ("backend/db.py", "_seed_entry_from_db"): 91,
    ("backend/db.py", "_stream_model_rollup"): 107,
    ("backend/db.py", "delete_removed_entries"): 83,
    ("backend/db.py", "query_bucketed_health"): 84,
    ("backend/db.py", "query_bucketed_history"): 113,
    ("backend/db.py", "record_result_async"): 140,
    ("backend/db.py", "record_retry_async"): 103,
    ("backend/main.py", "_shutdown"): 85,
    ("backend/main.py", "_startup"): 234,
    ("backend/model_info.py", "_fetch_hf_model"): 153,
    ("backend/model_info.py", "fetch_model_info_for_keys"): 95,
    ("backend/model_info.py", "fetch_provider_models"): 163,
    ("backend/notifications.py", "_check_metric_degradation"): 87,
    ("backend/probe.py", "run_probe_test"): 137,
    ("backend/push_service.py", "_send_push_sync"): 83,
    ("backend/routes.py", "get_metrics"): 138,
    ("backend/routes.py", "index"): 103,
    ("backend/scheduler.py", "_broadcast_result"): 87,
    ("backend/scheduler.py", "_dispatch_due"): 101,
    ("backend/scheduler.py", "apply_auto_archive"): 100,
    ("backend/scheduler.py", "run_test"): 215,
    ("backend/scheduler.py", "scheduler"): 101,
    ("backend/stats.py", "_attach_cross_ttft"): 100,
    ("backend/stats.py", "build_chart_response"): 234,
    ("backend/stats.py", "compute_bucketed_history"): 96,
    ("backend/stats.py", "compute_provider_summaries"): 89,
    ("backend/stats.py", "compute_trends"): 126,
    ("backend/streaming.py", "_build_stream_request"): 85,
    ("backend/streaming.py", "_compute_itl_statistics"): 213,
    ("backend/streaming.py", "aiter_sse_events"): 172,
    ("backend/streaming.py", "compute_stream_metrics"): 186,
    ("backend/streaming.py", "stream_test"): 264,
    ("scripts/util/_check_imports.py", "main"): 129,
    ("scripts/util/scale_test_db.py", "main"): 298,
}


def _production_paths(root: Path = ROOT) -> list[Path]:
    paths = list((root / "backend").glob("*.py"))
    paths += [
        p for p in (root / "scripts").rglob("*.py")
        if "tests" not in p.relative_to(root).parts
    ]
    return sorted(set(paths))


def _backend_subpackages(root: Path = ROOT) -> list[Path]:
    """Directories under ``backend/`` that hold Python modules.

    The package is deliberately flat. Three gates glob ``backend/*.py`` and
    would silently stop covering a subpackage: this module's size ratchet
    (``_production_paths``), the import graph gate
    (``scripts/util/_check_imports.py``), and the documented module count
    (``test_docs_contract.py``). A subdirectory with no Python is fine.
    """
    base = root / "backend"
    if not base.is_dir():
        return []
    return [
        child
        for child in sorted(base.iterdir())
        if child.is_dir()
        and child.name != "__pycache__"
        and any(child.rglob("*.py"))
    ]


def test_backend_stays_a_flat_package():
    """A backend subpackage escapes the ratchet, the import gate, and the count."""
    offenders = [path.relative_to(ROOT).as_posix() for path in _backend_subpackages()]
    assert not offenders, (
        "backend/ must stay a flat package: the size ratchet "
        "(test_structure._production_paths), the import graph gate "
        "(scripts/util/_check_imports.py), and the documented module count "
        "(test_docs_contract.py) all glob backend/*.py, so a subpackage "
        f"holding Python modules escapes all three. Move them to backend/*.py: {offenders}"
    )


def test_flat_backend_gate_catches_a_fabricated_subpackage(tmp_path):
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "flat.py").write_text("X = 1\n", encoding="utf-8")
    assets = backend / "assets"
    assets.mkdir()
    (assets / "notes.txt").write_text("not python\n", encoding="utf-8")
    assert _backend_subpackages(tmp_path) == []

    subpackage = backend / "subpkg"
    subpackage.mkdir()
    (subpackage / "__init__.py").write_text("", encoding="utf-8")
    (subpackage / "escaped.py").write_text("X = 1\n", encoding="utf-8")
    assert [
        path.relative_to(tmp_path).as_posix() for path in _backend_subpackages(tmp_path)
    ] == ["backend/subpkg"]


def _test_paths(root: Path = ROOT) -> list[Path]:
    return sorted((root / "scripts" / "tests").rglob("*.py"))


def _js_paths(root: Path = ROOT) -> list[Path]:
    # Shipped browser code. `frontend/js/vendor/` is third-party and therefore
    # outside the ratchet; a top-level `frontend/js/*.js` glob cannot reach it.
    return sorted([*(root / "frontend" / "js").glob("*.js"), root / "frontend" / "sw.js"])


def file_cap(path: Path, root: Path = ROOT) -> int:
    """The cap the file rule applies to one path.

    Test files (``scripts/tests/``) get the smaller cap; production Python and
    shipped JavaScript share the larger one. One owner for the mapping, used by
    ``_file_paths()`` so the scan and the cap cannot disagree.
    """
    if path.relative_to(root).parts[:2] == ("scripts", "tests"):
        return TEST_FILE_CAP
    return PRODUCTION_FILE_CAP


def _file_paths(root: Path = ROOT) -> list[tuple[Path, int]]:
    """(path, cap) for every file the size rule covers.

    Python production and test files share the rule with the shipped browser
    modules, so a growing JS monolith fails exactly like a Python one. Only the
    Python half feeds the function rule: it is parsed with `ast`, and inventing
    a second parser for JS functions would be a different gate.
    """
    paths = _production_paths(root) + _test_paths(root) + _js_paths(root)
    return sorted((path, file_cap(path, root)) for path in paths)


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


def _function_table(paths: list[Path], root: Path = ROOT) -> dict[tuple[str, str], int]:
    table: dict[tuple[str, str], int] = {}
    for path in paths:
        rel = str(path.relative_to(root))
        for name, size in _iter_functions(path):
            table[(rel, name)] = size
    return table


def _file_measurements(root: Path = ROOT) -> tuple[dict[str, int], dict[str, int]]:
    """(measured lines, cap) for every file the rule covers, keyed by path."""
    sizes: dict[str, int] = {}
    caps: dict[str, int] = {}
    for path, cap in _file_paths(root):
        rel = str(path.relative_to(root))
        sizes[rel] = _line_count(path)
        caps[rel] = cap
    return sizes, caps


def _over_file_cap(sizes: dict[str, int], caps: dict[str, int]) -> dict[str, int]:
    return {name: size for name, size in sizes.items() if size > caps[name]}


def measure_file_violations(root: Path = ROOT) -> dict[str, int]:
    """Every file above its cap: relative path -> measured lines.

    The single counting owner for both this test and
    ``scripts/util/pin_structure.py``. ``root`` is only ever overridden by the
    generator's own tests, which measure a temporary tree.
    """
    sizes, caps = _file_measurements(root)
    return _over_file_cap(sizes, caps)


def _over_function_cap(table: dict[tuple[str, str], int]) -> dict[tuple[str, str], int]:
    return {key: size for key, size in table.items() if size > FUNCTION_CAP}


def measure_function_violations(root: Path = ROOT) -> dict[tuple[str, str], int]:
    """Every production function above the cap: (path, qualified name) -> lines."""
    return _over_function_cap(_function_table(_production_paths(root), root))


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
    existing, caps = _file_measurements()
    problems = _file_size_problems(existing, caps, FILE_ALLOWLIST)
    if problems:
        over = _over_file_cap(existing, caps)
        raise AssertionError(
            "\n".join(problems) + "\n" + _format_table(
                [f"{name}  {size}" for name, size in over.items()]
            )
        )


def _check_functions() -> None:
    existing = _function_table(_production_paths())
    over = _over_function_cap(existing)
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


# ── The pin generator: exact measurements, diff, idempotency ────────────────
# `scripts/util/pin_structure.py` writes both dicts above. These cases drive it
# against a temporary git work tree so the committed pins are never mutated by
# a test, and prove the two properties the ledger depends on: a new violation is
# reported with its exact measurement, and a second `--write` is a no-op.

def _pin_fixture(tmp_path: Path, *, git: bool = True, ledger_pad: int = 0) -> Path:
    """A minimal tree: one 901-line module with an 81-line function.

    The real ratchet module is copied in because the generator rewrites it in
    place; it is a test file here, so its own size stays under the 700 cap
    unless ``ledger_pad`` pushes it over (the self-measurement case).
    """
    tests_dir = tmp_path / "scripts" / "tests"
    tests_dir.mkdir(parents=True)
    ledger = tests_dir / "test_structure.py"
    shutil.copyfile(ROOT / "scripts" / "tests" / "test_structure.py", ledger)
    if ledger_pad:
        with ledger.open("a", encoding="utf-8") as handle:
            handle.write("\n" + "# padding\n" * ledger_pad)
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "sw.js").write_text("// shipped worker\n", encoding="utf-8")
    lines = ["# synthetic over-cap module"] + [f"PAD_{i} = {i}" for i in range(819)]
    lines += ["def oversized():", "    value = 0"]
    lines += ["    value += 1"] * 78
    lines += ["    return value"]
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "synthetic.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if git:
        subprocess.run(
            ["git", "-C", str(tmp_path), "init", "--quiet"],
            check=True, capture_output=True, text=True,
        )
    return tmp_path


def _run_pin(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(PIN_GENERATOR), *args, "--root", str(root)],
        capture_output=True, text=True, check=False,
    )


def _pinned(text: str, name: str) -> dict[object, int]:
    for node in ast.parse(text).body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} is not an annotated dict assignment")


def test_pin_generator_reports_a_new_over_cap_file_and_function(tmp_path):
    root = _pin_fixture(tmp_path)
    assert measure_file_violations(root) == {"backend/synthetic.py": 901}
    assert measure_function_violations(root) == {("backend/synthetic.py", "oversized"): 81}
    assert _file_size_problems(
        {"backend/synthetic.py": 901}, {"backend/synthetic.py": 900}, {}
    ) == ["new file over 900 lines: backend/synthetic.py (901)"]

    result = _run_pin(root, "--check")
    assert result.returncode == 1, result.stderr
    assert '"backend/synthetic.py": 901,' in result.stdout
    assert '("backend/synthetic.py", "oversized"): 81,' in result.stdout
    assert "--- a/scripts/tests/test_structure.py" in result.stdout


def test_pin_generator_write_pins_the_tree_and_is_idempotent(tmp_path):
    root = _pin_fixture(tmp_path)
    target = root / "scripts" / "tests" / "test_structure.py"
    before = target.read_text(encoding="utf-8")

    first = _run_pin(root, "--write")
    assert first.returncode == 0, first.stderr
    assert "removed (" in first.stdout
    written = target.read_text(encoding="utf-8")
    assert written != before
    assert _pinned(written, "FILE_ALLOWLIST") == {"backend/synthetic.py": 901}
    assert _pinned(written, "FUNCTION_ALLOWLIST") == {
        ("backend/synthetic.py", "oversized"): 81
    }

    second = _run_pin(root, "--write")
    assert second.returncode == 0, second.stderr
    assert target.read_text(encoding="utf-8") == written
    assert "pinned measurements match the tree" in second.stdout

    assert _run_pin(root, "--check").returncode == 0


def test_pin_generator_refuses_a_tree_that_is_not_a_git_checkout(tmp_path):
    root = _pin_fixture(tmp_path, git=False)
    result = _run_pin(root, "--check")
    assert result.returncode == 2
    assert "refusing to pin" in result.stderr


def test_pin_generator_renders_an_empty_allowlist_as_one_line(tmp_path):
    root = _pin_fixture(tmp_path)
    (root / "backend" / "synthetic.py").unlink()
    target = root / "scripts" / "tests" / "test_structure.py"

    assert _run_pin(root, "--write").returncode == 0
    written = target.read_text(encoding="utf-8")
    assert "FILE_ALLOWLIST: dict[str, int] = {}" in written
    assert "FUNCTION_ALLOWLIST: dict[tuple[str, str], int] = {}" in written
    assert _pinned(written, "FILE_ALLOWLIST") == {}
    assert _run_pin(root, "--write").returncode == 0
    assert target.read_text(encoding="utf-8") == written


def test_pin_generator_settles_the_ledger_files_own_measurement(tmp_path):
    """The generator rewrites the file it measures; its entry must be post-write."""
    root = _pin_fixture(tmp_path, ledger_pad=300)
    target = root / "scripts" / "tests" / "test_structure.py"
    assert _line_count(target) > TEST_FILE_CAP

    assert _run_pin(root, "--write").returncode == 0
    written = target.read_text(encoding="utf-8")
    assert _pinned(written, "FILE_ALLOWLIST")["scripts/tests/test_structure.py"] == len(
        written.splitlines()
    )
    assert _run_pin(root, "--check").returncode == 0
