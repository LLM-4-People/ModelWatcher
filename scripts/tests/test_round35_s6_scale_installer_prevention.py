"""Round-35 S6 prevention: scale generator and installer findings.

The updater portion lives in ``test_round35_s6_deploy_prevention.py``. These
cases exercise the scale CLI and the fake systemd/crontab harness only.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import _deploy_harness as H
import pytest
import yaml

ROOT = H.ROOT
PY = sys.executable
INSTALL = ROOT / "scripts" / "deploy" / "install.sh"
UNIT = "modelwatcher-update"

OPERATOR_NAMES = (
    f".{UNIT}.service.bak",
    f".{UNIT}.service.dpkg-old",
    f".{UNIT}.service.operator-copy",
    f".{UNIT}.service.123.ABC123.bak",
    f".{UNIT}.timer.bak",
    f".{UNIT}.serviceX",
)
GENUINE_NEW = f".{UNIT}.service.tmp.9999999.A1b2C3"
GENUINE_LEGACY = f".{UNIT}.timer.9999999.XyZ123"


# --- S6-R35-3/7/8: scale template validation, span jitter, huge digits ------


def _scale_run(tmp_path: Path, config: Path, *args: str):
    return subprocess.run(
        [
            PY,
            str(ROOT / "scripts" / "util" / "scale_test_db.py"),
            "--data-dir",
            str(tmp_path / "data"),
            "--config-dir",
            str(config),
            *args,
        ],
        text=True,
        capture_output=True,
        check=False,
    )


def _template_run(tmp_path: Path, mutate) -> subprocess.CompletedProcess:
    config = tmp_path / "config"
    config.mkdir()
    app = yaml.safe_load((ROOT / "config" / "app.yaml.example").read_text())
    mutate(app)
    (config / "app.yaml").write_text(yaml.safe_dump(app, sort_keys=False))
    return _scale_run(
        tmp_path, config, "--providers", "1", "--models-per", "1", "--months", "0"
    )


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (
            lambda c: c["metrics"].__setitem__("cold_cache_mb", "many"),
            "metrics.cold_cache_mb must be an integer",
        ),
        (lambda c: c.__setitem__("testing", {}), "testing.max_retries is required"),
        (lambda c: c.__setitem__("metrics", {}), "metrics.retention_days is required"),
    ],
    ids=["cold-cache", "testing-empty", "metrics-empty"],
)
def test_round35_malformed_app_template_is_a_clean_refusal(
    tmp_path, mutate, needle
):
    result = _template_run(tmp_path, mutate)
    assert result.returncode == 2, result.stderr
    assert needle in result.stderr, result.stderr
    assert "Traceback" not in result.stderr, result.stderr
    assert result.stderr.strip().splitlines()[-1].startswith("scale_test_db.py: error:"), (
        result.stderr
    )
    assert not (tmp_path / "data" / "metrics-scale-test.db").exists()


def test_round35_span_bound_prices_the_emitted_jitter(tmp_path):
    from backend.config_validation import MAX_DAYS

    bound = MAX_DAYS * 86400
    config = tmp_path / "config"
    config.mkdir()
    shutil.copy(ROOT / "config" / "app.yaml.example", config / "app.yaml")
    exact = _scale_run(
        tmp_path,
        config,
        "--providers",
        "1",
        "--models-per",
        "1",
        "--months",
        "0",
        "--bench-interval",
        str(bound),
    )
    assert exact.returncode == 2, exact.stderr
    assert "first generated test timestamp" in exact.stderr, exact.stderr
    assert not (tmp_path / "data" / "metrics-scale-test.db").exists()

    under = tmp_path / "under"
    under.mkdir()
    under_config = under / "config"
    under_config.mkdir()
    shutil.copy(ROOT / "config" / "app.yaml.example", under_config / "app.yaml")
    before_epoch = time.time()
    accepted = _scale_run(
        under,
        under_config,
        "--providers",
        "1",
        "--models-per",
        "1",
        "--months",
        "0",
        "--bench-interval",
        str(bound - 60),
    )
    assert accepted.returncode == 0, accepted.stderr
    conn = sqlite3.connect(under / "data" / "metrics-scale-test.db")
    first_epoch = conn.execute("SELECT MIN(ts_epoch) FROM test_results").fetchone()[0]
    conn.close()
    assert first_epoch >= before_epoch - bound, (first_epoch, before_epoch, bound)


def test_round35_huge_fleet_digits_are_refused_before_formatting(tmp_path):
    big = "1" + "0" * 3000
    result = _scale_run(
        tmp_path,
        ROOT / "config",
        "--providers",
        big,
        "--models-per",
        big,
        "--months",
        "0",
    )
    assert result.returncode == 2, result.stderr
    assert "above the scale-test maximum" in result.stderr, result.stderr
    assert "Traceback" not in result.stderr, result.stderr
    assert not (tmp_path / "data" / "metrics-scale-test.db").exists()


# --- S6-R35-4/9/N2: installer sweeps and cron staging -----------------------


def _unit_world(tmp_path: Path) -> tuple[dict, Path]:
    world = H.make_world(tmp_path)
    return world, Path(world["units"])


def test_round35_unit_sweep_preserves_operator_names(tmp_path):
    world, units = _unit_world(tmp_path)
    for name in (*OPERATOR_NAMES, GENUINE_NEW, GENUINE_LEGACY):
        (units / name).write_text("data\n")
    victim = tmp_path / "victim"
    victim.write_text("target\n")
    (units / f".{UNIT}.service.operator-link").symlink_to(victim)
    result = H.install(world, "--no-first-run")
    assert result.returncode == 0, result.stdout + result.stderr
    for name in (*OPERATOR_NAMES, f".{UNIT}.service.operator-link"):
        assert (units / name).exists() or (units / name).is_symlink(), name
    assert not (units / GENUINE_NEW).exists()
    assert not (units / GENUINE_LEGACY).exists()
    assert victim.read_text() == "target\n"

    world2, units2 = _unit_world(tmp_path / "uninstall-world")
    for name in (*OPERATOR_NAMES, GENUINE_NEW, GENUINE_LEGACY):
        (units2 / name).write_text("data\n")
    result = H.install(world2, "--uninstall")
    assert result.returncode == 0, result.stdout + result.stderr
    for name in OPERATOR_NAMES:
        assert (units2 / name).exists(), name
    assert not (units2 / GENUINE_NEW).exists()
    assert not (units2 / GENUINE_LEGACY).exists()


def test_round35_unit_sweep_refuses_a_directory_at_a_temp_path(tmp_path):
    world, units = _unit_world(tmp_path)
    stray_dir = units / GENUINE_NEW
    stray_dir.mkdir()
    (stray_dir / "keep").write_text("operator data\n")
    backup = units / f".{UNIT}.service.bak"
    backup.write_text("operator backup\n")
    result = H.install(world, "--no-first-run")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "unexpected directory" in result.stderr, result.stderr
    assert stray_dir.is_dir() and (stray_dir / "keep").exists()
    assert backup.exists()


def _cron_world(tmp_path: Path):
    world = H.make_world(tmp_path)
    bindir = Path(world["env"]["PATH"].split(":")[0])
    wrap = tmp_path / "cron-bin"
    wrap.mkdir()
    (wrap / "crontab").write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${KILL_CRON:-0}" = 1 ] && [ "${1:-}" = "-l" ]; then\n'
        "  printf 'SECRET_TOKEN=abc123 /usr/bin/backup\\n'\n"
        "  sleep 0.05\n"
        "  kill -KILL 0\n"
        "fi\n"
        'exec "$REAL_CRONTAB" "$@"\n'
    )
    (wrap / "crontab").chmod(0o755)
    staging = tmp_path / "cron-tmp"
    staging.mkdir(mode=0o700)
    home = tmp_path / "home"
    home.mkdir()
    env = H.env(
        world,
        PATH=f"{wrap}:{world['env']['PATH']}",
        REAL_CRONTAB=str(bindir / "crontab"),
        TMPDIR=str(staging),
        FAKE_UID="1000",
        HOME=str(home),
        XDG_STATE_HOME=str(tmp_path / "state"),
    )
    args = [
        "bash",
        str(INSTALL),
        "--repo",
        str(world["repo"]),
        "--compose-file",
        str(world["compose"]),
        "--project",
        "testproj",
        "--service",
        "modelwatcher",
        "--health-url",
        "none",
        "--schedule",
        "cron",
        "--no-first-run",
    ]
    return world, env, staging, home, args


def test_round35_cron_sigkill_staging_is_swept_and_uninstall_cleans_up(tmp_path):
    world, env, staging, home, args = _cron_world(tmp_path)
    killed = subprocess.Popen(
        args,
        env={**env, "KILL_CRON": "1"},
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    killed.communicate(timeout=60)
    assert killed.returncode == -9
    leftovers = list(staging.glob("modelwatcher-install.*"))
    assert len(leftovers) == 1, [p.name for p in leftovers]
    staged = leftovers[0]
    assert (staged / "crontab").read_text().startswith("SECRET_TOKEN=abc123")

    live = staging / f"modelwatcher-install.{os.getpid()}.Live01"
    live.mkdir(mode=0o700)
    link = staging / "modelwatcher-install.999999999.A1b2C3"
    link.symlink_to(home)
    second = H.install_cron(
        world,
        "--no-first-run",
        PATH=env["PATH"],
        REAL_CRONTAB=env["REAL_CRONTAB"],
        TMPDIR=str(staging),
        KILL_CRON="0",
    )
    assert second.returncode == 0, second.stderr
    assert not staged.exists(), "dead-PID staging dir survived the next install"
    assert live.is_dir(), "a live concurrent installer's staging dir was deleted"
    assert link.is_symlink(), "a symlinked staging entry was followed or deleted"

    uninstall = H.install_cron(
        world,
        "--uninstall",
        PATH=env["PATH"],
        REAL_CRONTAB=env["REAL_CRONTAB"],
        TMPDIR=str(staging),
        KILL_CRON="0",
    )
    assert uninstall.returncode == 0, uninstall.stderr
    remaining = {p.name for p in staging.glob("modelwatcher-install.*")}
    assert remaining == {live.name, link.name}, remaining
