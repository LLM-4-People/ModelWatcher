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

import re
from pathlib import Path

import yaml
from _workflow_contracts import (
    action_paths,
    creates_release,
    local_action_paths,
    pipe_offenders,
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
    assert release["timeout-minutes"] == 10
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
            "Create a GitHub release (latest still requires a verified current main head)"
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
        run: python -m ruff check backend scripts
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


def test_deleting_a_required_ci_step_is_rejected_by_the_contract():
    document = yaml.safe_load(_CI_PYTHON_FIXTURE)
    assert required_ci_step_errors(document, REQUIRED_CI_COMMANDS) == []

    document["jobs"]["python"]["steps"] = [
        step
        for step in document["jobs"]["python"]["steps"]
        if "ruff" not in str(step.get("run", ""))
    ]
    assert required_ci_step_errors(document, REQUIRED_CI_COMMANDS) == [
        "ci.yml:python: missing required gate step `python -m ruff check backend scripts`"
    ]


def test_a_wrapped_required_step_is_still_recognized():
    """A shell continuation spells the same command; layout is not the contract."""
    document = yaml.safe_load(
        "jobs:\n"
        "  python:\n"
        "    steps:\n"
        "      - run: |\n"
        "          python -m ruff check backend \\\n"
        "            scripts\n"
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
        "          # python -m ruff check backend scripts\n"
        "      - run: python -m compileall -q backend\n"
        + _CI_PYTEST_STEP
    )
    assert required_ci_step_errors(document, REQUIRED_CI_COMMANDS) == [
        "ci.yml:python: missing required gate step `python -m ruff check backend scripts`"
    ]


def test_a_required_command_only_quoted_inside_a_larger_step_is_not_invoked():
    """`echo "python -m ruff ..."` used to satisfy the substring contract."""
    document = yaml.safe_load(
        "jobs:\n"
        "  python:\n"
        "    steps:\n"
        "      - run: |\n"
        '          echo "python -m ruff check backend scripts"\n'
        "      - run: python -m compileall -q backend\n"
        + _CI_PYTEST_STEP
    )
    errors = required_ci_step_errors(document, REQUIRED_CI_COMMANDS)
    assert len(errors) == 1, errors
    assert "python -m ruff check backend scripts" in errors[0]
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
