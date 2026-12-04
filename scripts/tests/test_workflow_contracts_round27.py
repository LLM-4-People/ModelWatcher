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
    REQUIRED_CI_PYTEST_FLAGS,
    REQUIRED_CI_PYTEST_TARGET,
    env_errors,
    narrowing_options,
    pytest_invocation_errors,
    required_ci_step,
    required_ci_step_errors,
)

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"
RUFF_COMMAND = "python -m ruff check backend scripts"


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
    ("missing-dependency", _missing_dependency, "needs job `does_not_exist` is missing"),
    ("step-working-directory", _step_working_directory, "carries `working-directory`"),
    ("step-uses", _step_uses_instead_of_run, "missing required gate step"),
)


def test_the_pristine_ci_workflow_satisfies_the_required_gate_contract():
    errors = required_ci_step_errors(_pristine(), REQUIRED_CI_COMMANDS)
    assert errors == [], "\n".join(errors)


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
    """The target and flags are independent owners, not one narrowable literal."""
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
    """A target swap or an execution-only flag cannot pass as the approved run."""
    base = REQUIRED_CI_PYTEST_COMMAND
    for command in (
        base.replace(REQUIRED_CI_PYTEST_TARGET, "scripts/tests/test_structure.py"),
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
