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
import configparser
import os
import re
import shlex
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest
import yaml
from _suite_files import TEST_FILE_PATTERNS, suite_module_paths
from _workflow_invocations import (
    REQUIRED_CI_COMMANDS,
    REQUIRED_CI_PYTEST_COMMAND,
    REQUIRED_CI_PYTEST_CONF_CUT,
    REQUIRED_CI_PYTEST_CONFIG,
    REQUIRED_CI_PYTEST_FLAGS,
    REQUIRED_CI_PYTEST_OPTION_PAIRS,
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
QUALITY = ROOT / "docs" / "QUALITY.md"

# `addopts` may only carry the quiet flag. A `-k`/`-m`/`--deselect`/`--ignore`
# there would silently shrink the gate on every run, including CI, with no
# visible diff to the test command anyone reviews. The option list lives in
# `_workflow_invocations` so `addopts` and the CI command share one definition.
APPROVED_ADDOPTS = ("-q",)

# `pyproject.toml` is the one config owner for both gates. The CI invocation
# names it explicitly (`-c pyproject.toml`, `--config pyproject.toml`) and cuts
# conftest discovery at `scripts/tests`, so a shadow file added later is inert.
# These are independent pins, not read back from the file they guard.
APPROVED_RUFF_SELECT = ("E", "F", "W", "I", "UP", "B", "SIM", "C4", "PIE", "RUF")
APPROVED_RUFF_IGNORE = ("E501", "RUF001", "RUF002", "RUF003")
_PYTEST_SHADOW_NAMES = frozenset(
    {"pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}
)
_RUFF_SHADOW_NAMES = frozenset({"ruff.toml", ".ruff.toml"})
_CONFIG_SCAN_SKIP = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "data",
        "node_modules",
        "venv",
    }
)

# Wall-clock inequalities are only legitimate when the time bound *is* the
# behaviour (a deadline, cancellation, or bounded wait). A throughput ceiling
# asserts the machine is fast, which is not a contract and false-fails under
# load. Each entry names the suite and test and why its bound is behavioural;
# a new timing assertion must be added here deliberately.
DEADLINE_ALLOWLIST: dict[str, str] = {
    "test_audit_process.py::test_cancelled_audit_reaps_child_process":
        "cancellation must reap the child promptly, not wait out its lifetime",
    "test_audit_process.py::test_audit_timeout_reaps_quickly_without_false_warning":
        "the subprocess deadline is the behaviour under test",
    "test_audit_process.py::test_reap_observes_returncode_not_a_stuck_wait":
        "the reaper must observe exit instead of blocking on the child",
    "test_audit_process.py::test_reap_deadline_warns_once_and_leaves_no_task":
        "the reap deadline floor and ceiling are the behaviour under test",
    "test_ws_close_drain.py::test_live_client_close_releases_the_slot_immediately":
        "the bounded wait only guards against a deadlock; the contract is the immediate release",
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
    "test_deploy_update.py::test_build_mode_bounds_the_config_preflight_and_refuses":
        "the updater must return within the configured config-preflight deadline",
    "test_deploy_update.py::test_config_preflight_hard_kills_a_checker_that_ignores_term":
        "the hard kill after the config-preflight deadline is the behaviour",
    "test_http_contract.py::test_rejected_body_drain_survives_every_failure_mode":
        "the bounded drain deadline is the refusal behaviour under test",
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
    "test_routes_cache_publication.py::test_concurrent_invalidations_stay_visible":
        "the bounded request loop is the contention harness; the deadline stops a hung loop",
    "test_routes_compression.py::test_concurrent_invalidations_are_never_overwritten_by_a_publish":
        "the bounded publish loop is the contention harness; the deadline stops a hung loop",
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

# Bounded waits that synchronize a test (a worker event, a subprocess exit, or
# a polling deadline). The timeout only prevents a hung suite; the duration is
# not the asserted property. Each test is still named so a new one is
# reviewed, and test_write_batcher.py is deliberately absent: its flush gate is
# ordered by an event, never by a deadline. Entries are per test, so a new wait
# inside an already-listed test is not separately reviewed.
_SYNC_WAIT_REASON = (
    "bounded synchronization wait: the timeout only prevents a hung suite and "
    "the duration is not the asserted property"
)
_SYNC_WAIT_TESTS: dict[str, set[str]] = {
    "test_audit_process.py": {
        "_assert_pid_gone",
        "_wait_pid_file",
    },
    "test_chart_pipeline.py": {
        "test_memo_store_cannot_absorb_a_concurrent_version_bump",
    },
    "test_chart_read_plan.py": {
        "test_a_card_old_since_is_admitted_like_a_modal",
        "test_four_concurrent_card_old_since_reads_do_not_oversubscribe",
        "test_ram_covered_charts_bypass_the_wide_slot",
    },
    "test_cold_read_snapshot.py": {
        "test_a_fold_committing_mid_read_cannot_shorten_the_page",
    },
    "test_config_reload_safety.py": {
        "test_a_purge_and_refill_under_contention_finish_and_keep_a_newer_write",
    },
    "test_db_durability_round9.py": {
        "test_partial_checkpoint_never_discards_committed_frames",
    },
    "test_db_integrity.py": {
        "test_archive_reservation_blocks_dispatch_until_the_prune_finishes",
        "test_cancelled_archive_drains_the_worker_and_publishes_before_raising",
        "test_cancelled_archive_that_cannot_persist_keeps_the_raced_record",
        "test_close_refuses_reentrancy_and_bounds_a_wedged_writer",
        "test_close_waits_for_inflight_write",
        "test_running_test_defers_the_archive_and_survives_the_barrier",
    },
    "test_db_wal_replacement.py": {
        "test_a_checkout_cannot_slip_past_a_concurrent_drain",
        "test_a_late_return_cannot_pool_a_replaced_generation",
    },
    "test_deploy_update.py": {
        "_wait_for_file",
        "test_lock_refuses_a_symlink_then_serializes_two_ticks",
    },
    "test_http_contract.py": {
        "test_config_cache_publishes_one_body_etag_pair",
        "test_config_invalidation_shares_the_publication_lock",
        "test_te_cl_pair_is_rejected_on_the_wire_under_h11",
    },
    "test_notification_dispatch.py": {
        "test_concurrency_rebuild_does_not_cancel_a_live_fanout",
        "test_dispatch_pool_rebuild_runs_queued_notifications",
    },
    "test_notification_history_thread.py": {
        "test_history_entry_has_display_type_before_it_is_visible",
        "test_notification_ids_are_unique_across_threads",
        "test_payload_snapshot_survives_concurrent_append_and_cap_pop",
    },
    "test_rate_limits.py": {
        "test_bucket_bound_eviction_scan_is_serialized",
        "test_bucket_wide_update_is_atomic",
        "test_push_dispatch_does_not_occupy_the_default_executor",
        "test_racing_caller_cannot_reset_an_exhausted_window",
    },
    "test_round10_durability.py": {
        "test_f5_retention_sync_must_not_clear_a_newer_first_ts",
    },
    "test_round11_durability.py": {
        "test_a1_archive_during_the_retention_window_clears_the_slot",
        "test_p23_generation_change_drops_instead_of_re_deferring",
        "test_p23_reload_unarchive_cannot_lose_to_an_in_flight_retry",
        "test_p34_a_completion_after_the_snapshot_survives",
    },
    "test_round11_write_executor.py": {
        "test_cancelled_caller_drains_the_write_to_commit",
        "test_write_is_not_queued_behind_the_default_executor",
    },
    "test_round26_cold_io.py": {
        "test_a_fold_that_keeps_the_cap_skips_the_guard_with_one_warning",
        "test_a_parked_group_holds_the_cap_lock_before_the_writer_lock",
        "test_cancelling_the_cap_wait_never_leaks_the_barrier",
        "test_the_due_group_scan_runs_outside_the_writer_lock",
        "test_the_fold_scan_leaves_the_write_executor_free",
        "test_the_watcher_cap_read_waits_for_an_in_flight_fold",
    },
    "test_round26_window_admission.py": {
        "test_second_wide_read_answers_the_shared_503_then_capacity_returns",
        "test_admission_follows_the_read_shape_not_the_request_label",
        "test_cancelled_waiter_and_cancelled_holder_never_leak_a_permit",
    },
    "test_round27_durability.py": {
        "test_a_parked_worker_cannot_commit_into_the_next_generation",
        "test_a_real_audit_insert_parked_before_its_lock_is_refused",
        "test_the_reconcile_read_window_cannot_write_into_the_next_generation",
    },
    "test_round29_durability.py": {
        "test_a_flush_trim_does_not_count_a_staged_failed_write",
    },
    "test_round29_projection.py": {
        "test_fold_policy_is_sampled_under_the_writer_lock",
    },
    "test_round33_s1_prevention.py": {
        "test_a_chart_waits_for_a_straddler_rewrite",
    },
    "test_round33_s3_prevention.py": {
        "_wait_live",
        "test_runner_fails_loudly_on_invalid_transport_env",
    },
    "test_round33_s6_prevention.py": {
        "_wait",
    },
    "test_round34_s1_prevention.py": {
        # The exact repair is held open while a result write races it; the
        # timeout only keeps a broken gate from hanging the suite.
        "test_a_repair_keeps_the_status_and_uptime_of_a_newer_write",
    },
    "test_round35_s1_prevention.py": {
        # The repair thread is held open while a failed write rolls back; the
        # timeout only keeps a broken gate from hanging the suite.
        "test_a_failed_write_on_the_small_fixture_never_keeps_a_phantom",
    },
    "test_round35_s2_prevention.py": {
        # The repair, write, cold-purge, and sync gates are held open so the
        # purge lands in the exact window (including a purge that commits
        # before a late adoption, one whose sync gap holds a first write, and
        # state-less/durable adoptions installed while the purge transaction
        # is open); the timeout only keeps a broken gate from hanging the
        # suite.
        "test_a_purge_during_a_pending_repair_reconciles_the_start",
        "test_a_purge_while_a_write_is_in_flight_keeps_the_settle_exact",
        "test_a_first_write_that_commits_during_the_sync_keeps_the_start",
        "test_an_adoption_after_the_purge_commit_stays_post_purge",
        "test_a_late_adoption_with_a_first_write_in_the_sync_gap_is_repaired",
        "test_an_adoption_inside_the_open_purge_transaction_is_reconciled",
        "test_a_durable_hot_add_inside_the_open_purge_transaction_is_reconciled",
    },
    "test_routes_cache_publication.py": {
        "test_a_build_from_the_invalidation_sentinel_is_revalidated",
        "test_a_superseded_config_build_cannot_replace_a_newer_publication",
        "test_an_invalidation_during_a_config_build_is_not_swallowed",
    },
    "test_routes_compression.py": {
        "test_all_response_caches_invalidate_under_the_state_lock",
        "test_invalidation_cannot_land_between_the_version_read_and_the_dirty_store",
    },
    "test_write_batcher.py": {
        # The two S8-1 gates are absent on purpose: they must stay event-ordered.
        "test_overlapping_flushes_cannot_commit_out_of_order",
    },
    "test_deploy_snapshot_identity.py": {
        "_wait_for_file",
    },
    "test_ws_broadcast_bounds.py": {
        "_settle",
        "test_uvicorn_denies_over_cap_refusals_before_accept",
    },
}
SYNC_WAIT_ALLOWLIST: dict[str, str] = {
    f"{module}::{test}": _SYNC_WAIT_REASON
    for module, tests in _SYNC_WAIT_TESTS.items()
    for test in tests
}

# A time value is a duration when it comes from a monotonic clock or is a
# difference of two time values. An absolute ``time.time()`` epoch is a
# timestamp, not a duration, so the scanner does not flag it.
_CLOCK_CALLS = frozenset({
    "time.monotonic", "time.monotonic_ns",
    "time.perf_counter", "time.perf_counter_ns",
    "time.process_time", "time.process_time_ns",
    "time.thread_time", "time.thread_time_ns",
    "loop.time",
})
_EPOCH_CALLS = frozenset({"time.time", "time.time_ns"})
# Names that conventionally denote a duration are also treated as durations.
# This is a deliberate conservative fallback for a duration returned by a helper
# the scanner cannot follow across functions (e.g.
# ``elapsed = asyncio.run(scenario())``). It can flag a non-time value named
# ``duration``; such an assertion must be renamed or explicitly allowlisted.
_DURATION_NAME = re.compile(
    r"^(?:elapsed\w*|duration\w*|took|latency\w*|waited|per_write\w*)$"
)
_ORDERING_OPS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)


def _dotted(node: ast.AST) -> str:
    """Dotted source name for a Name/Attribute chain (``time.monotonic``)."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _time_kind(node: ast.AST, tainted: dict[str, str]) -> str | None:
    """``clock`` for a duration, ``epoch`` for an absolute time, else ``None``.

    A subtraction is a duration when either side is a monotonic clock or both
    sides are time values (``epoch - epoch``); an epoch minus an offset stays
    an absolute time. A duration-looking attribute or mapping key follows the
    documented name fallback.
    """
    if isinstance(node, ast.Call):
        name = _dotted(node.func)
        if name in _CLOCK_CALLS:
            return "clock"
        if name in _EPOCH_CALLS:
            return "epoch"
        if name == "abs" and node.args:
            return _time_kind(node.args[0], tainted)
        if any(_time_kind(arg, tainted) == "clock" for arg in node.args):
            return "clock"
        return None
    if isinstance(node, ast.Name):
        return tainted.get(node.id) or (
            "clock" if _DURATION_NAME.match(node.id) else None
        )
    if isinstance(node, ast.Attribute):
        if _DURATION_NAME.match(node.attr):
            return "clock"
        return _time_kind(node.value, tainted)
    if isinstance(node, ast.Subscript):
        key = node.slice
        if (isinstance(key, ast.Constant) and isinstance(key.value, str)
                and _DURATION_NAME.match(key.value)):
            return "clock"
        return _time_kind(node.value, tainted)
    if isinstance(node, ast.BinOp):
        left = _time_kind(node.left, tainted)
        right = _time_kind(node.right, tainted)
        if isinstance(node.op, ast.Sub):
            if left == "clock" or right == "clock":
                return "clock"
            if left == "epoch" and right == "epoch":
                return "clock"
            # Epoch arithmetic stays an absolute time: ``time.time() - 3600``
            # is a cutoff, not a duration. A difference of two known time
            # values (above) is the duration form.
            return None
        if "clock" in (left, right):
            return "clock"
        return None
    if isinstance(node, ast.UnaryOp):
        return _time_kind(node.operand, tainted)
    return None


def _assigned_names(target: ast.AST) -> list[str]:
    names: list[str] = []

    def walk(node: ast.AST) -> None:
        if isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for element in node.elts:
                walk(element)

    walk(target)
    return names


def _timing_assertions(path: Path) -> list[tuple[str, int, str, str]]:
    """(test id, line, expression, kind) for wall-clock assertions in a module.

    ``kind`` is ``deadline`` for a duration bound and ``wait`` for a blocking
    timed wait or a bounded polling loop. Duration taint is propagated through
    local assignments, so ``t1 - t0 < 0.5`` and ``elapsed < BUDGET`` are caught
    as well as a literal compared directly against a clock call. Absolute
    ``time.time()`` comparisons are epochs and are not flagged; an epoch
    difference is a duration. Timed waits are scanned inside test functions,
    including their nested helpers. Non-goals: ``for``-loop sleeps without a
    clock comparison, bare ``time.sleep(n)``, and ``asyncio.wait_for(...)`` are
    not scanned.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[tuple[str, int, str, str]] = []
    scopes: list[dict[str, str]] = [{}]
    stacks: list[tuple[str, ...]] = [()]

    class Visitor(ast.NodeVisitor):
        def _owner(self) -> str:
            return f"{path.name}::" + (
                ".".join(stacks[-1]) if stacks[-1] else "<module>"
            )

        def _test_owner(self) -> str | None:
            name = next(
                (name for name in stacks[-1] if name.startswith("test_")), None
            )
            return f"{path.name}::{name}" if name is not None else None

        def visit_FunctionDef(self, node):
            scopes.append(dict(scopes[-1]))
            stacks.append(stacks[-1] + (node.name,))
            self.generic_visit(node)
            stacks.pop()
            scopes.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def _assign(self, target: ast.AST, value: ast.AST) -> None:
            kind = _time_kind(value, scopes[-1])
            if kind is not None:
                for name in _assigned_names(target):
                    scopes[-1][name] = kind

        def visit_Assign(self, node):
            self.generic_visit(node)
            for target in node.targets:
                self._assign(target, node.value)

        def visit_AnnAssign(self, node):
            if node.value is not None:
                self.visit(node.value)
                self._assign(node.target, node.value)

        def visit_AugAssign(self, node):
            self.visit(node.value)
            if (_time_kind(node.target, scopes[-1])
                    or _time_kind(node.value, scopes[-1])):
                self._assign(node.target, node.value)

        def visit_Assert(self, node):
            for compare in ast.walk(node.test):
                if not isinstance(compare, ast.Compare):
                    continue
                if not any(isinstance(op, _ORDERING_OPS) for op in compare.ops):
                    continue
                operands = [compare.left, *compare.comparators]
                if any(_time_kind(operand, scopes[-1]) == "clock"
                       for operand in operands):
                    hits.append((
                        self._test_owner() or self._owner(),
                        node.lineno,
                        ast.unparse(node.test),
                        "deadline",
                    ))
                    break
            self.generic_visit(node)

        def visit_Call(self, node):
            owner = self._test_owner()
            if (owner is not None and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "wait"
                    and (node.args or node.keywords)):
                hits.append((owner, node.lineno, ast.unparse(node), "wait"))
            self.generic_visit(node)

        def visit_While(self, node):
            bounded = any(
                isinstance(compare, ast.Compare)
                and any(isinstance(op, _ORDERING_OPS) for op in compare.ops)
                and any(_time_kind(operand, scopes[-1]) == "clock"
                        for operand in [compare.left, *compare.comparators])
                for compare in ast.walk(node.test)
            )
            sleeps = any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "sleep"
                for call in ast.walk(node)
            )
            if bounded and sleeps:
                hits.append((
                    self._test_owner() or self._owner(),
                    node.lineno,
                    ast.unparse(node.test),
                    "wait",
                ))
            self.generic_visit(node)

    Visitor().visit(tree)
    seen: set[tuple[str, int, str, str]] = set()
    unique: list[tuple[str, int, str, str]] = []
    for hit in hits:
        if hit in seen:
            continue
        seen.add(hit)
        unique.append(hit)
    return unique


def _unlisted_timing_assertions(paths: list[Path]) -> list[str]:
    offenders = []
    for path in paths:
        for test_id, lineno, expression, kind in _timing_assertions(path):
            allowed = (
                DEADLINE_ALLOWLIST if kind == "deadline" else SYNC_WAIT_ALLOWLIST
            )
            if test_id not in allowed:
                offenders.append(f"{test_id}:{lineno}: {expression}")
    return offenders


# A test name shared by two modules is almost always a copy: pytest collects
# both, so one copy can keep passing with the old contract while the other is
# fixed. Each entry names the exact pair of modules that legitimately share the
# name; a third copy fails. The two pairs are deliberate, separately-scoped
# contracts.
DUPLICATE_TEST_NAME_ALLOWLIST: dict[str, tuple[tuple[str, str], str]] = {
    "test_reset_epoch_flow_style_is_rewritten_in_place": (
        ("test_config_reload_safety.py", "test_docs_config_contract.py"),
        "runtime reload versus the documented rewrite",
    ),
    "test_yml_compose_suffix_is_collected_and_rejected": (
        ("test_docs_contract.py", "test_release_tooling.py"),
        "documented rule versus the release collector",
    ),
}


def _test_name_modules(paths: list[Path]) -> dict[str, list[str]]:
    """Every collected ``test_*`` name mapped to its modules.

    Covers module-level functions and ``Test*`` class methods; pytest does not
    collect arbitrary helper classes or nested functions, so they are ignored.
    """
    names: dict[str, list[str]] = {}

    def collect(body) -> None:
        for node in body:
            if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name.startswith("test_")):
                names.setdefault(node.name, []).append(path.name)
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                collect(node.body)

    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        collect(tree.body)
    return names


def _duplicate_test_names(paths: list[Path]) -> dict[str, list[str]]:
    """Names defined more than once outside an exactly documented allowed pair."""
    duplicates = {}
    for name, modules in _test_name_modules(paths).items():
        unique = tuple(sorted(set(modules)))
        if len(unique) < 2:
            continue
        allowed = DUPLICATE_TEST_NAME_ALLOWLIST.get(name)
        if allowed is None or unique != allowed[0]:
            duplicates[name] = list(unique)
    return duplicates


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
    """The target, flags, and config owner are independent pinned owners."""
    assert REQUIRED_CI_PYTEST_CONFIG == "pyproject.toml"
    assert REQUIRED_CI_PYTEST_CONF_CUT == "scripts/tests"
    assert REQUIRED_CI_PYTEST_OPTION_PAIRS == (
        ("-c", "pyproject.toml"),
        ("--confcutdir", "scripts/tests"),
    )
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


def test_the_ci_suite_command_names_the_one_config_owner():
    """Both shadow channels are closed at the invocation, not by file presence.

    `-c pyproject.toml` makes the reviewed file authoritative even if a
    `pytest.ini`/`.pytest.ini`/`pytest.toml` appears, and `--confcutdir
    scripts/tests` keeps an ancestor or root `conftest.py` from loading while
    the suite's own `conftest.py` still does.
    """
    document = yaml.safe_load(CI.read_text(encoding="utf-8"))
    assert required_ci_step_errors(document) == []
    step = required_ci_step(document, REQUIRED_CI_PYTEST_COMMAND)
    assert step is not None, "the required CI suite step is missing"
    command = normalized_step_run(step)
    for option, value in REQUIRED_CI_PYTEST_OPTION_PAIRS:
        assert f"{option} {value}" in command, command
    assert narrowing_options(command) == [], command
    assert pytest_invocation_errors(command) == [], command


DOCS_SUBSET_MARKER = "The documentation-specific subset is useful while editing docs:"


def _documented_docs_subset_command() -> str:
    """The bash block under the one docs-subset marker in `docs/QUALITY.md`."""
    text = QUALITY.read_text(encoding="utf-8")
    assert text.count(DOCS_SUBSET_MARKER) == 1, (
        f"docs/QUALITY.md must carry {DOCS_SUBSET_MARKER!r} exactly once")
    block = re.search(r"```bash\n(.*?)```", text.split(DOCS_SUBSET_MARKER, 1)[1],
                      re.DOTALL)
    assert block is not None, (
        "docs/QUALITY.md lost the bash block for the documentation-specific subset")
    return block.group(1)


def test_the_documented_docs_subset_names_the_one_config_owner():
    """The docs-only subset must use the same reviewed config and cutoff as CI.

    A contributor following the subset in a checkout with a stray `pytest.ini`
    or root `conftest.py` would otherwise run a different fixture/collection
    surface. The pair is read from its shared owner, not restated here, and the
    test is scoped to the documented docs block so one-off examples stay free.
    """
    command = _documented_docs_subset_command()
    for option, value in REQUIRED_CI_PYTEST_OPTION_PAIRS:
        assert f"{option} {value}" in command, (
            f"the documented docs subset lost `{option} {value}`, so a shadow "
            f"config can reshape it: {command}")


def _shadow_config_paths(names: frozenset[str]) -> list[Path]:
    """Every file with one of ``names`` anywhere in the working tree.

    A tracked-file query is not enough: the attack is an untracked file added
    just before the gate runs, so the scan is over the filesystem.
    """
    found: list[Path] = []
    for directory, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(
            name for name in dirnames if name not in _CONFIG_SCAN_SKIP
        )
        found.extend(
            Path(directory) / name for name in sorted(filenames) if name in names
        )
    return found


def _nested_tool_config_owners() -> list[str]:
    """Nested `pyproject.toml` files that configure pytest or ruff.

    A nested `pyproject.toml` is a legitimate package marker, but a
    `[tool.pytest]`/`[tool.pytest.ini_options]` or `[tool.ruff]` section in one
    is a second config owner. Both gates name the root file explicitly, so this
    is a tree-hygiene check rather than the protection itself.
    """
    offenders: list[str] = []
    for path in _shadow_config_paths(frozenset({"pyproject.toml"})):
        if path == PYPROJECT:
            continue
        tool = tomllib.loads(path.read_text(encoding="utf-8")).get("tool", {})
        if not isinstance(tool, dict) or "pytest" in tool or "ruff" in tool:
            offenders.append(path.relative_to(ROOT).as_posix())
    return offenders


def _legacy_pytest_sections() -> list[str]:
    """`[pytest]`/`[tool:pytest]` sections in the files pytest still reads."""
    offenders: list[str] = []
    for name in ("tox.ini", "setup.cfg"):
        path = ROOT / name
        if not path.is_file():
            continue
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(path, encoding="utf-8")
        offenders.extend(
            f"{name}: [{section}]"
            for section in ("pytest", "tool:pytest")
            if parser.has_section(section)
        )
    return offenders


def test_pytest_has_exactly_one_config_owner(pytestconfig):
    """The effective ini and the tree both name only `pyproject.toml`."""
    assert pytestconfig.inipath is not None
    assert Path(pytestconfig.inipath).resolve() == PYPROJECT.resolve(), (
        f"pytest is configured by {pytestconfig.inipath}, not {PYPROJECT}")
    assert (TESTS_DIR / "conftest.py").is_file()
    assert _shadow_config_paths(_PYTEST_SHADOW_NAMES) == [], (
        "a competing pytest config file exists; delete it and keep "
        "pyproject.toml as the only owner")
    assert _nested_tool_config_owners() == [], (
        "a nested pyproject.toml also configures pytest/ruff")
    assert not (ROOT / "conftest.py").exists(), (
        "a repository-root conftest.py can reshape collection; the CI gate "
        "cuts it off, but the tree must keep scripts/tests/conftest.py as the "
        "only conftest")
    assert not (ROOT / "scripts" / "conftest.py").exists(), (
        "a scripts/conftest.py is above the approved conftest cutoff")
    assert _legacy_pytest_sections() == [], (
        "tox.ini/setup.cfg must not carry a pytest section")


def _ruff_effective_settings(cwd: Path) -> tuple[Path, set[str]]:
    """The settings path and enabled rule codes `ruff --show-settings` reports."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--config",
            "pyproject.toml",
            "--show-settings",
            "scripts/tests/test_pytest_config.py",
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    match = re.search(
        r'^Settings path: "(?P<path>[^"]+)"$', result.stdout, re.MULTILINE
    )
    assert match, result.stdout[:2000]
    blocks = result.stdout.split("linter.rules.enabled = [", 1)
    assert len(blocks) == 2, result.stdout[:2000]
    enabled = set(re.findall(r"\(([A-Z]+[0-9]+)\)", blocks[1].split("\n]", 1)[0]))
    return Path(match.group("path")).resolve(), enabled


def test_ruff_has_exactly_one_config_owner():
    """The approved families survive edits and `ignore = ["ALL"]` is refused."""
    settings = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    lint = settings["tool"]["ruff"]["lint"]
    assert tuple(lint["select"]) == APPROVED_RUFF_SELECT, (
        "the approved ruff rule families changed; removing one weakens the gate")
    assert tuple(lint["ignore"]) == APPROVED_RUFF_IGNORE, (
        "the approved ruff ignore list changed")
    assert "ALL" not in lint["ignore"], (
        'ignore = ["ALL"] disables every rule while the command still looks green')
    assert _shadow_config_paths(_RUFF_SHADOW_NAMES) == [], (
        "a ruff.toml/.ruff.toml competes with pyproject.toml; even though CI "
        "passes --config, the tree must have one owner")
    settings_path, enabled = _ruff_effective_settings(ROOT)
    assert settings_path == PYPROJECT.resolve(), (
        f"ruff resolves settings from {settings_path}, not {PYPROJECT}")
    assert "B006" in enabled, (
        "the effective settings no longer enable B006; a shadow config or an "
        "ignore change has dropped the approved family")


# --- the real gate on a scratch copy ---------------------------------------
#
# The file-presence checks above cannot defend themselves: a root conftest can
# deselect them, and a pytest.ini can do the same. These tests run the exact
# pinned commands in a scratch project (the real pyproject.toml copied in) and
# prove each shadow is inert only because the invocation names the owner. Each
# control run removes that one flag and shows the shadow *would* have worked,
# so a broken fixture cannot make the protection test vacuously green.

_GATE_TEST_SOURCE = (
    "def test_one():\n"
    "    assert True\n"
    "\n"
    "def test_two():\n"
    "    assert True\n"
    "\n"
    "def test_package_conftest_loads(package_conftest):\n"
    "    assert package_conftest is True\n"
)
_GATE_CONFTEST_SOURCE = (
    "import pytest\n"
    "\n"
    "\n"
    "@pytest.fixture\n"
    "def package_conftest():\n"
    "    return True\n"
)
_SHADOW_PYTEST_CONFIG = {
    "pytest.ini": "[pytest]\naddopts = -k test_one\n",
    ".pytest.ini": "[pytest]\naddopts = -k test_one\n",
    "pytest.toml": '[pytest]\naddopts = ["-k", "test_one"]\n',
    ".pytest.toml": '[pytest]\naddopts = ["-k", "test_one"]\n',
}
_SHADOW_RUFF_CONFIG = {
    "ruff.toml": (
        "line-length = 120\n"
        "[lint]\n"
        'select = ["E", "F", "W", "I", "UP", "SIM", "C4", "PIE", "RUF"]\n'
        'ignore = ["E501", "RUF001", "RUF002", "RUF003"]\n'
    ),
    ".ruff.toml": 'line-length = 120\n[lint]\nignore = ["ALL"]\n',
    "backend/ruff.toml": 'line-length = 120\n[lint]\nignore = ["ALL"]\n',
}


def _gate_scratch(tmp_path: Path) -> Path:
    """A scratch copy of the real config owner plus three synthetic tests."""
    project = tmp_path / "gate"
    tests = project / "scripts" / "tests"
    tests.mkdir(parents=True)
    (project / "backend").mkdir()
    (project / "pyproject.toml").write_text(
        PYPROJECT.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tests / "conftest.py").write_text(_GATE_CONFTEST_SOURCE, encoding="utf-8")
    (tests / "test_gate.py").write_text(_GATE_TEST_SOURCE, encoding="utf-8")
    return project


def _run_pinned(project: Path, command: str) -> subprocess.CompletedProcess:
    """Run a pinned command verbatim (interpreter swapped for this one)."""
    tokens = shlex.split(command)
    assert tokens[0] == "python", tokens
    env = {key: value for key, value in os.environ.items()
           if key != "PYTEST_ADDOPTS"}
    return subprocess.run(
        [sys.executable, *tokens[1:]],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )


def _passed(result: subprocess.CompletedProcess) -> int:
    match = re.search(r"(\d+) passed", result.stdout + result.stderr)
    assert match, result.stdout + result.stderr
    return int(match.group(1))


def test_the_pristine_gate_scratch_runs_every_test(tmp_path):
    project = _gate_scratch(tmp_path)
    result = _run_pinned(project, REQUIRED_CI_PYTEST_COMMAND)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _passed(result) == 3, result.stdout + result.stderr


@pytest.mark.parametrize("name", sorted(_SHADOW_PYTEST_CONFIG))
def test_a_shadow_pytest_config_cannot_deselect_the_gate(tmp_path, name):
    project = _gate_scratch(tmp_path)
    (project / name).write_text(_SHADOW_PYTEST_CONFIG[name], encoding="utf-8")
    unguarded = REQUIRED_CI_PYTEST_COMMAND.replace(" -c pyproject.toml", "")
    control = _run_pinned(project, unguarded)
    assert control.returncode == 0, control.stdout + control.stderr
    assert _passed(control) == 1, (
        f"the {name} fixture did not deselect on the unguarded command:\n"
        + control.stdout + control.stderr)
    result = _run_pinned(project, REQUIRED_CI_PYTEST_COMMAND)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _passed(result) == 3, (
        f"{name} still shrank the explicitly configured gate:\n"
        + result.stdout + result.stderr)


def test_a_root_conftest_cannot_drop_tests_from_the_gate(tmp_path):
    project = _gate_scratch(tmp_path)
    (project / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n    del items[1:]\n",
        encoding="utf-8",
    )
    control = _run_pinned(
        project, "python -m pytest -c pyproject.toml scripts/tests/ -v"
    )
    assert control.returncode == 0, control.stdout + control.stderr
    assert _passed(control) == 1, (
        "the root conftest fixture did not drop tests on the unguarded "
        "command:\n" + control.stdout + control.stderr)
    result = _run_pinned(project, REQUIRED_CI_PYTEST_COMMAND)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _passed(result) == 3, (
        "a root conftest.py still loaded inside the gate:\n"
        + result.stdout + result.stderr)


@pytest.mark.parametrize("name", sorted(_SHADOW_RUFF_CONFIG))
def test_a_shadow_ruff_config_cannot_drop_b006(tmp_path, name):
    project = _gate_scratch(tmp_path)
    probe = project / "backend" / "probe_mutable_default.py"
    probe.write_text("def f(x=[]):\n    return x\n", encoding="utf-8")
    shadow = project / name
    shadow.parent.mkdir(parents=True, exist_ok=True)
    shadow.write_text(_SHADOW_RUFF_CONFIG[name], encoding="utf-8")
    unguarded = REQUIRED_CI_COMMANDS[0].replace(" --config pyproject.toml", "")
    control = _run_pinned(project, unguarded)
    assert control.returncode == 0, (
        f"the {name} fixture did not hide B006 on the unguarded command:\n"
        + control.stdout + control.stderr)
    assert "B006" not in control.stdout
    result = _run_pinned(project, REQUIRED_CI_COMMANDS[0])
    assert result.returncode == 1, result.stdout + result.stderr
    assert "B006" in result.stdout, (
        f"{name} still replaced the explicitly configured rule set:\n"
        + result.stdout + result.stderr)


def test_no_wall_clock_throughput_ceiling_is_added_silently():
    """Every timing bound must be an explicit behavioural deadline.

    `assert per_write_ms < 25` and `assert elapsed < 5.0` were throughput
    ceilings: they false-failed under CPU contention without protecting a
    contract. The semantic assertions beside them stay. A new wall-clock
    inequality or blocking timed wait fails here until it is named in the
    matching allowlist with a reason, so a machine-speed assertion or a
    deadlock-prone ordering wait cannot slip into the suite.
    """
    paths = suite_module_paths(TESTS_DIR)
    offenders = _unlisted_timing_assertions(paths)
    assert not offenders, (
        "wall-clock assertion not in DEADLINE_ALLOWLIST/SYNC_WAIT_ALLOWLIST "
        "(add it only if the time bound is the behaviour, with a reason):\n"
        + "\n".join(offenders)
    )

    found: dict[str, set[str]] = {"deadline": set(), "wait": set()}
    for path in paths:
        for test_id, _, _, kind in _timing_assertions(path):
            found[kind].add(test_id)
    stale = sorted(set(DEADLINE_ALLOWLIST) - found["deadline"])
    assert not stale, (
        "DEADLINE_ALLOWLIST names tests with no wall-clock assertion any more; "
        f"remove the stale entries: {stale}"
    )
    stale_waits = sorted(set(SYNC_WAIT_ALLOWLIST) - found["wait"])
    assert not stale_waits, (
        "SYNC_WAIT_ALLOWLIST names tests with no timed wait any more; "
        f"remove the stale entries: {stale_waits}"
    )


def test_the_suite_file_patterns_are_the_pytest_defaults(tmp_path):
    """The one enumerator and pytest itself must collect the same file set."""
    config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    configured = config["tool"]["pytest"]["ini_options"].get(
        "python_files", TEST_FILE_PATTERNS)
    assert tuple(configured) == TEST_FILE_PATTERNS, (
        "pyproject.toml overrides pytest's collected file patterns; update "
        f"_suite_files.TEST_FILE_PATTERNS and every gate together: {configured}")

    project = tmp_path / "patterns"
    project.mkdir()
    for name in ("test_prefix.py", "prefix_test.py"):
        (project / name).write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8")
    env = {key: value for key, value in os.environ.items()
           if key != "PYTEST_ADDOPTS"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q",
         "-p", "no:cacheprovider", "test_prefix.py", "prefix_test.py"],
        cwd=project, capture_output=True, text=True, timeout=60, env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 tests collected" in result.stdout, result.stdout


@pytest.mark.parametrize(
    "relative",
    ("nested/test_clock_probe.py", "nested/clock_probe_test.py"),
    ids=("nested-prefix", "nested-suffix"),
)
def test_the_wall_clock_gate_scans_nested_and_suffix_modules(
        tmp_path, monkeypatch, relative,
):
    """A nested or suffix-named module is collected, so its ceiling must fail."""
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(
        "import time\n"
        "def test_a_nested_throughput_ceiling():\n"
        "    started = time.perf_counter()\n"
        "    time.sleep(0)\n"
        "    assert time.perf_counter() - started < 2.0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "TESTS_DIR", tmp_path)
    with pytest.raises(
        AssertionError,
        match=rf"{re.escape(path.name)}::test_a_nested_throughput_ceiling",
    ):
        test_no_wall_clock_throughput_ceiling_is_added_silently()


def test_the_duplicate_name_gate_scans_nested_and_suffix_modules(
        tmp_path, monkeypatch,
):
    """A suffix copy is collected, so the duplicate-name gate must name it."""
    for relative in ("nested/test_dup_probe.py", "nested/dup_probe_test.py"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "def test_a_nested_duplicate_contract():\n    assert True\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(sys.modules[__name__], "TESTS_DIR", tmp_path)
    with pytest.raises(AssertionError, match=r"dup_probe_test\.py"):
        test_no_duplicate_test_name_across_the_suite()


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
    assert [(test_id, expression, kind) for test_id, _, expression, kind in hits] == [
        ("test_throughput.py::test_fast",
         "time.perf_counter() - started < 2.0", "deadline")
    ]
    assert _unlisted_timing_assertions([module])


def test_scanner_catches_named_bounds_and_local_time_spans(tmp_path):
    """The old scanner required a literal inside the comparison; both escaped."""
    named = tmp_path / "test_named.py"
    named.write_text(
        "import time\n"
        "BUDGET = 2.0\n"
        "def test_fast():\n"
        "    started = time.monotonic()\n"
        "    assert time.monotonic() - started < BUDGET\n",
        encoding="utf-8",
    )
    span = tmp_path / "test_span.py"
    span.write_text(
        "import time\n"
        "def test_fast():\n"
        "    t0 = time.monotonic()\n"
        "    t1 = time.monotonic()\n"
        "    assert t1 - t0 < 0.5\n",
        encoding="utf-8",
    )
    delta = tmp_path / "test_epoch_delta.py"
    delta.write_text(
        "import time\n"
        "STARTED = time.time()\n"
        "def test_delta():\n"
        "    assert time.time() - STARTED < 5\n",
        encoding="utf-8",
    )
    assert [(expression, kind) for _, _, expression, kind
            in _timing_assertions(named)] == [
        ("time.monotonic() - started < BUDGET", "deadline")
    ]
    assert [(expression, kind) for _, _, expression, kind
            in _timing_assertions(span)] == [("t1 - t0 < 0.5", "deadline")]
    assert [(expression, kind) for _, _, expression, kind
            in _timing_assertions(delta)] == [
        ("time.time() - STARTED < 5", "deadline")
    ]
    assert _unlisted_timing_assertions([named, span, delta])


def test_scanner_catches_a_timed_wait_and_a_polling_loop(tmp_path):
    """A blocking wait is an ordering assertion even with no numeric compare."""
    wait = tmp_path / "test_wait.py"
    wait.write_text(
        "import threading\n"
        "def test_gate():\n"
        "    assert threading.Event().wait(15)\n",
        encoding="utf-8",
    )
    poll = tmp_path / "test_poll.py"
    poll.write_text(
        "import time\n"
        "def test_poll():\n"
        "    deadline = time.monotonic() + 1\n"
        "    while time.monotonic() < deadline:\n"
        "        time.sleep(0.01)\n",
        encoding="utf-8",
    )
    assert [(expression, kind) for _, _, expression, kind
            in _timing_assertions(wait)] == [
        ("threading.Event().wait(15)", "wait")
    ]
    assert [(expression, kind) for _, _, expression, kind
            in _timing_assertions(poll)] == [
        ("time.monotonic() < deadline", "wait")
    ]
    assert _unlisted_timing_assertions([wait, poll])


def test_scanner_accepts_a_non_timing_assertion(tmp_path):
    """An absolute epoch is a timestamp, not a duration; it is not flagged.

    The legacy substring rule flagged a direct ``time.time() > <epoch>`` (and
    every epoch-arithmetic comparison); the time-kind rule must allow both the
    assigned and direct forms while still treating an epoch *difference* as a
    duration.
    """
    module = tmp_path / "test_plain.py"
    module.write_text(
        "import time\n"
        "def test_plain():\n"
        "    now = time.time()\n"
        "    assert now > 0\n"
        "    assert time.time() > 1700000000\n"
        "    cutoff = time.time() - 3600\n"
        "    assert now >= cutoff - 1\n",
        encoding="utf-8",
    )
    assert _timing_assertions(module) == []


def test_no_duplicate_test_name_across_the_suite():
    """A copied test keeps passing with the old contract after its twin is fixed.

    The audit lifecycle suite duplicated 14 tests in this way (10 exact, 4
    already drifted), so a duplicate-name gate catches both shapes.
    """
    paths = suite_module_paths(TESTS_DIR)
    duplicates = _duplicate_test_names(paths)
    assert not duplicates, (
        "the same test name is defined in more than one module; keep one "
        f"focused copy or justify it in DUPLICATE_TEST_NAME_ALLOWLIST: {duplicates}"
    )
    shared = {
        name: tuple(sorted(set(modules)))
        for name, modules in _test_name_modules(paths).items()
        if len(set(modules)) > 1
    }
    stale = sorted(
        name
        for name, (modules, _reason) in DUPLICATE_TEST_NAME_ALLOWLIST.items()
        if shared.get(name) != modules
    )
    assert not stale, (
        "DUPLICATE_TEST_NAME_ALLOWLIST no longer names exactly its documented "
        f"pair; remove or correct the stale entries: {stale}"
    )
    assert all(reason.strip() for _modules, reason
               in DUPLICATE_TEST_NAME_ALLOWLIST.values()), (
        "every shared test name needs a reason"
    )


def test_duplicate_test_name_gate_rejects_a_reintroduced_copy(
    tmp_path, monkeypatch,
):
    """The gate must fail a copy, a third copy of an allowed pair, and collect
    ``Test*`` methods while ignoring methods on arbitrary helper classes."""
    copy = tmp_path / "copy"
    copy.mkdir()
    for name in ("test_left.py", "test_right.py"):
        (copy / name).write_text(
            "def test_same_contract():\n    assert True\n", encoding="utf-8")
    assert _duplicate_test_names(sorted(copy.glob("test_*.py"))) == {
        "test_same_contract": ["test_left.py", "test_right.py"]
    }

    monkeypatch.setitem(
        DUPLICATE_TEST_NAME_ALLOWLIST,
        "test_shared_contract",
        (("test_a.py", "test_b.py"), "documented pair"),
    )
    third = tmp_path / "third"
    third.mkdir()
    for name in ("test_a.py", "test_b.py", "test_c.py"):
        (third / name).write_text(
            "def test_shared_contract():\n    assert True\n", encoding="utf-8")
    assert _duplicate_test_names(sorted(third.glob("test_*.py"))) == {
        "test_shared_contract": ["test_a.py", "test_b.py", "test_c.py"]
    }
    (third / "test_c.py").unlink()
    assert _duplicate_test_names(sorted(third.glob("test_*.py"))) == {}

    helper = tmp_path / "helper"
    helper.mkdir()
    (helper / "test_a.py").write_text(
        "class Helper:\n    def test_same_contract(self):\n        assert True\n",
        encoding="utf-8")
    (helper / "test_b.py").write_text(
        "def test_same_contract():\n    assert True\n", encoding="utf-8")
    assert _duplicate_test_names(sorted(helper.glob("test_*.py"))) == {}

    collected = tmp_path / "collected"
    collected.mkdir()
    (collected / "test_a.py").write_text(
        "class TestThing:\n    def test_same_contract(self):\n        assert True\n",
        encoding="utf-8")
    (collected / "test_b.py").write_text(
        "def test_same_contract():\n    assert True\n", encoding="utf-8")
    assert _duplicate_test_names(sorted(collected.glob("test_*.py"))) == {
        "test_same_contract": ["test_a.py", "test_b.py"]
    }
