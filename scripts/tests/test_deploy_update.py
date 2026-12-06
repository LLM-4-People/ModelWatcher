"""Contract tests for scripts/deploy/update.sh and install.sh.

The shared harness builds a real temporary git origin + clone and installs fake
docker/curl/git/sudo/systemd/chown stubs, so every mutating decision is asserted
from recorded argv. No test touches the real daemon, systemd, or service.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest
import yaml
from _deploy_harness import (
    INSTALL,
    ROOT,
    UPDATE,
    calls,
    env,
    failure_fields,
    failure_record,
    head,
    ilog,
    install,
    make_world,
    marker,
    mutating,
    popen_update,
    push,
    run_update,
    tag_state,
    write_compose,
)

IMAGE = "ghcr.io/llm-4-people/modelwatcher:latest"
DIGEST_A = f"{IMAGE}@sha256:aaa"
DIGEST_B = f"{IMAGE}@sha256:bbb"
A_IMAGE_ID = "sha256:" + "a" * 64
B_IMAGE_ID = "sha256:" + "b" * 64
DIGEST_C = f"{IMAGE}@sha256:ccc"
OCI_REVISION = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture()
def world(tmp_path: Path):
    return make_world(tmp_path)


def _image(**overrides) -> dict:
    base = {
        "MW_MODE": "image", "MW_BRANCH": "-",
        "FAKE_IMAGES": IMAGE, "FAKE_CONTAINER_IMAGE": IMAGE,
    }
    base.update(overrides)
    return base


def _no_stop_up_tag(call_list: list[str]) -> bool:
    return not any(re.search(r" (stop|up|tag)( |$)", f" {c} ") for c in call_list)


def _rollback_record(world) -> Path:
    return Path(world["env"]["MW_STATE_FILE"] + ".rollback")


def _marker_record(path: Path) -> Path:
    return Path(str(path) + ".rollback")


def _assert_marker_refused_before_docker(world, result, needle: str) -> None:
    assert result.returncode == 2, result.stderr
    assert needle in result.stderr
    assert calls(world) == [], calls(world)
    assert not any(" stop " in f" {c} " for c in calls(world))


def _first_image_deploy(world, digest: str = DIGEST_A, **overrides) -> str:
    args = {
        "FAKE_DIGEST": digest, "FAKE_IMAGES": digest,
        "FAKE_CONTAINER_IMAGE": digest, "FAKE_IMAGE_ID": "", "FAKE_CONTAINER_ID": "",
    }
    args.update(overrides)
    result = run_update(world, **_image(**args))
    assert result.returncode == 0, result.stderr
    return marker(world).read_text().strip()


@pytest.mark.parametrize("script", [UPDATE, INSTALL])
def test_scripts_parse_and_are_strict(script: Path):
    result = subprocess.run(
        ["bash", "-n", str(script)], text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "set -euo pipefail" in script.read_text().splitlines()


def test_install_help_lists_the_contract():
    result = subprocess.run(
        ["bash", str(INSTALL), "--help"], text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr
    for flag in (
        "--compose-file", "--project", "--service", "--mode", "--interval",
        "--health-url", "--github-repo", "--no-ci-gate", "--no-first-run",
        "--uninstall", "--schedule", "--log",
    ):
        assert flag in result.stdout
    assert "systemd (default) or cron" in result.stdout
    assert "no sudo" in result.stdout
    assert "whole minutes" in result.stdout
    assert "update.log" in result.stdout


def test_update_scrubs_git_stderr_urls(world):
    query_token = "s3cr3t-query-token"
    path_token = "private-path-token"
    stderr = (
        "fatal: unable to access "
        f"'https://user:{query_token}@nonexistent.invalid/{path_token}/repo.git"
        f"?token={query_token}': SSL certificate problem"
    )

    result = run_update(world, FAKE_GIT_STDERR=stderr)

    assert result.returncode == 1, result.stderr
    combined = result.stdout + result.stderr
    assert query_token not in combined
    assert path_token not in combined
    assert "https://nonexistent.invalid" in result.stderr
    assert "git fetch origin/main failed" in result.stderr
    assert "fatal: unable to access" in result.stderr


def test_update_requires_repo():
    result = subprocess.run(
        ["bash", str(UPDATE)], env={"PATH": os.environ["PATH"]},
        text=True, capture_output=True, check=False,
    )
    assert result.returncode != 0 and "MW_REPO is required" in result.stderr


def test_first_run_builds_then_fast_forwards_a_new_commit(world):
    result = run_update(world)
    assert result.returncode == 0, result.stderr
    calls_ = [c for c in calls(world) if " config --quiet" not in c]
    assert any(" build " in f" {c} " for c in calls_), calls_
    assert any(" stop -t 60 " in f" {c} " for c in calls_), calls_
    assert any(" up -d --no-deps --pull never --wait " in f" {c} " for c in calls_), calls_
    assert marker(world).read_text().strip() == head(world)
    new_rev = push(world, "two\n", "two")
    result = run_update(world)
    assert result.returncode == 0, result.stderr
    assert (world["repo"] / "app.txt").read_text() == "two\n"
    assert head(world) == new_rev
    assert marker(world).read_text().strip() == new_rev


def test_second_run_is_a_noop_but_a_dirty_tree_is_refused(world):
    assert run_update(world).returncode == 0
    before = len(calls(world))
    result = run_update(world)
    assert result.returncode == 0, result.stderr
    assert "already deployed" in result.stdout
    assert not mutating(calls(world)[before:])
    (world["repo"] / "app.txt").write_text("local edit\n")
    before = len(calls(world))
    result = run_update(world)
    assert result.returncode == 1
    assert "tracked files are modified" in result.stderr
    assert "already deployed" not in result.stdout
    assert not mutating(calls(world)[before:])


def test_marker_match_with_a_running_container_stays_fast(world):
    """The equal-identity fast path still requires a service to be running."""
    assert run_update(world).returncode == 0
    before = len(calls(world))
    result = run_update(world)
    assert result.returncode == 0, result.stderr
    assert "already deployed" in result.stdout
    assert _no_stop_up_tag(calls(world)[before:])
    assert not any(" build " in f" {c} " for c in calls(world)[before:])


def test_marker_match_with_a_removed_container_recreates_it(world):
    """A marker equality alone must not hide a missing container forever."""
    assert run_update(world).returncode == 0
    deployed = marker(world).read_text().strip()
    before = len(calls(world))
    result = run_update(world, FAKE_CONTAINER_ID="", FAKE_IMAGE_ID="")
    assert result.returncode == 0, result.stderr
    assert "is not running; recreating" in result.stdout
    calls_ = calls(world)[before:]
    assert sum(1 for c in calls_ if " up " in f" {c} ") == 1, calls_
    assert marker(world).read_text().strip() == deployed


def test_diverged_local_commit_is_refused(world):
    assert run_update(world).returncode == 0
    deployed = marker(world).read_text().strip()
    (world["repo"] / "app.txt").write_text("local\n")
    subprocess.run(["git", "commit", "-am", "local"], cwd=world["repo"], check=True,
                   text=True, capture_output=True)
    before = len(calls(world))
    result = run_update(world)
    assert result.returncode == 1
    assert "is not an ancestor" in result.stderr and "refusing to update" in result.stderr
    assert mutating(calls(world)[before:]) == []
    assert marker(world).read_text().strip() == deployed


def test_marker_matches_but_head_behind_recovers(world):
    assert run_update(world).returncode == 0
    older = head(world)
    new_rev = push(world, "two\n", "two")
    assert run_update(world).returncode == 0
    subprocess.run(["git", "reset", "--hard", older], cwd=world["repo"],
                   check=True, text=True, capture_output=True)
    before = len(calls(world))
    result = run_update(world)
    assert result.returncode == 0, result.stderr
    assert head(world) == new_rev
    assert any(" build " in f" {c} " for c in calls(world)[before:])
    assert marker(world).read_text().strip() == new_rev


def test_failed_build_is_retried_on_the_next_tick(world):
    result = run_update(world, FAKE_DOCKER_FAIL_BUILD="1")
    assert result.returncode == 1 and "build failed" in result.stderr
    assert not marker(world).exists()
    assert not any(" stop " in f" {c} " for c in calls(world))
    result = run_update(world)
    assert result.returncode == 0, result.stderr
    assert "retrying deployment" in result.stdout and marker(world).exists()


def test_dirty_tree_is_checked_before_the_ci_gate(world):
    push(world, "two\n", "two")
    (world["repo"] / "app.txt").write_text("local edit\n")
    result = run_update(
        world, MW_REQUIRE_CI="1", MW_GITHUB_REPO="owner/repo",
        FAKE_CI_JSON='{"workflow_runs":[{"conclusion":"failure"}]}',
    )
    assert result.returncode == 1
    assert "tracked files are modified" in result.stderr
    assert "waiting for the next tick" not in result.stdout
    assert calls(world, "curl_log") == []


def test_untracked_overwrite_fails_loudly_and_keeps_marker(world):
    assert run_update(world).returncode == 0
    deployed = marker(world).read_text().strip()
    new_rev = push(world, "origin\n", "add", name="newfile.txt")
    (world["repo"] / "newfile.txt").write_text("untracked local\n")
    before = len(calls(world))
    result = run_update(world)
    assert result.returncode == 1
    assert "fast-forward" in result.stderr and "refusing to deploy" in result.stderr
    assert (world["repo"] / "newfile.txt").read_text() == "untracked local\n"
    assert head(world) != new_rev
    assert marker(world).read_text().strip() == deployed
    assert not any(" build " in f" {c} " for c in calls(world)[before:])


def test_dry_run_is_pure_and_does_not_fetch(world):
    result = run_update(world, MW_DRY_RUN="1")
    assert result.returncode == 0, result.stderr
    assert "dry-run complete" in result.stdout
    assert not marker(world).exists()
    calls_ = calls(world)
    assert any(" config --quiet" in c for c in calls_), calls_
    assert mutating(calls_) == [], calls_
    assert any(line.startswith("DRY-RUN: docker compose") for line in result.stdout.splitlines())
    assert run_update(world).returncode == 0
    deployed = marker(world).read_text().strip()
    push(world, "two\n", "two")
    ref, head_ = head(world, "origin/main"), head(world)
    result = run_update(world, MW_DRY_RUN="1")
    assert result.returncode == 0, result.stderr
    assert head(world, "origin/main") == ref and head(world) == head_
    assert "already deployed" in result.stdout
    assert marker(world).read_text().strip() == deployed


@pytest.mark.parametrize(
    ("images", "container_image"),
    [
        ("testproj-modelwatcher", "testproj-modelwatcher"),
        ("sidecar-image\ntestproj-modelwatcher", "testproj-modelwatcher"),
    ],
)
def test_rollback_uses_the_service_image(world, images, container_image):
    assert run_update(world).returncode == 0
    deployed = marker(world).read_text().strip()
    push(world, "two\n", "two")
    before = len(calls(world))
    result = run_update(
        world, FAKE_IMAGES=images, FAKE_CONTAINER_IMAGE=container_image,
        FAKE_UP_FAIL_TIMES="1",
    )
    assert result.returncode == 1 and "start failed" in result.stderr
    calls_ = calls(world)[before:]
    assert "tag sha256:0123456789abcdef testproj-modelwatcher:rollback" in calls_
    assert "tag testproj-modelwatcher:rollback testproj-modelwatcher" in calls_
    assert not any("sidecar-image" in c for c in calls_ if " tag " in f" {c} "), calls_
    assert sum(1 for c in calls_ if " up " in f" {c} ") == 2
    assert marker(world).read_text().strip() == deployed


@pytest.mark.parametrize(
    ("prior", "fail_times", "needle", "expected_ups"),
    [
        (False, "1", "no rollback image available", 1),
        (True, "99", "rollback also failed", 2),
    ],
)
def test_failed_start_without_a_usable_rollback(world, prior, fail_times, needle, expected_ups):
    deployed = ""
    if prior:
        assert run_update(world).returncode == 0
        deployed = marker(world).read_text().strip()
    push(world, "two\n", "two")
    before = len(calls(world))
    extra = {} if prior else {"FAKE_IMAGE_ID": "", "FAKE_CONTAINER_ID": ""}
    result = run_update(world, FAKE_UP_FAIL_TIMES=fail_times, **extra)
    assert result.returncode == 1 and needle in result.stderr
    assert sum(1 for c in calls(world)[before:] if " up " in f" {c} ") == expected_ups
    if prior:
        assert marker(world).read_text().strip() == deployed
    else:
        assert not marker(world).exists()


def test_stop_failure_warns_and_start_continues(world):
    result = run_update(world, FAKE_DOCKER_FAIL_STOP="1")
    assert result.returncode == 0, result.stderr
    assert "WARNING: stop failed" in result.stderr
    assert any(" up " in f" {c} " for c in calls(world))
    assert marker(world).read_text().strip() == head(world)


def test_health_url_credential_never_reaches_logs_or_the_failure_record(world):
    """The functional URL still drives curl; only its origin is reported."""
    secret = "s3cr3t-health"
    url = f"https://user:{secret}@health.test/livez?token={secret}"
    image = _image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B, FAKE_CONTAINER_IMAGE=DIGEST_B,
    )

    dry = run_update(world, **image, MW_HEALTH_URL=url, MW_DRY_RUN="1")
    assert dry.returncode == 0, dry.stderr
    assert secret not in dry.stdout + dry.stderr
    assert "DRY-RUN: would check https://health.test" in dry.stdout

    failed = run_update(world, **image, MW_HEALTH_URL=url, FAKE_HEALTH_FAIL="1")
    assert failed.returncode == 1, failed.stderr
    combined = failed.stdout + failed.stderr
    assert secret not in combined
    assert "https://health.test" in failed.stderr
    fields = failure_fields(failure_record(world))
    assert secret not in fields["last_error"]
    assert fields["last_error"].startswith("health check failed at https://health.test")
    # The authenticated/pathed URL is still what the health request sends.
    assert any(url in line for line in ilog(world, "curl.log"))


@pytest.mark.parametrize("prior_image", [True, False])
def test_health_failure_never_writes_the_marker(world, prior_image):
    deployed = ""
    extra = {"FAKE_IMAGE_ID": "", "FAKE_CONTAINER_ID": ""} if not prior_image else {}
    if prior_image:
        assert run_update(world).returncode == 0
        deployed = marker(world).read_text().strip()
    push(world, "two\n", "two")
    before = len(calls(world))
    result = run_update(
        world, MW_HEALTH_URL="http://127.0.0.1:9/livez", FAKE_HEALTH_FAIL="1", **extra
    )
    assert result.returncode == 1 and "health check failed" in result.stderr
    calls_ = calls(world)[before:]
    if prior_image:
        assert "tag testproj-modelwatcher:rollback testproj-modelwatcher" in calls_
        assert sum(1 for c in calls_ if " up " in f" {c} ") == 2
        assert marker(world).read_text().strip() == deployed
    else:
        assert "no rollback image available" in result.stderr
        assert sum(1 for c in calls_ if " up " in f" {c} ") == 1
        assert not marker(world).exists()


def test_compose_preflight_failure_precedes_git_mutation(world):
    push(world, "two\n", "two")
    ref, head_ = head(world, "origin/main"), head(world)
    result = run_update(world, FAKE_COMPOSE_BAD="1")
    assert result.returncode == 1
    assert "compose file does not resolve" in result.stderr
    assert head(world, "origin/main") == ref and head(world) == head_
    assert not any(" build " in f" {c} " for c in calls(world))
    assert not marker(world).exists()


def test_lock_refuses_a_symlink_then_serializes_two_ticks(world):
    victim = world["tmp"] / "victim.txt"
    victim.write_text("IMPORTANT DATA\n")
    lock = world["tmp"] / "symlink.lock"
    os.symlink(victim, lock)
    result = run_update(world, MW_LOCK_FILE=str(lock))
    assert result.returncode == 2 and "symlinked lock file" in result.stderr
    assert victim.read_text() == "IMPORTANT DATA\n"
    assert not marker(world).exists()
    assert not any(" build " in f" {c} " for c in calls(world))
    started = world["tmp"] / "build.started"
    first = popen_update(world, FAKE_BUILD_STARTED=str(started), FAKE_BUILD_SLEEP="3")
    deadline = time.monotonic() + 10
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert started.exists(), "the first tick never reached the build"
    second = run_update(world)
    assert second.returncode == 0, second.stderr
    assert "another update is already running; skipping" in second.stdout
    _, stderr = first.communicate(timeout=30)
    assert first.returncode == 0, stderr
    assert marker(world).exists()


def test_marker_preflight_refuses_a_symlink_before_a_failing_deploy(world):
    """A symlinked marker is refused before docker, not read into the record."""
    victim = world["tmp"] / "marker-target.txt"
    victim.write_text("TARGET-SECRET-LINE\n")
    os.symlink(victim, marker(world))

    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_CONTAINER_ID="container-prior",
        FAKE_IMAGE_ID="sha256:0123456789abcdef", FAKE_UP_FAIL_TIMES="1",
    ))

    _assert_marker_refused_before_docker(
        world, result, "refusing symlinked deploy marker"
    )
    assert marker(world).is_symlink()
    assert victim.read_text() == "TARGET-SECRET-LINE\n"
    assert "TARGET-SECRET-LINE" not in result.stdout + result.stderr
    assert not _marker_record(marker(world)).exists()


def test_marker_preflight_refuses_a_directory_before_any_docker(world):
    marker(world).mkdir()
    args = _image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=DIGEST_A,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_CONTAINER_ID="", FAKE_IMAGE_ID="",
    )
    result = run_update(world, **args)
    _assert_marker_refused_before_docker(
        world, result, "deploy marker path is not a regular file"
    )
    assert "modelwatcher-update: deployed " not in result.stdout
    assert marker(world).is_dir()
    assert list(marker(world).iterdir()) == []

    # A second tick is refused identically: no repeat stop/start loop and no
    # temp file moved inside the directory.
    again = run_update(world, **args)
    assert again.returncode == 2
    assert calls(world) == []
    assert list(marker(world).iterdir()) == []


def test_marker_preflight_refuses_a_fifo_without_blocking(world):
    if not hasattr(os, "mkfifo"):
        pytest.skip("mkfifo is required")
    os.mkfifo(marker(world))
    try:
        result = subprocess.run(
            ["bash", str(UPDATE)],
            env=env(world, **_image(FAKE_DIGEST=DIGEST_A)),
            text=True, capture_output=True, check=False, timeout=10,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("the updater blocked on a FIFO deploy marker")
    _assert_marker_refused_before_docker(
        world, result, "deploy marker path is not a regular file"
    )
    assert stat.S_ISFIFO(marker(world).stat().st_mode)


@pytest.mark.parametrize("kind", ["missing", "unwritable"])
def test_marker_preflight_refuses_an_unusable_parent(world, kind):
    if kind == "missing":
        parent = world["tmp"] / "absent-marker-dir"
        state = parent / "deployed"
        needle = "deploy marker directory does not exist"
        restore = None
    else:
        if not hasattr(os, "geteuid") or os.geteuid() == 0:
            pytest.skip("root bypasses directory write permissions")
        parent = world["tmp"] / "readonly-marker-dir"
        parent.mkdir()
        parent.chmod(0o555)
        state = parent / "deployed"
        needle = "deploy marker directory is not writable"
        restore = parent
    try:
        result = run_update(
            world,
            **_image(FAKE_DIGEST=DIGEST_A, FAKE_CONTAINER_ID="", FAKE_IMAGE_ID=""),
            MW_STATE_FILE=str(state),
        )
        _assert_marker_refused_before_docker(world, result, needle)
        assert str(parent) in result.stderr
        assert str(state) in result.stderr
        assert not state.exists()
        assert not _marker_record(state).exists()
    finally:
        if restore is not None:
            restore.chmod(0o755)


def _install_mv_logger(world) -> Path:
    real_mv = shutil.which("mv")
    assert real_mv, "mv is required"
    log = world["tmp"] / "mv.log"
    stub = world["tmp"] / "bin" / "mv"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
        f"exec {shlex.quote(real_mv)} \"$@\"\n"
    )
    stub.chmod(0o755)
    return log


def test_marker_preflight_happy_path_writes_and_moves_the_marker_once(world):
    mv_log = _install_mv_logger(world)
    args = _image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=DIGEST_A,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_CONTAINER_ID="", FAKE_IMAGE_ID="",
    )
    first = run_update(world, **args)
    assert first.returncode == 0, first.stderr
    assert marker(world).read_text().strip() == DIGEST_A
    moves = [
        line for line in mv_log.read_text().splitlines()
        if line.split()[-1] == str(marker(world))
    ]
    assert len(moves) == 1, moves
    assert not _marker_record(marker(world)).exists()
    assert not list(marker(world).parent.glob(marker(world).name + ".*"))

    # The unchanged tick takes the already-deployed path and does not rewrite it.
    # The container that the first tick started is running now.
    second = run_update(world, **{**args, "FAKE_CONTAINER_ID": "container123"})
    assert second.returncode == 0, second.stderr
    assert "already deployed" in second.stdout
    moves = [
        line for line in mv_log.read_text().splitlines()
        if line.split()[-1] == str(marker(world))
    ]
    assert len(moves) == 1, moves


def test_marker_preflight_is_the_gate_before_the_first_stop(world):
    """Negative control: the same deploy stops only once the marker path is valid."""
    marker(world).mkdir()
    args = _image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=DIGEST_A,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_CONTAINER_ID="", FAKE_IMAGE_ID="",
    )
    blocked = run_update(world, **args)
    _assert_marker_refused_before_docker(
        world, blocked, "deploy marker path is not a regular file"
    )
    assert not any(" stop " in f" {c} " for c in calls(world))

    marker(world).rmdir()
    allowed = run_update(world, **args)
    assert allowed.returncode == 0, allowed.stderr
    assert sum(1 for c in calls(world) if " stop " in f" {c} ") == 1
    assert marker(world).read_text().strip() == DIGEST_A


def test_default_paths_and_relative_repo_resolve_once(world):
    result = run_update(world, MW_LOCK_FILE="", MW_STATE_FILE="")
    assert result.returncode == 0, result.stderr
    assert (world["repo"] / ".git" / "modelwatcher-update.lock").exists()
    default_marker = world["repo"] / ".git" / "modelwatcher-update.deployed"
    assert default_marker.read_text().strip() == head(world)
    default_marker.unlink()
    result = subprocess.run(
        ["bash", str(UPDATE)], cwd=world["tmp"],
        env=env(world, MW_REPO="repo", MW_COMPOSE_FILE="deploy/compose.yml",
                MW_LOCK_FILE="", MW_STATE_FILE=""),
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert default_marker.read_text().strip() == head(world)
    assert not (world["repo"] / "repo").exists()


@pytest.mark.parametrize(
    "conclusion",
    ["cancelled", "failure", "timed_out", "neutral", "skipped", "action_required"],
)
def test_ci_non_success_conclusions_wait_without_merging(world, conclusion):
    head_ = head(world)
    push(world, "two\n", "two")
    result = run_update(
        world, MW_REQUIRE_CI="1", MW_GITHUB_REPO="owner/repo",
        FAKE_CI_JSON=f'{{"workflow_runs":[{{"conclusion":"{conclusion}"}}]}}',
    )
    assert result.returncode == 0, result.stderr
    assert "waiting for the next tick" in result.stdout
    assert head(world) == head_
    assert not any(" build " in f" {c} " for c in calls(world))
    assert not marker(world).exists()


@pytest.mark.parametrize(
    ("ci_json", "curl_fail", "needle"),
    [
        ('{"workflow_runs":[{"status":"in_progress","conclusion":null}]}', "0", "in_progress"),
        ('{"workflow_runs":[]}', "0", "not found"),
        ("", "1", "CI status unavailable"),
        ("{not json", "0", "unreadable"),
    ],
)
def test_ci_pending_missing_and_unreadable_responses_wait(world, ci_json, curl_fail, needle):
    head_ = head(world)
    push(world, "two\n", "two")
    result = run_update(
        world, MW_REQUIRE_CI="1", MW_GITHUB_REPO="owner/repo",
        FAKE_CI_JSON=ci_json, FAKE_CURL_FAIL=curl_fail,
    )
    assert result.returncode == 0, result.stderr
    assert needle in result.stdout and "waiting for the next tick" in result.stdout
    assert "Traceback" not in result.stderr
    assert head(world) == head_
    assert not any(" build " in f" {c} " for c in calls(world))
    assert not marker(world).exists()


def test_ci_gate_ignores_a_newer_green_pull_request_run(world):
    """The gate asks for the push run, not the newest run for the SHA.

    GitHub's unfiltered list is ordered by run recency, so a green
    `pull_request` run could satisfy the gate while the merge commit's `push`
    run was red. The updater deploys a branch, so only `event=push` counts.
    """
    head_ = head(world)
    push(world, "two\n", "two")
    green_pr = '{"workflow_runs":[{"event":"pull_request","conclusion":"success"}]}'
    red_push = '{"workflow_runs":[{"event":"push","conclusion":"failure"}]}'
    result = run_update(
        world, MW_REQUIRE_CI="1", MW_GITHUB_REPO="owner/repo",
        FAKE_CI_NEWEST_JSON=green_pr,
        FAKE_CI_PUSH_JSON=red_push,
    )
    assert result.returncode == 0, result.stderr
    assert "failure" in result.stdout and "waiting for the next tick" in result.stdout
    assert head(world) == head_
    assert not any(" build " in f" {c} " for c in calls(world))
    assert not marker(world).exists()
    assert "event=push" in calls(world, "curl_log")[0]


def test_ci_success_deploys_and_queries_the_commit(world):
    new_rev = push(world, "two\n", "two")
    result = run_update(world, MW_REQUIRE_CI="1", MW_GITHUB_REPO="owner/repo")
    assert result.returncode == 0, result.stderr
    calls_ = calls(world, "curl_log")
    assert len(calls_) == 1, calls_
    assert f"head_sha={new_rev}" in calls_[0]
    assert "event=push" in calls_[0]
    assert "per_page=1" in calls_[0] and "workflows/ci.yml/runs" in calls_[0]
    assert any(" build " in f" {c} " for c in calls(world))
    assert marker(world).read_text().strip() == new_rev


@pytest.mark.parametrize(
    ("require_ci", "github_repo", "branch"),
    [("0", "owner/repo", "main"), ("1", "", "main"), ("1", "owner/repo", "-")],
)
def test_ci_gate_is_skipped_exactly_when_not_applicable(world, require_ci, github_repo, branch):
    if branch != "-":
        push(world, "two\n", "two")
    result = run_update(
        world, MW_REQUIRE_CI=require_ci, MW_GITHUB_REPO=github_repo,
        MW_BRANCH=branch, FAKE_CURL_FAIL="1",
    )
    assert result.returncode == 0, result.stderr
    assert calls(world, "curl_log") == []
    assert any(" build " in f" {c} " for c in calls(world))
    assert marker(world).read_text().strip() == head(world)


# ---------------------------------------------------------------------------
# Image mode: the digest is the deployed identity, and no git command runs.
# ---------------------------------------------------------------------------


def test_image_mode_deploys_by_digest_and_restarts_only_on_change(world):
    first = _image(FAKE_DIGEST=DIGEST_A, FAKE_IMAGE_ID="", FAKE_CONTAINER_ID="")
    result = run_update(world, **first)
    assert result.returncode == 0, result.stderr
    assert marker(world).read_text().strip() == DIGEST_A
    assert any(" pull " in f" {c} " for c in calls(world))
    assert calls(world, "git_log") == []

    before = len(calls(world))
    result = run_update(world, **_image(FAKE_DIGEST=DIGEST_A))
    assert result.returncode == 0, result.stderr
    assert f"already deployed {DIGEST_A}" in result.stdout
    assert _no_stop_up_tag(calls(world)[before:])
    assert calls(world, "git_log") == []

    before = len(calls(world))
    result = run_update(world, **_image(FAKE_DIGEST=DIGEST_B))
    assert result.returncode == 0, result.stderr
    calls_ = calls(world)[before:]
    assert sum(1 for c in calls_ if " stop " in f" {c} ") == 1
    assert sum(1 for c in calls_ if " up " in f" {c} ") == 1
    # A successful deploy needs no rollback tag: the target is captured and
    # recorded, then the record is removed after the marker moves.
    assert not any(" tag " in f" {c} " for c in calls_)
    assert marker(world).read_text().strip() == DIGEST_B
    assert not _rollback_record(world).exists()
    assert calls(world, "git_log") == []


def test_bare_image_id_marker_is_replaced_not_treated_as_deployed(world):
    """A legacy `sha256:<id>` marker is not a registry digest: it deploys."""
    marker(world).write_text("sha256:0123456789abcdef\n")
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=IMAGE, FAKE_CONTAINER_IMAGE=IMAGE,
        FAKE_IMAGE_ID="", FAKE_CONTAINER_ID="",
    ))
    assert result.returncode == 0, result.stderr
    calls_ = calls(world)[before:]
    assert any(" pull " in f" {c} " for c in calls_), calls_
    assert sum(1 for c in calls_ if " stop " in f" {c} ") == 1, calls_
    assert sum(1 for c in calls_ if " up " in f" {c} ") == 1, calls_
    assert "already deployed" not in result.stdout
    assert marker(world).read_text().strip() == DIGEST_A


def test_image_equal_digest_with_a_removed_container_recreates_it(world):
    """A removed container is repaired even while the digest is unchanged."""
    _first_image_deploy(world)
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_CONTAINER_ID="", FAKE_IMAGE_ID="",
        MW_HEALTH_URL="http://health.test/livez",
    ))
    assert result.returncode == 0, result.stderr
    assert f"already deployed {DIGEST_A}" in result.stdout
    assert "is not running; recreating" in result.stdout
    calls_ = calls(world)[before:]
    assert sum(1 for c in calls_ if " up " in f" {c} ") == 1, calls_
    assert len(calls(world, "curl_log")) == 1
    assert marker(world).read_text().strip() == DIGEST_A


def test_image_equal_digest_with_a_running_container_stays_fast(world):
    _first_image_deploy(world)
    before = len(calls(world))
    result = run_update(world, **_image(FAKE_DIGEST=DIGEST_A))
    assert result.returncode == 0, result.stderr
    assert f"already deployed {DIGEST_A}" in result.stdout
    assert _no_stop_up_tag(calls(world)[before:])
    assert calls(world, "curl_log") == []


def test_image_crash_record_supplies_the_missing_rollback_target(world):
    """A crash between stop and start leaves the record as the only target."""
    deployed = _first_image_deploy(world)
    fail_b = _image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
    )
    assert run_update(world, **fail_b).returncode == 1
    record = _rollback_record(world)
    assert record.exists()
    assert "previous_image_id=sha256:0123456789abcdef" in record.read_text()

    # No container now: the next tick cannot capture one, so the record is the
    # only source for the previous image. The bad target fails again.
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_ID="", FAKE_IMAGE_ID="", FAKE_UP_FAIL_TIMES="1",
    ))
    assert result.returncode == 1
    assert "using the rollback record" in result.stdout
    assert "no previous running image" not in result.stdout
    # The harness digest is too short to be a real 64-hex digest, so the record's
    # validated image id is the one named in the rollback line.
    assert f"rolled back to sha256:0123456789abcdef from {DIGEST_B}" in result.stderr
    calls_ = calls(world)[before:]
    assert "image tag sha256:0123456789abcdef testproj-modelwatcher:rollback" in calls_
    ups = [c for c in calls_ if " up " in f" {c} "]
    assert len(ups) == 2 and "--force-recreate" in ups[1]
    assert marker(world).read_text().strip() == deployed


def test_image_malformed_rollback_record_is_ignored_once(world):
    deployed = _first_image_deploy(world)
    victim = world["tmp"] / "rollback-injection"
    record = _rollback_record(world)
    record.write_text(
        f"previous_image_id=sha256:0123;touch {victim}\n"
        "previous_digest=not@sha256:valid\n"
    )
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_ID="", FAKE_IMAGE_ID="", FAKE_UP_FAIL_TIMES="1",
    ))
    assert result.returncode == 1
    assert result.stderr.count("ignoring rollback record") == 1
    assert "no previous image is available" in result.stderr
    assert not victim.exists()
    assert not any("sha256:0123" in c for c in calls(world))
    assert marker(world).read_text().strip() == deployed


def test_image_deploy_logs_the_oci_revision_once_from_the_identity_inspect(world):
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=DIGEST_A,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_IMAGE_ID="", FAKE_CONTAINER_ID="",
        FAKE_REVISION=OCI_REVISION,
    ))
    assert result.returncode == 0, result.stderr
    assert f"deployed {DIGEST_A} (image, revision {OCI_REVISION})" in result.stdout
    inspects = [c for c in calls(world) if " image inspect " in f" {c} "]
    assert len(inspects) == 1, inspects


def test_image_rollback_logs_the_previous_images_revision(world):
    assert run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=DIGEST_A,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_REVISION=OCI_REVISION,
    )).returncode == 0
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
        FAKE_REVISION=OCI_REVISION,
    ))
    assert result.returncode == 1
    assert f"rolled back to {DIGEST_A} from {DIGEST_B}" in result.stderr
    assert f"revision {OCI_REVISION}" in result.stderr


def test_absent_oci_revision_label_is_reported_as_unknown(world):
    first = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=DIGEST_A,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_IMAGE_ID="", FAKE_CONTAINER_ID="",
        FAKE_REVISION="",
    ))
    assert first.returncode == 0, first.stderr
    assert f"deployed {DIGEST_A} (image, revision unknown)" in first.stdout
    second = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1", FAKE_REVISION="",
    ))
    assert second.returncode == 1
    assert "revision unknown" in second.stderr


def test_already_deployed_cleans_a_stale_rollback_record(world):
    _first_image_deploy(world)
    record = _rollback_record(world)
    record.write_text("stale\n")
    before = len(calls(world))
    result = run_update(world, **_image(FAKE_DIGEST=DIGEST_A))
    assert result.returncode == 0, result.stderr
    assert "already deployed" in result.stdout
    assert not record.exists()
    assert _no_stop_up_tag(calls(world)[before:])


def test_image_mode_requires_a_branchless_configuration(world):
    result = run_update(world, MW_MODE="image", MW_BRANCH="main")
    assert result.returncode == 2
    assert "requires MW_BRANCH=-" in result.stderr
    assert calls(world) == [] and not marker(world).exists()


@pytest.mark.parametrize(
    ("digest", "pull_output", "needle"),
    [
        ("", "", "no RepoDigests"),
        (DIGEST_A, "modelwatcher Skipped No image to be pulled", "No image to be pulled"),
    ],
)
def test_image_mode_refuses_a_local_only_identity(world, digest, pull_output, needle):
    assert run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGE_ID="", FAKE_CONTAINER_ID=""
    )).returncode == 0
    deployed = marker(world).read_text().strip()
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=digest, FAKE_PULL_OUTPUT=pull_output,
        FAKE_IMAGE_ID="sha256:0123456789abcdef", FAKE_CONTAINER_ID="container123",
    ))
    assert result.returncode == 2
    assert needle in result.stderr
    assert str(world["compose"]) in result.stderr and "modelwatcher" in result.stderr
    assert "image: registry/repo:tag" in result.stderr and "--mode build" in result.stderr
    # A skipped pull did not move the tag. An empty RepoDigests after a successful
    # pull did move it, so the refusal must put the captured previous image back;
    # this is the safe form of the same refusal and never stops or starts.
    if digest:
        assert _no_stop_up_tag(calls(world)[before:])
    else:
        assert f"image tag sha256:0123456789abcdef {IMAGE}" in calls(world)[before:]
        assert not any(re.search(r" (stop|up)( |$)", f" {c} ")
                       for c in calls(world)[before:])
    assert marker(world).read_text().strip() == deployed


def test_image_mode_failures_keep_the_old_marker(world):
    assert run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGE_ID="", FAKE_CONTAINER_ID=""
    )).returncode == 0
    deployed = marker(world).read_text().strip()
    before = len(calls(world))
    result = run_update(world, **_image(FAKE_DIGEST=DIGEST_B, FAKE_DOCKER_FAIL_PULL="1"))
    assert result.returncode == 1 and "pull failed" in result.stderr
    assert _no_stop_up_tag(calls(world)[before:])
    assert marker(world).read_text().strip() == deployed

    before = len(calls(world))
    result = run_update(world, **_image(FAKE_DIGEST=DIGEST_B, FAKE_UP_FAIL_TIMES="1"))
    assert result.returncode == 1 and "start failed" in result.stderr
    calls_ = calls(world)[before:]
    assert f"image tag sha256:0123456789abcdef {IMAGE}" in calls_
    assert sum(1 for c in calls_ if " up " in f" {c} ") == 2
    assert marker(world).read_text().strip() == deployed


def test_digest_pinned_start_failure_restores_the_previous_image(world):
    """The probe's case: a digest reference cannot be retagged, so the restore
    uses the captured image id under a one-run compose override."""
    deployed = _first_image_deploy(world)
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
    ))
    assert result.returncode == 1
    assert f"ERROR: start failed for {DIGEST_B}" in result.stderr
    assert f"rolled back to {DIGEST_A} from {DIGEST_B}" in result.stderr
    calls_ = calls(world)[before:]
    assert [c for c in calls_ if " tag " in f" {c} "] == [
        "image tag sha256:0123456789abcdef testproj-modelwatcher:rollback"
    ]
    ups = [c for c in calls_ if " up " in f" {c} "]
    assert len(ups) == 2
    assert "--force-recreate" not in ups[0]
    assert "--force-recreate" in ups[1] and ".rollback.compose." in ups[1]
    assert marker(world).read_text().strip() == deployed
    record = _rollback_record(world).read_text()
    assert "previous_image_id=sha256:0123456789abcdef" in record
    assert f"previous_digest={DIGEST_A}" in record
    assert f"new_digest={DIGEST_B}" in record
    assert f"previously_deployed={DIGEST_A}" in record
    assert list(_rollback_record(world).parent.glob("deployed.rollback.compose.*")) == []


def test_tag_reference_start_failure_restores_the_compose_tag(world):
    deployed = _first_image_deploy(world)
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_UP_FAIL_TIMES="1",
    ))
    assert result.returncode == 1
    assert "start failed" in result.stderr and "rolled back" in result.stderr
    assert DIGEST_A in result.stderr and DIGEST_B in result.stderr
    calls_ = calls(world)[before:]
    assert f"image tag sha256:0123456789abcdef {IMAGE}" in calls_
    ups = [c for c in calls_ if " up " in f" {c} "]
    assert len(ups) == 2
    assert "--force-recreate" not in ups[0]
    assert "--force-recreate" in ups[1]
    assert not any(".rollback.compose." in c for c in calls_)
    assert marker(world).read_text().strip() == deployed


def test_health_failure_restores_the_previous_image(world):
    deployed = _first_image_deploy(world)
    health_bin = world["tmp"] / "health-bin"
    health_bin.mkdir()
    count = world["tmp"] / "health.count"
    curl_log = shlex.quote(str(world["curl_log"]))
    count_path = shlex.quote(str(count))
    curl = health_bin / "curl"
    curl.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s\\n' \"$*\" >> {curl_log}\n"
        f"n=\"$(cat {count_path} 2>/dev/null || echo 0)\"\n"
        "n=$((n + 1))\n"
        f"printf '%s\\n' \"$n\" > {count_path}\n"
        "[ \"$n\" -le 1 ] && exit 22\n"
        "exit 0\n"
    )
    curl.chmod(0o755)
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B, FAKE_CONTAINER_IMAGE=DIGEST_A,
        MW_HEALTH_URL="http://health.test/livez",
        PATH=f"{health_bin}:{world['env']['PATH']}",
    ))
    assert result.returncode == 1
    assert "health check failed" in result.stderr
    assert f"rolled back to {DIGEST_A} from {DIGEST_B}" in result.stderr
    assert len(calls(world, "curl_log")) == 2
    ups = [c for c in calls(world)[before:] if " up " in f" {c} "]
    assert len(ups) == 2 and "--force-recreate" in ups[1]
    assert marker(world).read_text().strip() == deployed


@pytest.mark.parametrize(
    ("overrides", "expected_ups", "needle"),
    [
        ({"FAKE_UP_FAIL_TIMES": "99"}, 2, "could not recreate"),
        ({"FAKE_UP_FAIL_TIMES": "1", "FAKE_DOCKER_FAIL_TAG": "1"}, 1,
         "could not tag previous image"),
    ],
)
def test_failed_rollback_names_both_digests_and_keeps_the_marker(
    world, overrides, expected_ups, needle
):
    deployed = _first_image_deploy(world)
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, **overrides,
    ))
    assert result.returncode == 1
    assert needle in result.stderr
    assert f"rollback to {DIGEST_A} failed for {DIGEST_B}" in result.stderr
    assert sum(1 for c in calls(world)[before:] if " up " in f" {c} ") == expected_ups
    assert marker(world).read_text().strip() == deployed
    assert _rollback_record(world).exists()


def test_image_mode_recovers_on_the_next_tick_after_a_rollback(world):
    deployed = _first_image_deploy(world)
    failed = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
    ))
    assert failed.returncode == 1
    assert marker(world).read_text().strip() == deployed
    assert _rollback_record(world).exists()

    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_C, FAKE_IMAGES=DIGEST_C,
        FAKE_CONTAINER_IMAGE=DIGEST_A,
    ))
    assert result.returncode == 0, result.stderr
    assert marker(world).read_text().strip() == DIGEST_C
    assert not _rollback_record(world).exists()
    assert sum(1 for c in calls(world)[before:] if " up " in f" {c} ") == 1


def test_image_failure_without_a_previous_container_does_not_fake_a_rollback(world):
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGE_ID="", FAKE_CONTAINER_ID="",
        FAKE_UP_FAIL_TIMES="1",
    ))
    assert result.returncode == 1
    assert "no previous running image" in result.stdout
    assert "no previous image is available" in result.stderr
    assert not any(" tag " in f" {c} " for c in calls(world))
    assert sum(1 for c in calls(world) if " up " in f" {c} ") == 1
    assert not marker(world).exists() and not _rollback_record(world).exists()


def test_image_dry_run_does_not_record_or_mutate(world):
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_CONTAINER_IMAGE=DIGEST_A, MW_DRY_RUN="1",
    ))
    assert result.returncode == 0, result.stderr
    assert "dry-run complete" in result.stdout
    assert "DRY-RUN: docker compose" in result.stdout
    assert not marker(world).exists() and not _rollback_record(world).exists()
    assert not any(" tag " in f" {c} " for c in calls(world))
    assert not any(" stop " in f" {c} " for c in calls(world))
    assert not any(" up " in f" {c} " for c in calls(world))


def test_deploy_harness_never_reaches_a_real_docker_daemon(world):
    fake = world["tmp"] / "bin" / "docker"
    assert shutil.which("docker", path=world["env"]["PATH"]) == str(fake)
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGE_ID="", FAKE_CONTAINER_ID="",
        DOCKER_HOST="unix:///nonexistent/modelwatcher-test.sock",
    ))
    assert result.returncode == 0, result.stderr
    docker_calls = calls(world)
    assert any(" pull " in f" {c} " for c in docker_calls)
    assert any(" up " in f" {c} " for c in docker_calls)
    assert "no previous running image" not in result.stderr


# ---------------------------------------------------------------------------
# install.sh
# ---------------------------------------------------------------------------


def test_install_generates_units_with_exact_environment(world):
    result = install(world, "--no-first-run")
    assert result.returncode == 0, result.stderr
    service = (world["units"] / "modelwatcher-update.service").read_text()
    timer = (world["units"] / "modelwatcher-update.timer").read_text()
    repo, compose = world["repo"], world["compose"]
    assert [line for line in service.splitlines() if line.startswith("Environment=")] == [
        f'Environment="MW_REPO={repo}"',
        f'Environment="MW_COMPOSE_FILE={compose}"',
        'Environment="MW_PROJECT=testproj"',
        'Environment="MW_SERVICE=modelwatcher"',
        'Environment="MW_MODE=build"',
        'Environment="MW_BRANCH=main"',
        'Environment="MW_HEALTH_URL="',
        'Environment="MW_REQUIRE_CI=0"',
        *('Environment="MW_GITHUB_REPO="', f'Environment="PATH={world["env"]["MW_CRON_PATH"]}"'),
    ]
    assert "MW_LOCK_FILE" not in service
    assert f"WorkingDirectory={repo}" in service
    assert f'ExecStart="{repo}/scripts/deploy/update.sh"' in service
    assert "User=testuser" in service and "SupplementaryGroups=docker" in service
    assert "OnActiveSec=2min" in timer
    assert "OnBootSec" not in timer
    assert "OnUnitActiveSec=5min" in timer
    assert "Persistent" not in timer
    assert "Unit=modelwatcher-update.service" in timer
    assert "WantedBy=timers.target" in timer
    systemctl = ilog(world, "systemctl.log")
    assert "daemon-reload" in systemctl
    assert "enable modelwatcher-update.timer" in systemctl
    assert "restart modelwatcher-update.timer" in systemctl
    assert "start modelwatcher-update.service" not in systemctl
    assert "first update skipped" in result.stdout


def test_install_no_first_run_never_calls_systemctl_start(world):
    result = install(world, "--no-first-run")
    assert result.returncode == 0, result.stderr
    assert not any(line.startswith("start ") for line in ilog(world, "systemctl.log"))


def test_install_runs_the_first_update_by_default(world):
    result = install(world)
    assert result.returncode == 0, result.stderr
    systemctl = ilog(world, "systemctl.log")
    assert "start modelwatcher-update.service" in systemctl
    assert "--no-pager --lines=20 status modelwatcher-update.service" in systemctl
    assert "journalctl -u modelwatcher-update.service -f" in result.stdout


def test_install_is_idempotent(world):
    assert install(world, "--no-first-run").returncode == 0
    names = ("modelwatcher-update.service", "modelwatcher-update.timer")
    before = [(world["units"] / name).read_bytes() for name in names]
    assert install(world, "--no-first-run").returncode == 0
    assert [(world["units"] / name).read_bytes() for name in names] == before


@pytest.mark.parametrize(
    ("overrides", "compose", "needle"),
    [
        ({"FAKE_UID": "1000"}, None, "sudo"),
        ({}, "missing", "compose file not found"),
        ({"MW_UNIT_DIR": "missing"}, None, "unit directory does not exist"),
    ],
)
def test_install_rejects_bad_preflight(world, overrides, compose, needle):
    env_ = env(world, **overrides)
    if overrides.get("MW_UNIT_DIR"):
        env_["MW_UNIT_DIR"] = str(world["tmp"] / "missing-units")
    compose_path = world["compose"]
    if compose == "missing":
        compose_path = world["tmp"] / "missing.yml"
    result = subprocess.run(
        [
            "bash", str(world["repo"] / "scripts" / "deploy" / "install.sh"),
            "--repo", str(world["repo"]), "--compose-file", str(compose_path),
            "--project", "testproj", "--user", "testuser", "--no-first-run",
        ],
        env=env_, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 2 and needle in result.stderr
    assert list(world["units"].iterdir()) == []


def test_install_chowns_only_the_top_level_env(world):
    envfile = world["compose"].parent / ".env"
    envfile.write_text("A=1\n")
    other = world["compose"].parent / "other.txt"
    other.write_text("keep\n")
    other.chmod(0o644)
    result = install(world, "--no-first-run", FAKE_ENV_UNREADABLE="1")
    assert result.returncode == 0, result.stderr
    assert ilog(world, "chown.log") == [f"testuser {envfile}"]
    assert f"made {envfile} readable by testuser" in result.stdout
    assert (envfile.stat().st_mode & 0o777) == 0o600
    assert (other.stat().st_mode & 0o777) == 0o644


def test_env_repair_accepts_a_primary_group_that_differs_from_the_user(world):
    """nobody's primary group is nogroup: a user:user chown would be invalid."""
    envfile = world["compose"].parent / ".env"
    envfile.write_text("A=1\n")
    result = install(world, "--no-first-run", "--user", "nobody", FAKE_ENV_UNREADABLE="1")
    assert result.returncode == 0, result.stderr
    assert ilog(world, "chown.log") == [f"nobody {envfile}"]
    assert (envfile.stat().st_mode & 0o777) == 0o600
    assert (world["units"] / "modelwatcher-update.service").exists()


def test_install_propagates_interval_mode_and_health_url(world):
    result = install(
        world, "--no-first-run", "--interval", "10min", "--mode", "image",
        "--health-url", "http://127.0.0.1:9090/livez",
    )
    assert result.returncode == 0, result.stderr
    service = (world["units"] / "modelwatcher-update.service").read_text()
    timer = (world["units"] / "modelwatcher-update.timer").read_text()
    assert 'Environment="MW_MODE=image"' in service
    assert 'Environment="MW_HEALTH_URL=http://127.0.0.1:9090/livez"' in service
    assert "OnUnitActiveSec=10min" in timer


def test_install_warns_but_never_echoes_a_credentialed_health_url(world):
    """The unit needs the working URL; the install log names only its origin."""
    secret = "s3cr3t-health"
    url = f"https://user:{secret}@health.test/livez?token={secret}"
    result = install(world, "--no-first-run", "--mode", "image", "--health-url", url)
    assert result.returncode == 0, result.stderr
    service = (world["units"] / "modelwatcher-update.service").read_text()
    assert f'Environment="MW_HEALTH_URL={url}"' in service
    combined = result.stdout + result.stderr
    assert secret not in combined
    assert "https://health.test" in result.stdout
    assert "health URL is stored in the installed schedule entry" in result.stdout


@pytest.mark.parametrize(
    ("args", "require_ci", "repo", "warning"),
    [
        ((), "0", "", True),
        (("--github-repo", "owner/repo"), "1", "owner/repo", False),
    ],
)
def test_install_ci_gate_configuration(world, args, require_ci, repo, warning):
    result = install(world, "--no-first-run", *args)
    assert result.returncode == 0, result.stderr
    assert ("CI gate disabled" in result.stdout) is warning
    service = (world["units"] / "modelwatcher-update.service").read_text()
    assert f'Environment="MW_REQUIRE_CI={require_ci}"' in service
    assert f'Environment="MW_GITHUB_REPO={repo}"' in service


def test_install_image_mode_defaults_branch_dash_and_skips_git(world):
    result = install(world, "--no-first-run", "--mode", "image")
    assert result.returncode == 0, result.stderr
    service = (world["units"] / "modelwatcher-update.service").read_text()
    assert 'Environment="MW_MODE=image"' in service
    assert 'Environment="MW_BRANCH=-"' in service
    assert 'Environment="MW_REQUIRE_CI=0"' in service
    assert "identity: image digest" in result.stdout
    assert calls(world, "git_log") == []


def test_install_image_mode_warns_when_a_branch_is_passed(world):
    result = install(world, "--no-first-run", "--mode", "image", "--branch", "main")
    assert result.returncode == 0, result.stderr
    assert "ignored in image mode" in result.stdout
    service = (world["units"] / "modelwatcher-update.service").read_text()
    assert 'Environment="MW_BRANCH=-"' in service


def test_install_preflight_pins_user_home_and_disables_prompts(world):
    result = install(world, "--no-first-run")
    assert result.returncode == 0, result.stderr
    sudo_lines = ilog(world, "sudo.log")
    assert sudo_lines and all(" -H " in f" {line} " for line in sudo_lines), sudo_lines
    git_env = ilog(world, "git-env.log")
    remote = [line for line in git_env if "ls-remote" in line]
    assert remote, git_env
    assert "PROMPT=0" in remote[-1]
    assert "ASKPASS=/bin/true" in remote[-1] and "SSH=/bin/true" in remote[-1]


def test_install_preflight_times_out_instead_of_prompting(world):
    started = time.monotonic()
    result = install(
        world, "--no-first-run", _timeout=20,
        FAKE_GIT_SLEEP="30", MW_PREFLIGHT_TIMEOUT="1",
    )
    assert time.monotonic() - started < 15
    assert result.returncode == 2
    assert "cannot read origin/main" in result.stderr
    assert "sudo -u testuser -H" in result.stderr


def test_install_rejects_quote_injection(world):
    result = install(world, "--no-first-run", "--project", 'a"b')
    assert result.returncode == 2
    assert "double quote or newline" in result.stderr
    assert list(world["units"].iterdir()) == []


def test_install_uninstall_removes_the_units(world):
    assert install(world, "--no-first-run").returncode == 0
    assert len(list(world["units"].iterdir())) == 2
    result = install(world, "--uninstall")
    assert result.returncode == 0, result.stderr
    assert list(world["units"].iterdir()) == []
    systemctl = ilog(world, "systemctl.log")
    assert "disable --now modelwatcher-update.timer" in systemctl
    assert "daemon-reload" in systemctl


def test_uninstall_honours_a_plain_custom_unit_name(world):
    """The shared guard must not over-reject the names systemd accepts."""
    assert install(world, "--no-first-run", MW_UNIT="custom-update").returncode == 0
    assert sorted(path.name for path in world["units"].iterdir()) == [
        "custom-update.service",
        "custom-update.timer",
    ]
    result = install(world, "--uninstall", MW_UNIT="custom-update")
    assert result.returncode == 0, result.stderr
    assert list(world["units"].iterdir()) == []
    assert "disable --now custom-update.timer" in ilog(world, "systemctl.log")


# MW_UNIT is an environment default, and the systemd uninstall branch is a root
# `rm -f`. A path component (or a systemctl option) must be refused before either
# mode branches, so uninstall cannot delete outside MW_UNIT_DIR; an explicitly
# empty name is refused too, because only an unset variable takes the default.
REFUSED_UNIT_NAMES = ("", "../outside/victim", "/tmp/outside/victim", "update/../victim", "-dash")


@pytest.mark.parametrize("unit", REFUSED_UNIT_NAMES)
def test_uninstall_refuses_a_unit_name_the_guard_rejects(world, unit):
    assert install(world, "--no-first-run").returncode == 0
    installed = sorted(path.name for path in world["units"].iterdir())
    assert installed == ["modelwatcher-update.service", "modelwatcher-update.timer"]
    outside = world["tmp"] / "outside"
    outside.mkdir()
    for suffix in (".service", ".timer"):
        (outside / f"victim{suffix}").write_text("victim\n")
    before = ilog(world, "systemctl.log")

    result = install(world, "--uninstall", MW_UNIT=unit)

    assert result.returncode == 2, result.stderr
    assert "MW_UNIT" in result.stderr
    assert not any("disable" in line for line in ilog(world, "systemctl.log")[len(before):])
    assert sorted(path.name for path in world["units"].iterdir()) == installed
    assert sorted(path.name for path in outside.iterdir()) == ["victim.service", "victim.timer"]


@pytest.mark.parametrize("unit", REFUSED_UNIT_NAMES)
def test_install_refuses_the_same_unit_names(world, unit):
    result = install(world, "--no-first-run", MW_UNIT=unit)

    assert result.returncode == 2, result.stderr
    assert "MW_UNIT" in result.stderr
    assert list(world["units"].iterdir()) == []
    assert ilog(world, "systemctl.log") == []


def test_a_relative_unit_directory_is_refused(world):
    """MW_UNIT_DIR reaches the same `rm -f`/write pair, so it is resolved first."""
    result = install(world, "--no-first-run", MW_UNIT_DIR="units")

    assert result.returncode == 2, result.stderr
    assert "MW_UNIT_DIR" in result.stderr
    assert list(world["units"].iterdir()) == []


def test_uninstall_refuses_a_unit_file_symlinked_outside_the_directory(world):
    """The plain-name pattern cannot see a symlink; the resolved check can.

    A symlinked unit whose target lives elsewhere is refused rather than
    deleted through, so the same pair of files can never be reached from a
    name the guard accepted.
    """
    outside = world["tmp"] / "outside"
    outside.mkdir()
    target = outside / "victim.service"
    target.write_text("victim\n")
    link = world["units"] / "linked.service"
    link.symlink_to(target)

    result = install(world, "--uninstall", MW_UNIT="linked")

    assert result.returncode == 2, result.stderr
    assert "MW_UNIT resolves outside MW_UNIT_DIR" in result.stderr
    assert link.is_symlink()
    assert target.read_text() == "victim\n"


# ---------------------------------------------------------------------------
# Image mode: a failed target backs off instead of bouncing the service
# ---------------------------------------------------------------------------


def _backoff(**overrides) -> dict:
    base = {"MW_RETRY_BASE_SECONDS": "3600", "MW_RETRY_MAX_SECONDS": "21600"}
    base.update(overrides)
    return base


def _next_attempt(record: Path) -> int:
    return int(failure_fields(record)["next_eligible_epoch"])


def test_image_failed_target_backs_off_without_touching_the_service(world):
    deployed = _first_image_deploy(world)
    args = _image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
        MW_RETRY_BASE_SECONDS="600", MW_RETRY_MAX_SECONDS="3600",
    )
    first = run_update(world, **args)
    assert first.returncode == 1
    assert "start failed" in first.stderr

    record = failure_record(world)
    fields = failure_fields(record)
    assert list(fields) == [
        "target_digest", "attempts", "next_eligible_epoch", "last_error",
    ]
    assert record.read_text().count("\n") == 4
    assert fields["target_digest"] == DIGEST_B
    assert fields["attempts"] == "1"
    assert fields["last_error"]
    assert _next_attempt(record) > int(time.time()) + 500
    assert marker(world).read_text().strip() == deployed

    # Tick 2 sees the same target inside its backoff: exit 0, no mutation.
    before = len(calls(world))
    second = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B, FAKE_CONTAINER_IMAGE=DIGEST_A,
        MW_RETRY_BASE_SECONDS="600", MW_RETRY_MAX_SECONDS="3600",
    ))
    assert second.returncode == 0, second.stderr
    assert "backing off" in second.stdout
    assert DIGEST_B in second.stdout and "MW_FORCE=1" in second.stdout
    assert _no_stop_up_tag(calls(world)[before:])
    assert failure_fields(record)["attempts"] == "1"
    assert marker(world).read_text().strip() == deployed


def test_image_backoff_restores_the_compose_tag_to_the_previous_image(world):
    """The backoff tick pulls before deciding, so it must put the tag back.

    A manual `docker compose up` during the 15 min-6 h window resolves the
    compose tag; leaving it on the candidate starts the image whose
    start/health just failed. The failed tick's rollback already restores it;
    the next (backoff) tick must too, without stopping or recreating anything.
    """
    deployed = _first_image_deploy(world)
    args = _image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=IMAGE,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
        MW_RETRY_BASE_SECONDS="600", MW_RETRY_MAX_SECONDS="3600",
    )
    failed = run_update(world, **args)
    assert failed.returncode == 1
    assert "start failed" in failed.stderr
    assert tag_state(world, IMAGE) == "sha256:0123456789abcdef"
    record = failure_record(world)
    assert failure_fields(record)["target_digest"] == DIGEST_B
    attempts = failure_fields(record)["attempts"]

    before = len(calls(world))
    second = run_update(world, **args)
    assert second.returncode == 0, second.stderr
    assert "backing off" in second.stdout
    calls_ = calls(world)[before:]
    # The tick pulled B (moving the tag), then put the tag back on A's image
    # before the exit-0 path.
    assert tag_state(world, IMAGE) == "sha256:0123456789abcdef"
    assert f"image tag sha256:0123456789abcdef {IMAGE}" in calls_
    assert not any(
        re.search(r" (stop|up)( |$)", f" {c} ") for c in calls_
    ), calls_
    assert marker(world).read_text().strip() == deployed
    assert failure_fields(record)["attempts"] == attempts

    # A manual compose up resolves the tag, not the container's stored image.
    Path(world["env"]["FAKE_UP_COUNT"]).unlink(missing_ok=True)
    manual = subprocess.run(
        [
            "docker", "compose", "-f", str(world["compose"]),
            "up", "-d", "--no-deps", "modelwatcher",
        ],
        env=env(world, FAKE_IMAGES=IMAGE), text=True, capture_output=True,
        check=False,
    )
    assert manual.returncode == 0, manual.stderr
    assert ilog(world, "up-image.log")[-1] == "sha256:0123456789abcdef"


def test_image_backoff_still_exits_nonzero_when_the_tag_restore_fails(world):
    """A failed restore leaves a bad tag; the tick must not report success."""
    deployed = _first_image_deploy(world)
    args = _image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=IMAGE,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
        MW_RETRY_BASE_SECONDS="600", MW_RETRY_MAX_SECONDS="3600",
    )
    assert run_update(world, **args).returncode == 1
    record = failure_record(world)
    attempts = failure_fields(record)["attempts"]

    result = run_update(world, **args, FAKE_DOCKER_FAIL_TAG="1")
    assert result.returncode == 1
    assert "backing off" in result.stdout
    assert "could not restore the compose tag" in result.stderr
    assert marker(world).read_text().strip() == deployed
    assert failure_fields(record)["attempts"] == attempts


def test_image_backoff_retries_when_nothing_is_running(world):
    """A failed first start leaves no container; the backoff must not gate it.

    The record still owns the schedule for a running service, but protecting a
    service that is not there leaves the deployment down for the whole window.
    """
    args = _image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=DIGEST_A,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_IMAGE_ID="", FAKE_CONTAINER_ID="",
        FAKE_UP_FAIL_TIMES="2",
        MW_RETRY_BASE_SECONDS="600", MW_RETRY_MAX_SECONDS="3600",
    )
    first = run_update(world, **args)
    assert first.returncode == 1
    assert "no previous running image" in first.stdout
    record = failure_record(world)
    assert failure_fields(record)["attempts"] == "1"

    before = len(calls(world))
    second = run_update(world, **args)
    assert second.returncode == 1
    calls_ = calls(world)[before:]
    assert any(" stop " in f" {c} " for c in calls_), calls_
    assert any(" up " in f" {c} " for c in calls_), calls_
    assert "not running; retrying now" in second.stdout
    assert "backing off" not in second.stdout + second.stderr
    assert failure_fields(record)["attempts"] == "2"
    assert not marker(world).exists()


def test_image_backoff_retries_a_running_but_unhealthy_service(world):
    """Docker never restarts an unhealthy container; the updater must retry it."""
    deployed = _first_image_deploy(world)
    fail_b = _image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
        MW_RETRY_BASE_SECONDS="600", MW_RETRY_MAX_SECONDS="3600",
    )
    assert run_update(world, **fail_b).returncode == 1
    record = failure_record(world)
    assert failure_fields(record)["attempts"] == "1"

    before = len(calls(world))
    second = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B, FAKE_CONTAINER_IMAGE=DIGEST_A,
        MW_HEALTH_URL="http://127.0.0.1:9/livez", FAKE_HEALTH_FAIL="1",
        MW_RETRY_BASE_SECONDS="600", MW_RETRY_MAX_SECONDS="3600",
    ))
    assert second.returncode == 1
    assert "running but not healthy" in second.stdout
    assert "retrying now" in second.stdout
    assert "backing off" not in second.stdout + second.stderr
    calls_ = calls(world)[before:]
    assert any(" stop " in f" {c} " for c in calls_), calls_
    assert any(" up " in f" {c} " for c in calls_), calls_
    assert failure_fields(record)["attempts"] == "2"
    assert marker(world).read_text().strip() == deployed


def test_image_backoff_force_retries_and_doubles_the_delay(world):
    _first_image_deploy(world)
    args = _image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
        **_backoff(),
    )
    assert run_update(world, **args).returncode == 1
    record = failure_record(world)
    first_next = _next_attempt(record)

    before = len(calls(world))
    forced = run_update(world, **args, MW_FORCE="1")
    assert forced.returncode == 1
    assert sum(1 for c in calls(world)[before:] if " stop " in f" {c} ") == 1
    fields = failure_fields(record)
    assert fields["attempts"] == "2"
    # min(3600 * 2**(2-1), 21600) = 7200s, not another 3600s.
    assert int(fields["next_eligible_epoch"]) >= first_next + 3600

    # Stand-in for the deadline passing: rewrite it into the past and the next
    # tick retries without MW_FORCE.
    stale = fields["next_eligible_epoch"]
    record.write_text(
        record.read_text().replace(
            f"next_eligible_epoch={stale}", "next_eligible_epoch=0"
        )
    )
    before = len(calls(world))
    expired = run_update(world, **args)
    assert expired.returncode == 1
    assert sum(1 for c in calls(world)[before:] if " stop " in f" {c} ") == 1
    assert failure_fields(record)["attempts"] == "3"


def test_image_backoff_resets_on_a_changed_target_and_clears_on_success(world):
    _first_image_deploy(world)
    fail_b = _image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1", **_backoff(),
    )
    assert run_update(world, **fail_b).returncode == 1
    record = failure_record(world)
    assert failure_fields(record)["attempts"] == "1"

    # A changed target starts a new retry budget instead of inheriting B's.
    fail_c = _image(
        FAKE_DIGEST=DIGEST_C, FAKE_IMAGES=DIGEST_C,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1", **_backoff(),
    )
    before = len(calls(world))
    assert run_update(world, **fail_c).returncode == 1
    assert sum(1 for c in calls(world)[before:] if " stop " in f" {c} ") == 1
    fields = failure_fields(record)
    assert fields["target_digest"] == DIGEST_C
    assert fields["attempts"] == "1"

    # Stand-in for C's backoff expiring; the retry now succeeds.
    stale = fields["next_eligible_epoch"]
    record.write_text(
        record.read_text().replace(
            f"next_eligible_epoch={stale}", "next_eligible_epoch=0"
        )
    )
    ok = _image(
        FAKE_DIGEST=DIGEST_C, FAKE_IMAGES=DIGEST_C, FAKE_CONTAINER_IMAGE=DIGEST_A,
    )
    result = run_update(world, **ok)
    assert result.returncode == 0, result.stderr
    assert marker(world).read_text().strip() == DIGEST_C
    assert not record.exists()
    assert calls(world, "git_log") == []


def test_failure_record_preflight_refuses_a_symlink_before_docker(world):
    victim = world["tmp"] / "failure-victim.txt"
    victim.write_text("IMPORTANT DATA\n")
    os.symlink(victim, failure_record(world))

    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGE_ID="", FAKE_CONTAINER_ID="",
    ))

    assert result.returncode == 2
    assert "refusing symlinked failure record" in result.stderr
    assert calls(world) == []
    assert victim.read_text() == "IMPORTANT DATA\n"
    assert not marker(world).exists()


def test_build_mode_refuses_a_stray_failure_record_symlink(world):
    """Build mode now owns the record too, so the path guard runs before Docker."""
    victim = world["tmp"] / "build-victim.txt"
    victim.write_text("KEEP\n")
    os.symlink(victim, failure_record(world))

    result = run_update(world)

    assert result.returncode == 2, result.stderr
    assert "refusing symlinked failure record" in result.stderr
    assert calls(world) == []
    assert victim.read_text() == "KEEP\n"


@pytest.mark.parametrize(
    ("name", "value"),
    [("MW_RETRY_BASE_SECONDS", "soon"), ("MW_RETRY_MAX_SECONDS", "-1")],
)
def test_retry_settings_must_be_whole_seconds(world, name, value):
    result = run_update(world, **{name: value})
    assert result.returncode == 2
    assert name in result.stderr
    assert calls(world) == []


def test_failure_record_error_is_single_line_and_bounded(world):
    _first_image_deploy(world)
    url = "http://health.test/" + "x" * 300 + "\nINJECTED=1"
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B, FAKE_CONTAINER_IMAGE=DIGEST_A,
        MW_HEALTH_URL=url, FAKE_HEALTH_FAIL="1",
        MW_RETRY_BASE_SECONDS="60", MW_RETRY_MAX_SECONDS="60",
    ))
    assert result.returncode == 1
    record = failure_record(world)
    assert len(record.read_text().splitlines()) == 4
    fields = failure_fields(record)
    # The reason names the origin only: the long path (and the newline that
    # would forge a record field) is dropped before the bound applies.
    assert fields["last_error"] == "health check failed at http://health.test"
    assert "INJECTED" not in fields["last_error"]
    assert len(fields["last_error"]) <= 200


# ---------------------------------------------------------------------------
# Build mode: a failed start with a successful rollback backs off too
# ---------------------------------------------------------------------------


def test_build_failed_target_backs_off_without_touching_the_service(world):
    """A rolled-back build failure must not bounce the healthy old container."""
    assert run_update(world).returncode == 0
    deployed = marker(world).read_text().strip()
    second = push(world, "two\n", "two")
    args = {"MW_RETRY_BASE_SECONDS": "600", "MW_RETRY_MAX_SECONDS": "3600"}

    first = run_update(world, FAKE_UP_FAIL_TIMES="1", **args)
    assert first.returncode == 1
    assert "start failed" in first.stderr
    assert "rollback succeeded" in first.stderr
    record = failure_record(world)
    fields = failure_fields(record)
    assert list(fields) == [
        "target_digest", "attempts", "next_eligible_epoch", "last_error",
    ]
    assert fields["target_digest"] == second
    assert fields["attempts"] == "1"
    assert fields["last_error"] == "start failed"
    assert _next_attempt(record) > int(time.time()) + 500
    assert marker(world).read_text().strip() == deployed

    # Tick 2 is the same commit inside the backoff: exit 0, log it, and do not
    # build, stop, start, or retag anything.
    before = len(calls(world))
    again = run_update(world, **args)
    assert again.returncode == 0, again.stderr
    assert "backing off" in again.stdout
    assert second in again.stdout and "MW_FORCE=1" in again.stdout
    calls_ = calls(world)[before:]
    assert not any(re.search(r" (build|stop|up|tag)( |$)", f" {c} ") for c in calls_), calls_
    assert failure_fields(record)["attempts"] == "1"
    assert marker(world).read_text().strip() == deployed

    # MW_FORCE=1 is the one-run override; the retry fails again and the attempt
    # count doubles the delay.
    forced = run_update(world, MW_FORCE="1", FAKE_UP_FAIL_TIMES="1", **args)
    assert forced.returncode == 1
    assert sum(1 for c in calls(world)[before:] if " stop " in f" {c} ") == 1
    assert failure_fields(record)["attempts"] == "2"

    # A new commit clears the record and deploys normally.
    third = push(world, "three\n", "three")
    recovered = run_update(world, **args)
    assert recovered.returncode == 0, recovered.stderr
    assert marker(world).read_text().strip() == third
    assert not record.exists()
    assert third in recovered.stdout or "cleared the failed-target record" in recovered.stderr


def test_build_failed_build_before_the_stop_is_not_recorded(world):
    """A build failure never stopped the service; it keeps retrying as before."""
    result = run_update(world, FAKE_DOCKER_FAIL_BUILD="1")
    assert result.returncode == 1 and "build failed" in result.stderr
    assert not failure_record(world).exists()
    retry = run_update(world)
    assert retry.returncode == 0, retry.stderr
    assert marker(world).exists()


# ---------------------------------------------------------------------------
# Last-good config snapshot: the rollback runs with the document the running
# image last accepted, not the operator's already-edited document.
# ---------------------------------------------------------------------------


OLD_APP = "notifications:\n  push:\n    max_per_client: 3\n"
NEW_APP = OLD_APP + "    max_per_source: 3\n"


def _live_config(world, app: str = OLD_APP) -> Path:
    path = world["tmp"] / "config-live"
    path.mkdir(exist_ok=True)
    (path / "app.yaml").write_text(app)
    (path / "models.yaml").write_text("providers: []\n")
    return path


def _snapshot_dir(world) -> Path:
    return Path(world["env"]["MW_STATE_FILE"] + ".config")


def _docker_refusing_image(world, image: str, *, snapshot: bool = False) -> str:
    """Fail ``image``'s preflight with (or without) the config snapshot mount."""
    bindir = world["tmp"] / "snapshot-refusal-bin"
    bindir.mkdir()
    stub = bindir / "docker"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'previous=""\n'
        'image=""\n'
        'snapshot=0\n'
        'for argument in "$@"; do\n'
        '  if [ "$previous" = "-f" ] && [ -f "$argument" ]; then\n'
        "    image=\"$(sed -n 's/^[[:space:]]*image:[[:space:]]*//p' \"$argument\" | tail -n1)\"\n"
        '  fi\n'
        '  case "$argument" in\n'
        '    MW_APP_YAML=/opt/modelwatcher-config-snapshot/app.yaml) snapshot=1 ;;\n'
        '  esac\n'
        '  previous=$argument\n'
        'done\n'
        f'[ "$image" = {shlex.quote(image)} ] && [ "$snapshot" = {int(snapshot)} ] && export FAKE_CONFIG_CHECK=invalid\n'
        f'exec {shlex.quote(str(world["tmp"] / "bin" / "docker"))} "$@"\n'
    )
    stub.chmod(0o755)
    return f"{bindir}:{world['env']['PATH']}"


def test_image_rollback_uses_the_last_good_config_snapshot(world):
    """The v1.2.6 -> v1.2.5 unknown-key rollback recreates with the old document.

    The operator edits app.yaml for the new release before the tick (a pre-stop
    capture would copy that same file and still be refused). The last-good
    snapshot was saved by the previous successful deploy, so the rollback
    preflight and recreate use it while the live candidate document stays
    untouched and recoverable.
    """
    config_dir = _live_config(world)
    deployed = _first_image_deploy(
        world, FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_ID="container123", FAKE_CONTAINER_IMAGE="",
    )
    snapshot = _snapshot_dir(world)
    assert (snapshot / "app.yaml").read_text() == OLD_APP
    (config_dir / "app.yaml").write_text(NEW_APP)

    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
        FAKE_CONFIG_DIR=str(config_dir),
        PATH=_docker_refusing_image(world, "sha256:0123456789abcdef"),
        MW_RETRY_BASE_SECONDS="600", MW_RETRY_MAX_SECONDS="3600",
    ))
    assert result.returncode == 1
    assert "start failed" in result.stderr
    assert "using the last-good config snapshot" in result.stderr
    assert "rolled back to" in result.stderr
    assert marker(world).read_text().strip() == deployed
    assert failure_fields(failure_record(world))["target_digest"] == DIGEST_B

    calls_ = calls(world)[before:]
    rollback_preflights = [
        c for c in calls_
        if " run --rm --no-deps -T " in f" {c} "
        and "MW_APP_YAML=/opt/modelwatcher-config-snapshot/app.yaml" in c
    ]
    assert rollback_preflights, calls_
    assert any(f"-v {snapshot}:/opt/modelwatcher-config-snapshot:ro" in c for c in rollback_preflights)
    override = ilog(world, "rollback-override.log")
    text = "\n".join(override)
    assert "MW_APP_YAML: '/opt/modelwatcher-config-snapshot/app.yaml'" in text, text
    assert "MW_MODELS_YAML: '/opt/modelwatcher-config-snapshot/models.yaml'" in text, text
    assert f"- '{snapshot}:/opt/modelwatcher-config-snapshot:ro'" in text, text
    assert ilog(world, "up-image.log")[-1] == "sha256:0123456789abcdef"
    # The operator's candidate document is still there, byte for byte.
    assert (config_dir / "app.yaml").read_text() == NEW_APP
    assert (snapshot / "app.yaml").read_text() == OLD_APP


def _docker_reporting_a_root_owned_live_config(world) -> str:
    """Make `stat` report the live config as root-owned (a root-run updater)."""
    bindir = world["tmp"] / "root-owner-bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "stat"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        "  *%u:%g*)\n"
        '    case "${!#}" in\n'
        "      *config-live*) printf '0:0\\n'; exit 0 ;;\n"
        "    esac ;;\n"
        "esac\n"
        f"exec {shlex.quote(shutil.which('stat') or '/usr/bin/stat')} \"$@\"\n"
    )
    stub.chmod(0o755)
    return f"{bindir}:{world['env']['PATH']}"


def test_last_good_snapshot_is_private_and_keeps_source_modes(world):
    """The snapshot keeps the live visibility, never wider than the live file."""
    config_dir = _live_config(world)
    config_dir.chmod(0o700)
    (config_dir / "app.yaml").chmod(0o600)
    (config_dir / "models.yaml").chmod(0o640)
    _first_image_deploy(
        world, FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_ID="container123", FAKE_CONTAINER_IMAGE="",
    )

    snapshot = _snapshot_dir(world)
    # A private live config stays private: the snapshot is never more permissive
    # and never more restrictive than the mount the container already reads.
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o700
    app_mode = stat.S_IMODE((snapshot / "app.yaml").stat().st_mode)
    assert app_mode == 0o600
    assert app_mode & 0o077 == 0
    # A group-readable source keeps its mode, but is never made more permissive.
    assert stat.S_IMODE((snapshot / "models.yaml").stat().st_mode) == 0o640
    # An absent audits.yaml takes app.yaml's owner and mode, not a hard-coded
    # 0600 that a non-owner container uid could not read.
    assert stat.S_IMODE((snapshot / "audits.yaml").stat().st_mode) == 0o600
    assert stat.S_IMODE((snapshot / "identity").stat().st_mode) == 0o600


def test_snapshot_stays_readable_when_the_live_config_owner_is_not_uid_1000(world):
    """A root-owned 0755 live config produces a 0755 snapshot, not a 0700 one.

    The image runs as uid 1000. A `0700` snapshot owned by root would deny it
    traversal and the rollback would fail on the snapshot it is supposed to use.
    The mode assertion is owner-independent; the stat stub models the root-run
    updater whose live config owner is not the container's uid.
    """
    config_dir = _live_config(world)
    config_dir.chmod(0o755)
    for name in ("app.yaml", "models.yaml"):
        (config_dir / name).chmod(0o644)
    _first_image_deploy(
        world, FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_ID="container123", FAKE_CONTAINER_IMAGE="",
        PATH=_docker_reporting_a_root_owned_live_config(world),
    )

    snapshot = _snapshot_dir(world)
    snapshot_mode = stat.S_IMODE(snapshot.stat().st_mode)
    assert snapshot_mode == 0o755
    # uid 1000 is not the owner, so only the other bits can grant traversal.
    assert snapshot_mode & 0o005 == 0o005
    app_mode = stat.S_IMODE((snapshot / "app.yaml").stat().st_mode)
    assert app_mode == 0o644
    assert stat.S_IMODE((snapshot / "models.yaml").stat().st_mode) == 0o644
    audits_mode = stat.S_IMODE((snapshot / "audits.yaml").stat().st_mode)
    assert audits_mode == app_mode
    assert audits_mode & 0o004 == 0o004
    assert stat.S_IMODE((snapshot / "identity").stat().st_mode) == 0o600

    # The copy kept the live owner (reported as root here), and the synthesized
    # document follows app.yaml's owner, so ownership is aligned with the mode.
    chown_log = ilog(world, "chown.log")
    assert any(
        line.startswith(f"--reference={config_dir} ") for line in chown_log
    ), chown_log
    assert any(
        line.startswith(f"--reference={config_dir / 'app.yaml'} ")
        and line.endswith("/audits.yaml")
        for line in chown_log
    ), chown_log


def test_failed_image_rollback_restores_the_compose_tag_for_a_manual_up(world):
    """A failed rollback must not leave the compose reference on the candidate."""
    config_dir = _live_config(world)
    _first_image_deploy(
        world, FAKE_CONFIG_DIR=str(config_dir), FAKE_IMAGES=IMAGE,
        FAKE_CONTAINER_ID="container123", FAKE_CONTAINER_IMAGE=DIGEST_A,
        FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID, FAKE_UP_IMAGE_ID=A_IMAGE_ID,
    )
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=IMAGE,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID,
        FAKE_UP_FAIL_TIMES="1", FAKE_CONFIG_DIR=str(config_dir),
        # The rollback target cannot load the snapshot it is preflighted with,
        # so the rollback returns before its own retag of IMAGE.
        PATH=_docker_refusing_image(world, A_IMAGE_ID, snapshot=True),
    ))
    assert result.returncode == 1, result.stderr
    assert "rollback to" in result.stderr and "failed" in result.stderr
    assert tag_state(world, IMAGE) == A_IMAGE_ID, (
        "compose tag left on the failed candidate: a manual `docker compose up` "
        f"starts {tag_state(world, IMAGE)}"
    )
    # The failed candidate is removed before the manual-up reference is restored.
    calls_ = calls(world)[before:]
    assert any(" rm -f -s modelwatcher" in f" {c} " for c in calls_), calls_
    assert any(
        f"image tag {A_IMAGE_ID} {IMAGE}" in f" {c} " for c in calls_
    ), calls_


def test_refused_build_preflight_restores_the_compose_tag(world):
    """A pre-stop build refusal points the service tag back at the running image."""
    config_dir = _live_config(world)
    first = run_update(
        world, FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID, FAKE_UP_IMAGE_ID=A_IMAGE_ID,
        FAKE_BUILD_IMAGE_ID=A_IMAGE_ID,
    )
    assert first.returncode == 0, first.stderr
    push(world, "two\n", "two")
    before = len(calls(world))
    result = run_update(
        world, FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID, FAKE_UP_IMAGE_ID=B_IMAGE_ID,
        FAKE_BUILD_IMAGE_ID=B_IMAGE_ID, FAKE_CONFIG_CHECK="invalid",
    )
    assert result.returncode == 1, result.stderr
    assert "was not stopped and the marker is unchanged" in result.stderr
    assert tag_state(world, "testproj-modelwatcher") == A_IMAGE_ID
    calls_ = calls(world)[before:]
    assert not any(re.search(r" (stop|up)( |$)", f" {c} ") for c in calls_), calls_


def test_refused_build_rollback_preflight_restores_the_compose_tag(world):
    """The first-update guard refuses while up; the built candidate tag is undone."""
    first = run_update(
        world, FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID, FAKE_UP_IMAGE_ID=A_IMAGE_ID,
        FAKE_BUILD_IMAGE_ID=A_IMAGE_ID, FAKE_CONFIG_DIR="",
    )
    assert first.returncode == 0, first.stderr
    assert not _snapshot_dir(world).exists()
    push(world, "two\n", "two")
    before = len(calls(world))
    result = run_update(
        world, FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID, FAKE_UP_IMAGE_ID=B_IMAGE_ID,
        FAKE_BUILD_IMAGE_ID=B_IMAGE_ID, FAKE_CONFIG_DIR="",
        PATH=_docker_refusing_image(world, A_IMAGE_ID),
    )
    assert result.returncode == 1, result.stderr
    assert "keeps running" in result.stderr
    assert tag_state(world, "testproj-modelwatcher") == A_IMAGE_ID
    calls_ = calls(world)[before:]
    assert not any(re.search(r" (stop|up)( |$)", f" {c} ") for c in calls_), calls_


def test_failed_build_rollback_restores_the_compose_tag_for_a_manual_up(world):
    """A failed build rollback leaves the service tag on the previous image."""
    config_dir = _live_config(world)
    first = run_update(
        world, FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID, FAKE_UP_IMAGE_ID=A_IMAGE_ID,
        FAKE_BUILD_IMAGE_ID=A_IMAGE_ID,
    )
    assert first.returncode == 0, first.stderr
    push(world, "two\n", "two")
    result = run_update(
        world, FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID, FAKE_UP_IMAGE_ID=B_IMAGE_ID,
        FAKE_BUILD_IMAGE_ID=B_IMAGE_ID, FAKE_UP_FAIL_TIMES="1",
        PATH=_docker_refusing_image(world, A_IMAGE_ID, snapshot=True),
    )
    assert result.returncode == 1, result.stderr
    assert f"config preflight failed for {A_IMAGE_ID}" in result.stderr
    assert "the rollback was not attempted" in result.stderr
    assert tag_state(world, "testproj-modelwatcher") == A_IMAGE_ID, (
        "a manual `docker compose up` would start the failed build candidate"
    )


def test_build_rollback_resolves_a_short_running_image_id(world):
    """A short `.Image` resolves to the full id the rollback tag names."""
    config_dir = _live_config(world)
    short_a = "sha256:" + "a" * 12
    Path(world["env"]["FAKE_IMAGE_ALIASES"]).write_text(f"{short_a}={A_IMAGE_ID}\n")
    first = run_update(
        world, FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID, FAKE_UP_IMAGE_ID=A_IMAGE_ID,
        FAKE_BUILD_IMAGE_ID=A_IMAGE_ID,
    )
    assert first.returncode == 0, first.stderr
    # The next tick sees the running container through a short id, as a
    # hand-written record or a short inspect can supply.
    Path(world["env"]["FAKE_RUNNING_IMAGE_STATE"]).write_text(short_a)
    push(world, "two\n", "two")
    result = run_update(
        world, FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_IMAGE_ID=short_a, FAKE_UP_IMAGE_ID=B_IMAGE_ID,
        FAKE_BUILD_IMAGE_ID=B_IMAGE_ID, FAKE_UP_FAIL_TIMES="1",
    )
    assert result.returncode == 1, result.stderr
    assert "rollback succeeded" in result.stderr, result.stderr
    assert tag_state(world, "testproj-modelwatcher") == A_IMAGE_ID


def test_first_update_without_a_snapshot_refuses_before_stopping(world):
    """No last-good snapshot: the rollback target is preflighted while up."""
    deployed = _first_image_deploy(world)
    assert not _snapshot_dir(world).exists()
    live = _live_config(world)

    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=IMAGE,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
        FAKE_CONFIG_DIR=str(live),
        PATH=_docker_refusing_one_image(world, "sha256:0123456789abcdef"),
    ))
    assert result.returncode == 1
    assert "no last-good config snapshot exists" in result.stderr
    assert "save the pre-update config before editing it" in result.stderr
    assert "MW_ALLOW_UNRECOVERABLE_ROLLBACK=1" in result.stderr
    calls_ = calls(world)[before:]
    assert not any(re.search(r" (stop|up)( |$)", f" {c} ") for c in calls_), calls_
    assert marker(world).read_text().strip() == deployed
    assert live.joinpath("app.yaml").read_text() == OLD_APP


def test_unrecoverable_rollback_opt_in_proceeds_after_the_refusal(world):
    """MW_ALLOW_UNRECOVERABLE_ROLLBACK=1 is explicit; the refusal is not bypassed silently."""
    deployed = _first_image_deploy(world)
    live = _live_config(world)
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=IMAGE,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
        FAKE_CONFIG_DIR=str(live),
        PATH=_docker_refusing_one_image(world, "sha256:0123456789abcdef"),
        MW_ALLOW_UNRECOVERABLE_ROLLBACK="1",
    ))
    assert result.returncode == 1
    assert "MW_ALLOW_UNRECOVERABLE_ROLLBACK=1" in result.stderr
    assert any(" stop " in f" {c} " for c in calls(world)[before:])
    assert marker(world).read_text().strip() == deployed


def test_build_rollback_preflights_the_snapshot_document(world):
    """A build-mode rollback must name the config cause, not attempt a doomed start."""
    config_dir = _live_config(world)
    assert run_update(world, FAKE_CONFIG_DIR=str(config_dir)).returncode == 0
    deployed = marker(world).read_text().strip()
    push(world, "two\n", "two")
    before = len(calls(world))
    result = run_update(
        world,
        FAKE_CONFIG_DIR=str(config_dir),
        FAKE_UP_FAIL_TIMES="1",
        PATH=_docker_refusing_one_image(world, "sha256:0123456789abcdef"),
    )
    assert result.returncode == 1
    assert "start failed" in result.stderr
    assert "config preflight failed for sha256:0123456789abcdef" in result.stderr
    assert "testing.max_stream_bytes is required" in result.stderr
    assert "the rollback was not attempted and the marker is unchanged" in result.stderr
    calls_ = calls(world)[before:]
    old_preflights = [
        c for c in calls_
        if " run --rm --no-deps -T " in f" {c} "
        and "MW_APP_YAML=/opt/modelwatcher-config-snapshot/app.yaml" in c
    ]
    assert old_preflights, calls_
    ups = [c for c in calls_ if " up " in f" {c} "]
    assert len(ups) == 1, calls_
    assert "--force-recreate" not in ups[0], calls_
    tags = [c for c in calls_ if " tag " in f" {c} "]
    # The snapshot tag is created before the rollback preflight, and the failed
    # rollback restores the compose reference to the running image so a manual
    # `up` cannot start the failed candidate.
    assert tags[0] == "tag sha256:0123456789abcdef testproj-modelwatcher:rollback", tags
    assert "image tag sha256:0123456789abcdef testproj-modelwatcher" in tags, tags
    assert tag_state(world, "testproj-modelwatcher") == "sha256:0123456789abcdef"
    assert marker(world).read_text().strip() == deployed
    assert not failure_record(world).exists()


def test_build_rollback_recreates_with_the_last_good_snapshot(world):
    """Build-mode rollback uses the same saved-document recovery as image mode."""
    config_dir = _live_config(world)
    assert run_update(world, FAKE_CONFIG_DIR=str(config_dir)).returncode == 0
    deployed = marker(world).read_text().strip()
    snapshot = _snapshot_dir(world)
    assert (snapshot / "app.yaml").read_text() == OLD_APP
    (config_dir / "app.yaml").write_text(NEW_APP)
    push(world, "two\n", "two")
    before = len(calls(world))
    result = run_update(
        world,
        FAKE_CONFIG_DIR=str(config_dir),
        FAKE_UP_FAIL_TIMES="1",
        PATH=_docker_refusing_image(world, "sha256:0123456789abcdef"),
    )
    assert result.returncode == 1
    assert "start failed" in result.stderr
    assert "using the last-good config snapshot" in result.stderr
    assert "rollback succeeded" in result.stderr
    calls_ = calls(world)[before:]
    ups = [c for c in calls_ if " up " in f" {c} "]
    assert len(ups) == 2, calls_
    assert "--force-recreate" in ups[1] and ".rollback.compose." in ups[1]
    assert ilog(world, "up-image.log")[-1] == "sha256:0123456789abcdef"
    override = "\n".join(ilog(world, "rollback-override.log"))
    assert "MW_APP_YAML: '/opt/modelwatcher-config-snapshot/app.yaml'" in override
    assert (config_dir / "app.yaml").read_text() == NEW_APP
    assert marker(world).read_text().strip() == deployed


def test_compose_files_allow_a_graceful_shutdown():
    for name in ("compose.modelwatcher.yaml", "compose.modelwatcher.build.yaml"):
        assert "stop_grace_period: 60s" in (ROOT / name).read_text(), name


def test_compose_commands_exec_uvicorn_so_stop_reaches_the_app():
    """`docker compose stop` signals PID 1 only.

    `sh -c "uvicorn …"` leaves dash as PID 1, and dash does not forward SIGTERM
    to a foreground child, so the lifespan drain (write batcher, SQLite close,
    WAL checkpoint) never runs and `stop_grace_period` is decorative. The image
    CMD execs for the same reason; every compose command that launches uvicorn
    must too.
    """
    checked: list[str] = []
    for name in ("compose.modelwatcher.yaml", "compose.modelwatcher.build.yaml"):
        document = yaml.safe_load((ROOT / name).read_text())
        command = document["services"]["modelwatcher"].get("command")
        if command is None:
            continue  # inherits the image CMD (test_release_tooling pins it)
        checked.append(name)
        assert command[:2] == ["sh", "-c"], f"{name}: {command}"
        assert command[2].startswith("exec uvicorn "), f"{name}: {command[2]}"
    assert "compose.modelwatcher.build.yaml" in checked, "the build command was not exercised"


# ---------------------------------------------------------------------------
# Config preflight: the candidate image validates the mounted config before
# anything is stopped, in both modes and with the candidate's own identity.
# ---------------------------------------------------------------------------


def _preflight_calls(world) -> list[str]:
    return [c for c in calls(world) if " run --rm --no-deps -T " in f" {c} "]


def _preflight_call(world) -> str:
    matches = _preflight_calls(world)
    assert len(matches) == 1, matches
    return matches[0]


def _stop_index(world) -> int:
    return next(
        i for i, c in enumerate(calls(world)) if " stop " in f" {c} "
    )


def _assert_no_preflight_residue(world) -> None:
    assert list(Path(world["env"]["MW_STATE_FILE"]).parent.glob("deployed.preflight.*")) == []


def _docker_refusing_one_image(world, image: str) -> str:
    """A docker stub whose preflight fails only for ``image``.

    Every call is delegated to the world's fake docker (which records argv and
    implements the compose verbs); only a compose ``run`` whose one-run override
    pins ``image`` sets the harness's invalid-config mode. That makes the
    candidate preflight pass while the rollback target's preflight refuses, so a
    test can prove the rollback image is checked before it is tagged or run.
    """
    bindir = world["tmp"] / "image-refusal-bin"
    bindir.mkdir()
    stub = bindir / "docker"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'previous=""\n'
        'image=""\n'
        'for argument in "$@"; do\n'
        '  if [ "$previous" = "-f" ] && [ -f "$argument" ]; then\n'
        "    image=\"$(sed -n 's/^[[:space:]]*image:[[:space:]]*//p' \"$argument\")\"\n"
        '  fi\n'
        '  previous=$argument\n'
        'done\n'
        f'[ "$image" = {shlex.quote(image)} ] && export FAKE_CONFIG_CHECK=invalid\n'
        f'exec {shlex.quote(str(world["tmp"] / "bin" / "docker"))} "$@"\n'
    )
    stub.chmod(0o755)
    return f"{bindir}:{world['env']['PATH']}"


def test_build_mode_validates_the_mounted_config_before_the_first_stop(world):
    result = run_update(world)
    assert result.returncode == 0, result.stderr

    checks = _preflight_calls(world)
    # The candidate is checked first; the harness world already has a running
    # container, so the no-snapshot rollback guard checks that target too. Both
    # run before the stop.
    assert len(checks) == 2, checks
    check = checks[0]
    assert "--entrypoint python3" in check
    assert "MW_DATA_DIR=/tmp/modelwatcher-config-check" in check
    assert "MW_DISABLE_TESTS=1" in check
    assert "check_config.py:/opt/modelwatcher-config-check.py:ro" in check
    assert "/opt/modelwatcher-config-check.py" in check
    # The one-run override pins exactly the built reference for the candidate.
    check_images = ilog(world, "config-check-image.log")
    assert check_images[0] == "testproj-modelwatcher"
    assert "sha256:0123456789abcdef" in check_images, check_images
    assert calls(world).index(check) < _stop_index(world)
    assert "validating the deployed config with testproj-modelwatcher" in result.stdout
    assert marker(world).read_text().strip() == head(world)
    _assert_no_preflight_residue(world)


def test_image_mode_validates_the_pulled_digest_before_stop(world):
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=DIGEST_A,
        FAKE_IMAGE_ID="", FAKE_CONTAINER_ID="",
    ))
    assert result.returncode == 0, result.stderr

    check = _preflight_call(world)
    assert ilog(world, "config-check-image.log")[-1] == DIGEST_A
    assert calls(world).index(check) < _stop_index(world)
    assert f"validating the deployed config with {DIGEST_A}" in result.stdout
    assert marker(world).read_text().strip() == DIGEST_A
    _assert_no_preflight_residue(world)


@pytest.mark.parametrize(
    ("service_image", "restores_tag"),
    [(IMAGE, True), (DIGEST_B, False)],
)
def test_image_invalid_config_refuses_before_stop_and_keeps_the_marker(
    world, service_image, restores_tag
):
    deployed = _first_image_deploy(world)
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=service_image, FAKE_CONTAINER_IMAGE=DIGEST_A,
        FAKE_CONFIG_CHECK="invalid",
    ))
    assert result.returncode == 1
    assert "config preflight failed" in result.stderr
    assert "testing.max_stream_bytes is required" in result.stderr
    assert "was not stopped and the marker is unchanged" in result.stderr
    # One bounded reason: the compose progress line is not part of it.
    assert "level=warning" not in result.stderr
    calls_ = calls(world)[before:]
    assert not any(" stop " in f" {c} " for c in calls_)
    assert not any(" up " in f" {c} " for c in calls_)
    # The pull moved the compose tag before the preflight ran. A tag reference
    # is put back on the image that was running; a digest-pinned reference has
    # no tag to restore and is left alone.
    tags = [c for c in calls_ if " tag " in f" {c} "]
    if restores_tag:
        assert tags == [f"image tag sha256:0123456789abcdef {IMAGE}"], tags
        restored = [
            line for line in result.stdout.splitlines()
            if "restored the compose tag" in line
        ]
        assert len(restored) == 1, restored
        assert IMAGE in restored[0] and "sha256:0123456789abcdef" in restored[0]
    else:
        assert tags == [], tags
        assert "digest-pinned; no tag to restore" in result.stdout
    assert marker(world).read_text().strip() == deployed
    # A refused config is not a failed target: nothing is recorded and the
    # rollback record is not planted, so fixing the document retries next tick.
    assert not failure_record(world).exists()
    assert not _rollback_record(world).exists()
    _assert_no_preflight_residue(world)


def test_refused_preflight_still_exits_nonzero_when_the_tag_restore_fails(world):
    """A failed retag is reported, but it cannot turn a refusal into a deploy."""
    deployed = _first_image_deploy(world)
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=IMAGE, FAKE_CONTAINER_IMAGE=DIGEST_A,
        FAKE_CONFIG_CHECK="invalid", FAKE_DOCKER_FAIL_TAG="1",
    ))
    assert result.returncode == 1
    assert "config preflight failed" in result.stderr
    assert "could not restore the compose tag" in result.stderr
    calls_ = calls(world)[before:]
    assert not any(" stop " in f" {c} " for c in calls_)
    assert not any(" up " in f" {c} " for c in calls_)
    assert marker(world).read_text().strip() == deployed
    assert not failure_record(world).exists()
    _assert_no_preflight_residue(world)


def test_rollback_preflights_the_restored_image(world):
    """A first update with no snapshot refuses before stopping, service still up.

    The rollback target would run with the live document (there is no last-good
    snapshot yet), and the old image rejects it. The guard runs that check before
    the stop, so the healthy service is never taken down for an update that
    could not be rolled back.
    """
    deployed = _first_image_deploy(world)
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=IMAGE,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
        PATH=_docker_refusing_one_image(world, "sha256:0123456789abcdef"),
    ))
    assert result.returncode == 1
    assert "config preflight failed for sha256:0123456789abcdef" in result.stderr
    assert "testing.max_stream_bytes is required" in result.stderr
    assert "the rollback was not attempted and the marker is unchanged" in result.stderr
    assert "no last-good config snapshot exists" in result.stderr
    assert "save the pre-update config before editing it" in result.stderr
    assert "MW_ALLOW_UNRECOVERABLE_ROLLBACK=1" in result.stderr
    calls_ = calls(world)[before:]
    assert not any(" stop " in f" {c} " for c in calls_), calls_
    # The pull moved the compose tag before the candidate preflight; the refusal
    # puts it back on the running image. It never touches the rollback tag or
    # recreates anything.
    assert [c for c in calls_ if " tag " in f" {c} "] == [
        f"image tag sha256:0123456789abcdef {IMAGE}"
    ], calls_
    assert "refusing to update modelwatcher" in result.stderr
    assert marker(world).read_text().strip() == deployed
    _assert_no_preflight_residue(world)


def test_build_invalid_config_refuses_after_the_build_and_before_stop(world):
    before = len(calls(world))
    result = run_update(world, FAKE_CONFIG_CHECK="invalid")
    assert result.returncode == 1
    assert "config preflight failed" in result.stderr
    calls_ = calls(world)[before:]
    assert any(" build " in f" {c} " for c in calls_), calls_
    assert not any(" stop " in f" {c} " for c in calls_)
    assert not any(" up " in f" {c} " for c in calls_)
    assert not marker(world).exists()
    _assert_no_preflight_residue(world)


def test_config_preflight_tool_failure_refuses_instead_of_deploying(world):
    deployed = _first_image_deploy(world)
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B, FAKE_CONTAINER_IMAGE=DIGEST_A,
        FAKE_CONFIG_CHECK="tool",
    ))
    assert result.returncode == 1
    assert "config preflight failed" in result.stderr
    assert "failed to start preflight container" in result.stderr
    assert "was not stopped and the marker is unchanged" in result.stderr
    assert not any(" stop " in f" {c} " for c in calls(world)[before:])
    assert marker(world).read_text().strip() == deployed
    assert not failure_record(world).exists()
    _assert_no_preflight_residue(world)


def test_config_preflight_reason_is_one_bounded_line(world):
    _first_image_deploy(world)
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B, FAKE_CONTAINER_IMAGE=DIGEST_A,
        FAKE_CONFIG_CHECK="long",
    ))
    assert result.returncode == 1
    reasons = [line for line in result.stderr.splitlines() if "config preflight failed" in line]
    assert len(reasons) == 1, reasons
    reason = reasons[0].split(f"config preflight failed for {DIGEST_B}: ", 1)[1]
    reason = reason.split("; modelwatcher was not stopped", 1)[0]
    assert len(reason) == 200
    assert reason.endswith("x" * 50)


@pytest.mark.parametrize("value", ["abc", "0", "00", "-1", "1.5"])
def test_config_check_timeout_must_be_a_positive_whole_number(world, value):
    result = run_update(world, MW_CONFIG_CHECK_TIMEOUT=value)
    assert result.returncode == 2, result.stderr
    assert "MW_CONFIG_CHECK_TIMEOUT must be a positive whole number of seconds" in result.stderr
    assert calls(world) == [], calls(world)


def test_build_mode_bounds_the_config_preflight_and_refuses(world):
    """A parked checker is refused by the updater, not by an external signal."""
    assert run_update(world).returncode == 0
    deployed = marker(world).read_text().strip()
    push(world, "two\n", "two")
    before = len(calls(world))
    started = time.monotonic()
    result = run_update(
        world, MW_CONFIG_CHECK_TIMEOUT="2", FAKE_CONFIG_CHECK_SLEEP="30",
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 1, result.stderr
    assert elapsed < 20, f"the preflight deadline did not bound the tick ({elapsed:.1f}s)"
    reasons = [line for line in result.stderr.splitlines() if "config preflight failed" in line]
    assert len(reasons) == 1, reasons
    assert "the config preflight exceeded 2s and was stopped" in result.stderr
    assert "modelwatcher was not stopped and the marker is unchanged" in result.stderr
    calls_ = calls(world)[before:]
    assert not any(re.search(r" (stop|up)( |$)", f" {c} ") for c in calls_), calls_
    assert marker(world).read_text().strip() == deployed
    assert not failure_record(world).exists()
    _assert_no_preflight_residue(world)
    assert list(marker(world).parent.glob("deployed.rollback.compose.*")) == []
    # The next tick is neither locked out nor still parked: it deploys.
    retry = run_update(world)
    assert retry.returncode == 0, retry.stderr
    assert marker(world).read_text().strip() == head(world)


def test_config_preflight_hard_kills_a_checker_that_ignores_term(world):
    """`timeout --kill-after` turns a TERM-ignoring checker into a refusal."""
    assert run_update(world).returncode == 0
    deployed = marker(world).read_text().strip()
    push(world, "two\n", "two")
    before = len(calls(world))
    started = time.monotonic()
    result = run_update(
        world, MW_CONFIG_CHECK_TIMEOUT="1", FAKE_CONFIG_CHECK_SLEEP="30",
        FAKE_CONFIG_CHECK_IGNORE_TERM="1",
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 1, result.stderr
    assert elapsed < 25, f"the hard kill did not bound the tick ({elapsed:.1f}s)"
    assert "the config preflight exceeded 1s and was stopped" in result.stderr
    assert marker(world).read_text().strip() == deployed
    assert not failure_record(world).exists()
    assert not any(re.search(r" (stop|up)( |$)", f" {c} ") for c in calls(world)[before:])
    _assert_no_preflight_residue(world)


def test_image_mode_bounded_preflight_restores_the_compose_tag(world):
    deployed = _first_image_deploy(world)
    before = len(calls(world))
    result = run_update(world, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=IMAGE, FAKE_CONTAINER_IMAGE=DIGEST_A,
        MW_CONFIG_CHECK_TIMEOUT="2", FAKE_CONFIG_CHECK_SLEEP="30",
    ))
    assert result.returncode == 1, result.stderr
    assert "the config preflight exceeded 2s and was stopped" in result.stderr
    calls_ = calls(world)[before:]
    assert f"image tag sha256:0123456789abcdef {IMAGE}" in calls_
    assert not any(re.search(r" (stop|up)( |$)", f" {c} ") for c in calls_), calls_
    assert marker(world).read_text().strip() == deployed
    assert not failure_record(world).exists()
    _assert_no_preflight_residue(world)


@pytest.mark.parametrize(
    ("new_image", "renamed_service"),
    [
        ("testproj-modelwatcher", False),
        ("testproj-modelwatcher-v2", False),
        ("testproj-modelwatcher-v2", True),
    ],
)
def test_build_rollback_recreates_the_snapshot_image_not_the_new_reference(
    world, new_image, renamed_service
):
    """A release may rename the compose image or service; rollback must not care."""
    assert run_update(world).returncode == 0
    deployed = marker(world).read_text().strip()
    old_id = "sha256:0123456789abcdef"
    candidate_id = "sha256:fedcba9876543210"
    if new_image != "testproj-modelwatcher":
        write_compose(
            world,
            f"services:\n  modelwatcher:\n    image: {new_image}\n    build: .\n"
            "  sidecar:\n    image: sidecar-image\n",
        )
    push(world, "two\n", "two")
    before = len(calls(world))
    started_images = len(ilog(world, "up-image.log"))
    overrides = {"FAKE_COMPOSE_SERVICES": "modelwatcher-v2\nsidecar"} if renamed_service else {}
    result = run_update(
        world,
        FAKE_IMAGES=new_image,
        FAKE_CONTAINER_IMAGE="testproj-modelwatcher",
        FAKE_BUILD_IMAGE_ID=candidate_id,
        FAKE_UP_FAIL_TIMES="1",
        **overrides,
    )
    assert result.returncode == 1
    assert "start failed" in result.stderr
    calls_ = calls(world)[before:]
    ups = [c for c in calls_ if " up " in f" {c} "]
    started = ilog(world, "up-image.log")[started_images:]
    if renamed_service:
        # A safe restore is impossible: refuse loudly instead of recreating a
        # bare service from the override and claiming the snapshot is back.
        assert len(ups) == 1, calls_
        assert "refusing to roll back modelwatcher" in result.stderr
        assert "no longer defines that service" in result.stderr
        assert "rollback succeeded" not in result.stderr
        assert started == [candidate_id], started
    else:
        assert len(ups) == 2, calls_
        assert "--force-recreate" in ups[1] and ".rollback.compose." in ups[1]
        assert f"image {old_id}" in result.stderr
        assert "rollback succeeded" in result.stderr
        # The candidate start resolved the new compose reference; the rollback
        # recreate resolved the snapshot tag, which still names the old id.
        assert started == [candidate_id, old_id], started
        assert f"tag {old_id} testproj-modelwatcher:rollback" in calls_
        assert "tag testproj-modelwatcher:rollback testproj-modelwatcher" in calls_
    assert marker(world).read_text().strip() == deployed
    assert list(marker(world).parent.glob("deployed.rollback.compose.*")) == []
    _assert_no_preflight_residue(world)


# ---------------------------------------------------------------------------
# Signal cleanup: one EXIT/INT/TERM trap owns every temporary file. A tick
# killed while the config preflight or a digest-pinned rollback is parked must
# leave neither its mode-600 override nor a marker/failure record behind.
# ---------------------------------------------------------------------------


def _wait_for_file(path: Path, label: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    pytest.fail(f"timed out waiting for {label}: {path}")


def _sigterm_update(proc: subprocess.Popen) -> tuple[str, str]:
    """Send SIGTERM to the update's own process group and collect its output."""
    assert proc.poll() is None, "the update exited before the signal"
    os.killpg(proc.pid, signal.SIGTERM)
    return proc.communicate(timeout=20)


def _reap_update(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()


def test_temp_cleanup_traps_one_owner_and_every_mktemp_is_registered():
    lines = UPDATE.read_text().splitlines()
    assert "trap cleanup_temp_files EXIT" in lines
    assert "trap 'signal_exit 130' INT" in lines
    assert "trap 'signal_exit 143' TERM" in lines
    mktemps = [i for i, line in enumerate(lines) if '"$(mktemp ' in line]
    assert mktemps, "update.sh no longer creates a temporary file"
    for index in mktemps:
        following = "\n".join(lines[index + 1:index + 8])
        assert "register_temp_file" in following, (
            f"unregistered temporary file at update.sh:{index + 1}: "
            f"{lines[index].strip()}"
        )


def test_sigterm_during_config_preflight_removes_its_override(world):
    started = world["tmp"] / "preflight.started"
    proc = popen_update(
        world, new_session=True,
        FAKE_CONFIG_CHECK_STARTED=str(started),
        FAKE_CONFIG_CHECK_SLEEP="30",
    )
    try:
        _wait_for_file(started, "the config preflight")
        stdout, stderr = _sigterm_update(proc)
    finally:
        _reap_update(proc)

    assert "validating the deployed config with testproj-modelwatcher" in stdout
    state_dir = marker(world).parent
    preflight_residue = list(state_dir.glob("deployed.preflight.*"))
    rollback_residue = list(state_dir.glob("deployed.rollback.compose.*"))
    assert proc.returncode == 128 + signal.SIGTERM, (
        proc.returncode, preflight_residue, rollback_residue, stdout, stderr
    )
    assert preflight_residue == []
    assert rollback_residue == []
    assert not marker(world).exists()
    assert not failure_record(world).exists()
    assert not any(" stop " in f" {c} " for c in calls(world))


def test_sigterm_during_rollback_override_removes_it(world):
    deployed = _first_image_deploy(world)
    started = world["tmp"] / "rollback-up.started"
    proc = popen_update(world, new_session=True, **_image(
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
        FAKE_ROLLBACK_UP_STARTED=str(started),
        FAKE_ROLLBACK_UP_SLEEP="30",
    ))
    try:
        _wait_for_file(started, "the rollback compose up")
        stdout, stderr = _sigterm_update(proc)
    finally:
        _reap_update(proc)

    assert "start failed" in stderr
    rollback_ups = [
        c for c in calls(world)
        if " up " in f" {c} " and ".rollback.compose." in c
    ]
    assert len(rollback_ups) == 1, calls(world)
    state_dir = marker(world).parent
    preflight_residue = list(state_dir.glob("deployed.preflight.*"))
    rollback_residue = list(state_dir.glob("deployed.rollback.compose.*"))
    assert proc.returncode == 128 + signal.SIGTERM, (
        proc.returncode, preflight_residue, rollback_residue, stdout, stderr
    )
    assert preflight_residue == []
    assert rollback_residue == []
    assert marker(world).read_text().strip() == deployed
    assert not failure_record(world).exists()
