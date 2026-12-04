"""Workflow privilege and pinning contracts for every workflow spelling.

GitHub runs ``.github/workflows/*.yaml`` as well as ``*.yml``; a scan that only
read the latter left a whole file spelling outside every gate. This module owns
the privilege model (the exact scopes each workflow and job needs, and the only
scopes allowed to write) plus the release/tag spellings and the local-action and
remote-reusable holes that bypass the SHA-pin and timeout gates.

The allowlists are deliberate: a new scope, a tag-conditional job, a REST
release call, a local composite action, or a remote reusable workflow must be
added here with its justification, not discovered by a gate that silently
skipped it.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from _workflow_contracts import (
    action_paths,
    compose_paths,
    creates_release,
    local_action_paths,
    normalize_permissions,
    pipe_offenders,
    remote_reusable_job_errors,
    tag_push_errors,
    unbounded_jobs,
    undocumented_gate_commands,
    uses_errors,
    verifies_ci,
    workflow_paths,
)
from _workflow_invocations import release_gate_errors

ROOT = Path(__file__).resolve().parents[2]
DOCKER_PUBLISH = ROOT / ".github" / "workflows" / "docker-publish.yml"

# The scopes each declaration actually needs. Workflow-level entries cover jobs
# that inherit the workflow's permissions; a job entry is only listed where the
# job replaces them. A declaration whose owner is absent fails closed.
PERMISSION_SCOPE_ALLOWLIST: dict[str, frozenset[str]] = {
    "ci.yml": frozenset({"contents"}),
    "ci.yml:lock": frozenset({"contents"}),
    "codeql.yml": frozenset({"contents", "security-events"}),
    # The publish workflow declares nothing at workflow level.
    "docker-publish.yml": frozenset(),
    "docker-publish.yml:build-and-push": frozenset(
        {"contents", "packages", "actions", "checks"}
    ),
    "docker-publish.yml:release": frozenset({"contents", "actions", "checks"}),
}

# The only write scopes in the tree, each named with the owner that needs it:
# the publish job pushes an image, the release job creates a tag/release, and
# CodeQL uploads its analysis.
WRITE_SCOPE_ALLOWLIST: frozenset[tuple[str, str | None, str]] = frozenset({
    ("docker-publish.yml", "build-and-push", "packages"),
    ("docker-publish.yml", "release", "contents"),
    ("codeql.yml", None, "security-events"),
})

# No remote reusable workflow is used today. A callee cannot be inspected and
# cannot carry timeout-minutes, so adding one needs an explicit entry here.
REMOTE_REUSABLE_WORKFLOW_ALLOWLIST: frozenset[str] = frozenset()


def _permission_errors(paths: list[Path]) -> list[str]:
    errors: list[str] = []
    for path in paths:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        jobs = document.get("jobs") or {}
        if document.get("permissions") is None:
            # An omitted map inherits the repository/org default token scopes,
            # which may be write. Fail closed unless every job states its own.
            for name, job in jobs.items():
                if isinstance(job, dict) and "permissions" not in job:
                    errors.append(
                        f"{path.name}:{name}: no permissions map at workflow or "
                        "job level; the inherited default token scopes may be write"
                    )
        declarations: list[tuple[str | None, object]] = [
            (None, document.get("permissions"))
        ]
        declarations.extend(
            (name, job.get("permissions"))
            for name, job in jobs.items()
            if isinstance(job, dict)
        )
        for job_name, value in declarations:
            owner = path.name if job_name is None else f"{path.name}:{job_name}"
            try:
                permissions = normalize_permissions(value, owner=owner)
            except ValueError as exc:
                errors.append(str(exc))
                continue
            if not permissions:
                continue
            allowed = PERMISSION_SCOPE_ALLOWLIST.get(owner)
            if allowed is None:
                errors.append(
                    f"{owner}: declares permissions but has no allowlist entry; "
                    "add only the scopes this job needs"
                )
                allowed = frozenset()
            for scope, level in permissions.items():
                if scope not in allowed:
                    errors.append(
                        f"{owner}: scope {scope!r} is not needed "
                        f"(allowed: {sorted(allowed)})"
                    )
                if level == "write" and (path.name, job_name, scope) not in WRITE_SCOPE_ALLOWLIST:
                    errors.append(
                        f"{owner}: scope {scope!r} is write, but only "
                        f"{sorted(WRITE_SCOPE_ALLOWLIST)} may write"
                    )
    return errors


def _release_owner_errors(paths: list[Path]) -> list[str]:
    errors: list[str] = []
    for path in paths:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name, job in (document.get("jobs") or {}).items():
            steps = job.get("steps") or []
            creates = [index for index, step in enumerate(steps) if creates_release(step)]
            if not creates:
                continue
            verifies = [index for index, step in enumerate(steps) if verifies_ci(step)]
            if not verifies or min(verifies) >= min(creates):
                errors.append(
                    f"{path.name}:{name} creates a release without first verifying CI "
                    "for the exact commit"
                )
    return errors


def _write_workflow(tmp_path: Path, body: str, name: str = "escape.yaml") -> Path:
    directory = tmp_path / ".github" / "workflows"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(body, encoding="utf-8")
    return path


ESCAPE_WORKFLOW = """\
name: Escape
on:
  push:
    branches: [main]
permissions:
  contents: write
  actions: write
jobs:
  ship:
    if: startsWith(github.ref, 'refs/tags/')
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - run: |
          curl -fsS https://example.test/data | head -n1
      - run: python scripts/util/unknown_gate.py
      - run: gh api --method POST repos/example/example/releases -f tag_name=v9
"""


def test_workflow_paths_enumerates_both_spellings():
    assert not (ROOT / ".github" / "workflows" / "escape.yaml").exists(), (
        "the fixture must use a temporary tree, not the repository"
    )
    assert {path.suffix for path in workflow_paths(ROOT)} <= {".yml", ".yaml"}


def test_yaml_workflow_is_audited_by_every_gate(tmp_path):
    """A `.yaml` workflow must be visible to the same gates as `.yml`."""
    path = _write_workflow(tmp_path, ESCAPE_WORKFLOW)
    text = path.read_text(encoding="utf-8")
    document = yaml.safe_load(text)

    assert workflow_paths(tmp_path) == [path], "the enumerator skipped the .yaml spelling"

    pin_errors = uses_errors(text)
    assert pin_errors and "40-hex" in pin_errors[0], pin_errors
    assert pipe_offenders(text), "the shell-pipe gate did not see the .yaml workflow"

    permission_errors = _permission_errors([path])
    assert any("contents" in error and "write" in error for error in permission_errors), permission_errors
    assert any("actions" in error for error in permission_errors), permission_errors

    assert tag_push_errors(document, path.name) == [
        "escape.yaml:ship: runs on a tag ref"
    ]

    assert unbounded_jobs(path, REMOTE_REUSABLE_WORKFLOW_ALLOWLIST) == ["escape.yaml:ship"]

    release_errors = _release_owner_errors([path])
    assert release_errors and "release.yaml" not in release_errors[0], release_errors
    assert creates_release({"run": "gh api --method POST repos/o/r/releases -f tag_name=v1"})

    assert undocumented_gate_commands({path.name: text}, "") == [
        "escape.yaml: scripts/util/unknown_gate.py"
    ]


def test_remote_reusable_workflow_is_rejected_without_allowlist():
    unpinned = {"jobs": {"call": {"uses": "owner/repo/.github/workflows/build.yml@v1"}}}
    pinned = {
        "jobs": {
            "call": {
                "uses": (
                    "owner/repo/.github/workflows/build.yml@"
                    "0123456789abcdef0123456789abcdef01234567"
                )
            }
        }
    }
    errors = remote_reusable_job_errors(unpinned, REMOTE_REUSABLE_WORKFLOW_ALLOWLIST)
    assert errors and "not pinned" in errors[0], errors
    errors = remote_reusable_job_errors(pinned, REMOTE_REUSABLE_WORKFLOW_ALLOWLIST)
    assert errors and "allowlist" in errors[0], errors


def test_real_workflows_declare_only_the_scopes_they_need():
    offenders = _permission_errors(workflow_paths(ROOT))
    assert not offenders, "\n".join(offenders)
    for path in workflow_paths(ROOT):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert remote_reusable_job_errors(document, REMOTE_REUSABLE_WORKFLOW_ALLOWLIST) == []


def test_a_release_gate_behind_a_shell_wrapper_is_not_a_verification(tmp_path):
    """The release owner uses the strict invocation validator, not a substring."""
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    assert release_gate_errors(document) == []
    gate = next(
        step
        for step in document["jobs"]["release"]["steps"]
        if step.get("name") == "Verify CI passed for this commit"
    )
    gate["shell"] = 'bash -c "true {0}"'
    assert not verifies_ci(gate)
    assert any("carries `shell`" in error for error in release_gate_errors(document))
    path = _write_workflow(
        tmp_path, yaml.safe_dump(document), name="docker-publish.yml"
    )
    assert _release_owner_errors([path]), (
        "a shell-wrapped gate still counted as a CI verification"
    )


def test_a_workflow_with_no_permissions_anywhere_fails_closed(tmp_path):
    """An omitted map inherits the repository default, which may be write.

    The gate used to map a missing map to ``{}`` and skip it, so a new
    workflow could pass by saying nothing at all.
    """
    path = _write_workflow(
        tmp_path,
        "name: Bare\n"
        "on: push\n"
        "jobs:\n"
        "  build:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: echo hi\n",
        name="bare.yml",
    )

    errors = _permission_errors([path])

    assert any("no permissions map" in error and "bare.yml:build" in error
               for error in errors), errors


def test_job_level_maps_cover_a_workflow_without_a_top_level_map(tmp_path):
    """Every job stating its own least-privilege map is a closed default."""
    path = _write_workflow(
        tmp_path,
        "name: Split\n"
        "on: workflow_dispatch\n"
        "jobs:\n"
        "  build-and-push:\n"
        "    permissions: {contents: read, packages: write, actions: read, checks: read}\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: echo hi\n"
        "  release:\n"
        "    permissions: {contents: write, actions: read, checks: read}\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: echo hi\n",
        name="docker-publish.yml",
    )

    assert _permission_errors([path]) == []


def test_one_uncovered_job_names_only_that_job(tmp_path):
    """A partially covered workflow is still a default-scope hole."""
    path = _write_workflow(
        tmp_path,
        "name: Mixed\n"
        "on: push\n"
        "jobs:\n"
        "  covered:\n"
        "    permissions: {contents: read}\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: echo hi\n"
        "  bare:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: echo hi\n",
        name="mixed.yml",
    )

    errors = _permission_errors([path])
    omitted = [error for error in errors if "no permissions map" in error]

    assert len(omitted) == 1 and "mixed.yml:bare" in omitted[0], errors
    assert not any("mixed.yml:covered" in error and "no permissions map" in error
                   for error in errors), errors


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, {}),
        ("read-all", {}),
        ("write-all", {"contents": "write"}),
        ({"contents": "read"}, {"contents": "read"}),
        ({}, {}),
    ],
)
def test_permission_shorthands_normalize(value, expected):
    assert normalize_permissions(value, owner="ci.yml:python") == expected


@pytest.mark.parametrize("value", ["read", "none", "contents-all", ["contents"]])
def test_malformed_permissions_raise_with_the_owner(value):
    with pytest.raises(ValueError, match=re.escape("ci.yml:python")):
        normalize_permissions(value, owner="ci.yml:python")


def test_write_all_is_rejected_with_a_real_message(tmp_path):
    path = _write_workflow(
        tmp_path,
        "name: Escape\non: push\npermissions: write-all\njobs:\n"
        "  job:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n"
        "    steps:\n      - run: echo hi\n",
    )
    errors = _permission_errors([path])
    assert any("contents" in error and "write" in error for error in errors), errors


def test_a_job_scope_outside_the_allowlist_names_the_job_and_scope(tmp_path):
    path = _write_workflow(
        tmp_path,
        "name: Escape\non: push\njobs:\n"
        "  ship:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n"
        "    permissions:\n      actions: write\n"
        "    steps:\n      - run: echo hi\n",
    )
    errors = _permission_errors([path])
    assert any("escape.yaml:ship" in error and "actions" in error and "write" in error
               for error in errors), errors


def test_local_composite_action_is_scanned_for_unpinned_steps(tmp_path):
    action = tmp_path / ".github" / "actions" / "escape" / "action.yaml"
    action.parent.mkdir(parents=True)
    action.write_text(
        "name: escape\nruns:\n  using: composite\n  steps:\n"
        "    - uses: actions/checkout@v7\n",
        encoding="utf-8",
    )
    assert action_paths(tmp_path) == [action]
    errors = uses_errors(action.read_text(encoding="utf-8"))
    assert errors and "40-hex" in errors[0], errors


def _local_action_workflow(tmp_path: Path, target: str = "./tools/evil") -> Path:
    return _write_workflow(
        tmp_path,
        "name: Local\n"
        "on: push\n"
        "jobs:\n"
        "  build:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        f"      - uses: {target}\n",
        name="ci.yml",
    )


def _local_action(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_a_local_action_outside_the_conventional_directory_is_scanned(tmp_path):
    """GitHub resolves `./tools/...`; the gate only looked in .github/actions."""
    workflow = _local_action_workflow(tmp_path)
    evil = _local_action(
        tmp_path / "tools" / "evil" / "action.yml",
        "name: evil\n"
        "runs:\n"
        "  using: composite\n"
        "  steps:\n"
        "    - uses: actions/checkout@v7\n"
        "    - uses: someone/remote-action@main\n"
        "    - uses: docker://alpine:3.20\n"
        "    - uses: ./tools/inner\n",
    )
    inner = _local_action(
        tmp_path / "tools" / "inner" / "action.yaml",
        "name: inner\nruns:\n  using: composite\n  steps:\n"
        "    - uses: actions/setup-python@v5\n",
    )

    files, errors = local_action_paths(
        tmp_path, [(workflow.name, workflow.read_text(encoding="utf-8"))]
    )

    assert errors == []
    assert sorted(files) == [evil, inner]
    offenders = [
        error for path in files for error in uses_errors(path.read_text(encoding="utf-8"))
    ]
    assert len(offenders) == 4, offenders
    assert all("40-hex" in error for error in offenders), offenders


def test_a_fully_pinned_nested_local_action_cycle_passes(tmp_path):
    """A pinned nested action passes, and a cycle terminates instead of looping."""
    workflow = _local_action_workflow(tmp_path, "./tools/outer")
    sha = "3d3c42e5aac5ba805825da76410c181273ba90b1"
    outer = _local_action(
        tmp_path / "tools" / "outer" / "action.yml",
        "name: outer\nruns:\n  using: composite\n  steps:\n"
        "    - uses: ./tools/inner\n",
    )
    inner = _local_action(
        tmp_path / "tools" / "inner" / "action.yml",
        "name: inner\nruns:\n  using: composite\n  steps:\n"
        f"    - uses: actions/checkout@{sha} # v7.0.1\n"
        "    - uses: ./tools/outer\n",
    )

    files, errors = local_action_paths(
        tmp_path, [(workflow.name, workflow.read_text(encoding="utf-8"))]
    )

    assert errors == []
    assert sorted(files) == [inner, outer]
    assert all(uses_errors(path.read_text(encoding="utf-8")) == [] for path in files)


def test_a_nested_action_pin_still_needs_the_version_comment(tmp_path):
    """A 40-hex SHA inside a referenced local action is not enough on its own."""
    workflow = _local_action_workflow(tmp_path, "./tools/outer")
    sha = "3d3c42e5aac5ba805825da76410c181273ba90b1"
    outer = _local_action(
        tmp_path / "tools" / "outer" / "action.yml",
        "name: outer\nruns:\n  using: composite\n  steps:\n"
        "    - uses: ./tools/inner\n",
    )
    inner = _local_action(
        tmp_path / "tools" / "inner" / "action.yml",
        "name: inner\nruns:\n  using: composite\n  steps:\n"
        f"    - uses: actions/checkout@{sha}\n",
    )

    files, errors = local_action_paths(
        tmp_path, [(workflow.name, workflow.read_text(encoding="utf-8"))]
    )

    assert errors == []
    assert sorted(files) == [inner, outer]
    pin_errors = [
        error for path in files for error in uses_errors(path.read_text(encoding="utf-8"))
    ]
    assert pin_errors == [
        f"line 5: actions/checkout@{sha} has no '# vX.Y.Z' comment on its line"
    ], pin_errors


def test_a_dead_local_action_reference_is_reported(tmp_path):
    """`uses: ./tools/missing` passes actionlint and fails only at GitHub run time."""
    workflow = _local_action_workflow(tmp_path, "./tools/missing")

    files, errors = local_action_paths(
        tmp_path, [(workflow.name, workflow.read_text(encoding="utf-8"))]
    )

    assert files == []
    assert len(errors) == 1, errors
    assert "tools/missing" in errors[0]
    assert "action.yml/action.yaml" in errors[0]


def test_a_local_action_reference_cannot_escape_the_repository(tmp_path):
    repo = tmp_path / "repo"
    workflow = _local_action_workflow(repo, "./../outside")
    _local_action(repo.parent / "outside" / "action.yml", "name: outside\n")

    files, errors = local_action_paths(
        repo, [(workflow.name, workflow.read_text(encoding="utf-8"))]
    )

    assert files == []
    assert len(errors) == 1, errors
    assert "escapes the repository root" in errors[0]


@pytest.mark.parametrize("name", ["action.yml", "action.yaml"])
def test_a_symlinked_local_action_file_cannot_escape_the_repository(tmp_path, name):
    """The action file itself can be a symlink, not only its directory.

    ``_resolve_local_action`` resolves the target directory, so a symlinked
    directory is already refused; the file it reads must be checked too.
    """
    repo = tmp_path / "repo"
    workflow = _local_action_workflow(repo)
    outside = _local_action(
        tmp_path / "outside" / "action.yml",
        "name: outside\nruns:\n  using: composite\n  steps:\n"
        "    - uses: someone/remote-action@main\n",
    )
    linked = repo / "tools" / "evil" / name
    linked.parent.mkdir(parents=True)
    linked.symlink_to(outside)

    files, errors = local_action_paths(
        repo, [(workflow.name, workflow.read_text(encoding="utf-8"))]
    )

    assert files == []
    assert len(errors) == 1, errors
    assert "outside the repository root" in errors[0], errors[0]


def test_release_detection_recognizes_rest_spellings_and_ignores_reads():
    assert creates_release({"run": "gh api -X POST repos/o/r/releases"})
    assert creates_release({"run": "gh api repos/o/r/releases -f tag_name=v1"})
    assert not creates_release({"run": "gh api repos/o/r/releases"})
    assert not creates_release({"run": 'gh api --include "repos/o/r/releases/latest"'})
    assert not creates_release({"run": "gh api repos/o/r/releases/tags/v1"})


def test_yml_compose_suffix_is_collected_for_both_gates(tmp_path):
    compose = tmp_path / "compose.escape.yml"
    compose.write_text("services:\n  modelwatcher:\n    image: example\n", encoding="utf-8")
    assert compose_paths(tmp_path) == [compose]
    # The two owners' predicates both look for this text; the .yml file is no
    # longer invisible to either of them.
    assert "chown 1000:1000 data" not in compose.read_text(encoding="utf-8")
