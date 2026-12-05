"""Regression prevention for the round-33 S6 deploy/release findings.

Each case reproduces a confirmed v1.2.8 defect at the owner that was fixed:

* S6-R33-1: a successful build rollback must restore the current compose
  reference, not only the old checkout's reference.
* S6-R33-2: the build-mode "already deployed" fast path must recover a SIGKILL
  snapshot aside before it exits.
* S6-R33-3: a row-budget-valid history that overflows ``datetime`` must be
  refused before the database or YAML exists.
* S6-R33-4: a bumped release tag must still satisfy the 18-digit tag grammar.
* S6-R33-N1: a trappable signal after the pull/build must put the last-good
  compose reference back without discarding a container.

All updater cases use the shared fake Docker/compose/git harness; no real
daemon, systemd, crontab, service, tag, or remote is touched.
"""
from __future__ import annotations

import importlib.util
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from _deploy_harness import (
    UPDATE,
    calls,
    env,
    ilog,
    make_world,
    marker,
    popen_update,
    push,
    run_update,
    tag_state,
    write_compose,
)

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64
REF = "testproj-modelwatcher"
REF2 = "testproj-modelwatcher-v2"
SCALE = ROOT / "scripts" / "util" / "scale_test_db.py"
NEXT_VERSION = ROOT / "scripts" / "util" / "next_version.py"


@pytest.fixture()
def world(tmp_path: Path):
    return make_world(tmp_path)


def _clean_env() -> dict[str, str]:
    """The subprocess environment without the runner's MW_* overrides."""
    return {key: value for key, value in os.environ.items() if not key.startswith("MW_")}


def _config_with_example(tmp_path: Path) -> Path:
    import shutil

    config = tmp_path / "config"
    config.mkdir()
    shutil.copy(ROOT / "config" / "app.yaml.example", config / "app.yaml")
    return config


def _live_config(world) -> Path:
    path = world["tmp"] / "live-config"
    path.mkdir(exist_ok=True)
    (path / "app.yaml").write_text("notifications:\n  push:\n    max_per_client: 3\n")
    (path / "models.yaml").write_text("providers: []\n")
    return path


def _manual_up(world, image: str) -> str:
    log = world["tmp"] / "manual-up-image.log"
    if log.exists():
        log.unlink()
    subprocess.run(
        [str(world["tmp"] / "bin" / "docker"), "compose", "up", "-d", "modelwatcher"],
        env=env(world, FAKE_IMAGES=image, FAKE_UP_IMAGE_LOG=str(log)),
        check=True, capture_output=True, text=True,
    )
    return log.read_text().strip().splitlines()[-1] if log.exists() else ""


# --- S6-R33-1 ---------------------------------------------------------------


def test_build_successful_rollback_restores_the_renamed_compose_reference(world):
    """A manual `up` after a successful rollback must start the old image."""
    assert run_update(world, FAKE_BUILD_IMAGE_ID=A, FAKE_UP_IMAGE_ID=A).returncode == 0
    deployed = marker(world).read_text().strip()
    write_compose(
        world,
        f"services:\n  modelwatcher:\n    image: {REF2}\n    build: .\n"
        "  sidecar:\n    image: sidecar-image\n",
    )
    push(world, "two\n", "two")
    before = len(ilog(world, "up-image.log"))
    result = run_update(
        world, FAKE_IMAGES=REF2, FAKE_BUILD_IMAGE_ID=B, FAKE_UP_FAIL_TIMES="1",
    )
    assert result.returncode == 1
    assert "rollback succeeded" in result.stderr, result.stderr
    output = result.stdout + result.stderr
    assert f"restored the compose tag {REF2}" in output, output
    started = ilog(world, "up-image.log")[before:]
    assert started[-1] == A, started
    assert tag_state(world, REF2) == A, tag_state(world, REF2)
    assert _manual_up(world, REF2) == A
    assert marker(world).read_text().strip() == deployed
    # The old checkout's own reference is still restored too.
    assert tag_state(world, REF) == A
    # The success restore must not discard the container it just recreated.
    assert not any(" rm " in f" {c} " for c in calls(world)), calls(world)


# --- S6-R33-2 ---------------------------------------------------------------


def test_build_already_deployed_fast_path_recovers_a_sigkill_snapshot_aside(world):
    """The build fast path must restore an orphaned `.old.*` before exiting."""
    config = _live_config(world)
    assert run_update(world, FAKE_CONFIG_DIR=str(config)).returncode == 0
    snapshot = Path(world["env"]["MW_STATE_FILE"] + ".config")
    identity = (snapshot / "identity").read_text()
    aside = Path(str(snapshot) + ".old.999999")
    snapshot.rename(aside)
    before = len((world["tmp"] / "docker.log").read_text().splitlines())
    result = run_update(world, FAKE_CONFIG_DIR=str(config))
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "already deployed" in output, output
    assert "recovered the last-good config snapshot" in output, output
    assert snapshot.is_dir() and (snapshot / "app.yaml").is_file()
    assert (snapshot / "identity").read_text() == identity
    assert list(snapshot.parent.glob(snapshot.name + ".old.*")) == []
    # The fast path still does not build, stop, up, or tag.
    after = (world["tmp"] / "docker.log").read_text().splitlines()[before:]
    mutating = [
        c for c in after
        if any(f" {verb} " in f" {c} " for verb in ("build", "stop", "up", "tag"))
    ]
    assert mutating == [], mutating


# --- S6-R33-3 ---------------------------------------------------------------


def _scale_module():
    spec = importlib.util.spec_from_file_location("scale_r33", SCALE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_out_of_datetime_months_is_refused_before_any_output(tmp_path):
    """1x1 at 30,000 months is under MAX_ROWS but outside datetime."""
    from backend import config_validation

    config = _config_with_example(tmp_path)
    data = tmp_path / "data"
    result = subprocess.run(
        [
            PY, str(SCALE),
            "--providers", "1", "--models-per", "1", "--months", "30000",
            "--data-dir", str(data), "--config-dir", str(config),
        ],
        capture_output=True, text=True, timeout=120, env=_clean_env(),
    )
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert result.returncode == 2, result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    assert "longer than" in lines[-1], lines
    assert f"{config_validation.MAX_DAYS:,} days" in lines[-1], lines
    assert not (data / "metrics-scale-test.db").exists()
    assert sorted(p.name for p in config.iterdir()) == ["app.yaml"]


def test_span_boundary_uses_the_loader_owner():
    """At/below the loader's ``MAX_DAYS`` is accepted; no copy exists here."""
    import argparse

    from backend import config_validation

    module = _scale_module()
    assert not hasattr(module, "MAX_HISTORY_DAYS"), (
        "the generator must read backend.config_validation.MAX_DAYS instead "
        "of owning a second 100-year literal"
    )
    accepted_months = config_validation.MAX_DAYS // 30  # whole months <= bound
    parser = argparse.ArgumentParser(prog="scale_test_db.py")
    args = argparse.Namespace(
        providers=1, models_per=1, months=accepted_months,
        bench_interval=module.BENCH_INTERVAL,
        health_interval=module.HEALTH_INTERVAL,
    )
    total_models, n_bench, n_health = module._validate_scale_budget(parser, args)
    assert total_models == 1
    assert total_models * (n_bench + n_health) <= module.MAX_ROWS
    assert (
        module._history_span_seconds(accepted_months)
        <= config_validation.MAX_DAYS * 86400
    )


def test_span_just_over_the_loader_owner_is_refused_before_output(tmp_path):
    """One whole month past the owner's bound writes nothing."""
    from backend import config_validation

    config = _config_with_example(tmp_path)
    data = tmp_path / "data"
    months = config_validation.MAX_DAYS // 30 + 1
    result = subprocess.run(
        [
            PY, str(SCALE),
            "--providers", "1", "--models-per", "1", "--months", str(months),
            "--data-dir", str(data), "--config-dir", str(config),
        ],
        capture_output=True, text=True, timeout=120, env=_clean_env(),
    )
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert result.returncode == 2, result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    assert f"scale-test maximum of {config_validation.MAX_DAYS:,} days" in lines[-1], lines
    assert not (data / "metrics-scale-test.db").exists()
    assert sorted(p.name for p in config.iterdir()) == ["app.yaml"]


def test_six_month_history_is_still_generated(tmp_path):
    """A legal history under the span bound keeps working end to end."""
    config = _config_with_example(tmp_path)
    data = tmp_path / "data"
    result = subprocess.run(
        [
            PY, str(SCALE),
            "--providers", "1", "--models-per", "1", "--months", "6",
            "--data-dir", str(data), "--config-dir", str(config),
        ],
        capture_output=True, text=True, timeout=180, env=_clean_env(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    db = data / "metrics-scale-test.db"
    assert db.is_file()
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM test_results").fetchone()[0] > 0


# --- S6-R33-4 ---------------------------------------------------------------


def _tagged_repo(tmp_path: Path, tag: str, heading: str, message: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *args: subprocess.run(  # noqa: E731 - tiny local git wrapper
        args, cwd=repo, check=True, capture_output=True, text=True,
    )
    run("git", "init", "-b", "main")
    run("git", "config", "user.email", "test@example.com")
    run("git", "config", "user.name", "Test")
    (repo / "docs").mkdir()
    (repo / "docs" / "UPGRADING.md").write_text(
        f"## {heading}\n\nNo upgrade action required.\n", encoding="utf-8"
    )
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    run("git", "add", ".")
    run("git", "commit", "-m", "base")
    run("git", "tag", tag)
    (repo / "change.txt").write_text("change\n", encoding="utf-8")
    run("git", "add", ".")
    run("git", "commit", "-m", message)
    return repo


def _run_next_version(repo: Path, tmp_path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            PY, str(NEXT_VERSION), "--repo", str(repo),
            "--upgrading-file", str(repo / "docs" / "UPGRADING.md"),
            "--notes-file", str(tmp_path / "notes.md"),
            "--github-output", str(tmp_path / "github-output"),
        ],
        capture_output=True, text=True, timeout=60,
    )


@pytest.mark.parametrize(
    ("tag", "heading", "message"),
    [
        ("v999999999999999999.0.0", "v1000000000000000000.0.0",
         "feat!: break everything"),
        ("v1.999999999999999999.0", "v1.1000000000000000000.0",
         "feat: add a feature"),
        ("v1.0.999999999999999999", "v1.0.1000000000000000000",
         "fix: repair a bug"),
    ],
)
def test_max_component_bump_is_refused_not_emitted(tmp_path, tag, heading, message):
    """A 19-digit computed tag is not a release tag and must not be output."""
    repo = _tagged_repo(tmp_path, tag, heading, message)
    result = _run_next_version(repo, tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout == "", result.stdout
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert len(lines) == 1, lines
    assert "computed release tag" in lines[0] and "18 digits" in lines[0], lines
    assert not (tmp_path / "notes.md").exists()
    assert not (tmp_path / "github-output").exists()


def test_legal_max_width_component_bump_still_works(tmp_path):
    """Max-minus-one is legal and must still produce the 18-digit tag."""
    repo = _tagged_repo(
        tmp_path, "v999999999999999998.0.0",
        "v999999999999999999.0.0", "feat!: break everything",
    )
    result = _run_next_version(repo, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "v999999999999999999.0.0", result.stdout
    assert (tmp_path / "notes.md").is_file()


def test_upgrade_heading_grammar_matches_the_tag_grammar():
    spec = importlib.util.spec_from_file_location("nv_heading", NEXT_VERSION)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    legal = [
        "## v1.2.8\n",
        "   ## v1.2.8\n",
        "## v1.2.8 ##\n",
        "## v1.2.8 #  \n",
        "## v999999999999999999.0.0\n",
    ]
    illegal = [
        "## v1000000000000000000.0.0\n",
        "    ## v1.2.8\n",
        "##v1.2.8\n",
        "### v1.2.8\n",
        "## v1.2.8 extra\n",
    ]
    for heading in legal:
        assert module.parse_upgrade_notes(heading + "body\n"), heading
    for heading in illegal:
        assert module.parse_upgrade_notes(heading + "body\n") == {}, heading


# --- S6-R33-N1 --------------------------------------------------------------


def _wait(path: Path, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path}")


def _signal_update(proc: subprocess.Popen) -> tuple[str, str]:
    assert proc.poll() is None, "the update exited before the signal"
    os.killpg(proc.pid, signal.SIGTERM)
    return proc.communicate(timeout=20)


def _reap(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()


def test_sigterm_after_build_restores_the_last_good_reference(world):
    """A signal after the build moved the tag must not leave the candidate."""
    first = run_update(world, FAKE_BUILD_IMAGE_ID=A, FAKE_UP_IMAGE_ID=A)
    assert first.returncode == 0, first.stdout + first.stderr
    deployed = marker(world).read_text().strip()
    push(world, "two\n", "two")
    started = world["tmp"] / "preflight.started"
    proc = popen_update(
        world, new_session=True,
        FAKE_IMAGES=REF, FAKE_BUILD_IMAGE_ID=B,
        FAKE_CONFIG_CHECK_STARTED=str(started), FAKE_CONFIG_CHECK_SLEEP="30",
    )
    try:
        _wait(started)
        stdout, stderr = _signal_update(proc)
    finally:
        _reap(proc)
    assert proc.returncode == 128 + signal.SIGTERM, (proc.returncode, stderr)
    assert "validating the deployed config" in stdout, stdout + stderr
    assert tag_state(world, REF) == A, (
        "an interrupted build left the candidate on the service reference; a "
        f"manual up would start {tag_state(world, REF)}"
    )
    assert marker(world).read_text().strip() == deployed


def test_sigterm_after_pull_restores_the_last_good_reference(world):
    """A signal after the pull moved the tag must restore the previous image."""
    image = "ghcr.io/llm-4-people/modelwatcher:latest"
    digest_a = f"{image}@sha256:aaa"
    digest_b = f"{image}@sha256:bbb"
    image_env = {
        "MW_MODE": "image", "MW_BRANCH": "-",
        "FAKE_IMAGES": image, "FAKE_CONTAINER_IMAGE": image,
        "FAKE_CONTAINER_IMAGE_ID": A, "FAKE_UP_IMAGE_ID": A,
        "FAKE_DIGEST": digest_a,
    }
    first = run_update(world, **image_env)
    assert first.returncode == 0, first.stdout + first.stderr
    deployed = marker(world).read_text().strip()
    started = world["tmp"] / "preflight.started"
    merged = {
        **image_env,
        "FAKE_DIGEST": digest_b,
        "FAKE_CONFIG_CHECK_STARTED": str(started),
        "FAKE_CONFIG_CHECK_SLEEP": "30",
    }
    proc = popen_update(world, new_session=True, **merged)
    try:
        _wait(started)
        stdout, stderr = _signal_update(proc)
    finally:
        _reap(proc)
    assert proc.returncode == 128 + signal.SIGTERM, (proc.returncode, stderr)
    assert "validating the deployed config" in stdout, stdout + stderr
    assert tag_state(world, image) == A, (
        "an interrupted image pull left the candidate on the service reference; "
        f"a manual up would start {tag_state(world, image)}"
    )
    assert marker(world).read_text().strip() == deployed


def test_exit_cleanup_uses_restore_compose_tag_not_the_discarding_owner():
    """The signal path must never route through restore_last_good_reference."""
    text = UPDATE.read_text(encoding="utf-8")
    start = text.index("cleanup_temp_files() {")
    end = text.index("\n}\n", start)
    cleanup = text[start:end]
    assert 'restore_compose_tag "after an interrupted update"' in cleanup
    assert "restore_last_good_reference" not in cleanup
    assert "discard_failed_candidate" not in cleanup
