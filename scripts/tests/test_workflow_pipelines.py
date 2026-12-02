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

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
DEVELOPMENT = ROOT / "docs" / "DEVELOPMENT.md"
CI = WORKFLOW_DIR / "ci.yml"
DOCKER_PUBLISH = WORKFLOW_DIR / "docker-publish.yml"

# `curl ... | anything` - the consumer may close early. `curl ... -o file` has
# no pipe and is the supported form.
CURL_INTO_PIPE = re.compile(r"\bcurl\b.*\|")
# Any early-closing consumer in a pipeline, whoever the producer is.
EARLY_CLOSING_CONSUMER = re.compile(r"\|\s*(?:grep\s+-q|head)\b")


def test_workflows_never_pipe_a_writer_into_an_early_closing_consumer():
    offenders = []
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if CURL_INTO_PIPE.search(line) or EARLY_CLOSING_CONSUMER.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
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

USES_LINE = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)(?:\s+#\s*(\S.*))?\s*$")
PINNED = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
LOCAL_ACTION = ("./",)


def _uses_errors(text: str) -> list[str]:
    errors = []
    for lineno, line in enumerate(text.splitlines(), 1):
        match = USES_LINE.match(line)
        if not match:
            continue
        value, comment = match.groups()
        if value.startswith(LOCAL_ACTION):
            continue
        if not PINNED.fullmatch(value):
            errors.append(f"line {lineno}: {value} is not a 40-hex commit SHA")
        elif not comment or not re.match(r"v\d+\.\d+\.\d+", comment):
            errors.append(f"line {lineno}: {value} has no '# vX.Y.Z' comment")
    return errors


def test_every_action_is_pinned_to_a_full_commit_sha():
    offenders = []
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        offenders.extend(f"{path.name}: {error}" for error in _uses_errors(path.read_text(encoding="utf-8")))
    assert not offenders, (
        "a floating action tag can change what CI runs without a repository "
        "change; pin every action to a 40-hex SHA with a '# vX.Y.Z' comment:\n"
        + "\n".join(offenders)
    )


def test_floating_action_tag_is_rejected_by_the_contract():
    assert _uses_errors("      - uses: actions/checkout@v7\n")
    assert _uses_errors(
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
    )
    assert not _uses_errors(
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
    )
    assert not _uses_errors("    uses: ./.github/workflows/ci.yml\n")


def _unbounded_jobs(path: Path, seen: frozenset[Path] = frozenset()) -> list[str]:
    """Jobs with neither a timeout nor a fully bounded local reusable callee.

    A job that calls a reusable workflow accepts only name/uses/with/secrets/
    strategy/needs/if/concurrency/permissions, so `timeout-minutes` is invalid
    there. Its bound is the called workflow's own jobs, which must each carry
    one; the call is checked recursively instead of skipped.
    """
    path = path.resolve()
    if path in seen:
        return [f"{path.name}: recursive reusable-workflow call"]
    seen = seen | {path}
    unbounded: list[str] = []
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for name, job in (document.get("jobs") or {}).items():
        timeout = job.get("timeout-minutes")
        if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0:
            continue
        target = job.get("uses")
        if isinstance(target, str) and target.startswith("./.github/workflows/"):
            called = (ROOT / target).resolve()
            if called.is_file():
                unbounded.extend(_unbounded_jobs(called, seen))
                continue
        if isinstance(target, str) and not target.startswith("./"):
            # A remote reusable workflow cannot be inspected offline; its owner
            # sets the timeouts on the jobs that actually run.
            continue
        unbounded.append(f"{path.name}:{name}")
    return unbounded


def test_every_job_has_a_bounded_run_time():
    """GitHub's default job timeout is 360 min.

    `pytest --timeout=60` bounds one test, not `npm ci`, `docker build`, or the
    image-health loop. Both the publish trigger and the host updater gate on a
    CI `success` conclusion, so a wedged job looks like a pending one for up to
    six hours.
    """
    unbounded = []
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        unbounded.extend(_unbounded_jobs(path))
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


def test_only_the_release_job_may_write_contents():
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        workflow_permissions = document.get("permissions") or {}
        assert workflow_permissions.get("contents") != "write", (
            f"{path.name}: workflow-level contents: write is not least privilege"
        )
        for name, job in (document.get("jobs") or {}).items():
            permissions = job.get("permissions") or {}
            if permissions.get("contents") == "write":
                assert path.name == "docker-publish.yml" and name == "release", (
                    f"{path.name}:{name} must not write repository contents"
                )
    publish = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    assert publish["jobs"]["release"]["permissions"]["contents"] == "write"
    assert publish["jobs"]["build-and-push"]["permissions"]["packages"] == "write"


def test_release_workflow_is_gone_and_nothing_calls_it():
    """One release owner: the publish workflow's release job."""
    assert not (WORKFLOW_DIR / "release.yml").exists()
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        assert "release.yml" not in text, f"{path.name} still calls the retired workflow"


RELEASE_CREATE_MARKERS = (
    "softprops/action-gh-release",
    "actions/create-release",
)


def _creates_release(step: dict) -> bool:
    return "gh release create" in str(step.get("run", "")) or any(
        marker in str(step.get("uses", "")) for marker in RELEASE_CREATE_MARKERS
    )


def _verifies_ci(step: dict) -> bool:
    """The commit-scoped CI re-verification the release gate must carry."""
    run = str(step.get("run", ""))
    return "scripts/util/verify_ci.py" in run and "--mode release" in run


def test_exactly_one_job_creates_releases():
    owners = []
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name, job in (document.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if _creates_release(step):
                    owners.append(f"{path.name}:{name}")
    assert owners == ["docker-publish.yml:release"], owners


def _release_gate() -> dict:
    release = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))["jobs"]["release"]
    gates = [step for step in release["steps"] if _verifies_ci(step)]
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


def _one_line(run: str) -> str:
    """Join backslash continuations so one command is one searchable line."""
    return re.sub(r"\\\s*\n\s*", " ", run)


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
        index for index, step in enumerate(steps) if _creates_release(step)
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
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name, job in (document.get("jobs") or {}).items():
            steps = job.get("steps") or []
            creates = [index for index, step in enumerate(steps) if _creates_release(step)]
            if not creates:
                continue
            owners.append(f"{path.name}:{name}")
            verifies = [index for index, step in enumerate(steps) if _verifies_ci(step)]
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
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        triggers = _triggers(document)
        assert "workflow_call" not in triggers, f"{path.name} still exposes workflow_call"
        for name, trigger in triggers.items():
            if name == "push" and isinstance(trigger, dict):
                assert "tags" not in trigger, f"{path.name} publishes from a tag push"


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
        "description": "Create a GitHub release for the built commit",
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

GATE_SCRIPT = re.compile(r"scripts/(?:util|tests)/[\w./-]+\.(?:py|sh)")
# Commands with no script path that still gate a workflow. The docs text is
# normalized for the two spellings the tree uses (`python`/`python3`).
GATE_COMMANDS = (
    "scripts/tests/",
    "npm run build:css",
    "node --check",
    "python -m pytest",
    "ruff check",
    "python -m compileall",
    "tests/perf-test.mjs",
    "tests/stress-ui.mjs",
)


def _normalize(text: str) -> str:
    return text.replace("python3 -m", "python -m")


def undocumented_gate_commands(workflows: dict[str, str], docs: str) -> list[str]:
    """Gate commands present in a workflow but absent from the development doc."""
    haystack = _normalize(docs)
    missing = []
    for name, text in workflows.items():
        for script in sorted(set(GATE_SCRIPT.findall(text))):
            if script not in haystack:
                missing.append(f"{name}: {script}")
        for command in GATE_COMMANDS:
            if command in _normalize(text) and command not in haystack:
                missing.append(f"{name}: {command}")
    return missing


def test_every_ci_gate_command_is_documented():
    workflows = {path.name: path.read_text(encoding="utf-8") for path in WORKFLOW_DIR.glob("*.yml")}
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
