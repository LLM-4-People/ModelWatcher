"""Workflow contracts: shell safety, pinned actions, permissions, documented gates.

`grep -q` and `head` exit as soon as they have what they need, which closes the
read end. The producer then gets SIGPIPE: curl exits 23 ("Failed writing body"),
so `set -euo pipefail` fails the step even though the assertion matched. Capture
the body with `curl ... -o file` (or into a variable) and grep the file instead.

Actions are pinned to a full commit SHA with a `# vX.Y.Z` comment so a moved tag
cannot change what CI runs; Dependabot updates the SHA and the comment together.
Only the release job may write repository contents. Every CI gate command is
documented in `docs/DEVELOPMENT.md`, so a step added without a doc row fails.
"""

import copy
import re
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from _workflow_contracts import (
    REQUIRED_JOB_TIMEOUTS,
    action_paths,
    creates_release,
    job_timeout_errors,
    local_action_paths,
    pipe_offenders,
    reviewed_job_timeout_errors,
    tag_push_errors,
    unbounded_jobs,
    undocumented_gate_commands,
    uses_errors,
    verifies_ci,
    workflow_paths,
)
from _workflow_invocations import (
    REQUIRED_CI_COMMANDS,
    REQUIRED_CI_PYTEST_COMMAND,
    REQUIRED_RELEASE_COMMAND,
    REQUIRED_RELEASE_STEP_PINS,
    normalized_step_run,
    release_gate_errors,
    required_ci_jobs_errors,
    required_ci_step,
    required_ci_step_errors,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
DEVELOPMENT = ROOT / "docs" / "DEVELOPMENT.md"
CI = WORKFLOW_DIR / "ci.yml"
DOCKER_PUBLISH = WORKFLOW_DIR / "docker-publish.yml"

# A remote reusable workflow cannot carry timeout-minutes and cannot be
# inspected offline, so every remote callee must be named here. The repository
# currently uses none: adding one requires a deliberate entry with its bound.
REMOTE_REUSABLE_WORKFLOW_ALLOWLIST: frozenset[str] = frozenset()


def test_workflows_never_pipe_a_writer_into_an_early_closing_consumer():
    offenders = []
    for path in workflow_paths(ROOT):
        offenders.extend(f"{path.name}: {problem}" for problem in pipe_offenders(path.read_text(encoding="utf-8")))
    assert not offenders, (
        "pipefail + early-closing consumer fails the step after a successful "
        "match (producer dies with SIGPIPE; curl exits 23). Capture the body "
        "with `curl ... -o <file>` and grep the file:\n" + "\n".join(offenders)
    )


def test_codeql_init_uses_the_languages_input():
    """`language:` is silently ignored by codeql-action/init.

    The action documents `languages`. A singular key produced a warning on every
    run and made both matrix jobs auto-detect and analyze every language, so the
    matrix no longer partitioned the work (duplicate analyses, doubled minutes).
    """
    document = yaml.safe_load((WORKFLOW_DIR / "codeql.yml").read_text(encoding="utf-8"))
    steps = [step for job in document["jobs"].values() for step in job["steps"]]
    init_steps = [step for step in steps if "codeql-action/init" in step.get("uses", "")]
    assert init_steps, "codeql.yml has no codeql-action/init step"
    for step in init_steps:
        inputs = step.get("with", {})
        assert "languages" in inputs, "codeql-action/init requires the `languages` input"
        assert "language" not in inputs, (
            "`language` is not a codeql-action/init input (use `languages`); "
            "the action ignores it and auto-detects every language"
        )


# --- action pins and permissions -------------------------------------------


def test_every_action_is_pinned_to_a_full_commit_sha():
    workflows = workflow_paths(ROOT)
    local_actions, reference_errors = local_action_paths(
        ROOT, [(path.name, path.read_text(encoding="utf-8")) for path in workflows]
    )
    assert not reference_errors, (
        "a local action reference the pin gate cannot resolve is a dead step; "
        "it fails at GitHub run time, never at review time:\n"
        + "\n".join(reference_errors)
    )
    # The directory union is the no-reference baseline; the resolver adds every
    # action a workflow actually invokes, wherever the repository keeps it.
    paths = list(dict.fromkeys([*workflows, *action_paths(ROOT), *local_actions]))
    offenders = []
    for path in paths:
        offenders.extend(f"{path.name}: {error}" for error in uses_errors(path.read_text(encoding="utf-8")))
    assert not offenders, (
        "a floating action tag can change what CI runs without a repository "
        "change; pin every action to a 40-hex SHA with a '# vX.Y.Z' comment:\n"
        + "\n".join(offenders)
    )


def test_floating_action_tag_is_rejected_by_the_contract():
    assert uses_errors("      - uses: actions/checkout@v7\n")
    assert uses_errors(
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
    )
    assert not uses_errors(
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
    )
    assert not uses_errors("    uses: ./.github/workflows/ci.yml\n")


def test_flow_style_step_cannot_hide_an_unpinned_action():
    """A flow mapping is a real step; the old line regex never matched it."""
    sha = "3d3c42e5aac5ba805825da76410c181273ba90b1"
    flow = (
        "jobs:\n"
        "  build:\n"
        "    steps:\n"
        "      - {uses: actions/checkout@v7}\n"
    )
    assert uses_errors(flow) == [
        "line 4: actions/checkout@v7 is not a 40-hex commit SHA"
    ]

    pinned_without_comment = (
        "jobs:\n"
        "  build:\n"
        "    steps:\n"
        f"      - {{uses: actions/checkout@{sha}}}\n"
    )
    assert uses_errors(pinned_without_comment) == [
        f"line 4: actions/checkout@{sha} has no '# vX.Y.Z' comment on its line"
    ]

    pinned_with_comment = (
        "jobs:\n"
        "  build:\n"
        "    steps:\n"
        f"      - {{uses: actions/checkout@{sha}}} # v7.0.1\n"
    )
    assert uses_errors(pinned_with_comment) == []


def test_invalid_yaml_is_one_error_instead_of_an_exception():
    errors = uses_errors("jobs: [unclosed\n")
    assert len(errors) == 1
    assert "invalid YAML" in errors[0]


def test_composite_action_flow_style_step_is_scanned(tmp_path):
    action = tmp_path / ".github" / "actions" / "escape" / "action.yml"
    action.parent.mkdir(parents=True)
    action.write_text(
        "name: escape\nruns:\n  using: composite\n  steps:\n"
        "    - {uses: actions/checkout@v7}\n",
        encoding="utf-8",
    )
    assert action_paths(tmp_path) == [action]
    errors = uses_errors(action.read_text(encoding="utf-8"))
    assert errors == ["line 5: actions/checkout@v7 is not a 40-hex commit SHA"]


def test_every_job_has_a_bounded_run_time():
    """GitHub's default job timeout is 360 min.

    `pytest --timeout=60` bounds one test, not `npm ci`, `docker build`, or the
    image-health loop. Both the publish trigger and the host updater gate on a
    CI `success` conclusion, so a wedged job looks like a pending one for up to
    six hours.
    """
    unbounded = []
    for path in workflow_paths(ROOT):
        unbounded.extend(unbounded_jobs(path, REMOTE_REUSABLE_WORKFLOW_ALLOWLIST))
    assert not unbounded, (
        "every job needs a positive timeout-minutes (or a local reusable "
        "callee whose jobs all have one) so a hang fails instead of parking "
        "the deploy gate:\n" + "\n".join(unbounded)
    )


def test_every_job_timeout_is_the_reviewed_budget():
    """A positive timeout is not enough: GitHub's default is 360 minutes.

    The suite is the deploy gate, so a wedged install, lock regeneration,
    Docker build, CodeQL analysis, or publish build must fail within the
    reviewed budget instead of parking the gate for six hours. The
    bounded-run-time test above admits any positive value; this compares every
    job with the one reviewed-budget table. A job missing from the table is an
    error too, so a new job cannot inherit the six-hour default.
    """
    assert reviewed_job_timeout_errors(ROOT) == []


@pytest.mark.parametrize(
    ("workflow", "job"),
    [
        (workflow, job)
        for workflow, jobs in REQUIRED_JOB_TIMEOUTS.items()
        for job in jobs
    ],
)
def test_a_single_wedged_job_budget_is_rejected(workflow, job):
    document = yaml.safe_load((WORKFLOW_DIR / workflow).read_text(encoding="utf-8"))
    mutant = copy.deepcopy(document)
    mutant_value = 360 if REQUIRED_JOB_TIMEOUTS[workflow][job] != 360 else 1
    mutant["jobs"][job]["timeout-minutes"] = mutant_value
    errors = job_timeout_errors(mutant, workflow)
    assert any(
        error.startswith(f"{workflow}:{job}:") and str(mutant_value) in error
        for error in errors
    ), errors


def test_a_multi_job_timeout_mutation_is_rejected(tmp_path):
    """The audit's mutant changed five jobs at once across three workflows."""
    workflows = tmp_path / ".github" / "workflows"
    shutil.copytree(WORKFLOW_DIR, workflows)
    for workflow, jobs in REQUIRED_JOB_TIMEOUTS.items():
        path = workflows / workflow
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job in jobs:
            document["jobs"][job]["timeout-minutes"] = 360
        path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    errors = reviewed_job_timeout_errors(tmp_path)
    for workflow, jobs in REQUIRED_JOB_TIMEOUTS.items():
        for job in jobs:
            assert any(
                error.startswith(f"{workflow}:{job}:") and "360" in error
                for error in errors
            ), (workflow, job, errors)


def test_a_new_job_without_a_reviewed_budget_is_rejected():
    document = yaml.safe_load(CI.read_text(encoding="utf-8"))
    mutant = copy.deepcopy(document)
    mutant["jobs"]["escape"] = {
        "runs-on": "ubuntu-latest", "timeout-minutes": 5, "steps": [],
    }
    errors = job_timeout_errors(mutant, "ci.yml")
    assert "ci.yml:escape: no reviewed timeout budget" in errors, errors


def test_a_reviewed_budget_without_the_job_is_rejected():
    document = yaml.safe_load(CI.read_text(encoding="utf-8"))
    mutant = copy.deepcopy(document)
    del mutant["jobs"]["lock"]
    errors = job_timeout_errors(mutant, "ci.yml")
    assert "ci.yml:lock: reviewed job is missing" in errors, errors


def test_a_workflow_outside_the_reviewed_budget_table_is_rejected(tmp_path):
    workflows = tmp_path / ".github" / "workflows"
    shutil.copytree(WORKFLOW_DIR, workflows)
    (workflows / "escape.yml").write_text(
        "jobs:\n  escape:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n",
        encoding="utf-8",
    )
    assert reviewed_job_timeout_errors(tmp_path) == [
        "escape.yml: no reviewed job-timeout table"
    ]


def test_dependabot_keeps_github_actions_pinned_updates_available():
    """Dependabot updates a SHA pin and its version comment; keep the updater."""
    document = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    ecosystems = {update["package-ecosystem"] for update in document["updates"]}
    assert "github-actions" in ecosystems


def _triggers(document: dict) -> dict:
    """PyYAML parses the `on:` key as the boolean True under YAML 1.1."""
    return document.get("on", document.get(True)) or {}


def test_release_workflow_is_gone_and_nothing_calls_it():
    """One release owner: the publish workflow's release job."""
    assert not (WORKFLOW_DIR / "release.yml").exists()
    for path in workflow_paths(ROOT):
        text = path.read_text(encoding="utf-8")
        assert "release.yml" not in text, f"{path.name} still calls the retired workflow"


def test_exactly_one_job_creates_releases():
    owners = []
    for path in workflow_paths(ROOT):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name, job in (document.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if creates_release(step):
                    owners.append(f"{path.name}:{name}")
    assert owners == ["docker-publish.yml:release"], owners


def _release_gate() -> dict:
    release = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))["jobs"]["release"]
    gates = [step for step in release["steps"] if verifies_ci(step)]
    assert len(gates) == 1, "the release job must carry exactly one CI-verification step"
    return gates[0]


def _guard_body(run: str, condition: str) -> str:
    """The shell body of `if [ <condition> ]; then ... fi` in the gate step."""
    match = re.search(
        rf"if \[ {re.escape(condition)} \]; then\n(?P<body>.*?)\n *fi\b",
        run,
        re.DOTALL,
    )
    assert match, f"no `if [ {condition} ]; then ... exit 1 ... fi` guard"
    return match.group("body")


def test_release_job_reverifies_ci_before_it_creates_the_release():
    """`workflow_run.conclusion` alone cannot gate a manual dispatch.

    It describes only the run that triggered this workflow; a dispatch has no CI
    run behind it, so `release: true` used to mint a version no check had
    passed. The gate must run before the release step on every path, and no
    step-level `if:`/`continue-on-error` may disable it.
    """
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    release = document["jobs"]["release"]
    gate = _release_gate()
    assert "if" not in gate, "a step-level `if:` could skip the gate on one path"
    assert gate.get("continue-on-error") in (None, False)

    steps = release["steps"]
    gate_index = steps.index(gate)
    create_index = next(
        index for index, step in enumerate(steps) if creates_release(step)
    )
    assert gate_index < create_index, (
        "the CI verification must run before the release is created"
    )

    # Both paths still need the image publish; only the gate is added.
    assert release["needs"] == "build-and-push"
    condition = str(release["if"])
    assert "github.event_name == 'workflow_run'" in condition
    assert "github.event.workflow_run.conclusion == 'success'" in condition
    assert "github.event_name == 'workflow_dispatch'" in condition
    assert "github.event.inputs.release == 'true'" in condition


def _release_gate_in(document: dict) -> dict:
    """Locate the gate semantically; fall back to the shipped name."""
    steps = document["jobs"]["release"]["steps"]
    for step in steps:
        if verifies_ci(step):
            return step
    return next(
        step
        for step in steps
        if step.get("name") == "Verify CI passed for this commit"
    )


def _release_step_named(document: dict, name: str) -> dict:
    return next(
        step for step in document["jobs"]["release"]["steps"]
        if step.get("name") == name
    )


def _release_step_shell(document: dict) -> None:
    _release_gate_in(document)["shell"] = 'bash -c "true {0}"'


def _release_comment_only(document: dict) -> None:
    _release_gate_in(document)["run"] = (
        'true # python3 scripts/util/verify_ci.py --mode release --sha "${RESOLVED_SHA}"'
    )


def _release_echo(document: dict) -> None:
    _release_gate_in(document)["run"] = f'echo \'{REQUIRED_RELEASE_COMMAND}\''


def _release_step_if(document: dict) -> None:
    _release_gate_in(document)["if"] = "false"


def _release_step_continue_on_error(document: dict) -> None:
    _release_gate_in(document)["continue-on-error"] = True


def _release_step_uses(document: dict) -> None:
    _release_gate_in(document)["uses"] = "evil/verify@main"


def _release_step_working_directory(document: dict) -> None:
    _release_gate_in(document)["working-directory"] = "/tmp"


def _release_job_defaults_run(document: dict) -> None:
    document["jobs"]["release"]["defaults"] = {"run": {"shell": "bash"}}


def _release_job_continue_on_error(document: dict) -> None:
    document["jobs"]["release"]["continue-on-error"] = True


def _release_job_strategy(document: dict) -> None:
    document["jobs"]["release"]["strategy"] = {
        "matrix": {"os": ["ubuntu-latest"], "exclude": [{"os": "ubuntu-latest"}]}
    }


def _release_job_container(document: dict) -> None:
    document["jobs"]["release"]["container"] = "python:3.13"


def _release_workflow_defaults_run(document: dict) -> None:
    document["defaults"] = {"run": {"shell": 'bash -c "true {0}"'}}


def _release_job_if_weakened(document: dict) -> None:
    document["jobs"]["release"]["if"] = "true"


def _release_build_job_if_weakened(document: dict) -> None:
    document["jobs"]["build-and-push"]["if"] = "true"


def _release_env_extra(document: dict) -> None:
    document["env"]["UNREVIEWED_SWITCH"] = "1"


def _release_github_env_extra(document: dict) -> None:
    step = document["jobs"]["release"]["steps"][1]
    step["run"] = f'{step["run"]}\necho "UNREVIEWED_SWITCH=1" >> "$GITHUB_ENV"'


def _release_resolve_run_altered(document: dict) -> None:
    step = _release_step_named(document, "Resolve the released commit")
    old = 'git rev-parse --verify --quiet "${SOURCE_SHA}^{commit}"'
    assert old in step["run"]
    step["run"] = step["run"].replace(
        old, 'git rev-parse --verify --quiet "HEAD^{commit}"'
    )


def _release_extra_script_rewrite_step(document: dict) -> None:
    steps = document["jobs"]["release"]["steps"]
    steps.insert(
        steps.index(_release_gate_in(document)),
        {
            "name": "Prepare the verifier",
            "run": "printf 'exit 0\\n' > scripts/util/verify_ci.py",
        },
    )


def _release_extra_github_env_step(document: dict) -> None:
    steps = document["jobs"]["release"]["steps"]
    steps.insert(
        steps.index(_release_gate_in(document)),
        {
            "name": "Pin the resolved commit",
            "run": 'echo "RESOLVED_SHA=deadbeef" >> "$GITHUB_ENV"',
        },
    )


def _release_reordered_steps(document: dict) -> None:
    steps = document["jobs"]["release"]["steps"]
    steps[3], steps[4] = steps[4], steps[3]


def _release_missing_step(document: dict) -> None:
    del document["jobs"]["release"]["steps"][3]


def _release_gate_comment_continuation(document: dict) -> None:
    """The W3b bypass: a comment ending in a backslash hides the next command."""
    _release_gate_in(document)["run"] = (
        "set -euo pipefail\n"
        "# harmless \\\n"
        "printf 'exit 0\\n' > scripts/util/verify_ci.py\n"
        'python3 scripts/util/verify_ci.py --mode release --sha "${RESOLVED_SHA}"\n'
    )


def _release_gate_folded(document: dict) -> None:
    """The W3c bypass: folding the guard runs `set` with positional args."""
    _release_gate_in(document)["run"] = " ".join(
        REQUIRED_RELEASE_COMMAND.split()
    )


def _release_resolve_comment_continuation(document: dict) -> None:
    step = _release_step_named(document, "Resolve the released commit")
    step["run"] = (
        str(step["run"])
        + "# harmless \\\n"
        + 'n=GITHUB_; n+=ENV; echo "RESOLVED_SHA=evil" >> "${!n}"\n'
    )


RELEASE_MUTANTS: tuple[tuple[str, Callable[[dict], None], str], ...] = (
    ("step-shell-wrapper", _release_step_shell, "carries `shell`"),
    ("step-comment-only-run", _release_comment_only,
     "missing required release gate step"),
    ("step-echo", _release_echo, "must be the whole step"),
    ("step-if", _release_step_if, "carries `if`"),
    ("step-continue-on-error", _release_step_continue_on_error,
     "carries `continue-on-error`"),
    ("step-uses", _release_step_uses, "carries `uses`"),
    ("step-working-directory", _release_step_working_directory,
     "carries `working-directory`"),
    ("job-defaults-run", _release_job_defaults_run, "`defaults.run`"),
    ("job-continue-on-error", _release_job_continue_on_error,
     "`continue-on-error` can change or skip the required job"),
    ("job-strategy", _release_job_strategy,
     "`strategy` can change or skip the required job"),
    ("job-container", _release_job_container,
     "`container` can change or skip the required job"),
    ("workflow-defaults-run", _release_workflow_defaults_run, "`defaults.run`"),
    ("release-job-if-weakened", _release_job_if_weakened,
     "documented automatic-or-manual release condition"),
    ("build-job-if-weakened", _release_build_job_if_weakened,
     "documented successful-push-or-dispatch condition"),
    ("workflow-env-extra", _release_env_extra, "allowed environment"),
    ("github-env-extra-write", _release_github_env_extra, "GITHUB_ENV"),
    ("resolve-run-altered", _release_resolve_run_altered,
     "`run` does not match the shipped step"),
    ("extra-script-rewrite-step", _release_extra_script_rewrite_step,
     f"the job must have exactly {len(REQUIRED_RELEASE_STEP_PINS)} steps in the shipped order"),
    ("extra-github-env-step", _release_extra_github_env_step,
     f"the job must have exactly {len(REQUIRED_RELEASE_STEP_PINS)} steps in the shipped order"),
    ("reordered-steps", _release_reordered_steps,
     "`name` does not match the shipped step"),
    ("missing-step", _release_missing_step,
     f"the job must have exactly {len(REQUIRED_RELEASE_STEP_PINS)} steps in the shipped order"),
    ("gate-comment-continuation", _release_gate_comment_continuation,
     "`run` does not match the shipped step"),
    ("resolve-comment-continuation", _release_resolve_comment_continuation,
     "`run` does not match the shipped step"),
    ("gate-folded", _release_gate_folded, "line structure"),
)


def test_the_pristine_release_gate_satisfies_the_invocation_contract():
    """The release job's CI gate is a whole invocation, not a substring."""
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    errors = release_gate_errors(document)
    assert errors == [], "\n".join(errors)


def test_an_ordinary_comment_line_does_not_change_the_release_gate():
    """Only a comment that continues into an executed line is dangerous."""
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    gate = _release_gate_in(document)
    gate["run"] = f"# ordinary note\n{gate['run']}"
    assert release_gate_errors(document) == []


_RELEASE_GATE_FOLDED = (
    "run: >-\n"
    "  set -euo pipefail\n"
    '  python3 scripts/util/verify_ci.py --mode release --sha "${RESOLVED_SHA}"\n'
)


def test_a_folded_release_gate_block_is_rejected():
    """`>-` folds the guard and the verifier into one `set` invocation."""
    folded = yaml.safe_load(_RELEASE_GATE_FOLDED)["run"]
    assert folded == " ".join(REQUIRED_RELEASE_COMMAND.split())
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    _release_gate_in(document)["run"] = folded
    errors = release_gate_errors(document)
    assert errors, "a folded release gate left the contract green"
    assert any("line structure" in error for error in errors), errors


def test_a_literal_release_gate_block_is_the_approved_line_sequence():
    """Literal `|-` keeps the guard on its own line and is accepted."""
    literal = yaml.safe_load(
        "run: |-\n"
        "  set -euo pipefail\n"
        '  python3 scripts/util/verify_ci.py --mode release --sha "${RESOLVED_SHA}"\n'
    )["run"]
    assert "\n" in literal
    assert normalized_step_run({"run": literal}) == REQUIRED_RELEASE_COMMAND
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    _release_gate_in(document)["run"] = literal
    assert release_gate_errors(document) == []
    assert (
        normalized_step_run(_release_gate_in(document))
        == REQUIRED_RELEASE_COMMAND
    )


def test_a_re_spaced_release_gate_block_is_rejected_fail_closed():
    """An interior blank line executes but is not the approved sequence.

    The pins compare shell line structure, so a body that adds a blank line is
    rejected rather than silently accepted as a layout variant. Rejection is
    fail-closed: the contract never has to decide whether the extra line is
    inert.
    """
    literal = yaml.safe_load(
        "run: |-\n"
        "  set -euo pipefail\n"
        "\n"
        '  python3 scripts/util/verify_ci.py --mode release --sha "${RESOLVED_SHA}"\n'
    )["run"]
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    _release_gate_in(document)["run"] = literal
    errors = release_gate_errors(document)
    assert errors, "a re-spaced release gate left the contract green"
    assert any("line structure" in error for error in errors), errors


@pytest.mark.parametrize(
    ("label", "mutate", "reason"),
    RELEASE_MUTANTS,
    ids=[label for label, _, _ in RELEASE_MUTANTS],
)
def test_a_disabled_or_rewritten_release_gate_is_rejected(label, mutate, reason):
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    mutate(document)
    errors = release_gate_errors(document)
    assert errors, f"{label} left the release-gate contract green"
    assert any(reason in error for error in errors), (label, errors)


def test_release_gate_is_the_shared_verifier_in_release_mode():
    """One owner: the workflow calls scripts/util/verify_ci.py, not a copy.

    The script's nine API fixtures (and the new API-error case) are exercised in
    test_release_tooling.py, so the queries themselves are tested once where
    they live.
    """
    gate = _release_gate()
    run = str(gate["run"])
    assert "scripts/util/verify_ci.py" in run
    assert "--mode release" in run
    assert '--sha "${RESOLVED_SHA}"' in run
    assert "gh api" not in run and "jq" not in run, (
        "the workflow must not carry a second copy of the API queries"
    )
    assert gate["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"

    script = (ROOT / "scripts" / "util" / "verify_ci.py").read_text(encoding="utf-8")
    for needle in (
        "actions/workflows/ci.yml/runs?head_sha=",
        "/jobs?per_page=100",
        "/check-runs?per_page=100",
        '"github-actions"',
        '"push", "workflow_dispatch"',
        "check_suite",
    ):
        assert needle in script, f"verify_ci.py lost the {needle!r} query/rule"
    assert "run_id" in script and "check_suite_id" in script


def test_build_job_verifies_ci_before_it_can_move_latest():
    """A plain dispatch has no CI run behind it; `latest` still needs the gate."""
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    build = document["jobs"]["build-and-push"]
    assert build["permissions"]["actions"] == "read"
    assert build["permissions"]["checks"] == "read"
    steps = build["steps"]
    gate = next(step for step in steps if step.get("id") == "ci")
    assert "if" not in gate, "the build gate must run on the automatic path too"
    assert gate.get("continue-on-error") in (None, False)
    assert "scripts/util/verify_ci.py" in gate["run"]
    assert "--mode build" in gate["run"]
    assert "--github-output" in gate["run"]

    tags = next(step for step in steps if step.get("id") == "tags")
    assert tags["env"]["CI_VERIFIED"] == "${{ steps.ci.outputs.verified }}"
    assert tags["env"]["CI_REASON"] == "${{ steps.ci.outputs.reason }}"
    assert "CI_VERIFIED" in tags["run"]
    gate_index = steps.index(gate)
    assert gate_index < steps.index(tags), "verification must precede the latest decision"


def test_release_job_holds_only_the_read_permissions_its_queries_need():
    release = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))["jobs"]["release"]
    assert release["permissions"] == {
        "contents": "write",
        "actions": "read",
        "checks": "read",
    }, "the gate needs actions:read and checks:read; nothing else may be widened"


def test_no_workflow_creates_a_release_without_reverifying_ci():
    """The gate is a property of "creates a release", not of one job."""
    owners = []
    for path in workflow_paths(ROOT):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name, job in (document.get("jobs") or {}).items():
            steps = job.get("steps") or []
            creates = [index for index, step in enumerate(steps) if creates_release(step)]
            if not creates:
                continue
            owners.append(f"{path.name}:{name}")
            verifies = [index for index, step in enumerate(steps) if verifies_ci(step)]
            assert verifies and min(verifies) < min(creates), (
                f"{path.name}:{name} creates a release without first verifying CI "
                "for the exact commit"
            )
    assert owners, "no workflow creates releases; the release contract is stale"


def test_publish_triggers_are_ci_completion_and_manual_dispatch_only():
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    triggers = _triggers(document)
    assert set(triggers) == {"workflow_run", "workflow_dispatch"}, triggers
    assert triggers["workflow_run"] == {
        "workflows": ["CI"],
        "types": ["completed"],
        "branches": ["main"],
    }
    build_if = str(document["jobs"]["build-and-push"]["if"])
    assert "workflow_run" in build_if and "workflow_dispatch" in build_if
    assert "event_name == 'workflow_call'" not in build_if
    assert "event_name == 'push'" not in build_if


def test_no_workflow_publishes_or_releases_from_a_tag_push():
    """A tag is an output of the pipeline, never an input that bypasses CI."""
    offenders = []
    for path in workflow_paths(ROOT):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        offenders.extend(tag_push_errors(document, path.name))
    assert not offenders, "\n".join(offenders)


def test_release_job_needs_the_build_and_uses_its_digest():
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    build = document["jobs"]["build-and-push"]
    release = document["jobs"]["release"]
    assert release["needs"] == "build-and-push"
    assert build["outputs"]["digest"] == "${{ steps.build.outputs.digest }}"
    build_step = next(
        step for step in build["steps"]
        if "docker/build-push-action" in str(step.get("uses", ""))
    )
    assert build_step["id"] == "build"
    steps = {step.get("name"): step for step in release["steps"]}
    version = next(step for step in release["steps"] if step.get("id") == "version")
    assert "needs.build-and-push.outputs.digest" in str(version["env"]["DIGEST"])
    assert "--image" in version["run"]
    assert '--commit "${RESOLVED_SHA}"' in version["run"]
    create = steps["Create the GitHub release"]
    assert '--target "${RESOLVED_SHA}"' in create["run"], (
        "the release tag must point at the commit the image was built from"
    )
    assert "--notes-file release-notes.md" in create["run"]
    assert "--latest=" in create["run"]
    assert create["if"] == "steps.version.outputs.skip != 'true'"


def test_release_job_is_bounded_serialized_and_write_scoped():
    release = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))["jobs"]["release"]
    # The exact run-time budget lives in REQUIRED_JOB_TIMEOUTS and is checked by
    # test_every_job_timeout_is_the_reviewed_budget.
    # The exact permission set (including the read scopes the CI gate needs) is
    # owned by test_release_job_holds_only_the_read_permissions_its_queries_need.
    assert release["permissions"]["contents"] == "write"
    assert release["concurrency"] == {"group": "release", "cancel-in-progress": False}
    condition = str(release["if"])
    assert "github.event_name" in condition
    assert "github.event.inputs.release" in condition and "'true'" in condition


def test_manual_dispatch_does_not_release_by_default():
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    release_input = _triggers(document)["workflow_dispatch"]["inputs"]["release"]
    assert release_input == {
        "description": (
            "Create a GitHub release (default-branch commits only; latest still "
            "requires the verified current main-head)"
        ),
        "required": False,
        "default": False,
        "type": "boolean",
    }
    # The build job never consults the release input, so a plain dispatch still
    # publishes the image; only the release job opts in.
    build_if = str(document["jobs"]["build-and-push"]["if"])
    assert "inputs.release" not in build_if


def test_no_manual_release_tag_recipe_remains_in_docs_or_tests():
    # `git fetch --tags` is unrelated; only the retired release option matches.
    needle = re.compile("--" + r"tag(?![\w-])")
    offenders = []
    for path in sorted((ROOT / "docs").glob("**/*.md")):
        if needle.search(path.read_text(encoding="utf-8")):
            offenders.append(path.relative_to(ROOT).as_posix())
    for path in sorted((ROOT / "scripts" / "tests").glob("*.py")):
        if needle.search(path.read_text(encoding="utf-8")):
            offenders.append(path.relative_to(ROOT).as_posix())
    assert not offenders, f"a manual release tag recipe survives in: {offenders}"


# --- CI gates are documented ------------------------------------------------


def test_every_ci_gate_command_is_documented():
    workflows = {path.name: path.read_text(encoding="utf-8") for path in workflow_paths(ROOT)}
    missing = undocumented_gate_commands(workflows, DEVELOPMENT.read_text(encoding="utf-8"))
    assert not missing, (
        "a CI gate is not documented in docs/DEVELOPMENT.md; add it to the CI "
        "table or the verification gate:\n" + "\n".join(missing)
    )
    assert "MW_RELEASE=1" in DEVELOPMENT.read_text(encoding="utf-8")


def test_undocumented_gate_command_is_rejected_by_the_contract():
    docs = "run npm run build:css"
    fabricated = {"ci.yml": "run: python scripts/util/unknown_gate.py"}
    assert undocumented_gate_commands(fabricated, docs) == ["ci.yml: scripts/util/unknown_gate.py"]


# --- required CI gate steps -------------------------------------------------

_CI_PYTHON_FIXTURE = f"""
jobs:
  python:
    steps:
      - name: Lint (ruff)
        run: {REQUIRED_CI_COMMANDS[0]}
      - name: Byte-compile backend
        run: python -m compileall -q backend
      - name: Unit, contract, and invariant tests
        env:
          MW_REQUIRE_NODE: "1"
          MW_RELEASE: "1"
        run: {REQUIRED_CI_PYTEST_COMMAND}
"""

# The suite step's required env, as a YAML step body the inline fixtures append.
_CI_PYTEST_STEP = (
    "      - env:\n"
    '          MW_REQUIRE_NODE: "1"\n'
    '          MW_RELEASE: "1"\n'
    f"        run: {REQUIRED_CI_PYTEST_COMMAND}\n"
)


def test_ci_python_job_keeps_every_required_gate_step():
    """A deleted, disabled, or rewritten required step fails here.

    `required_ci_step_errors` is the one validator: each required gate must be
    the whole normalized `run` of a step that carries no `if`,
    `continue-on-error`, `uses`, `working-directory`, `strategy`, or `shell`,
    in a job with no `if`, `continue-on-error`, `strategy`, or non-empty
    `defaults.run`, and with env at each inherited scope only from its
    allowlist. The executable frontend and release contracts must fail, not
    skip, when the runner lacks Node or the built bundle, so the suite step's
    `MW_REQUIRE_NODE=1` and `MW_RELEASE=1` are part of the same contract.
    """
    document = yaml.safe_load(CI.read_text(encoding="utf-8"))
    errors = required_ci_step_errors(document, REQUIRED_CI_COMMANDS)
    assert not errors, "\n".join(errors)
    assert required_ci_step(document, REQUIRED_CI_PYTEST_COMMAND) is not None


def test_every_required_ci_job_keeps_every_required_gate_step():
    """The per-job table is the owner for both the suite and lock jobs.

    The lock reproducibility job is the only check that requirements.lock was
    regenerated; it must be a guaranteed invocation under the same policy as
    the python suite, not a content-only test.
    """
    document = yaml.safe_load(CI.read_text(encoding="utf-8"))
    errors = required_ci_jobs_errors(document)
    assert not errors, "\n".join(errors)


def test_deleting_a_required_ci_step_is_rejected_by_the_contract():
    document = yaml.safe_load(_CI_PYTHON_FIXTURE)
    assert required_ci_step_errors(document, REQUIRED_CI_COMMANDS) == []

    document["jobs"]["python"]["steps"] = [
        step
        for step in document["jobs"]["python"]["steps"]
        if "ruff" not in str(step.get("run", ""))
    ]
    assert required_ci_step_errors(document, REQUIRED_CI_COMMANDS) == [
        f"ci.yml:python: missing required gate step `{REQUIRED_CI_COMMANDS[0]}`"
    ]


def test_a_wrapped_required_step_is_still_recognized():
    """A shell continuation spells the same command; layout is not the contract."""
    document = yaml.safe_load(
        "jobs:\n"
        "  python:\n"
        "    steps:\n"
        "      - run: |\n"
        "          python -m ruff check --config pyproject.toml \\\n"
        "            backend scripts\n"
        "      - run: python -m compileall -q backend\n"
        + _CI_PYTEST_STEP
    )
    assert required_ci_step_errors(document, REQUIRED_CI_COMMANDS) == []


def test_a_commented_out_required_step_is_not_an_invoked_gate():
    document = yaml.safe_load(
        "jobs:\n"
        "  python:\n"
        "    steps:\n"
        "      - run: |\n"
        f"          # {REQUIRED_CI_COMMANDS[0]}\n"
        "      - run: python -m compileall -q backend\n"
        + _CI_PYTEST_STEP
    )
    assert required_ci_step_errors(document, REQUIRED_CI_COMMANDS) == [
        f"ci.yml:python: missing required gate step `{REQUIRED_CI_COMMANDS[0]}`"
    ]


def test_a_required_command_only_quoted_inside_a_larger_step_is_not_invoked():
    """`echo "python -m ruff ..."` used to satisfy the substring contract."""
    document = yaml.safe_load(
        "jobs:\n"
        "  python:\n"
        "    steps:\n"
        "      - run: |\n"
        f'          echo "{REQUIRED_CI_COMMANDS[0]}"\n'
        "      - run: python -m compileall -q backend\n"
        + _CI_PYTEST_STEP
    )
    errors = required_ci_step_errors(document, REQUIRED_CI_COMMANDS)
    assert len(errors) == 1, errors
    assert REQUIRED_CI_COMMANDS[0] in errors[0]
    assert "whole step" in errors[0]


def _build_push_steps(path: Path) -> list[dict]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [
        step
        for job in document["jobs"].values()
        for step in job.get("steps", [])
        if "docker/build-push-action" in str(step.get("uses", ""))
    ]


def test_docker_build_cache_scopes_are_distinct():
    """Both Docker builds exported into buildx's default gha scope.

    Two workflows sharing one cache scope overwrite each other's layers, so the
    publishing build re-exports what the validation build just wrote. Each build
    keeps its own scope; type and mode stay identical.
    """
    ci_steps = _build_push_steps(CI)
    publish_steps = _build_push_steps(DOCKER_PUBLISH)
    assert len(ci_steps) == 1, "ci.yml must have exactly one build-push step"
    assert len(publish_steps) == 1, "docker-publish.yml must have exactly one build-push step"

    def cache_value(step: dict, key: str) -> tuple[str, str]:
        value = str(step["with"][key])
        match = re.search(r"(?:^|,)scope=([^,]+)", value)
        assert match, f"{key} has no explicit cache scope: {value!r}"
        return match.group(1), value

    ci_from, ci_from_raw = cache_value(ci_steps[0], "cache-from")
    ci_to, ci_to_raw = cache_value(ci_steps[0], "cache-to")
    publish_from, publish_from_raw = cache_value(publish_steps[0], "cache-from")
    publish_to, publish_to_raw = cache_value(publish_steps[0], "cache-to")

    assert ci_from == ci_to == "ci-build"
    assert publish_from == publish_to == "publish"
    assert ci_from != publish_from, "the two builds still share one cache export"

    assert ci_from_raw == "type=gha,scope=ci-build"
    assert ci_to_raw == "type=gha,mode=max,scope=ci-build"
    assert publish_from_raw == "type=gha,scope=publish"
    assert publish_to_raw == "type=gha,mode=max,scope=publish"
