"""The strict-config/strict-markers guarantee is owned by the CI command line.

R12-F1: ``--strict-config`` and ``--strict-markers`` sat in
``[tool.pytest.ini_options] addopts``, and ``docs/DEVELOPMENT.md`` claimed they
made an unknown option (or marker) a hard error. On pytest 9.0 that was inert:
``Config.parse()`` called ``determine_setup(override_ini=...)`` **before** it
appended the ``addopts`` arguments, so a strictness flag that arrived through
``addopts`` never reached the ini ``_validate_config_options()`` read. An
unknown ini key warned and exited 0, and an unregistered marker warned and
exited 0 - the exact failure the comment promised to prevent.

pytest 9.1 fixed that ordering: both spellings now fail. Either is therefore
effective, but the guarantee still lives on the command line - the one reviewed
command that runs the suite carries both flags, and ``addopts`` stays the
approved quiet flag so it cannot silently reshape a run. This module pins both
halves: each spelling fails a bad ini, and the CI invocation carries the flags.
"""
from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import yaml
from _workflow_invocations import (
    REQUIRED_CI_PYTEST_COMMAND,
    REQUIRED_CI_PYTEST_FLAGS,
    REQUIRED_CI_PYTEST_TARGET,
    REQUIRED_CI_STEP_ENV,
    narrowing_options,
    normalized_step_run,
    pytest_invocation_errors,
    required_ci_step,
    required_ci_step_errors,
)

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT = ROOT / "pyproject.toml"
TESTS_DIR = ROOT / "scripts" / "tests"

# `addopts` may only carry the quiet flag. A `-k`/`-m`/`--deselect`/`--ignore`
# there would silently shrink the gate on every run, including CI, with no
# visible diff to the test command anyone reviews. The option list lives in
# `_workflow_invocations` so `addopts` and the CI command share one definition.
APPROVED_ADDOPTS = ("-q",)

# Wall-clock inequalities are only legitimate when the time bound *is* the
# behaviour (a deadline, cancellation, or bounded wait). A throughput ceiling
# asserts the machine is fast, which is not a contract and false-fails under
# load. Each entry names the suite and test and why its bound is behavioural;
# a new timing assertion must be added here deliberately.
DEADLINE_ALLOWLIST: dict[str, str] = {
    "test_api_transport_round9.py::test_metrics_envelope_carries_one_server_snapshot_stamp":
        "the envelope stamp must be the server's wall-clock time, not a request epoch",
    "test_audit_process.py::test_cancelled_audit_reaps_child_process":
        "cancellation must reap the child promptly, not wait out its lifetime",
    "test_audit_process.py::test_audit_timeout_reaps_quickly_without_false_warning":
        "the subprocess deadline is the behaviour under test",
    "test_audit_process.py::test_reap_observes_returncode_not_a_stuck_wait":
        "the reaper must observe exit instead of blocking on the child",
    "test_audit_process.py::test_reap_deadline_warns_once_and_leaves_no_task":
        "the reap deadline floor and ceiling are the behaviour under test",
    "test_audit_process.py::test_reap_already_exited_child_returns_immediately":
        "an already-exited child must not incur the wait",
    "test_audit_process.py::test_child_output_over_the_cap_fails_and_reports_no_passed_eval":
        "the output-cap path must fail instead of hanging",
    "test_db_durability_round9.py::test_external_reader_ready_wait_is_bounded":
        "the ready wait must converge on the reader, not spin unbounded",
    "test_db_durability_round9.py::test_deferred_recovery_is_one_bounded_wait":
        "the bound is derived from the configured close-lock timeout",
    "test_deploy_update.py::test_install_preflight_times_out_instead_of_prompting":
        "the installer preflight must time out rather than prompt",
    "test_deploy_update.py::test_image_failed_target_backs_off_without_touching_the_service":
        "the next attempt must be scheduled in the future, not at the failed tick",
    "test_round11_durability.py::test_p33_delete_old_results_never_iterates_the_live_cache":
        "the purge window is anchored at the current epoch; the assertion counts rows",
    "test_lifecycle.py::test_cancelled_audit_reaps_child_process":
        "the lifecycle copy of the cancellation-reap contract",
    "test_lifecycle.py::test_audit_timeout_reaps_quickly_without_false_warning":
        "the lifecycle copy of the subprocess-deadline contract",
    "test_lifecycle.py::test_reap_observes_returncode_not_a_stuck_wait":
        "the lifecycle copy of the reap contract",
    "test_lifecycle.py::test_reap_deadline_warns_once_and_leaves_no_task":
        "the lifecycle copy of the reap-deadline contract",
    "test_lifecycle.py::test_reap_already_exited_child_returns_immediately":
        "the lifecycle copy of the already-exited contract",
    "test_notification_dispatch.py::test_concurrency_rebuild_does_not_cancel_a_live_fanout":
        "one slow send must not exhaust the dispatch budget",
    "test_probe_metadata.py::test_hf_candidate_loop_has_a_total_budget":
        "the candidate loop must respect its total enrichment budget",
    "test_rate_limits.py::test_push_dispatch_does_not_occupy_the_default_executor":
        "dispatch must not queue behind unrelated default-executor work",
    "test_resource_boundaries.py::test_decompression_bomb_is_rejected_from_the_header_before_decoding":
        "the header check must reject before the expensive decode",
    "test_resource_boundaries.py::test_metadata_total_budget_bounds_a_slow_drip":
        "the whole-request metadata budget is the behaviour under test",
    "test_resource_boundaries.py::test_metadata_redirect_chain_is_inside_the_same_budget":
        "redirect hops must share the one request budget",
    "test_round11_write_executor.py::test_write_is_not_queued_behind_the_default_executor":
        "a durable write must not wait behind read work",
    "test_round11_write_executor.py::test_write_after_close_is_refused_without_hanging":
        "a write after close must be refused rather than block",
    "test_scheduler_lifecycle.py::test_dispatch_backoff_doubles_from_the_loop_floor_and_caps_at_the_interval":
        "the backoff must actually wait before retrying",
    "test_security_boundaries.py::test_webhook_32mb_non_2xx_body_is_capped":
        "a non-2xx body must be capped instead of fully buffered",
    "test_security_boundaries.py::test_webhook_absolute_deadline_stops_a_slow_drip":
        "the absolute webhook deadline is the behaviour under test",
    "test_streaming_bounds.py::test_oversized_event_is_rejected_at_the_cap":
        "an oversized event must be rejected, not buffered",
    "test_streaming_bounds.py::test_one_huge_chunk_is_sliced_before_the_buffer_grows":
        "the slice limit must keep the buffer bounded",
    "test_ws_broadcast_bounds.py::test_stuck_send_does_not_block_the_broadcast":
        "a stuck client must not hold the broadcast",
    "test_ws_broadcast_bounds.py::test_close_all_with_a_stuck_close_returns":
        "a stuck close must not hold close_all",
    "test_ws_broadcast_bounds.py::test_an_oversized_frame_close_is_bounded_by_the_send_budget":
        "the close must stay inside the send budget",
    "test_ws_broadcast_bounds.py::test_close_all_uses_one_aggregate_deadline":
        "the aggregate close deadline is the behaviour under test",
}

WALL_CLOCK = re.compile(
    r"\b(?:elapsed\w*|duration\w*|took|latency\w*|waited|per_write\w*)\b"
    r"|monotonic\(\)|perf_counter\(\)|time\.time\(\)"
)


def _timing_assertions(path: Path) -> list[tuple[str, int, str]]:
    """(test id, line, expression) for every wall-clock inequality in a module."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[tuple[str, int, str]] = []
    stack: list[str] = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            stack.append(node.name)
            self.generic_visit(node)
            stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Compare(self, node):
            expression = ast.unparse(node)
            has_number = any(
                isinstance(child, ast.Constant)
                and isinstance(child.value, (int, float))
                and not isinstance(child.value, bool)
                for child in ast.walk(node)
            )
            if has_number and WALL_CLOCK.search(expression):
                owner = ".".join(stack) if stack else "<module>"
                hits.append((f"{path.name}::{owner}", node.lineno, expression))
            self.generic_visit(node)

    Visitor().visit(tree)
    return hits


def _unlisted_timing_assertions(paths: list[Path]) -> list[str]:
    return [
        f"{test_id}:{lineno}: {expression}"
        for path in paths
        for test_id, lineno, expression in _timing_assertions(path)
        if test_id not in DEADLINE_ALLOWLIST
    ]


_TRIVIAL_TEST = "def test_ok():\n    assert True\n"
_MARKED_TEST = textwrap.dedent(
    """\
    import pytest

    @pytest.mark.bogus_marker_zzz
    def test_marked():
        assert True
    """
)


def _run_pytest(tmp_path: Path, ini: str, filename: str = "test_ok.py",
                source: str = _TRIVIAL_TEST, *extra: str) -> subprocess.CompletedProcess:
    """Run a throwaway pytest project; ``extra`` are the command-line flags."""
    project = tmp_path / "project"
    project.mkdir(parents=True, exist_ok=True)
    (project / "pyproject.toml").write_text(ini, encoding="utf-8")
    (project / filename).write_text(source, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    return subprocess.run(
        [sys.executable, "-m", "pytest", filename, "-p", "no:cacheprovider", *extra],
        cwd=project, capture_output=True, text=True, timeout=60, env=env,
    )


def test_unknown_ini_key_fails_from_addopts_and_cli(tmp_path):
    """Both spellings fail an unknown key with exit 4 (pytest >= 9.1)."""
    ini = textwrap.dedent(
        """\
        [tool.pytest.ini_options]
        addopts = "-q --strict-config"
        bogus_key_xyz = 1
        """
    )
    addopts_only = _run_pytest(tmp_path / "addopts", ini)
    assert addopts_only.returncode == 4, addopts_only.stdout + addopts_only.stderr
    assert "Unknown config option: bogus_key_xyz" in addopts_only.stdout + addopts_only.stderr, (
        "the fixture did not reproduce the unknown key")

    from_cli = _run_pytest(tmp_path / "cli", ini, "test_ok.py", _TRIVIAL_TEST,
                           "--strict-config")
    assert from_cli.returncode == 4, from_cli.stdout + from_cli.stderr
    assert "Unknown config option: bogus_key_xyz" in from_cli.stdout + from_cli.stderr


def test_unregistered_marker_fails_from_addopts_and_cli(tmp_path):
    """Marker strictness fails from either source (exit 2, not 0)."""
    ini = '[tool.pytest.ini_options]\naddopts = "-q --strict-markers"\n'
    addopts_only = _run_pytest(tmp_path / "addopts", ini, "test_ok.py", _MARKED_TEST)
    assert addopts_only.returncode == 2, addopts_only.stdout + addopts_only.stderr
    assert "not found in `markers` configuration option" in addopts_only.stdout + addopts_only.stderr

    from_cli = _run_pytest(tmp_path / "cli", ini, "test_ok.py", _MARKED_TEST,
                           "--strict-markers")
    assert from_cli.returncode == 2, from_cli.stdout + from_cli.stderr


def test_ci_runs_the_suite_with_the_strict_flags():
    """The command that runs the suite owns the guarantee; losing it fails here.

    The step is located through the shared required-gate validator, so it is
    guaranteed to be the whole, unconditional invocation, not a line inside a
    larger or disabled step.
    """
    document = yaml.safe_load(CI.read_text(encoding="utf-8"))
    assert required_ci_step_errors(document) == []
    step = required_ci_step(document, REQUIRED_CI_PYTEST_COMMAND)
    assert step is not None, "the required CI suite step is missing"
    command = normalized_step_run(step)
    assert re.search(r"--timeout=\d+", command), command
    assert "--strict-config" in command, (
        "CI no longer passes --strict-config; an unknown ini option would stop "
        f"being a gate: {command}")
    assert "--strict-markers" in command, (
        "CI no longer passes --strict-markers; an unregistered marker would stop "
        f"being a gate: {command}")
    assert narrowing_options(command) == [], command
    assert pytest_invocation_errors(command) == [], command
    assert REQUIRED_CI_STEP_ENV[REQUIRED_CI_PYTEST_COMMAND] == {
        "MW_REQUIRE_NODE": "1",
        "MW_RELEASE": "1",
    }, (
        "the suite step must fail a Node-less runner and a missing release CSS "
        "artifact instead of skipping either contract green"
    )


def test_addopts_is_exactly_the_approved_allowlist():
    """`addopts` must not be able to deselect gates silently.

    A `-k "not ..."`, `-m`, `--deselect`, or `--ignore` in `addopts` shrinks
    every run, including CI, while the reviewed command line still looks
    complete. Only the approved spelling is allowed.
    """
    settings = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    addopts = settings["tool"]["pytest"]["ini_options"]["addopts"]
    assert addopts in APPROVED_ADDOPTS, (
        f"pyproject addopts is {addopts!r}; approved: {APPROVED_ADDOPTS}. "
        "Deselection belongs on an explicit command line, never in the default run"
    )
    assert narrowing_options(addopts) == [], addopts


def test_the_approved_target_and_flags_are_pinned():
    """The target and flags are independent owners, not one narrowable literal."""
    assert REQUIRED_CI_PYTEST_TARGET == "scripts/tests/", (
        "the approved target must stay the whole suite directory"
    )
    assert REQUIRED_CI_PYTEST_FLAGS == (
        "-v",
        "--timeout=60",
        "--strict-config",
        "--strict-markers",
        "-ra",
    )
    target = ROOT / REQUIRED_CI_PYTEST_TARGET
    assert target.is_dir(), REQUIRED_CI_PYTEST_TARGET
    assert list(target.glob("test_*.py")), "the approved target has no test files"
    assert pytest_invocation_errors(REQUIRED_CI_PYTEST_COMMAND) == []
    assert narrowing_options(REQUIRED_CI_PYTEST_COMMAND) == []


def test_no_wall_clock_throughput_ceiling_is_added_silently():
    """Every timing bound must be an explicit behavioural deadline.

    `assert per_write_ms < 25` and `assert elapsed < 5.0` were throughput
    ceilings: they false-failed under CPU contention without protecting a
    contract. The semantic assertions beside them stay. A new wall-clock
    inequality fails here until it is named in DEADLINE_ALLOWLIST with a
    reason, so a machine-speed assertion cannot slip into the suite.
    """
    paths = sorted(TESTS_DIR.glob("test_*.py"))
    offenders = _unlisted_timing_assertions(paths)
    assert not offenders, (
        "wall-clock inequality not in DEADLINE_ALLOWLIST (add it only if the "
        "time bound is the behaviour, with a reason):\n" + "\n".join(offenders)
    )

    found = {
        test_id
        for path in paths
        for test_id, _, _ in _timing_assertions(path)
    }
    stale = sorted(set(DEADLINE_ALLOWLIST) - found)
    assert not stale, (
        "DEADLINE_ALLOWLIST names tests with no wall-clock assertion any more; "
        f"remove the stale entries: {stale}"
    )


def test_every_test_starts_with_the_runtime_config_loaded():
    """A module run alone must not depend on a sibling having loaded config.

    The application calls ``reload_config()`` before serving, and the autouse
    ``loaded_config`` fixture gives a solo file the same guarantee. The first
    file to drive a route or the WebSocket endpoint used to fail on a missing
    ``c`` attribute only when no earlier module had loaded config.
    """
    from backend import state as st

    assert hasattr(st.c, "app_name"), "conftest must load config before tests"
    conftest = (TESTS_DIR / "conftest.py").read_text(encoding="utf-8")
    assert "def loaded_config()" in conftest
    assert "reload_config()" in conftest


def test_new_wall_clock_ceiling_is_rejected_by_the_scanner(tmp_path):
    module = tmp_path / "test_throughput.py"
    module.write_text(
        "import time\n"
        "def test_fast():\n"
        "    started = time.perf_counter()\n"
        "    time.sleep(0)\n"
        "    assert time.perf_counter() - started < 2.0\n",
        encoding="utf-8",
    )
    hits = _timing_assertions(module)
    assert [(test_id, expression) for test_id, _, expression in hits] == [
        ("test_throughput.py::test_fast", "time.perf_counter() - started < 2.0")
    ]
    assert _unlisted_timing_assertions([module])
