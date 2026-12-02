"""The release pipeline's executable edges: the CI gate and the `latest` step.

`scripts/util/verify_ci.py` is the one commit-scoped CI query set the publish
and release jobs share. The nine API fixtures below are the decisions the old
inline gate carried, so extracting it cannot quietly change an accept/refuse
answer, and the API-error exit is separate from a definite negative.

The tag step is the shell that decides `latest`; it runs against a fake `git`
so an unreachable remote is executable offline (and must fail the run rather
than skip the tag).

Kept in its own module so the older release-tooling and workflow suites stay
under the repository's test-file size cap.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DOCKER_PUBLISH = ROOT / ".github" / "workflows" / "docker-publish.yml"
OCI_LABELS = ROOT / "scripts" / "util" / "docker_oci_labels.sh"
VERIFY_CI = ROOT / "scripts" / "util" / "verify_ci.py"


# ---------------------------------------------------------------------------
# Commit-scoped CI verification: one owner, exercised through its 9 fixtures.
# ---------------------------------------------------------------------------

VERIFY_CI = ROOT / "scripts" / "util" / "verify_ci.py"
CI_SHA = "a" * 40
CI_OTHER = "b" * 40
CI_JOB_NAMES = ("Python tests and lint", "Docker image builds")


def _ci_runs(**overrides) -> list[dict]:
    run = {
        "id": 42,
        "head_sha": CI_SHA,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "run_started_at": "2026-01-01T00:00:00Z",
        "check_suite_id": 777,
    }
    run.update(overrides)
    return [{"workflow_runs": [run]}]


def _ci_runs_newest_of_several() -> list[dict]:
    """Two completed successful runs for one SHA; only the newer one is green.

    The older run's check suite has no successful check runs, so selecting it
    (a ``max`` -> ``min`` edit) is refused rather than silently verified.
    """
    older = {
        "id": 41,
        "head_sha": CI_SHA,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "run_started_at": "2025-12-31T00:00:00Z",
        "check_suite_id": 111,
    }
    newer = {
        "id": 43,
        "head_sha": CI_SHA,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "run_started_at": "2026-01-01T00:00:00Z",
        "check_suite_id": 777,
    }
    return [{"workflow_runs": [older, newer]}]


def _ci_jobs(names=CI_JOB_NAMES, **overrides) -> list[dict]:
    return [{"jobs": [{"name": name, "status": "completed", "conclusion": "success", **overrides} for name in names]}]


def _ci_checks(names=CI_JOB_NAMES, suite=777, app="github-actions", **overrides) -> list[dict]:
    return [{"check_runs": [
        {
            "name": name,
            "status": "completed",
            "conclusion": "success",
            "check_suite": {"id": suite},
            "app": {"slug": app},
            **overrides,
        }
        for name in names
    ]}]


CI_CASES = {
    "happy": (_ci_runs(), _ci_jobs(), _ci_checks(), 0),
    "wrong_sha": (_ci_runs(head_sha=CI_OTHER), _ci_jobs(), _ci_checks(), 1),
    "pull_request_only": (_ci_runs(event="pull_request"), _ci_jobs(), _ci_checks(), 1),
    "skipped_job": (
        _ci_runs(),
        [{"jobs": [
            {"name": CI_JOB_NAMES[0], "status": "completed", "conclusion": "success"},
            {"name": CI_JOB_NAMES[1], "status": "skipped", "conclusion": "skipped"},
        ]}],
        _ci_checks(),
        1,
    ),
    "pending_check": (
        _ci_runs(),
        _ci_jobs(),
        [{"check_runs": [
            {"name": CI_JOB_NAMES[0], "status": "completed", "conclusion": "success",
             "check_suite": {"id": 777}, "app": {"slug": "github-actions"}},
            {"name": CI_JOB_NAMES[1], "status": "in_progress", "conclusion": None,
             "check_suite": {"id": 777}, "app": {"slug": "github-actions"}},
        ]}],
        1,
    ),
    "other_suite": (_ci_runs(), _ci_jobs(), _ci_checks(suite=999), 1),
    "third_party_app": (_ci_runs(), _ci_jobs(), _ci_checks(app="some-ci"), 1),
    "no_jobs": (_ci_runs(), [{"jobs": []}], _ci_checks(), 1),
    "renamed_job": (_ci_runs(), _ci_jobs(("Python tests and lint", "Docker image builds (renamed)")), _ci_checks(), 1),
}


def _run_verify_ci(
    tmp_path: Path,
    runs: list[dict],
    jobs: list[dict],
    checks: list[dict],
    *,
    mode: str = "release",
    gh_fail: bool = False,
    case: str = "case",
) -> tuple[subprocess.CompletedProcess, str]:
    run_dir = tmp_path / case
    run_dir.mkdir()
    for name, payload in (("runs", runs), ("jobs", jobs), ("checks", checks)):
        (run_dir / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    bin_dir = run_dir / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "if os.environ.get('FAKE_CI_FAIL'):\n"
        "    sys.stderr.write('HTTP 502: Bad Gateway\\n'); raise SystemExit(1)\n"
        "url = sys.argv[-1]\n"
        "key = ('runs' if '/actions/workflows/' in url else\n"
        "       'jobs' if '/actions/runs/' in url else 'checks')\n"
        "with open(os.path.join(os.environ['FAKE_CI_DIR'], key + '.json')) as handle:\n"
        "    sys.stdout.write(handle.read())\n",
        encoding="utf-8",
    )
    (bin_dir / "gh").chmod(0o755)
    output = run_dir / "github-output"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_CI_DIR": str(run_dir),
        "FAKE_CI_FAIL": "1" if gh_fail else "",
        "GITHUB_STEP_SUMMARY": str(run_dir / "summary"),
    }
    result = subprocess.run(
        [
            sys.executable, str(VERIFY_CI),
            "--mode", mode,
            "--sha", CI_SHA,
            "--repo", "LLM-4-People/ModelWatcher",
            "--github-output", str(output),
        ],
        env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    return result, output.read_text(encoding="utf-8") if output.exists() else ""


@pytest.mark.parametrize("case", sorted(CI_CASES))
def test_verify_ci_release_mode_matches_the_gate_fixtures(tmp_path, case):
    runs, jobs, checks, expected = CI_CASES[case]
    # Four fixtures expect success; the rest are definite negatives.
    expected_rc = 0 if case == "happy" else expected
    result, _ = _run_verify_ci(
        tmp_path, runs, jobs, checks, mode="release", case=case,
    )
    assert result.returncode == expected_rc, (case, result.stdout, result.stderr)


def test_newest_successful_run_is_selected_when_several_match(tmp_path):
    """A page can hold several runs for one SHA; the newest is the evidence."""
    result, output = _run_verify_ci(
        tmp_path, _ci_runs_newest_of_several(), _ci_jobs(), _ci_checks(),
        mode="release", case="newest",
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "CI run 43" in result.stdout
    assert "CI run 41" not in result.stdout
    assert "verified=true" in output


def test_pytest_timeout_default_is_effective_and_ci_is_stricter(pytestconfig):
    """Removing the repository default (or the plugin) must fail here."""
    assert pytestconfig.pluginmanager.hasplugin("timeout"), (
        "pytest-timeout is mandatory: without it the timeout option is a no-op"
    )
    assert int(pytestconfig.getini("timeout")) == 600
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "--timeout=60" in ci


def test_verify_ci_release_mode_fails_closed_on_an_api_error(tmp_path):
    result, _ = _run_verify_ci(
        tmp_path, _ci_runs(), _ci_jobs(), _ci_checks(), mode="release", gh_fail=True,
    )
    assert result.returncode == 2, result.stderr
    assert "::error::" in result.stdout + result.stderr


def test_verify_ci_build_mode_distinguishes_unverified_from_api_error(tmp_path):
    result, output = _run_verify_ci(tmp_path, _ci_runs(), _ci_jobs(), _ci_checks(), mode="build")
    assert result.returncode == 0
    assert "verified=true" in output

    result, output = _run_verify_ci(
        tmp_path, _ci_runs(head_sha=CI_OTHER), _ci_jobs(), _ci_checks(), mode="build",
        case="unverified",
    )
    assert result.returncode == 1
    assert "verified=false" in output

    result, output = _run_verify_ci(
        tmp_path, _ci_runs(), _ci_jobs(), _ci_checks(), mode="build",
        gh_fail=True, case="api-error",
    )
    assert result.returncode == 2
    assert "verified=false" in output
    assert "reason=api-error" in output


@pytest.mark.parametrize(
    "value",
    (
        "deadbeef",  # a hex branch name or short prefix
        "0123456789abcdef0123456789abcdef0123456",  # 39 characters
        "0123456789abcdef0123456789abcdef012345678",  # 41 characters
        "0123456789abcdef0123456789abcdef0123456g",  # not hex
        "0123456789ABCDEF0123456789abcdef01234567",  # uppercase
    ),
)
def test_oci_labels_refuse_a_value_that_is_not_a_full_commit(tmp_path, value):
    """A false `revision` label is worse than a failed build."""
    env = {
        "PATH": os.environ["PATH"],
        "SOURCE_SHA": value,
        "GITHUB_REPOSITORY": "LLM-4-People/ModelWatcher",
    }
    result = subprocess.run(
        ["bash", str(OCI_LABELS)], env=env, text=True, capture_output=True, check=False
    )
    assert result.returncode == 1, result.stdout
    assert "full 40-character lowercase hex commit id" in result.stderr


def _run_tag_step(
    tmp_path: Path,
    resolved_sha: str,
    main_sha: str,
    ref: str,
    *,
    ci_verified: str = "true",
    ci_reason: str = "",
    lsremote_rc: int = 0,
) -> tuple[subprocess.CompletedProcess, list[str] | None, str]:
    """Run the workflow's real tag-computation shell with a fake `git`."""
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    step = next(
        step for step in document["jobs"]["build-and-push"]["steps"]
        if step.get("id") == "tags"
    )
    run_dir = tmp_path / (
        f"{resolved_sha[:8]}-{ref.replace('/', '_')}-{ci_verified or 'empty'}-{lsremote_rc}"
    )
    run_dir.mkdir(exist_ok=True)
    bin_dir = run_dir / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_git = bin_dir / "git"
    fake_git.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "ls-remote" ]; then\n'
        '  if [ "${FAKE_LSREMOTE_RC}" -ne 0 ]; then exit "${FAKE_LSREMOTE_RC}"; fi\n'
        '  if [ -n "${FAKE_MAIN_SHA}" ]; then\n'
        '    printf \'%s\\t%s\\n\' "${FAKE_MAIN_SHA}" refs/heads/main\n'
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    output = run_dir / "github-output"
    summary = run_dir / "summary"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        "REGISTRY": "ghcr.io",
        "IMAGE_NAME": "LLM-4-People/ModelWatcher",
        "IMAGE_NAME_LOWER": "llm-4-people/modelwatcher",
        "RESOLVED_SHA": resolved_sha,
        "GITHUB_REF": ref,
        "CI_VERIFIED": ci_verified,
        "CI_REASON": ci_reason,
        "FAKE_MAIN_SHA": main_sha,
        "FAKE_LSREMOTE_RC": str(lsremote_rc),
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    tags = None
    if result.returncode == 0:
        text = output.read_text(encoding="utf-8")
        match = re.search(r"tags<<TAGS_EOF\n(.*)\nTAGS_EOF", text, re.DOTALL)
        assert match, text
        tags = match.group(1).splitlines()
    return result, tags, summary.read_text(encoding="utf-8") if summary.exists() else ""


def test_latest_only_moves_for_the_current_main_head(tmp_path):
    """A stale, unverified, or unreadable run must never move `latest`."""
    source = "a" * 40
    result, tags, _ = _run_tag_step(tmp_path, source, source, "refs/heads/main")
    assert result.returncode == 0, result.stderr
    assert f"ghcr.io/llm-4-people/modelwatcher:sha-{source}" in tags
    assert "ghcr.io/llm-4-people/modelwatcher:latest" in tags

    older = "b" * 40
    result, tags, _ = _run_tag_step(tmp_path, older, source, "refs/heads/main")
    assert result.returncode == 0, result.stderr
    assert f"ghcr.io/llm-4-people/modelwatcher:sha-{older}" in tags
    assert "llm-4-people/modelwatcher:latest" not in tags, (
        "an older SHA dispatched on main must publish its sha only"
    )

    result, tags, _ = _run_tag_step(tmp_path, source, source, "refs/heads/feature")
    assert result.returncode == 0, result.stderr
    assert "ghcr.io/llm-4-people/modelwatcher:latest" not in tags, (
        "only refs/heads/main may move latest"
    )

    # A dispatch at the current head whose CI is red/running: no latest.
    result, tags, summary = _run_tag_step(
        tmp_path, source, source, "refs/heads/main",
        ci_verified="false", ci_reason="no completed successful CI run",
    )
    assert result.returncode == 0, result.stderr
    assert f"ghcr.io/llm-4-people/modelwatcher:sha-{source}" in tags
    assert "ghcr.io/llm-4-people/modelwatcher:latest" not in tags
    assert "::notice::" in result.stdout
    assert "not verified" in summary

    # An API error leaves the output field empty: still no latest.
    result, tags, summary = _run_tag_step(
        tmp_path, source, source, "refs/heads/main",
        ci_verified="", ci_reason="api-error",
    )
    assert result.returncode == 0, result.stderr
    assert "ghcr.io/llm-4-people/modelwatcher:latest" not in tags
    assert "::notice::" in result.stdout
    assert "not verified" in summary

    # Verified at the head: latest moves.
    result, tags, summary = _run_tag_step(
        tmp_path, source, source, "refs/heads/main",
        ci_verified="true", ci_reason="CI run 42",
    )
    assert result.returncode == 0, result.stderr
    assert "ghcr.io/llm-4-people/modelwatcher:latest" in tags
    assert "Publishing" in summary


def test_ls_remote_failure_fails_the_run_instead_of_skipping_latest(tmp_path):
    """rc != 0 is "cannot tell", not "the ref is absent": the run must go red.

    A green run that silently skipped `latest` left followers behind while a
    release still claimed the newer digest. Only rc 0 with empty output is the
    genuinely absent ref, and that still publishes the sha- image.
    """
    source = "a" * 40
    result, tags, _ = _run_tag_step(
        tmp_path, source, source, "refs/heads/main", lsremote_rc=1,
    )
    assert result.returncode != 0
    assert tags is None, "a failed head query must not publish a tag set"
    assert "::error::git ls-remote failed" in result.stdout + result.stderr

    result, tags, _ = _run_tag_step(
        tmp_path, source, "", "refs/heads/main",
    )
    assert result.returncode == 0, result.stderr
    assert tags == [f"ghcr.io/llm-4-people/modelwatcher:sha-{source}"], tags
    assert "ref absent" in result.stdout


def _workflow_step(job_name: str, step_name: str) -> dict:
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    return next(
        step for step in document["jobs"][job_name]["steps"]
        if step.get("name") == step_name
    )


def test_a_dispatched_sha_must_be_a_full_commit_id(tmp_path):
    """A hex branch name would become a false sha- tag and revision label."""
    step = _workflow_step("build-and-push", "Validate the dispatched commit")
    assert "workflow_dispatch" in step["if"]
    for value, expected in (
        ("deadbeef", 1),
        ("0123456789abcdef0123456789abcdef0123456", 1),
        ("0123456789abcdef0123456789abcdef01234567", 0),
    ):
        env = {**os.environ, "INPUT_SHA": value}
        result = subprocess.run(
            ["bash", "-c", step["run"]],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        assert result.returncode == expected, (value, result.stdout, result.stderr)
        if expected:
            assert "full 40-character lowercase hex commit id" in result.stdout


def test_every_artifact_names_the_commit_checkout_resolved():
    """One commit id: image tag, OCI label, CI query, release target."""
    document = yaml.safe_load(DOCKER_PUBLISH.read_text(encoding="utf-8"))
    build_steps = document["jobs"]["build-and-push"]["steps"]
    names = [step.get("name") for step in build_steps]
    resolve = names.index("Resolve the built commit")
    resolve_step = build_steps[resolve]
    assert resolve > names.index("Checkout")
    assert resolve_step["id"] == "commit"
    assert 'resolved="$(git rev-parse HEAD)"' in resolve_step["run"]
    assert "RESOLVED_SHA=${resolved}" in resolve_step["run"]
    assert "sha=${resolved}" in resolve_step["run"]
    assert resolve < names.index("Verify CI passed for this commit")
    assert resolve < names.index("Compute image tags")
    assert resolve < names.index("Compute OCI image labels")

    tags = next(step for step in build_steps if step.get("id") == "tags")
    assert "sha-${RESOLVED_SHA}" in tags["run"]
    assert "${SOURCE_SHA}" not in tags["run"]
    oci = next(step for step in build_steps if step.get("id") == "oci")
    # The `env` context cannot read a GITHUB_ENV write, so the label step must
    # take the explicit output; `env.RESOLVED_SHA` would fall back to
    # docker_oci_labels.sh's GITHUB_SHA and mislabel a ref dispatch.
    assert oci["env"]["SOURCE_SHA"] == "${{ steps.commit.outputs.sha }}"

    release_steps = document["jobs"]["release"]["steps"]
    release_names = [step.get("name") for step in release_steps]
    release_resolve = release_names.index("Resolve the released commit")
    assert release_resolve > release_names.index("Checkout")
    assert release_resolve < release_names.index("Verify CI passed for this commit")
    for name in (
        "Verify CI passed for this commit",
        "Compute the next version and release notes",
        "Determine whether this is the newest release",
        "Create the GitHub release",
    ):
        run = str(release_steps[release_names.index(name)]["run"])
        assert "${SOURCE_SHA}" not in run, f"{name} still names the requested ref"
        assert "${RESOLVED_SHA}" in run, name


def test_concurrency_comments_describe_pending_cancellation():
    """`cancel-in-progress: false` protects only the in-progress run."""
    text = DOCKER_PUBLISH.read_text(encoding="utf-8")
    assert "cancels a *pending* run" in text
    assert "queued rather than cancelled" not in text
    assert "Queue release jobs" not in text
    document = yaml.safe_load(text)
    assert document["concurrency"]["cancel-in-progress"] is False
    release = document["jobs"]["release"]
    assert release["concurrency"]["cancel-in-progress"] is False
