"""The required-CI-invocation contract: one guaranteed, unmodified gate step.

A workflow file is never executed by the suite, so every required gate is a
contract here. Presence of a command's text is not an invocation: a step-level
``if:``, ``continue-on-error``, ``shell:``, ``defaults.run``, an ``echo`` that
quotes the command, ``|| true``, ``set +e``, ``exit 0`` before it, a
``-k``/``--deselect`` selection flag, a narrowing or execution-only pytest
option, ``-o``/``--override-ini`` (which can inject ``addopts``) or
``-c``/``--config-file`` (which can select another config file), an
environment variable that redirects the interpreter, a matrix that can exclude
its only leg, a job ``container`` that replaces the runtime, or a ``needs`` job
that can be skipped all leave the job green while the gate never runs.
``required_ci_step_errors()`` is the single validator; its consumers are
``test_workflow_pipelines``, ``test_workflow_contracts_round27``, and
``test_pytest_config``.

The approved pytest invocation is composed from independent owners
(``REQUIRED_CI_PYTEST_TARGET`` and ``REQUIRED_CI_PYTEST_FLAGS``), so a test can
prove the target is still the whole suite directory and no flag was dropped.
The environment a step inherits has one allowlist per scope; the keys that
redirect an interpreter or reshape pytest are refused even if a later edit
adds them to an allowlist.
"""
from __future__ import annotations

import shlex

from _workflow_contracts import ROOT, join_continuations

# --- required gates ---------------------------------------------------------

# The `python` job owns these gates. Each is otherwise deletable, skippable, or
# neutralizable with the whole suite green: pytest never executes the workflow
# file. The import graph and compileall are covered elsewhere (test_contract_gates
# runs the importer, and an import-time syntax error fails every
# backend-importing test), but ruff is the unique unpinned gate, so the lint and
# byte-compile commands are required here explicitly.
REQUIRED_CI_JOB = "python"

# The suite command is composed, not spelled once: a single literal could be
# narrowed to one test file (or gain `--collect-only`) and every consumer would
# follow it. `pytest_invocation_errors()` re-checks these owners on every run.
REQUIRED_CI_PYTEST_TARGET = "scripts/tests/"
REQUIRED_CI_PYTEST_FLAGS = (
    "-v",
    "--timeout=60",
    "--strict-config",
    "--strict-markers",
    "-ra",
)
REQUIRED_CI_PYTEST_PREFIX = ("python", "-m", "pytest")
REQUIRED_CI_PYTEST_COMMAND = " ".join(
    (*REQUIRED_CI_PYTEST_PREFIX, REQUIRED_CI_PYTEST_TARGET, *REQUIRED_CI_PYTEST_FLAGS)
)
REQUIRED_CI_COMMANDS: tuple[str, ...] = (
    "python -m ruff check backend scripts",
    "python -m compileall -q backend",
    REQUIRED_CI_PYTEST_COMMAND,
)

# Options that narrow a pytest run, or exit successfully without running it.
# `addopts` and the CI command line are both checked against this one list: a
# selection or execution-only flag added to either shrinks the gate while the
# reviewed command still looks complete. Two more channels rewrite the run
# without naming a selector: `-o`/`--override-ini` can inject `addopts`, and
# `-c`/`--config-file` can select a different config file that does the same.
NARROWING_OPTIONS = (
    "-k",
    "-m",
    "-p",
    "-o",
    "--override-ini",
    "-c",
    "--config-file",
    "--deselect",
    "--ignore",
    "--ignore-glob",
    "--pyargs",
    "-x",
    "--maxfail",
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
)
# Short options that consume the rest of the token as their value (`-kexpr`).
_SHORT_VALUE_OPTIONS = ("-k", "-m", "-p", "-o", "-c")

# Disposition keys that can make a required invocation conditional, optional,
# or a different command. Presence is the violation, whatever the value:
# `if: ${{ false }}` and `if: false` skip identically, `continue-on-error`
# reports success for a failed gate, and `shell:` (even `bash`) means the
# script is not the runner's built-in `bash -e -o pipefail` execution. `uses`
# and `working-directory` mean the `run` body is not what executes, or not
# where it executes. A job `container:` replaces the interpreter/runtime and
# the mounts for every step without touching `env`, `shell`, or `defaults`, so
# the command can run under another Python than the reviewed one.
_REQUIRED_JOB_DISPOSITION_KEYS = (
    "if", "continue-on-error", "strategy", "container")
_REQUIRED_STEP_DISPOSITION_KEYS = (
    "if",
    "continue-on-error",
    "uses",
    "working-directory",
    "strategy",
    "shell",
)

# One allowlist per inherited scope. A required step inherits the workflow and
# job scopes, so an extra key at either one reaches the command even though the
# step's own `env` is clean. Today the workflow only carries `MW_DISABLE_TESTS`
# (the suite runs without the scheduler), the python job adds nothing, and the
# suite step declares its own release/node/cache switches.
ALLOWED_WORKFLOW_ENV: frozenset[str] = frozenset({"MW_DISABLE_TESTS"})
ALLOWED_JOB_ENV: frozenset[str] = frozenset()
ALLOWED_STEP_ENV: dict[str, frozenset[str]] = {
    REQUIRED_CI_PYTEST_COMMAND: frozenset(
        {"MW_REQUIRE_NODE", "MW_RELEASE", "TIKTOKEN_CACHE_DIR"}
    ),
}

# Environment names that change what the same command text executes, or how
# pytest selects tests. They are refused before the allowlist is consulted, so
# adding one to an allowlist later cannot open the hole again.
FORBIDDEN_ENV_KEYS = frozenset(
    {
        "PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "BASH_ENV",
        "ENV",
        "SHELLOPTS",
        "BASHOPTS",
        "CDPATH",
    }
)
FORBIDDEN_ENV_PREFIXES = ("PYTEST_",)

# Runner command files. A prior `run` can append `PYTEST_ADDOPTS` or a `PATH`
# directory for every later step without touching the suite step's own `env`;
# no step in the python job has a legitimate use for either file.
FORBIDDEN_RUN_REFERENCES = ("GITHUB_ENV", "GITHUB_PATH")

# Environment a required step must carry, keyed by its command. CI sets
# `MW_REQUIRE_NODE` so the executable frontend contracts fail on a Node-less
# runner instead of skipping green, and `MW_RELEASE` so the built-bundle
# contract fails a missing/stale artifact instead of skipping it. A developer
# run without either still skips; `TIKTOKEN_CACHE_DIR` is allowlisted but not
# mandatory because its absence is caught by an explicit test, not a skip.
REQUIRED_CI_STEP_ENV: dict[str, dict[str, str]] = {
    REQUIRED_CI_PYTEST_COMMAND: {"MW_REQUIRE_NODE": "1", "MW_RELEASE": "1"},
}


def _job_steps(document: dict, job_name: str) -> list[dict]:
    jobs = document.get("jobs") if isinstance(document, dict) else None
    job = jobs.get(job_name) if isinstance(jobs, dict) else None
    steps = job.get("steps") if isinstance(job, dict) else None
    return [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []


def normalized_step_run(step: dict) -> str:
    """One run body as one space-separated line, with comments dropped.

    A backslash continuation or a wrapped shell block still spells the same
    command; normalizing whitespace keeps the required-command match about the
    command, not about how the YAML laid it out. A commented-out command is not
    an invoked gate, so comment-only lines are removed first.
    """
    run = step.get("run")
    if not isinstance(run, str):
        return ""
    body = "\n".join(
        line for line in join_continuations(run).split("\n") if not line.lstrip().startswith("#")
    )
    return " ".join(body.split())


def required_ci_step(
    document: dict, command: str, job: str = REQUIRED_CI_JOB
) -> dict | None:
    """The one step in ``job`` whose whole normalized run is ``command``.

    The single lookup every consumer uses (the gate test and the pytest
    strictness contract), so "the required step" cannot mean two different steps
    in two tests. `required_ci_step_errors()` is the validator; this is its
    locator.
    """
    needle = " ".join(command.split())
    for step in _job_steps(document, job):
        if normalized_step_run(step) == needle:
            return step
    return None


def narrowing_options(command: str) -> list[str]:
    """Selection-narrowing or execution-only pytest options in a command line.

    A full invocation starts with the interpreter (``python -m pytest``), whose
    ``-m`` runs a module and is not pytest's marker selector, so the scan starts
    after the ``pytest`` token when one is present. Bare ``addopts`` text has no
    such prefix and is scanned whole. Attached values count: ``--deselect=x``,
    ``--maxfail=1``, ``-kexpr``, ``-mexpr``, ``-pno:cacheprovider``,
    ``-oaddopts=...`` and ``-cother.ini`` all narrow or rewrite a run just as
    their separated spellings do.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        return ["<unparseable command>"]
    if "pytest" in tokens:
        tokens = tokens[tokens.index("pytest") + 1:]
    found: list[str] = []
    for token in tokens:
        if token in NARROWING_OPTIONS:
            found.append(token)
            continue
        if token.startswith("--"):
            name = token.split("=", 1)[0]
            if name in NARROWING_OPTIONS:
                found.append(name)
            continue
        for short in _SHORT_VALUE_OPTIONS:
            if token.startswith(short) and len(token) > len(short):
                found.append(short)
                break
    return found


def pytest_invocation_errors(command: str, owner: str = "ci.yml") -> list[str]:
    """The approved invocation must keep its one target and every required flag.

    Equality with the workflow step is not enough: if the approved constant
    itself is narrowed to one test file, or gains ``-x``/``--collect-only``, the
    step can still match it exactly. The target must also be a real directory
    containing ``test_*.py`` at validation time, so a narrowed target cannot pass
    because the file happens to exist.
    """
    errors: list[str] = []
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        return [f"{owner}: approved pytest invocation is not shell-parseable: {exc}"]
    prefix = tuple(tokens[: len(REQUIRED_CI_PYTEST_PREFIX)])
    if prefix != REQUIRED_CI_PYTEST_PREFIX:
        errors.append(
            f"{owner}: approved pytest invocation must start with "
            f"{' '.join(REQUIRED_CI_PYTEST_PREFIX)!r}"
        )
    if "pytest" not in tokens:
        return [*errors, f"{owner}: approved pytest invocation does not invoke pytest"]
    rest = tokens[tokens.index("pytest") + 1:]
    positional = [token for token in rest if not token.startswith("-")]
    if positional != [REQUIRED_CI_PYTEST_TARGET]:
        errors.append(
            f"{owner}: approved pytest invocation must name exactly one target "
            f"{REQUIRED_CI_PYTEST_TARGET!r}; got {positional}"
        )
    missing = [flag for flag in REQUIRED_CI_PYTEST_FLAGS if flag not in rest]
    if missing:
        errors.append(
            f"{owner}: approved pytest invocation is missing required flags {missing}"
        )
    narrowing = narrowing_options(command)
    if narrowing:
        errors.append(
            f"{owner}: approved pytest invocation narrows the run with {narrowing}"
        )
    target = ROOT / REQUIRED_CI_PYTEST_TARGET
    if not target.is_dir():
        errors.append(
            f"{owner}: approved pytest target {REQUIRED_CI_PYTEST_TARGET!r} is not a directory"
        )
    elif not any(target.glob("test_*.py")):
        errors.append(
            f"{owner}: approved pytest target {REQUIRED_CI_PYTEST_TARGET!r} "
            "contains no test_*.py files"
        )
    return errors


def env_errors(owner: str, env: object, allowed: frozenset[str]) -> list[str]:
    """Every key in one inherited scope must be on that scope's allowlist.

    Forbidden names are refused first, whatever the allowlist says: a later
    edit that adds ``PATH`` to an allowlist must not reopen the redirect.
    """
    if env is None:
        return []
    if not isinstance(env, dict):
        return [f"{owner}: `env` must be a mapping"]
    errors: list[str] = []
    for name in env:
        if not isinstance(name, str) or not name:
            errors.append(f"{owner}: env names must be non-empty strings")
            continue
        forbidden = name in FORBIDDEN_ENV_KEYS or any(
            name.startswith(prefix) for prefix in FORBIDDEN_ENV_PREFIXES
        )
        if forbidden:
            errors.append(
                f"{owner}: env {name!r} can redirect the required invocation and is never allowed"
            )
        elif name not in allowed:
            errors.append(
                f"{owner}: env {name!r} is not in the allowed environment for this scope"
            )
    return errors


def defaults_errors(owner: str, defaults: object) -> list[str]:
    """A non-empty ``defaults.run`` changes how or where every run executes."""
    if defaults is None:
        return []
    if not isinstance(defaults, dict):
        return [f"{owner}: `defaults` must be a mapping"]
    run = defaults.get("run")
    if run is None:
        return []
    if not isinstance(run, dict):
        return [f"{owner}: `defaults.run` must be a mapping"]
    if run:
        keys = ", ".join(sorted(str(key) for key in run))
        return [
            f"{owner}: `defaults.run` ({keys}) can change how or where the required "
            "command executes"
        ]
    return []


def dependency_errors(document: dict, job_document: dict, owner: str) -> list[str]:
    """Every job the required job needs must exist and run unconditionally.

    A dependency skipped by ``if:`` (or reduced to zero legs by a matrix) skips
    the dependent job too, while the workflow run can still conclude success:
    PR CI would be green with the suite never run. ``needs`` accepts a job name
    or a list of names.
    """
    needs = job_document.get("needs")
    if needs is None:
        return []
    if isinstance(needs, str):
        names: list[str] = [needs]
        errors: list[str] = []
    elif isinstance(needs, list):
        names = []
        errors = []
        for entry in needs:
            if isinstance(entry, str) and entry:
                names.append(entry)
            else:
                errors.append(f"{owner}: `needs` entries must be job names")
    else:
        return [f"{owner}: `needs` must be a job name or a list of job names"]
    jobs = document.get("jobs") if isinstance(document, dict) else None
    for name in names:
        target = jobs.get(name) if isinstance(jobs, dict) else None
        if not isinstance(target, dict):
            errors.append(f"{owner}: needs job `{name}` is missing")
            continue
        for key in ("if", "strategy"):
            if key in target:
                errors.append(
                    f"{owner}: needs job `{name}` carries `{key}` and can skip "
                    "the required job"
                )
    return errors


def github_env_errors(steps: list[dict], owner: str = "ci.yml:python") -> list[str]:
    """A prior run must not write an environment file for the later gate step."""
    errors: list[str] = []
    for index, step in enumerate(steps, 1):
        run = step.get("run")
        if not isinstance(run, str):
            continue
        for token in FORBIDDEN_RUN_REFERENCES:
            if token in run:
                errors.append(
                    f"{owner}: step {index} references {token}; a later step's "
                    "environment would change"
                )
    return errors


def _step_errors(
    owner: str, step: dict, command: str, required_env: dict[str, dict[str, str]]
) -> list[str]:
    errors: list[str] = []
    for key in _REQUIRED_STEP_DISPOSITION_KEYS:
        if key in step:
            errors.append(f"{owner}: required step `{command}` carries `{key}`")
    errors.extend(
        env_errors(
            f"{owner}:{command}",
            step.get("env"),
            ALLOWED_STEP_ENV.get(command, frozenset()),
        )
    )
    step_env = step.get("env") if isinstance(step.get("env"), dict) else {}
    for name, value in required_env.get(command, {}).items():
        if step_env.get(name) != value:
            errors.append(
                f"{owner}: required step `{command}` must set env {name}={value!r}"
            )
    return errors


def required_ci_step_errors(
    document: dict,
    required: tuple[str, ...] = REQUIRED_CI_COMMANDS,
    job: str = REQUIRED_CI_JOB,
    required_env: dict[str, dict[str, str]] | None = None,
) -> list[str]:
    """Every required gate must be a guaranteed, whole, unchanged invocation.

    Presence is not invocation. A missing step, a skipped step (`if: false`,
    `if: ${{ false }}`, an excluded matrix), an optional step
    (`continue-on-error`), a different command (`echo "..."`), a
    failure-swallowing wrapper (`|| true`, `set +e`), an unreachable command
    (`exit 0` before it), a narrowed suite (`-k`, `--deselect`,
    `PYTEST_ADDOPTS`, `--collect-only`, `-o addopts=...`, `-c other.ini`), a
    different shell or directory (`shell:`, `defaults.run`,
    `working-directory`), a job `container:` (a different runtime), an
    environment that redirects the interpreter, or a dependency job that can be
    skipped (`needs`) is reported with its cause.
    """
    if required_env is None:
        required_env = REQUIRED_CI_STEP_ENV
    errors: list[str] = []
    jobs = document.get("jobs") if isinstance(document, dict) else None
    job_document = jobs.get(job) if isinstance(jobs, dict) else None
    if not isinstance(job_document, dict):
        return [f"ci.yml:{job}: required CI job is missing"]
    owner = f"ci.yml:{job}"

    errors.extend(pytest_invocation_errors(REQUIRED_CI_PYTEST_COMMAND, owner))
    errors.extend(defaults_errors("ci.yml", document.get("defaults")))
    errors.extend(defaults_errors(owner, job_document.get("defaults")))
    errors.extend(dependency_errors(document, job_document, owner))
    for key in _REQUIRED_JOB_DISPOSITION_KEYS:
        if key in job_document:
            errors.append(
                f"{owner}: `{key}` can change or skip the required job")
    errors.extend(env_errors("ci.yml", document.get("env"), ALLOWED_WORKFLOW_ENV))
    errors.extend(env_errors(owner, job_document.get("env"), ALLOWED_JOB_ENV))

    steps = _job_steps(document, job)
    errors.extend(github_env_errors(steps, owner))
    runs = [normalized_step_run(step) for step in steps]
    for command in required:
        needle = " ".join(command.split())
        matched = [index for index, run in enumerate(runs) if run == needle]
        if not matched:
            if any(needle in run for run in runs):
                # Name the rewrite that made the near-miss not the whole step:
                # a `-o addopts=...` or `-c other.ini` suffix is otherwise
                # indistinguishable from an innocuous wrapper in the message.
                channels = sorted({
                    option
                    for run in runs if needle in run
                    for option in narrowing_options(run)
                })
                detail = f"; it adds {', '.join(channels)}" if channels else ""
                errors.append(
                    f"{owner}: `{command}` must be the whole step{detail}; split any "
                    "setup, teardown, or conditional wrapper into its own step so "
                    "the command cannot be skipped or swallowed"
                )
            else:
                errors.append(f"{owner}: missing required gate step `{command}`")
            continue
        if len(matched) > 1:
            errors.append(f"{owner}: `{command}` is declared more than once")
        if command != REQUIRED_CI_PYTEST_COMMAND and "pytest" in command.split():
            errors.extend(pytest_invocation_errors(command, owner))
        for index in matched:
            errors.extend(_step_errors(owner, steps[index], command, required_env))
    return errors
