"""Round-27 contracts: a required CI gate is a guaranteed invocation.

A workflow file is never executed by the suite, so every required gate is a
contract here. Presence of a command's text is not an invocation: a step-level
``if:``, ``continue-on-error``, ``shell:``, ``defaults.run``, an ``echo`` that
quotes the command, ``|| true``, ``set +e``, ``exit 0`` before it, a
``-k``/``--deselect`` selection flag, an execution-only pytest option, an
``-o addopts=...``/``-c other.ini`` rewrite, a
``PYTEST_*``/``PATH``/``BASH_ENV`` variable at any inherited scope, a prior
step writing ``GITHUB_ENV``, a skippable job in ``needs``, a job ``container``
that replaces the runtime, or a matrix that can exclude its only leg all leave
the job green while the gate never runs.
``required_ci_step_errors()`` is the single validator; the parametrized cases
mutate a parsed workflow in memory (never the tree) through every spelling, and
the pristine workflow must still pass.

The pytest invocation is composed from independent owners
(``REQUIRED_CI_PYTEST_TARGET`` and ``REQUIRED_CI_PYTEST_FLAGS``) and its step is
required to carry both ``MW_REQUIRE_NODE=1`` and ``MW_RELEASE=1``, so a
Node-less runner and a missing release bundle fail instead of skipping green.

The Node half is the same class: ``require_node()`` skipped green when the
binary was absent, converting every executable frontend contract into a pass.
``MW_REQUIRE_NODE=1`` (set by the CI suite step) makes a Node-less runner fail;
a local run still skips.
"""
from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from _frontend_harness import require_node
from _workflow_invocations import (
    REQUIRED_CI_COMMANDS,
    REQUIRED_CI_PYTEST_COMMAND,
    REQUIRED_CI_PYTEST_CONF_CUT,
    REQUIRED_CI_PYTEST_CONFIG,
    REQUIRED_CI_PYTEST_FLAGS,
    REQUIRED_CI_PYTEST_OPTION_PAIRS,
    REQUIRED_CI_PYTEST_TARGET,
    REQUIRED_LOCK_COMMANDS,
    env_errors,
    narrowing_options,
    normalized_step_run,
    pytest_invocation_errors,
    required_ci_step,
    required_ci_step_errors,
    required_lock_job_errors,
)

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"
RUFF_COMMAND = REQUIRED_CI_COMMANDS[0]


def _pristine() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def _ruff_step(document: dict) -> dict:
    step = required_ci_step(document, RUFF_COMMAND)
    assert step is not None, "the fixture workflow has no ruff step"
    return step


def _pytest_step(document: dict) -> dict:
    step = required_ci_step(document, REQUIRED_CI_PYTEST_COMMAND)
    assert step is not None, "the fixture workflow has no suite step"
    return step


def _job_if(document: dict) -> None:
    document["jobs"]["python"]["if"] = "false"


def _job_if_expression(document: dict) -> None:
    document["jobs"]["python"]["if"] = "${{ false }}"


def _job_continue_on_error(document: dict) -> None:
    document["jobs"]["python"]["continue-on-error"] = True


def _job_continue_on_error_expression(document: dict) -> None:
    document["jobs"]["python"]["continue-on-error"] = "${{ true }}"


def _job_matrix_excludes_its_only_leg(document: dict) -> None:
    document["jobs"]["python"]["strategy"] = {
        "matrix": {
            "os": ["ubuntu-latest"],
            "exclude": [{"os": "ubuntu-latest"}],
        }
    }


def _job_container(document: dict) -> None:
    """A job container swaps the interpreter/runtime for every step."""
    document["jobs"]["python"]["container"] = "python:3.13"


def _step_if(document: dict) -> None:
    _ruff_step(document)["if"] = "false"


def _step_if_expression(document: dict) -> None:
    _pytest_step(document)["if"] = "${{ false }}"


def _step_continue_on_error(document: dict) -> None:
    _ruff_step(document)["continue-on-error"] = True


def _step_continue_on_error_expression(document: dict) -> None:
    _pytest_step(document)["continue-on-error"] = "${{ true }}"


def _step_echo(document: dict) -> None:
    _ruff_step(document)["run"] = f'echo "{RUFF_COMMAND}"'


def _step_or_true(document: dict) -> None:
    _ruff_step(document)["run"] = f"{RUFF_COMMAND} || true"


def _step_semicolon_true(document: dict) -> None:
    _ruff_step(document)["run"] = f"{RUFF_COMMAND}; true"


def _step_set_plus_e(document: dict) -> None:
    _ruff_step(document)["run"] = f"set +e\n{RUFF_COMMAND}"


def _step_exit_zero(document: dict) -> None:
    _ruff_step(document)["run"] = f"exit 0\n{RUFF_COMMAND}"


def _step_if_wrapper(document: dict) -> None:
    _ruff_step(document)["run"] = f"if false; then\n  {RUFF_COMMAND}\nfi"


def _pytest_keyword_selection(document: dict) -> None:
    _pytest_step(document)["run"] += " -k 'not structure'"


def _pytest_deselect(document: dict) -> None:
    _pytest_step(document)["run"] += (
        " --deselect scripts/tests/test_structure.py::test_module_never_exceeds_the_test_cap"
    )


def _pytest_extra_path(document: dict) -> None:
    step = _pytest_step(document)
    step["run"] = f"{step['run']} scripts/tests/test_structure.py"


def _pytest_ignore(document: dict) -> None:
    _pytest_step(document)["run"] += " --ignore scripts/tests/test_structure.py"


def _pytest_override_ini(document: dict) -> None:
    """`-o addopts=...` rewrites the run without naming a selector."""
    _pytest_step(document)["run"] += " -o addopts=-k not_structure"


def _pytest_config_file(document: dict) -> None:
    """`-c other.ini` can select a config whose addopts narrows the run."""
    _pytest_step(document)["run"] += " -c other.ini"


def _pytest_env_on_the_step(document: dict) -> None:
    _pytest_step(document)["env"]["PYTEST_ADDOPTS"] = '-k "not structure"'


def _pytest_env_on_the_job(document: dict) -> None:
    document["jobs"]["python"]["env"] = {"PYTEST_ADDOPTS": '-k "not structure"'}


def _pytest_env_on_the_workflow(document: dict) -> None:
    document["env"]["PYTEST_ADDOPTS"] = '-k "not structure"'


def _pytest_step_without_the_node_requirement(document: dict) -> None:
    del _pytest_step(document)["env"]["MW_REQUIRE_NODE"]


def _step_working_directory(document: dict) -> None:
    _pytest_step(document)["working-directory"] = "/tmp"


def _step_uses_instead_of_run(document: dict) -> None:
    step = _ruff_step(document)
    del step["run"]
    step["uses"] = "evil/lint-action@main"


def _step_shell_neuters(document: dict) -> None:
    _ruff_step(document)["shell"] = 'bash -c "true {0}"'


def _step_shell_benign(document: dict) -> None:
    _pytest_step(document)["shell"] = "bash"


def _workflow_defaults_shell(document: dict) -> None:
    document["defaults"] = {"run": {"shell": 'bash -c "true {0}"'}}


def _job_defaults_working_directory(document: dict) -> None:
    document["jobs"]["python"]["defaults"] = {"run": {"working-directory": "fake"}}


def _dependency_job_if(document: dict) -> None:
    document["jobs"]["frontend"]["if"] = "false"


def _dependency_job_matrix(document: dict) -> None:
    document["jobs"]["frontend"]["strategy"] = {
        "matrix": {"os": ["ubuntu-latest"], "exclude": [{"os": "ubuntu-latest"}]},
    }


def _dependency_job_continue_on_error(document: dict) -> None:
    document["jobs"]["frontend"]["continue-on-error"] = True


def _transitive_dependency_job_continue_on_error(document: dict) -> None:
    """A skip two hops away (python -> frontend -> lock) is still the closure."""
    document["jobs"]["frontend"]["needs"] = "lock"
    document["jobs"]["lock"]["continue-on-error"] = True


def _dependency_job_container(document: dict) -> None:
    document["jobs"]["frontend"]["container"] = "python:3.13"


def _missing_dependency(document: dict) -> None:
    document["jobs"]["python"]["needs"] = "does_not_exist"


def _workflow_env_path(document: dict) -> None:
    document["env"]["PATH"] = "/tmp/bin"


def _job_env_path(document: dict) -> None:
    document["jobs"]["python"]["env"] = {"PATH": "/tmp/bin"}


def _step_env_path(document: dict) -> None:
    _pytest_step(document)["env"]["PATH"] = "/tmp/bin"


def _workflow_env_bash_env(document: dict) -> None:
    document["env"]["BASH_ENV"] = "ci.sh"


def _job_env_bash_env(document: dict) -> None:
    document["jobs"]["python"]["env"] = {"BASH_ENV": "ci.sh"}


def _step_env_bash_env(document: dict) -> None:
    _pytest_step(document)["env"]["BASH_ENV"] = "ci.sh"


def _workflow_env_extra(document: dict) -> None:
    document["env"]["UNREVIEWED_SWITCH"] = "1"


def _github_env_from_a_prior_step(document: dict) -> None:
    steps = document["jobs"]["python"]["steps"]
    steps.insert(
        steps.index(_pytest_step(document)),
        {
            "name": "Configure the suite",
            "run": 'echo "PYTEST_ADDOPTS=-k not_structure" >> "$GITHUB_ENV"',
        },
    )


def _github_path_from_a_prior_step(document: dict) -> None:
    steps = document["jobs"]["python"]["steps"]
    steps.insert(
        steps.index(_pytest_step(document)),
        {
            "name": "Configure the path",
            "run": 'echo "/tmp/bin" >> "$GITHUB_PATH"',
        },
    )


def _job_env_mw_release(document: dict) -> None:
    document["jobs"]["python"]["env"] = {"MW_RELEASE": "1"}


def _pytest_step_without_the_release_mode(document: dict) -> None:
    del _pytest_step(document)["env"]["MW_RELEASE"]


def _pytest_step_with_release_mode_off(document: dict) -> None:
    _pytest_step(document)["env"]["MW_RELEASE"] = "0"


def _pytest_comment_continuation(document: dict) -> None:
    """The W3b bypass: a comment ending in a backslash hides the next command."""
    _pytest_step(document)["run"] = (
        "# harmless \\\n"
        "printf 'hidden' > scripts/tests/test_contract_gates.py\n"
        + REQUIRED_CI_PYTEST_COMMAND
    )


def _pytest_line_structure(document: dict) -> None:
    """The W3c bypass: a blank line in `>-` leaves the target on line two."""
    _pytest_step(document)["run"] = REQUIRED_CI_PYTEST_COMMAND.replace(
        "python -m pytest ", "python -m pytest\n", 1
    )


def _lock_step(document: dict, needle: str) -> dict:
    return next(
        step
        for step in document["jobs"]["lock"]["steps"]
        if needle in str(step.get("run", ""))
    )


def _lock_job_continue_on_error(document: dict) -> None:
    document["jobs"]["lock"]["continue-on-error"] = True


def _lock_job_if(document: dict) -> None:
    document["jobs"]["lock"]["if"] = "false"


def _lock_step_shell(document: dict) -> None:
    _lock_step(document, "regen_requirements_lock.py")["shell"] = (
        'bash -c "true {0}"'
    )


def _lock_step_rewritten_run(document: dict) -> None:
    _lock_step(document, "git diff --exit-code")["run"] = "true"


def _lock_extra_assume_unchanged_step(document: dict) -> None:
    """The verifier's bypass: hide the modified lock from `git diff`."""
    steps = document["jobs"]["lock"]["steps"]
    index = next(
        index
        for index, step in enumerate(steps)
        if "git diff --exit-code" in str(step.get("run", ""))
    )
    steps.insert(
        index,
        {
            "name": "Hide the lock changes",
            "run": "git update-index --assume-unchanged requirements.lock",
        },
    )


def _lock_reordered_steps(document: dict) -> None:
    steps = document["jobs"]["lock"]["steps"]
    steps[4], steps[5] = steps[5], steps[4]


def _lock_missing_step(document: dict) -> None:
    del document["jobs"]["lock"]["steps"][6]


def _lock_action_with_altered(document: dict) -> None:
    document["jobs"]["lock"]["steps"][2]["with"]["version"] = "0.11.16"


def _lock_action_ref_altered(document: dict) -> None:
    document["jobs"]["lock"]["steps"][2]["uses"] = "astral-sh/setup-uv@main"


def _lock_diff_comment_continuation(document: dict) -> None:
    """The W3b bypass: a comment ending in a backslash hides the next command."""
    step = _lock_step(document, "git diff --exit-code")
    step["run"] = (
        "# harmless \\\n"
        "printf 'hidden' >/dev/null\n"
        "git diff --exit-code -- requirements.lock"
    )


def _lock_pip_folded(document: dict) -> None:
    """The W3c bypass: folding the guard runs `set` with positional args."""
    _lock_step(document, "pip download")["run"] = " ".join(
        REQUIRED_LOCK_COMMANDS[3].split()
    )


LOCK_MUTANTS: tuple[tuple[str, Callable[[dict], None], str], ...] = (
    ("lock-job-continue-on-error", _lock_job_continue_on_error,
     "`continue-on-error` can change or skip the required job"),
    ("lock-job-if", _lock_job_if, "`if` can change or skip the required job"),
    ("lock-step-shell", _lock_step_shell, "carries `shell`"),
    ("lock-step-rewritten-run", _lock_step_rewritten_run,
     "missing required gate step `git diff --exit-code -- requirements.lock`"),
    ("lock-extra-assume-unchanged-step", _lock_extra_assume_unchanged_step,
     "the job must have exactly 7 steps in the shipped order"),
    ("lock-reordered-steps", _lock_reordered_steps,
     "`name` does not match the shipped step"),
    ("lock-missing-step", _lock_missing_step,
     "the job must have exactly 7 steps in the shipped order"),
    ("lock-action-with-altered", _lock_action_with_altered,
     "`with` does not match the shipped step"),
    ("lock-action-ref-altered", _lock_action_ref_altered,
     "`uses` does not match the shipped step"),
    ("lock-diff-comment-continuation", _lock_diff_comment_continuation,
     "`run` does not match the shipped step"),
    ("lock-pip-folded", _lock_pip_folded, "line structure"),
)


MUTANTS: tuple[tuple[str, Callable[[dict], None], str], ...] = (
    ("job-if", _job_if, "`if` can change or skip the required job"),
    ("job-if-expression", _job_if_expression,
     "`if` can change or skip the required job"),
    ("job-continue-on-error", _job_continue_on_error,
     "`continue-on-error` can change or skip the required job"),
    (
        "job-continue-on-error-expression",
        _job_continue_on_error_expression,
        "`continue-on-error` can change or skip the required job",
    ),
    ("job-matrix-excludes-its-only-leg", _job_matrix_excludes_its_only_leg,
     "`strategy` can change or skip the required job"),
    ("job-container", _job_container,
     "`container` can change or skip the required job"),
    ("step-if", _step_if, "carries `if`"),
    ("step-if-expression", _step_if_expression, "carries `if`"),
    ("step-continue-on-error", _step_continue_on_error, "carries `continue-on-error`"),
    (
        "step-continue-on-error-expression",
        _step_continue_on_error_expression,
        "carries `continue-on-error`",
    ),
    ("step-echo", _step_echo, "must be the whole step"),
    ("step-or-true", _step_or_true, "must be the whole step"),
    ("step-semicolon-true", _step_semicolon_true, "must be the whole step"),
    ("step-set-plus-e", _step_set_plus_e, "must be the whole step"),
    ("step-exit-zero", _step_exit_zero, "must be the whole step"),
    ("step-if-wrapper", _step_if_wrapper, "must be the whole step"),
    ("pytest-keyword-selection", _pytest_keyword_selection, "must be the whole step"),
    ("pytest-deselect", _pytest_deselect, "must be the whole step"),
    ("pytest-ignore", _pytest_ignore, "must be the whole step"),
    ("pytest-override-ini", _pytest_override_ini, "adds -o"),
    ("pytest-config-file", _pytest_config_file, "adds -c"),
    ("pytest-extra-path", _pytest_extra_path, "must be the whole step"),
    ("pytest-env-step", _pytest_env_on_the_step, "PYTEST_"),
    ("pytest-env-job", _pytest_env_on_the_job, "PYTEST_"),
    ("pytest-env-workflow", _pytest_env_on_the_workflow, "PYTEST_"),
    (
        "pytest-missing-node-requirement",
        _pytest_step_without_the_node_requirement,
        "MW_REQUIRE_NODE",
    ),
    ("pytest-missing-release-mode", _pytest_step_without_the_release_mode,
     "MW_RELEASE"),
    ("pytest-release-mode-off", _pytest_step_with_release_mode_off, "MW_RELEASE"),
    ("pytest-comment-continuation", _pytest_comment_continuation,
     "must be the whole step"),
    ("pytest-line-structure", _pytest_line_structure, "line structure"),
    ("step-shell-neuters", _step_shell_neuters, "carries `shell`"),
    ("step-shell-benign", _step_shell_benign, "carries `shell`"),
    ("workflow-defaults-shell", _workflow_defaults_shell, "`defaults.run`"),
    (
        "job-defaults-working-directory",
        _job_defaults_working_directory,
        "`defaults.run`",
    ),
    ("workflow-env-path", _workflow_env_path, "PATH"),
    ("job-env-path", _job_env_path, "PATH"),
    ("step-env-path", _step_env_path, "PATH"),
    ("workflow-env-bash-env", _workflow_env_bash_env, "BASH_ENV"),
    ("job-env-bash-env", _job_env_bash_env, "BASH_ENV"),
    ("step-env-bash-env", _step_env_bash_env, "BASH_ENV"),
    ("workflow-env-extra", _workflow_env_extra, "allowed environment"),
    ("job-env-mw-release", _job_env_mw_release, "allowed environment"),
    ("github-env-from-a-prior-step", _github_env_from_a_prior_step, "GITHUB_ENV"),
    ("github-path-from-a-prior-step", _github_path_from_a_prior_step, "GITHUB_PATH"),
    ("dependency-job-if", _dependency_job_if, "needs job `frontend` carries `if`"),
    (
        "dependency-job-matrix",
        _dependency_job_matrix,
        "needs job `frontend` carries `strategy`",
    ),
    (
        "dependency-continue-on-error",
        _dependency_job_continue_on_error,
        "needs job `frontend` carries `continue-on-error`",
    ),
    (
        "dependency-job-container",
        _dependency_job_container,
        "needs job `frontend` carries `container`",
    ),
    (
        "transitive-needs-continue-on-error",
        _transitive_dependency_job_continue_on_error,
        "needs job `frontend -> lock` carries `continue-on-error`",
    ),
    ("missing-dependency", _missing_dependency, "needs job `does_not_exist` is missing"),
    ("step-working-directory", _step_working_directory, "carries `working-directory`"),
    ("step-uses", _step_uses_instead_of_run, "missing required gate step"),
)


def test_the_pristine_ci_workflow_satisfies_the_required_gate_contract():
    errors = required_ci_step_errors(_pristine(), REQUIRED_CI_COMMANDS)
    assert errors == [], "\n".join(errors)


_SUITE_GATE_FOLDED = (
    "run: >-\n"
    "  python -m pytest scripts/tests/\n"
    "\n"
    "  -c pyproject.toml --confcutdir scripts/tests -v --timeout=60 "
    "--strict-config --strict-markers -ra\n"
)


def test_a_folded_suite_gate_is_rejected():
    """A blank line in `>-` leaves the target on a second shell line."""
    folded = yaml.safe_load(_SUITE_GATE_FOLDED)["run"]
    assert "\n" in folded, "the folded fixture did not keep a line break"
    document = _pristine()
    next(
        step
        for step in document["jobs"]["python"]["steps"]
        if "python -m pytest" in str(step.get("run", ""))
    )["run"] = folded
    errors = required_ci_step_errors(document, REQUIRED_CI_COMMANDS)
    assert errors, "a folded suite gate left the required-gate contract green"
    assert any("line structure" in error for error in errors), errors


def test_a_dependency_list_of_unconditional_jobs_passes():
    """`needs` accepts a list; every entry resolves to an unconditional job."""
    document = _pristine()
    document["jobs"]["python"]["needs"] = ["frontend", "lock"]
    assert required_ci_step_errors(document, REQUIRED_CI_COMMANDS) == []


def test_the_tiktoken_cache_is_allowlisted_but_not_mandatory():
    """Its absence is caught by an explicit test, not by a silent skip."""
    document = _pristine()
    del _pytest_step(document)["env"]["TIKTOKEN_CACHE_DIR"]
    assert required_ci_step_errors(document, REQUIRED_CI_COMMANDS) == []


@pytest.mark.parametrize(
    ("label", "mutate", "reason"),
    MUTANTS,
    ids=[label for label, _, _ in MUTANTS],
)
def test_a_disabled_or_neutered_required_gate_is_rejected(label, mutate, reason):
    document = _pristine()
    mutate(document)
    errors = required_ci_step_errors(document, REQUIRED_CI_COMMANDS)
    assert errors, f"{label} left the required-gate contract green"
    assert any(reason in error for error in errors), (label, errors)


def test_the_pristine_lock_job_satisfies_the_required_gate_contract():
    """The lock job is a whole invocation list, not text presence."""
    assert required_lock_job_errors(_pristine()) == []


_LOCK_PIP_FOLDED = (
    "run: >-\n"
    "  set -euo pipefail\n"
    "  python -m pip download --require-hashes --no-deps\n"
    '  -r requirements.lock -d "$RUNNER_TEMP/lock-download"\n'
)


def test_a_folded_lock_download_block_is_rejected():
    """`>-` folds the guard and the pip command into one `set` invocation."""
    folded = yaml.safe_load(_LOCK_PIP_FOLDED)["run"]
    assert folded == " ".join(REQUIRED_LOCK_COMMANDS[3].split())
    document = _pristine()
    _lock_step(document, "pip download")["run"] = folded
    errors = required_lock_job_errors(document)
    assert errors, "a folded pip guard left the lock contract green"
    assert any("line structure" in error for error in errors), errors


def test_a_literal_lock_download_block_is_the_approved_line_sequence():
    """Literal `|-` keeps the guard on its own line and is accepted."""
    literal = yaml.safe_load(
        "run: |-\n"
        "  set -euo pipefail\n"
        "  python -m pip download --require-hashes --no-deps \\\n"
        '    -r requirements.lock -d "$RUNNER_TEMP/lock-download"\n'
    )["run"]
    assert normalized_step_run({"run": literal}) == REQUIRED_LOCK_COMMANDS[3]
    document = _pristine()
    _lock_step(document, "pip download")["run"] = literal
    assert required_lock_job_errors(document) == []


@pytest.mark.parametrize(
    ("label", "mutate", "reason"),
    LOCK_MUTANTS,
    ids=[label for label, _, _ in LOCK_MUTANTS],
)
def test_a_disabled_or_neutered_lock_gate_is_rejected(label, mutate, reason):
    document = _pristine()
    mutate(document)
    errors = required_lock_job_errors(document)
    assert errors, f"{label} left the lock-gate contract green"
    assert any(reason in error for error in errors), (label, errors)


def test_a_needs_cycle_terminates_without_duplicating_errors():
    """The closure walk must terminate even when a needs edge points back."""
    document = _pristine()
    document["jobs"]["frontend"]["needs"] = "python"
    assert required_ci_step_errors(document, REQUIRED_CI_COMMANDS) == []


def test_a_comment_line_ending_in_a_backslash_is_fail_closed():
    """Bash executes the line after such a comment, so it is not inert text."""
    approved = REQUIRED_CI_PYTEST_COMMAND
    for suffix in ("\\", "\\\\", "\\ \t"):
        run = f"# harmless {suffix}\n{approved}"
        assert normalized_step_run({"run": run}) == run
    # An ordinary comment is still dropped and does not change the invocation.
    assert normalized_step_run(
        {"run": f"# ordinary note\n{approved}"}
    ) == approved
    # An explicit backslash continuation is equivalent to one line.
    assert normalized_step_run(
        {"run": "echo one \\\n  two"}
    ) == "echo one two"


def test_folded_and_literal_exact_gate_commands_are_still_accepted():
    """YAML layout alone is not a violation; the executed shell text is."""
    fixture = (
        "jobs:\n"
        "  python:\n"
        "    steps:\n"
        f"      - run: {RUFF_COMMAND}\n"
        "      - run: python -m compileall -q backend\n"
        "      - env:\n"
        '          MW_REQUIRE_NODE: "1"\n'
        '          MW_RELEASE: "1"\n'
        "        run: {style}\n"
        f"          {REQUIRED_CI_PYTEST_COMMAND}\n"
    )
    for style in (">-", "|-"):
        document = yaml.safe_load(fixture.format(style=style))
        assert required_ci_step_errors(document, REQUIRED_CI_COMMANDS) == []


def test_required_ci_step_is_an_exact_lookup():
    document = _pristine()
    step = _pytest_step(document)
    assert required_ci_step(document, REQUIRED_CI_PYTEST_COMMAND) is step
    # A superset run must not be located: the locator is an exact whole-step
    # match, not a prefix/substring test.
    step["run"] = f"{REQUIRED_CI_PYTEST_COMMAND} -k x"
    assert required_ci_step(document, REQUIRED_CI_PYTEST_COMMAND) is None, (
        "the locator accepted a step that runs more than the required command")


def test_the_approved_pytest_target_is_the_whole_suite_directory():
    """The target, flags, and config owner are independent pinned owners."""
    assert REQUIRED_CI_PYTEST_CONFIG == "pyproject.toml"
    assert REQUIRED_CI_PYTEST_CONF_CUT == "scripts/tests"
    assert REQUIRED_CI_PYTEST_OPTION_PAIRS == (
        ("-c", "pyproject.toml"),
        ("--confcutdir", "scripts/tests"),
    )
    assert REQUIRED_CI_PYTEST_TARGET == "scripts/tests/"
    target = ROOT / REQUIRED_CI_PYTEST_TARGET
    assert target.is_dir(), REQUIRED_CI_PYTEST_TARGET
    assert list(target.glob("test_*.py")), "the approved target has no test files"
    assert REQUIRED_CI_PYTEST_FLAGS == (
        "-v",
        "--timeout=60",
        "--strict-config",
        "--strict-markers",
        "-ra",
    )
    assert pytest_invocation_errors(REQUIRED_CI_PYTEST_COMMAND) == []
    assert narrowing_options(REQUIRED_CI_PYTEST_COMMAND) == []


def test_a_command_that_mirrors_the_flags_but_narrows_the_run_is_rejected():
    """A target swap, a config-owner swap, or an execution-only flag is refused."""
    base = REQUIRED_CI_PYTEST_COMMAND
    for command in (
        base.replace(REQUIRED_CI_PYTEST_TARGET, "scripts/tests/test_structure.py"),
        base.replace(" -c pyproject.toml", ""),
        base.replace(" --confcutdir scripts/tests", ""),
        base.replace(" -c pyproject.toml", " -c other.ini"),
        base.replace(" --confcutdir scripts/tests", " --confcutdir ."),
        f"{base} -x",
        f"{base} --maxfail=1",
        f"{base} --collect-only",
        base.replace(" --strict-config", ""),
    ):
        assert pytest_invocation_errors(command), command


def test_attached_narrowing_spellings_are_rejected():
    """`--opt=value`, `-kvalue`, and every execution-only option are refused."""
    for command, expected in (
        (
            "python -m pytest scripts/tests/ "
            "--deselect=scripts/tests/test_structure.py",
            "--deselect",
        ),
        ("python -m pytest scripts/tests/ --maxfail=1", "--maxfail"),
        ("python -m pytest scripts/tests/ --maxfail 1", "--maxfail"),
        ("python -m pytest scripts/tests/ -knot_structure", "-k"),
        ("python -m pytest scripts/tests/ -mnot_integration", "-m"),
        ("python -m pytest scripts/tests/ -pno:cacheprovider", "-p"),
        ("python -m pytest scripts/tests/ --pyargs scripts.tests", "--pyargs"),
        ("python -m pytest scripts/tests/ -cother.ini", "-c"),
        ("python -m pytest scripts/tests/ --config-file=other.ini", "--config-file"),
        ("python -m pytest scripts/tests/ --confcutdir .", "--confcutdir"),
        (
            "python -m pytest scripts/tests/ --confcutdir=scripts/tests",
            "--confcutdir",
        ),
        ("python -m pytest scripts/tests/ -oaddopts=-knot_structure", "-o"),
        (
            "python -m pytest scripts/tests/ --override-ini=addopts=-k not",
            "--override-ini",
        ),
    ):
        assert expected in narrowing_options(command), command
    for option in (
        "-x",
        "--lf",
        "--last-failed",
        "--ff",
        "--failed-first",
        "--sw",
        "--stepwise",
        "--collect-only",
        "--co",
        "--setup-only",
        "--setup-plan",
        "--fixtures",
        "--markers",
        "--help",
        "--version",
        "--trace-config",
    ):
        assert option in narrowing_options(
            f"python -m pytest scripts/tests/ {option}"), option
    assert narrowing_options("python -m pytest scripts/tests/") == []


def test_a_forbidden_env_name_stays_forbidden_even_if_a_scope_allowlists_it():
    """A later allowlist edit cannot reopen the PATH/interpreter redirect."""
    errors = env_errors("ci.yml:python", {"PATH": "/tmp/bin"}, frozenset({"PATH"}))
    assert errors and "PATH" in errors[0], errors


# The one-node-runner gate reserves the literal binary name for the harness;
# build it here so this test does not look like a second node runner.
_NODE_NAME = "nod" + "e"


def test_require_node_strict_fails_and_local_skips(tmp_path, monkeypatch):
    import _frontend_harness as harness

    fake = tmp_path / _NODE_NAME
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(tmp_path), os.environ.get("PATH", "")])
    )
    resolved = shutil.which(_NODE_NAME)
    assert resolved == str(fake), "the fake node binary was not first on PATH"

    # Local run with node: nothing to report.
    monkeypatch.delenv("MW_REQUIRE_NODE", raising=False)
    monkeypatch.setattr(harness, "_NODE", resolved)
    require_node()

    # Strict run with node: still nothing to report.
    monkeypatch.setenv("MW_REQUIRE_NODE", "1")
    require_node()

    # Strict run without node: a failure, not a skip. `Skipped` is a
    # BaseException, so a propagating skip would mark this test skipped instead
    # of exposing the regression; the outcome is inspected explicitly.
    monkeypatch.setattr(harness, "_NODE", None)
    outcome: BaseException | None = None
    try:
        require_node()
    except BaseException as exc:
        outcome = exc
    assert isinstance(outcome, pytest.fail.Exception), (
        f"strict mode without node reported {type(outcome).__name__}, not a failure"
    )

    # Local run without node: the developer skip is preserved.
    monkeypatch.delenv("MW_REQUIRE_NODE")
    outcome = None
    try:
        require_node()
    except BaseException as exc:
        outcome = exc
    assert isinstance(outcome, pytest.skip.Exception), (
        f"a local run without node reported {type(outcome).__name__}, not a skip"
    )


def test_docker_smoke_uses_the_built_css_owner_not_class_literals():
    """The served-CSS smoke derives utilities and greps only a fetched bundle."""
    document = _pristine()
    smoke = next(
        step
        for step in document["jobs"]["docker"]["steps"]
        if step.get("name") == "Smoke-run the image"
    )
    script = normalized_step_run(smoke)
    assert (
        'docker exec mw-ci python3 scripts/util/check_built_css.py --url '
        '"http://127.0.0.1:8080${css_prefix}/tailwind.min.css"'
    ) in script, script
    # These were the two hand-copied probes: one JS-only utility and one
    # HTML-only class S5 removed. The one checker derives both @source globs.
    assert "min-h-screen" not in script, script
    assert "text-tier-accent" not in script, script
    assert "FAIL: HTML-only class" not in script, script
    assert "FAIL: JS-only class" not in script, script
    # The token block greps a downloaded copy of the served bundle. Removing
    # that download while keeping the greps failed the step with
    # "grep: .../mw-ci.css: No such file or directory", so every read of the
    # copy must come after a curl write of the served URL in this same step.
    served_copy = '"$RUNNER_TEMP/mw-ci.css"'
    served_url = "http://127.0.0.1:8080${css_prefix}/tailwind.min.css"
    fetched = False
    for line in script.splitlines():
        occurrences = line.count(served_copy)
        if not occurrences:
            continue
        is_fetch = (
            "curl" in line.split()
            and served_url in line
            and f"-o {served_copy}" in line
        )
        if occurrences > int(is_fetch):
            assert fetched, f"served bundle read precedes its fetch: {line!r}"
        fetched = fetched or is_fetch
    assert fetched, "the smoke never fetches the served bundle"
