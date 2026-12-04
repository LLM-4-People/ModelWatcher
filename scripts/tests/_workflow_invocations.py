"""The required-CI-invocation contract: one guaranteed, unmodified gate step.

A workflow file is never executed by the suite, so every required gate is a
contract here. Presence of a command's text is not an invocation: a step-level
``if:``, ``continue-on-error``, ``shell:``, ``defaults.run``, an ``echo`` that
quotes the command, ``|| true``, ``set +e``, ``exit 0`` before it, a
``-k``/``--deselect`` selection flag, a narrowing or execution-only pytest
option, ``-o``/``--override-ini`` (which can inject ``addopts``), or a
``-c``/``--config-file``/``--confcutdir`` value other than the one approved
config owner (a competing file would replace the reviewed gate), an
environment variable that redirects the interpreter, a matrix that can exclude
its only leg, a job ``container`` that replaces the runtime, or a ``needs`` job
that can be skipped all leave the job green while the gate never runs.
``required_ci_step_errors()`` is the single validator for every required job;
``REQUIRED_CI_JOBS`` is the per-job table (the python suite gates and the lock
reproducibility gates). ``release_gate_errors()`` is the same policy for the
publish workflow's release job, whose dispositions and environment differ
enough to need an explicit allowance list instead of the CI job defaults.
All three required jobs also pin their full shipped step list
(``REQUIRED_PYTHON_STEP_PINS``, ``REQUIRED_LOCK_STEP_PINS``, and
``REQUIRED_RELEASE_STEP_PINS``): a required command is not enough when an
inserted step can rewrite the verifier, delete a guard, or hide the lock diff.
Consumers are ``test_workflow_pipelines``,
``test_workflow_contracts_round27``, ``test_workflow_security``, and
``test_pytest_config``.

The approved pytest invocation is composed from independent owners
(``REQUIRED_CI_PYTEST_TARGET``, ``REQUIRED_CI_PYTEST_FLAGS``, and
``REQUIRED_CI_PYTEST_OPTION_PAIRS``), so a test can prove the target is still
the whole suite directory, no flag was dropped, and the config file and conftest
cutoff still name the only config owner.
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
#
# The two option pairs name the one config owner. `-c pyproject.toml` makes the
# reviewed file authoritative even when a `pytest.ini`/`.pytest.ini`/
# `pytest.toml` appears; `--confcutdir scripts/tests` stops pytest from loading
# an ancestor or root `conftest.py`, while `scripts/tests/conftest.py` still
# loads. Both are relative to the invocation directory, which the workflow fixes
# at the repository root (the step may not carry `working-directory`).
REQUIRED_CI_PYTEST_CONFIG = "pyproject.toml"
REQUIRED_CI_PYTEST_CONF_CUT = "scripts/tests"
REQUIRED_CI_PYTEST_OPTION_PAIRS = (
    ("-c", REQUIRED_CI_PYTEST_CONFIG),
    ("--confcutdir", REQUIRED_CI_PYTEST_CONF_CUT),
)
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
    (
        *REQUIRED_CI_PYTEST_PREFIX,
        REQUIRED_CI_PYTEST_TARGET,
        *(token for pair in REQUIRED_CI_PYTEST_OPTION_PAIRS for token in pair),
        *REQUIRED_CI_PYTEST_FLAGS,
    )
)
REQUIRED_CI_COMMANDS: tuple[str, ...] = (
    "python -m ruff check --config pyproject.toml backend scripts",
    "python -m compileall -q backend",
    REQUIRED_CI_PYTEST_COMMAND,
)

# The lock job is the only check that requirements.lock was regenerated from
# requirements.txt. It has the same "presence is not an invocation" exposure as
# the suite job, so it gets the same whole-step/disposition policy. The pip
# step is one run because the guard and the download must not be separable.
REQUIRED_LOCK_JOB = "lock"
REQUIRED_LOCK_COMMANDS: tuple[str, ...] = (
    "python scripts/util/regen_requirements_lock.py",
    "git ls-files --error-unmatch requirements.lock",
    "git diff --exit-code -- requirements.lock",
    "set -euo pipefail\n"
    "python -m pip download --require-hashes --no-deps "
    '-r requirements.lock -d "$RUNNER_TEMP/lock-download"',
)

# One table owns the per-job policy: adding a required CI job means adding its
# commands here, not a second validator with weaker rules. The lock job's
# validator also pins its full step list (`REQUIRED_LOCK_STEP_PINS`) so no
# inserted step can hide the diff.
REQUIRED_CI_JOBS: dict[str, tuple[str, ...]] = {
    REQUIRED_CI_JOB: REQUIRED_CI_COMMANDS,
    REQUIRED_LOCK_JOB: REQUIRED_LOCK_COMMANDS,
}

# --- required release gate ---------------------------------------------------

# The release job's commit-scoped CI check is the last gate before a version is
# minted. Its command is matched whole (the `set -euo pipefail` guard is part of
# the approved invocation), and the job allows only the dispositions the
# documented automatic/manual paths need.
REQUIRED_RELEASE_JOB = "release"
REQUIRED_RELEASE_BUILD_JOB = "build-and-push"
REQUIRED_RELEASE_NEEDS = REQUIRED_RELEASE_BUILD_JOB
REQUIRED_RELEASE_COMMAND = (
    "set -euo pipefail\n"
    "python3 scripts/util/verify_ci.py --mode release "
    '--sha "${RESOLVED_SHA}"'
)
REQUIRED_RELEASE_JOB_IF = (
    "(github.event_name == 'workflow_run' "
    "&& github.event.workflow_run.conclusion == 'success') "
    "|| (github.event_name == 'workflow_dispatch' "
    "&& github.event.inputs.release == 'true')"
)
REQUIRED_RELEASE_BUILD_JOB_IF = (
    "github.event_name == 'workflow_dispatch' "
    "|| (github.event_name == 'workflow_run' "
    "&& github.event.workflow_run.conclusion == 'success' "
    "&& github.event.workflow_run.event == 'push')"
)

# The publish workflow's three top-level values are inputs to the build/release
# steps, not switches for the gate. The release job adds no inherited env; the
# gate step needs only its token.
ALLOWED_RELEASE_WORKFLOW_ENV: frozenset[str] = frozenset(
    {"REGISTRY", "IMAGE_NAME", "SOURCE_SHA"}
)
ALLOWED_RELEASE_JOB_ENV: frozenset[str] = frozenset()
ALLOWED_RELEASE_STEP_ENV: dict[str, frozenset[str]] = {
    REQUIRED_RELEASE_COMMAND: frozenset({"GH_TOKEN"}),
}
REQUIRED_RELEASE_STEP_ENV: dict[str, dict[str, str]] = {
    REQUIRED_RELEASE_COMMAND: {"GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}"},
}

# The Resolve step is the one legitimate GITHUB_ENV writer before the gate: the
# resolved commit id is the object every later step names. Any other write (or
# any change to this line) could redefine what the gate verifies.
ALLOWED_RELEASE_GITHUB_ENV_WRITES: tuple[str, ...] = (
    'echo "RESOLVED_SHA=${resolved}" >> "${GITHUB_ENV}"',
)

# The release job may carry a job-level `if` only in its documented form; these
# are the other job keys that can green/skip/replace it.
_RELEASE_JOB_DISPOSITION_KEYS = ("continue-on-error", "strategy", "container")

# --- pinned step lists -------------------------------------------------------
# The gate checks above prove the required command runs. They do not prove the
# surrounding step list is unchanged: an added step can rewrite the verifier
# before the gate runs, and an added `git update-index --assume-unchanged
# requirements.lock` makes the lock job's `git diff --exit-code` exit 0 on a
# changed lock. These pins are the shipped step identity, in order: every
# allowed action ref and `with` value, the exact normalized `run`, `env`, `id`,
# and the one documented step `if`. Any inserted, removed, reordered, or
# rewritten step is rejected.
CHECKOUT_ACTION = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_PYTHON_ACTION = (
    "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0"
)
SETUP_UV_ACTION = (
    "astral-sh/setup-uv@1db35dd8eee11c5894872e0b383ae6c406cf738d"
)
DOWNLOAD_ARTIFACT_ACTION = (
    "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333"
)

# Environment a required step must carry, keyed by its command. CI sets
# `MW_REQUIRE_NODE` so the executable frontend contracts fail on a Node-less
# runner instead of skipping green, and `MW_RELEASE` so the built-bundle
# contract fails a missing/stale artifact instead of skipping it. A developer
# run without either still skips; `TIKTOKEN_CACHE_DIR` is allowlisted but not
# mandatory because its absence is caught by an explicit test, not a skip.
REQUIRED_CI_STEP_ENV: dict[str, dict[str, str]] = {
    REQUIRED_CI_PYTEST_COMMAND: {"MW_REQUIRE_NODE": "1", "MW_RELEASE": "1"},
}

# The python job is the largest gate: its whole ordered step list is pinned for
# the same reason as the lock/release jobs. An inserted step can delete the
# suite's own config guard before pytest starts; a rewritten install can move
# the runtime; a removed browser step turns rendered release contracts into
# skips. The cache path is one value so setup-python and its pin cannot drift.
_PYTHON_CACHE_PATHS = "requirements.lock\nrequirements-dev.txt\n"
_TIKTOKEN_CACHE_ENV = {"TIKTOKEN_CACHE_DIR": "${{ runner.temp }}/tiktoken"}

REQUIRED_PYTHON_STEP_PINS: tuple[dict[str, object], ...] = (
    {
        "uses": CHECKOUT_ACTION,
        "with": {"fetch-depth": 0},
    },
    {
        "uses": SETUP_PYTHON_ACTION,
        "with": {
            "python-version": "3.13",
            "cache": "pip",
            "cache-dependency-path": _PYTHON_CACHE_PATHS,
        },
    },
    {
        "name": "Install the locked runtime",
        "run": "python -m pip install --upgrade pip\n"
               "python -m pip install --require-hashes -r requirements.lock",
    },
    {
        "name": "Install dev tools",
        "run": "python -m pip install -r requirements-dev.txt",
    },
    {
        "name": "Verify runtime parity with the shipped lock",
        "run": "python scripts/util/check_runtime_lock.py",
    },
    {
        "name": "Install the rendered-test browser",
        "run": "python -m playwright install --with-deps chromium",
    },
    {
        "name": "Download the built CSS for the release-mode test",
        "uses": DOWNLOAD_ARTIFACT_ACTION,
        "with": {"name": "built-css", "path": "frontend"},
    },
    {
        "name": "Bootstrap config from tracked examples",
        "run": "cp config/app.yaml.example config/app.yaml\n"
               "cp config/models.yaml.example config/models.yaml",
    },
    {
        "name": "Warm the tiktoken encoding",
        "env": _TIKTOKEN_CACHE_ENV,
        "run": "python -c \"import tiktoken; tiktoken.get_encoding('o200k_base')\"",
    },
    {
        "name": "Lint (ruff)",
        "run": "python -m ruff check --config pyproject.toml backend scripts",
    },
    {
        "name": "Byte-compile backend",
        "run": "python -m compileall -q backend",
    },
    {
        "name": "Backend import graph",
        "run": "python scripts/util/_check_imports.py",
    },
    {
        "name": "Unit, contract, and invariant tests",
        "env": {
            **REQUIRED_CI_STEP_ENV[REQUIRED_CI_PYTEST_COMMAND],
            **_TIKTOKEN_CACHE_ENV,
        },
        "run": REQUIRED_CI_PYTEST_COMMAND,
    },
)

_RELEASE_RESOLVE_RUN = r"""
set -euo pipefail
if ! resolved="$(git rev-parse --verify --quiet "${SOURCE_SHA}^{commit}")"; then
  echo "::error::${SOURCE_SHA} is not a commit in this repository"
  exit 1
fi
echo "RESOLVED_SHA=${resolved}" >> "${GITHUB_ENV}"
"""

_RELEASE_FETCH_TAGS_RUN = r"""
set -euo pipefail
git fetch --tags --force --quiet origin
git fetch --quiet origin "+refs/heads/${DEFAULT_BRANCH}:refs/remotes/origin/${DEFAULT_BRANCH}"
"""

_RELEASE_ON_DEFAULT_BRANCH_RUN = r"""
set -euo pipefail
if ! git merge-base --is-ancestor "${RESOLVED_SHA}" "refs/remotes/origin/${DEFAULT_BRANCH}"; then
  echo "::error::${RESOLVED_SHA} is not reachable from origin/${DEFAULT_BRANCH}; a stable release must be on the default branch. Publish the commit with release: false or merge it first."
  exit 1
fi
"""

_RELEASE_COMPUTE_VERSION_RUN = r"""
set -euo pipefail
# A missing digest would put an unusable image reference in the
# release body; fail before minting a version.
if [ -z "${DIGEST}" ]; then
  echo "::error::the build job reported no image digest"
  exit 1
fi
image="${REGISTRY}/$(echo "${IMAGE_NAME}" | tr '[:upper:]' '[:lower:]')@${DIGEST}"
python3 scripts/util/next_version.py \
  --until "${RESOLVED_SHA}" \
  --remote origin \
  --image "${image}" \
  --commit "${RESOLVED_SHA}" \
  --run-url "${RUN_URL}" \
  --github-output "${GITHUB_OUTPUT}" \
  --notes-file release-notes.md
"""

_RELEASE_DETERMINE_LATEST_RUN = r"""
set -euo pipefail
latest=false
# The badge belongs to the default branch alone. A same-repo feature
# branch can have its own successful CI run and is fetched by the
# checkout above, so the ancestry of the target is checked before any
# release metadata is trusted.
if ! git merge-base --is-ancestor "${RESOLVED_SHA}" "refs/remotes/origin/${DEFAULT_BRANCH}"; then
  echo "::notice::${RESOLVED_SHA} is not reachable from origin/${DEFAULT_BRANCH}; Latest stays where it is."
  echo "Latest not moved: \`${RESOLVED_SHA}\` is not on \`${DEFAULT_BRANCH}\`." >> "${GITHUB_STEP_SUMMARY}"
  echo "latest=${latest}" >> "$GITHUB_OUTPUT"
  exit 0
fi
# `gh release view || true` collapsed "no previous release" with
# 401/403/429/5xx/transport failures, so a transient blip let an older
# commit take the Latest badge. Read the HTTP status line instead: only
# 404 means there is no previous release. Any other unreadable answer
# keeps the badge where it is (the release is still created).
rc=0
response="$(gh api --include "repos/${GITHUB_REPOSITORY}/releases/latest" 2>&1)" || rc=$?
status="$(printf '%s\n' "${response}" | awk 'tolower($1) ~ /^http\// {print $2; exit}')"
if [ "${status}" = "404" ]; then
  latest=true
elif [ "${status}" = "200" ]; then
  previous_tag="$(printf '%s\n' "${response}" | sed -n '/^{/,$p' | jq -r '.tag_name // empty')"
  if [ -z "${previous_tag}" ]; then
    echo "::warning::GitHub returned no tag name for the latest release; creating the release without moving Latest."
    echo "Latest not moved: the previous release metadata was unreadable." >> "${GITHUB_STEP_SUMMARY}"
  else
    # Resolve the previous release's own tag, not targetCommitish: an
    # older release may record a branch name there.
    previous_sha="$(git rev-parse --verify --quiet "refs/tags/${previous_tag}^{commit}" || true)"
    if [ -z "${previous_sha}" ]; then
      head_sha="$(git rev-parse --verify --quiet "refs/remotes/origin/${DEFAULT_BRANCH}^{commit}" || true)"
      if [ -n "${head_sha}" ] && [ "${RESOLVED_SHA}" = "${head_sha}" ]; then
        latest=true
      fi
    elif [ "${RESOLVED_SHA}" = "${previous_sha}" ]; then
      latest=false
    elif git merge-base --is-ancestor "${previous_sha}" "${RESOLVED_SHA}"; then
      # The target strictly descends from the current Latest release:
      # the only relation that may move the badge forward.
      latest=true
    else
      # Equal, older, or unrelated (a side branch, a stale CI re-run,
      # or a deliberate older-SHA dispatch): never move Latest.
      latest=false
    fi
  fi
else
  echo "::warning::Could not read the current Latest release (HTTP ${status:-unknown}, gh exit ${rc}); creating the release without moving Latest."
  echo "Latest not moved: the previous release could not be read (HTTP ${status:-unknown}, gh exit ${rc})." >> "${GITHUB_STEP_SUMMARY}"
fi
echo "latest=${latest}" >> "$GITHUB_OUTPUT"
"""

_RELEASE_CREATE_RELEASE_RUN = r"""
set -euo pipefail
# The tag is created at the exact commit this image was built from,
# never at the current default-branch head.
gh release create "${TAG}" \
  --target "${RESOLVED_SHA}" \
  --title "${TAG}" \
  --notes-file release-notes.md \
  --draft=false \
  --prerelease=false \
  --latest="${LATEST}"
echo "Released \`${TAG}\` at \`${RESOLVED_SHA}\` (latest=${LATEST})." >> "$GITHUB_STEP_SUMMARY"
"""

REQUIRED_RELEASE_STEP_PINS: tuple[dict[str, object], ...] = (
    {
        "name": "Checkout",
        "uses": CHECKOUT_ACTION,
        "with": {
            "ref": "${{ github.event.repository.default_branch }}",
            "fetch-depth": 0,
            "fetch-tags": True,
        },
    },
    {
        "name": "Resolve the released commit",
        "run": _RELEASE_RESOLVE_RUN,
    },
    {
        "name": "Verify CI passed for this commit",
        "env": REQUIRED_RELEASE_STEP_ENV[REQUIRED_RELEASE_COMMAND],
        "run": REQUIRED_RELEASE_COMMAND,
    },
    {
        "name": "Fetch release tags and the default branch",
        "env": {"DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}"},
        "run": _RELEASE_FETCH_TAGS_RUN,
    },
    {
        "name": "Require the released commit on the default branch",
        "env": {"DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}"},
        "run": _RELEASE_ON_DEFAULT_BRANCH_RUN,
    },
    {
        "name": "Compute the next version and release notes",
        "id": "version",
        "env": {
            "DIGEST": "${{ needs.build-and-push.outputs.digest }}",
            "RUN_URL": (
                "${{ github.server_url }}/${{ github.repository }}/actions/runs/"
                "${{ github.run_id }}"
            ),
        },
        "run": _RELEASE_COMPUTE_VERSION_RUN,
    },
    {
        "name": "Determine whether this is the newest release",
        "id": "newest",
        "env": {
            "GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
            "DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}",
        },
        "run": _RELEASE_DETERMINE_LATEST_RUN,
    },
    {
        "name": "Create the GitHub release",
        "if": "steps.version.outputs.skip != 'true'",
        "env": {
            "GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
            "TAG": "${{ steps.version.outputs.tag }}",
            "LATEST": "${{ steps.newest.outputs.latest }}",
        },
        "run": _RELEASE_CREATE_RELEASE_RUN,
    },
)

REQUIRED_LOCK_STEP_PINS: tuple[dict[str, object], ...] = (
    {"uses": CHECKOUT_ACTION},
    {"uses": SETUP_PYTHON_ACTION, "with": {"python-version": "3.13"}},
    {
        "uses": SETUP_UV_ACTION,
        "with": {"version": "0.11.17", "enable-cache": False},
    },
    {"name": "Regenerate the lock", "run": REQUIRED_LOCK_COMMANDS[0]},
    {"name": "The lock is tracked", "run": REQUIRED_LOCK_COMMANDS[1]},
    {
        "name": "The committed lock matches requirements.txt",
        "run": REQUIRED_LOCK_COMMANDS[2],
    },
    {
        "name": "The lock downloads with hashes on Linux",
        "run": REQUIRED_LOCK_COMMANDS[3],
    },
)

# Options that narrow a pytest run, reshape its config, or exit successfully
# without running it. `addopts` and the CI command line are both checked against
# this one list: a selection or execution-only flag added to either shrinks the
# gate while the reviewed command still looks complete. Two more channels
# rewrite the run without naming a selector: `-o`/`--override-ini` can inject
# `addopts`, and `-c`/`--config-file`/`--confcutdir` can change which config or
# ancestor conftest applies. Only the exact approved option pairs in
# `REQUIRED_CI_PYTEST_OPTION_PAIRS` are exempt; any other value is reported.
NARROWING_OPTIONS = (
    "-k",
    "-m",
    "-p",
    "-o",
    "--override-ini",
    "-c",
    "--config-file",
    "--confcutdir",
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

def _job_steps(document: dict, job_name: str) -> list[dict]:
    jobs = document.get("jobs") if isinstance(document, dict) else None
    job = jobs.get(job_name) if isinstance(jobs, dict) else None
    steps = job.get("steps") if isinstance(job, dict) else None
    return [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []


def _comment_line_continues(run: str) -> bool:
    """A comment-only line ending in a backslash executes the next line.

    Bash ends the comment at the escaped newline and runs the following line.
    Joining that line into the comment before dropping comment lines would hide
    an arbitrary command, so any trailing backslash (odd or even, with optional
    trailing whitespace) makes the whole body fail closed.
    """
    return any(
        line.lstrip().startswith("#") and line.rstrip().endswith("\\")
        for line in run.split("\n")
    )


def normalized_step_run(step: dict) -> str:
    """A run body as its exact line sequence, with inert text removed.

    Shell line breaks are semantic: ``set -euo pipefail`` alone is a guard, but
    ``set -euo pipefail command`` passes ``command`` to ``set`` and never runs
    it. An explicit backslash continuation is equivalent to one line, so it is
    joined; everything else keeps its line structure. A commented-out command is
    not an invoked gate, so comment-only lines are removed. A comment-only line
    ending in a backslash is different: bash executes the line after it, so the
    raw body is returned instead, which cannot equal any approved command.

    Only trailing whitespace on each line and blank lines at the outer edges are
    ignored; leading indentation and interior blank lines are part of the pinned
    body.
    """
    run = step.get("run")
    if not isinstance(run, str):
        return ""
    if _comment_line_continues(run):
        return run
    lines = [
        line.rstrip()
        for line in join_continuations(run).split("\n")
        if not line.lstrip().startswith("#")
    ]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def _normalized_expression(value: object) -> str:
    """A job ``if`` as one line, so layout does not change the contract."""
    return " ".join(str(value or "").split())


def _collapsed(text: str) -> str:
    """One line with every whitespace run collapsed (diagnostics only).

    Equality after collapsing means the same tokens survived but their line
    structure changed, which is exactly the folded/split-guard bypass.
    """
    return " ".join(text.split())


# The keys a pinned step may carry. Anything else (`shell`, `working-directory`,
# `continue-on-error`, `timeout-minutes`, a second `uses`, ...) is not in the
# shipped step and is reported.
_PINNED_STEP_KEYS = ("name", "id", "uses", "with", "run", "env", "if")


def _pinned_step_errors(
    owner: str, index: int, step: object, pin: dict[str, object]
) -> list[str]:
    """One worked step must be exactly its shipped pin, field for field."""
    label = pin.get("name") or pin.get("uses") or f"step {index}"
    prefix = f"{owner}: step {index} ({label})"
    if not isinstance(step, dict):
        return [f"{prefix} must be a mapping"]
    errors: list[str] = []
    extra = sorted(str(key) for key in step if key not in _PINNED_STEP_KEYS)
    if extra:
        errors.append(f"{prefix} carries unapproved keys {extra}")
    for key in _PINNED_STEP_KEYS:
        expected = pin.get(key)
        if key == "run":
            actual = normalized_step_run(step) if "run" in step else None
            wanted = (
                normalized_step_run({"run": expected})
                if isinstance(expected, str)
                else None
            )
        elif key == "if":
            actual = _normalized_expression(step["if"]) if "if" in step else None
            wanted = (
                _normalized_expression(expected)
                if isinstance(expected, str)
                else None
            )
        else:
            actual = step.get(key)
            wanted = expected
        if actual != wanted:
            errors.append(f"{prefix}: `{key}` does not match the shipped step")
    return errors


def _step_list_errors(
    owner: str,
    document: dict,
    job: str,
    pins: tuple[dict[str, object], ...],
) -> list[str]:
    """The job's whole step list, in order, is exactly the shipped list.

    The step count catches an inserted or removed step. When the count matches,
    the positional comparison catches a replacement or reordering. ``run``
    bodies are compared after the same normalization as the gate command, so
    layout alone is not a violation. The raw list is used, not the dict-filtered
    locator, so a malformed extra step cannot hide from the count.
    """
    jobs = document.get("jobs") if isinstance(document, dict) else None
    job_document = jobs.get(job) if isinstance(jobs, dict) else None
    steps = job_document.get("steps") if isinstance(job_document, dict) else None
    steps = steps if isinstance(steps, list) else []
    errors: list[str] = []
    if len(steps) != len(pins):
        errors.append(
            f"{owner}: the job must have exactly {len(pins)} steps in the "
            f"shipped order; found {len(steps)}"
        )
        return errors
    for index, pin in enumerate(pins, 1):
        errors.extend(_pinned_step_errors(owner, index, steps[index - 1], pin))
    return errors


def release_gate_step_errors(
    step: dict, owner: str = "docker-publish.yml:release"
) -> list[str]:
    """The release gate is exactly the approved whole command, unmodified.

    A substring test accepts ``shell:`` (the run text is unchanged) and a
    comment-only or quoted body. The step must be the whole normalized
    invocation, carry no disposition key, and declare only its token env.
    """
    errors: list[str] = []
    if normalized_step_run(step) != REQUIRED_RELEASE_COMMAND:
        errors.append(
            f"{owner}: the release gate must be the whole approved command "
            f"`{REQUIRED_RELEASE_COMMAND}`"
        )
    errors.extend(
        _step_errors(
            owner,
            step,
            REQUIRED_RELEASE_COMMAND,
            REQUIRED_RELEASE_STEP_ENV,
            ALLOWED_RELEASE_STEP_ENV,
        )
    )
    return errors


def required_ci_step(
    document: dict, command: str, job: str = REQUIRED_CI_JOB
) -> dict | None:
    """The one step in ``job`` whose whole normalized run is ``command``.

    The single lookup every consumer uses (the gate test and the pytest
    strictness contract), so "the required step" cannot mean two different steps
    in two tests. `required_ci_step_errors()` is the validator; this is its
    locator.
    """
    needle = normalized_step_run({"run": command})
    for step in _job_steps(document, job):
        if normalized_step_run(step) == needle:
            return step
    return None


def narrowing_options(command: str) -> list[str]:
    """Selection-narrowing or config-rewriting pytest options in a command line.

    A full invocation starts with the interpreter (``python -m pytest``), whose
    ``-m`` runs a module and is not pytest's marker selector, so the scan starts
    after the ``pytest`` token when one is present. Bare ``addopts`` text has no
    such prefix and is scanned whole. Attached values count: ``--deselect=x``,
    ``--maxfail=1``, ``-kexpr``, ``-mexpr``, ``-pno:cacheprovider``,
    ``-oaddopts=...`` and ``-cother.ini`` all narrow or rewrite a run just as
    their separated spellings do. The only exception is the exact approved
    config pair: ``-c pyproject.toml`` and ``--confcutdir scripts/tests`` are
    skipped, because naming the reviewed file and cutoff is the gate. A
    different value or an attached spelling is still reported here;
    ``pytest_invocation_errors()`` also rejects a duplicate approved pair.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        return ["<unparseable command>"]
    if "pytest" in tokens:
        tokens = tokens[tokens.index("pytest") + 1:]
    approved = frozenset(REQUIRED_CI_PYTEST_OPTION_PAIRS)
    found: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if index + 1 < len(tokens) and (token, tokens[index + 1]) in approved:
            index += 2
            continue
        if token in NARROWING_OPTIONS:
            found.append(token)
        elif token.startswith("--"):
            name = token.split("=", 1)[0]
            if name in NARROWING_OPTIONS:
                found.append(name)
        else:
            for short in _SHORT_VALUE_OPTIONS:
                if token.startswith(short) and len(token) > len(short):
                    found.append(short)
                    break
        index += 1
    return found


def pytest_invocation_errors(command: str, owner: str = "ci.yml") -> list[str]:
    """The approved invocation must keep its target, flags, and config owner.

    Equality with the workflow step is not enough: if the approved constant
    itself is narrowed to one test file, or gains ``-x``/``--collect-only``, the
    step can still match it exactly. The invocation must also carry exactly one
    ``-c pyproject.toml`` and one ``--confcutdir scripts/tests``, so a competing
    pytest config file or an ancestor/root conftest cannot replace the gate. The
    target must be a real directory containing ``test_*.py`` at validation time,
    so a narrowed target cannot pass because the file happens to exist.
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
    approved = frozenset(REQUIRED_CI_PYTEST_OPTION_PAIRS)
    for option, value in REQUIRED_CI_PYTEST_OPTION_PAIRS:
        occurrences = sum(
            1
            for index in range(len(rest) - 1)
            if (rest[index], rest[index + 1]) == (option, value)
        )
        if occurrences == 0:
            errors.append(
                f"{owner}: approved pytest invocation must pass "
                f"`{option} {value}` to name the one config owner"
            )
        elif occurrences > 1:
            errors.append(
                f"{owner}: approved pytest invocation passes "
                f"`{option} {value}` more than once"
            )
    positional: list[str] = []
    index = 0
    while index < len(rest):
        token = rest[index]
        if index + 1 < len(rest) and (token, rest[index + 1]) in approved:
            index += 2
            continue
        if not token.startswith("-"):
            positional.append(token)
        index += 1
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
    config = ROOT / REQUIRED_CI_PYTEST_CONFIG
    if not config.is_file():
        errors.append(
            f"{owner}: approved pytest config {REQUIRED_CI_PYTEST_CONFIG!r} is not a file"
        )
    conf_cut = ROOT / REQUIRED_CI_PYTEST_CONF_CUT
    if not conf_cut.is_dir():
        errors.append(
            f"{owner}: approved pytest conftest cutoff "
            f"{REQUIRED_CI_PYTEST_CONF_CUT!r} is not a directory"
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


def _needs_names(value: object, owner: str) -> tuple[list[str], list[str]]:
    """Parse one ``needs`` value into job names plus shape errors."""
    if value is None:
        return [], []
    if isinstance(value, str):
        if value:
            return [value], []
        return [], [f"{owner}: `needs` entries must be non-empty job names"]
    if isinstance(value, list):
        names: list[str] = []
        errors: list[str] = []
        for entry in value:
            if isinstance(entry, str) and entry:
                names.append(entry)
            else:
                errors.append(f"{owner}: `needs` entries must be job names")
        return names, errors
    return [], [f"{owner}: `needs` must be a job name or a list of job names"]


def dependency_errors(document: dict, job_document: dict, owner: str) -> list[str]:
    """Every job in the required job's ``needs`` closure must run cleanly.

    A dependency skipped by ``if:``, reduced to zero legs by a matrix, made
    optional by ``continue-on-error`` (a failed job then does not fail the run),
    or replaced by a ``container`` skips or greens the dependent job while the
    workflow run can still conclude success: PR CI would be green with the suite
    never run. The whole closure is walked, so a skip two hops away is caught
    too; a visited set terminates a cycle. Messages name the chain.
    """
    direct, errors = _needs_names(job_document.get("needs"), owner)
    jobs = document.get("jobs") if isinstance(document, dict) else None
    seen: set[str] = set()
    pending: list[tuple[str, tuple[str, ...]]] = [
        (name, (name,)) for name in direct
    ]
    while pending:
        name, chain = pending.pop(0)
        if name in seen:
            continue
        seen.add(name)
        path = " -> ".join(chain)
        target = jobs.get(name) if isinstance(jobs, dict) else None
        if not isinstance(target, dict):
            errors.append(f"{owner}: needs job `{path}` is missing")
            continue
        for key in _REQUIRED_JOB_DISPOSITION_KEYS:
            if key in target:
                errors.append(
                    f"{owner}: needs job `{path}` carries `{key}` and can skip "
                    "the required job"
                )
        children, child_errors = _needs_names(target.get("needs"), owner)
        errors.extend(child_errors)
        for child in children:
            if child not in seen:
                pending.append((child, (*chain, child)))
    return errors


def github_env_errors(
    steps: list[dict],
    owner: str = "ci.yml:python",
    allowed_writes: tuple[str, ...] = (),
) -> list[str]:
    """A prior run must not write an environment file for the later gate step.

    ``allowed_writes`` names exact, normalized lines that a job legitimately
    needs (the release job's resolved commit id). A line is allowed only when
    every GITHUB_ENV/GITHUB_PATH line in that step is one of them; an extra
    append on the same step is still a rewrite of the later environment.
    """
    allowed = {" ".join(line.split()) for line in allowed_writes}
    errors: list[str] = []
    for index, step in enumerate(steps, 1):
        run = step.get("run")
        if not isinstance(run, str):
            continue
        for token in FORBIDDEN_RUN_REFERENCES:
            if token not in run:
                continue
            lines = {
                " ".join(line.split())
                for line in join_continuations(run).split("\n")
                if token in line
            }
            if allowed and lines and lines <= allowed:
                continue
            errors.append(
                f"{owner}: step {index} references {token}; a later step's "
                "environment would change"
            )
    return errors


def _step_errors(
    owner: str,
    step: dict,
    command: str,
    required_env: dict[str, dict[str, str]],
    allowed_env: dict[str, frozenset[str]] | None = None,
) -> list[str]:
    errors: list[str] = []
    for key in _REQUIRED_STEP_DISPOSITION_KEYS:
        if key in step:
            errors.append(f"{owner}: required step `{command}` carries `{key}`")
    if allowed_env is None:
        allowed_env = ALLOWED_STEP_ENV
    errors.extend(
        env_errors(
            f"{owner}:{command}",
            step.get("env"),
            allowed_env.get(command, frozenset()),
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
        needle = normalized_step_run({"run": command})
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
            elif any(_collapsed(run) == _collapsed(needle) for run in runs):
                errors.append(
                    f"{owner}: `{command}` must keep the approved line structure; "
                    "folding, splitting, or re-spacing the body changes what bash "
                    "executes"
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


def required_lock_job_errors(document: dict) -> list[str]:
    """The lock job's required commands and its full shipped step list."""
    errors = required_ci_step_errors(
        document, REQUIRED_LOCK_COMMANDS, job=REQUIRED_LOCK_JOB
    )
    errors.extend(
        _step_list_errors(
            f"ci.yml:{REQUIRED_LOCK_JOB}",
            document,
            REQUIRED_LOCK_JOB,
            REQUIRED_LOCK_STEP_PINS,
        )
    )
    return errors


def required_ci_jobs_errors(document: dict) -> list[str]:
    """Every required CI job in ``REQUIRED_CI_JOBS``, under the same policy."""
    errors: list[str] = []
    for job, commands in REQUIRED_CI_JOBS.items():
        if job == REQUIRED_LOCK_JOB:
            errors.extend(required_lock_job_errors(document))
        else:
            errors.extend(required_ci_step_errors(document, commands, job=job))
    errors.extend(
        _step_list_errors(
            f"ci.yml:{REQUIRED_CI_JOB}",
            document,
            REQUIRED_CI_JOB,
            REQUIRED_PYTHON_STEP_PINS,
        )
    )
    return errors


def release_gate_errors(
    document: dict, owner: str = "docker-publish.yml"
) -> list[str]:
    """The release job's CI gate is a whole invocation in its documented job.

    The release job legitimately carries a job-level ``if``, needs a job with
    its own ``if``, inherits three workflow env values, and resolves the commit
    through one ``GITHUB_ENV`` write. Those are the only allowances: any other
    job disposition, a changed condition, another inherited env key, or a gate
    step that is not exactly the approved command (with only ``GH_TOKEN``) is
    reported. The job's whole step list is pinned too, so an inserted step
    cannot rewrite the verifier the gate calls or the commit it verifies.
    ``release_gate_step_errors()`` owns the step half so ``verifies_ci()`` and
    this document validator cannot disagree.
    """
    jobs = document.get("jobs") if isinstance(document, dict) else None
    release = jobs.get(REQUIRED_RELEASE_JOB) if isinstance(jobs, dict) else None
    if not isinstance(release, dict):
        return [f"{owner}:{REQUIRED_RELEASE_JOB}: required release job is missing"]
    prefix = f"{owner}:{REQUIRED_RELEASE_JOB}"
    errors: list[str] = []
    build = jobs.get(REQUIRED_RELEASE_BUILD_JOB) if isinstance(jobs, dict) else None
    if not isinstance(build, dict):
        errors.append(
            f"{owner}:{REQUIRED_RELEASE_BUILD_JOB}: required build job is missing"
        )
    elif _normalized_expression(build.get("if")) != REQUIRED_RELEASE_BUILD_JOB_IF:
        errors.append(
            f"{owner}:{REQUIRED_RELEASE_BUILD_JOB}: `if` must remain the documented "
            "successful-push-or-dispatch condition"
        )
    if _normalized_expression(release.get("if")) != REQUIRED_RELEASE_JOB_IF:
        errors.append(
            f"{prefix}: `if` must remain the documented automatic-or-manual "
            "release condition"
        )
    needs = release.get("needs")
    needs_names = [needs] if isinstance(needs, str) else needs
    if needs_names != [REQUIRED_RELEASE_NEEDS]:
        errors.append(f"{prefix}: `needs` must be `{REQUIRED_RELEASE_NEEDS}`")
    errors.extend(defaults_errors(owner, document.get("defaults")))
    errors.extend(defaults_errors(prefix, release.get("defaults")))
    for key in _RELEASE_JOB_DISPOSITION_KEYS:
        if key in release:
            errors.append(f"{prefix}: `{key}` can change or skip the required job")
    errors.extend(env_errors(owner, document.get("env"), ALLOWED_RELEASE_WORKFLOW_ENV))
    errors.extend(env_errors(prefix, release.get("env"), ALLOWED_RELEASE_JOB_ENV))

    steps = _job_steps(document, REQUIRED_RELEASE_JOB)
    errors.extend(
        github_env_errors(steps, prefix, ALLOWED_RELEASE_GITHUB_ENV_WRITES)
    )
    errors.extend(
        _step_list_errors(
            prefix, document, REQUIRED_RELEASE_JOB, REQUIRED_RELEASE_STEP_PINS
        )
    )
    runs = [normalized_step_run(step) for step in steps]
    matched = [
        index for index, run in enumerate(runs) if run == REQUIRED_RELEASE_COMMAND
    ]
    if not matched:
        if any(REQUIRED_RELEASE_COMMAND in run for run in runs):
            errors.append(
                f"{prefix}: the release gate must be the whole step "
                f"`{REQUIRED_RELEASE_COMMAND}`; split any wrapper or quoted copy "
                "into its own step so the command cannot be skipped or swallowed"
            )
        elif any(
            _collapsed(run) == _collapsed(REQUIRED_RELEASE_COMMAND) for run in runs
        ):
            errors.append(
                f"{prefix}: the release gate must keep the approved line structure "
                f"`{REQUIRED_RELEASE_COMMAND}`; folding, splitting, or re-spacing the "
                "body changes what bash executes (a one-line guard passes the "
                "verifier to `set` instead of running it)"
            )
        else:
            errors.append(
                f"{prefix}: missing required release gate step "
                f"`{REQUIRED_RELEASE_COMMAND}`"
            )
        return errors
    if len(matched) > 1:
        errors.append(f"{prefix}: the release gate is declared more than once")
    for index in matched:
        errors.extend(release_gate_step_errors(steps[index], prefix))
    return errors
