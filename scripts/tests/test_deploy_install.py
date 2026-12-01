"""Contract tests for install.sh's no-sudo cron scheduling mode.

The systemd path is covered by test_deploy_update.py. These tests drive the
same installer through ``--schedule cron`` with a fake ``crontab`` and a fake
``update.sh`` recorder, so no real crontab, systemd unit, Docker daemon, or
service is touched.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

import pytest
from _deploy_harness import (
    calls,
    crontab_lines,
    env,
    ilog,
    install,
    install_cron,
    make_world,
    record_update,
    recorded_update_env,
)

BEGIN = "# >>> modelwatcher-update >>>"
END = "# <<< modelwatcher-update <<<"


@pytest.fixture()
def world(tmp_path: Path):
    return make_world(tmp_path)


def _cron_entries(world) -> list[str]:
    lines = crontab_lines(world)
    begins = [i for i, line in enumerate(lines) if line == BEGIN]
    ends = [i for i, line in enumerate(lines) if line == END]
    assert len(begins) == 1, lines
    assert len(ends) == 1, lines
    assert begins[0] < ends[0], lines
    return lines[begins[0] + 1 : ends[0]]


def _cron_line(world) -> str:
    entries = _cron_entries(world)
    assert len(entries) == 1, entries
    return entries[0]


def _schedule(line: str) -> str:
    return " ".join(line.split()[:5])


def _command(line: str) -> str:
    return line.split(None, 5)[5]


def _assignments(command: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for token in shlex.split(command):
        if not re.match(r"^[A-Z][A-Z0-9_]*=", token):
            break
        name, _, value = token.partition("=")
        values[name] = value
    return values


def _unit_env(service: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in service.splitlines():
        match = re.fullmatch(r'Environment="([A-Z][A-Z0-9_]*)=(.*)"', line)
        if match:
            values[match.group(1)] = match.group(2)
    return values


def _crontab_path(world) -> Path:
    return Path(world["env"]["FAKE_CRONTAB_FILE"])


def test_cron_installs_one_tagged_block_and_replaces_it(world):
    result = install_cron(world, "--no-first-run")
    assert result.returncode == 0, result.stderr

    assert crontab_lines(world)[0] == BEGIN
    assert crontab_lines(world)[-1] == END
    line = _cron_line(world)
    assert _schedule(line) == "*/5 * * * *"
    values = _assignments(_command(line))
    expected = {
        "MW_REPO": str(world["repo"]),
        "MW_COMPOSE_FILE": str(world["compose"]),
        "MW_PROJECT": "testproj",
        "MW_SERVICE": "modelwatcher",
        "MW_MODE": "build",
        "MW_BRANCH": "main",
        "MW_HEALTH_URL": "",
        "MW_REQUIRE_CI": "0",
        "MW_GITHUB_REPO": "",
        "MW_LOCK_FILE": str(world["repo"] / ".git" / "modelwatcher-update.lock"),
        "MW_STATE_FILE": str(world["repo"] / ".git" / "modelwatcher-update.deployed"),
    }
    assert {name: values[name] for name in expected} == expected
    assert set(values) == {*expected, "PATH"}
    assert values["PATH"] == world["env"]["MW_CRON_PATH"]
    log = world["tmp"] / "state" / "modelwatcher" / "update.log"
    assert f"'{world['repo']}/scripts/deploy/update.sh'" in _command(line)
    assert f">> '{log}' 2>&1" in _command(line)

    # Installing again replaces the block and never appends a second copy.
    result = install_cron(world, "--no-first-run", "--interval", "15min")
    assert result.returncode == 0, result.stderr
    assert crontab_lines(world).count(BEGIN) == 1
    assert crontab_lines(world).count(END) == 1
    assert _schedule(_cron_line(world)) == "*/15 * * * *"


def test_cron_uninstall_removes_only_the_block_and_is_idempotent(world):
    unrelated = ["MAILTO=\"\"", "0 1 * * * /usr/bin/backup", "# operator note"]
    _crontab_path(world).write_text("\n".join(unrelated) + "\n")

    assert install_cron(world, "--no-first-run").returncode == 0
    assert crontab_lines(world)[: len(unrelated)] == unrelated
    assert len(_cron_entries(world)) == 1

    # A line an operator added after the block must also survive.
    after = "30 2 * * * /usr/bin/after-block"
    with _crontab_path(world).open("a") as handle:
        handle.write(after + "\n")

    result = install_cron(world, "--uninstall")
    assert result.returncode == 0, result.stderr
    assert crontab_lines(world) == [*unrelated, after]

    before = _crontab_path(world).read_bytes()
    result = install_cron(world, "--uninstall")
    assert result.returncode == 0, result.stderr
    assert "nothing to remove" in result.stdout
    assert _crontab_path(world).read_bytes() == before
    assert ilog(world, "crontab.log")[-1] == "-l"

    # A host with no crontab at all is also a no-op.
    _crontab_path(world).unlink()
    result = install_cron(world, "--uninstall")
    assert result.returncode == 0, result.stderr
    assert "nothing to remove" in result.stdout
    assert not _crontab_path(world).exists()


@pytest.mark.parametrize(
    ("interval", "schedule"),
    [
        ("30s", "* * * * *"),
        ("59s", "* * * * *"),
        ("61", "*/2 * * * *"),
        ("900", "*/15 * * * *"),
        ("5min", "*/5 * * * *"),
        ("3600", "0 * * * *"),
        ("90min", "0 */2 * * *"),
    ],
)
def test_cron_interval_rounds_up_and_uses_valid_steps(world, interval, schedule):
    result = install_cron(world, "--no-first-run", "--interval", interval)
    assert result.returncode == 0, result.stderr
    assert _schedule(_cron_line(world)) == schedule


def test_cron_quotes_spaces_and_single_quotes_through_the_shell(tmp_path):
    base = tmp_path / "re po'x"
    base.mkdir(parents=True)
    world = make_world(base)
    record_update(world)
    log = base / "state dir'log" / "update.log"

    result = install_cron(world, "--no-first-run", "--log", str(log))
    assert result.returncode == 0, result.stderr
    command = _command(_cron_line(world))

    parsed = subprocess.run(
        ["bash", "-n", "-c", command], text=True, capture_output=True, check=False
    )
    assert parsed.returncode == 0, parsed.stderr

    # Cron runs the command with /bin/sh; execute the captured line verbatim.
    ran = subprocess.run(
        ["sh", "-c", command], env=env(world, FAKE_UID="1000"),
        text=True, capture_output=True, check=False,
    )
    assert ran.returncode == 0, ran.stderr
    values = recorded_update_env(world)
    assert values["MW_REPO"] == str(world["repo"])
    assert values["MW_COMPOSE_FILE"] == str(world["compose"])
    assert values["MW_LOCK_FILE"] == str(world["repo"] / ".git" / "modelwatcher-update.lock")
    assert values["MW_STATE_FILE"] == str(world["repo"] / ".git" / "modelwatcher-update.deployed")
    assert values["PATH"] == world["env"]["MW_CRON_PATH"]
    assert log.read_text().strip() == "fake update ran"

    # The first synchronous run passes the same values through `env`, so the
    # space and quote also survive that path (no shell re-parsing).
    result = install_cron(world, "--log", str(log))
    assert result.returncode == 0, result.stderr
    assert "fake update ran" in result.stdout
    assert log.read_text().splitlines().count("fake update ran") == 2


def test_cron_refuses_a_malformed_block_without_rewriting(world):
    original = f"{BEGIN}\n*/5 * * * * echo stale\n"
    _crontab_path(world).write_text(original)
    result = install_cron(world, "--no-first-run")
    assert result.returncode == 2
    assert "malformed ModelWatcher cron block" in result.stderr
    assert _crontab_path(world).read_text() == original

    result = install_cron(world, "--uninstall")
    assert result.returncode == 2
    assert "malformed ModelWatcher cron block" in result.stderr
    assert _crontab_path(world).read_text() == original


def test_cron_first_run_failure_keeps_the_entry_and_logs(world):
    record_update(world)
    result = install_cron(world, FAKE_UPDATE_FAIL="1")
    assert result.returncode == 2
    assert "first update failed; the cron entry stays installed" in result.stderr
    assert len(_cron_entries(world)) == 1
    log = world["tmp"] / "state" / "modelwatcher" / "update.log"
    assert "fake update ran" in log.read_text()


def test_cron_log_falls_back_to_home_state_dir(world):
    result = install_cron(world, "--no-first-run", XDG_STATE_HOME="")
    assert result.returncode == 0, result.stderr
    log = world["tmp"] / "home" / ".local" / "state" / "modelwatcher" / "update.log"
    assert f">> '{log}' 2>&1" in _command(_cron_line(world))


def test_cron_never_calls_systemd_or_writes_units(world):
    result = install_cron(world, "--no-first-run")
    assert result.returncode == 0, result.stderr
    assert list(world["units"].iterdir()) == []
    assert ilog(world, "systemctl.log") == []
    assert ilog(world, "journal.log") == []
    assert ilog(world, "sudo.log") == []


def test_cron_runs_the_same_docker_and_git_preflight(world):
    result = install_cron(world, "--no-first-run")
    assert result.returncode == 0, result.stderr
    docker = calls(world)
    assert any(" info" in f" {call} " for call in docker), docker
    assert any(" config --quiet" in f" {call} " for call in docker), docker
    git = ilog(world, "git.log")
    assert any("rev-parse --verify HEAD" in call for call in git), git
    assert any("ls-remote --exit-code origin main" in call for call in git), git
    assert ilog(world, "sudo.log") == []


def test_cron_requires_its_tools_on_the_deterministic_path(world):
    result = install_cron(world, "--no-first-run", MW_CRON_PATH="/nonexistent")
    assert result.returncode == 2
    assert "is not on the cron PATH" in result.stderr
    assert crontab_lines(world) == []


def test_cron_refuses_an_unreadable_env_file_instead_of_chowning(world):
    envfile = world["compose"].parent / ".env"
    envfile.write_text("A=1\n")
    result = install_cron(world, "--no-first-run", FAKE_ENV_UNREADABLE="1")
    assert result.returncode == 2
    assert "cron mode cannot chown it" in result.stderr
    assert ilog(world, "chown.log") == []
    assert crontab_lines(world) == []


def test_cron_refuses_root_before_reading_or_writing_the_crontab(world):
    result = install_cron(world, "--no-first-run", FAKE_UID="0")
    assert result.returncode == 2
    assert "cron mode must run as the deploying user, not root" in result.stderr
    assert ilog(world, "crontab.log") == []
    assert not _crontab_path(world).exists()
    assert list(world["units"].iterdir()) == []


def test_first_update_runs_in_both_modes_with_the_same_env(world):
    # systemd: the unit is the environment source; systemctl start is the first
    # synchronous run (the fake never executes the unit).
    result = install(world)
    assert result.returncode == 0, result.stderr
    assert "start modelwatcher-update.service" in ilog(world, "systemctl.log")
    service = (world["units"] / "modelwatcher-update.service").read_text()
    unit_env = _unit_env(service)

    # cron: the fake update.sh records the environment it actually receives.
    record_update(world)
    result = install_cron(world)
    assert result.returncode == 0, result.stderr
    recorded = recorded_update_env(world)
    for name, value in unit_env.items():
        assert recorded[name] == value, name
    assert recorded["MW_LOCK_FILE"] == str(
        world["repo"] / ".git" / "modelwatcher-update.lock"
    )
    assert recorded["MW_STATE_FILE"] == str(
        world["repo"] / ".git" / "modelwatcher-update.deployed"
    )

    log = world["tmp"] / "state" / "modelwatcher" / "update.log"
    assert "fake update ran" in log.read_text()
    assert "fake update ran" in result.stdout


@pytest.mark.parametrize("schedule", ["systemd", "cron"])
@pytest.mark.parametrize(
    ("args", "overrides", "needle"),
    [
        (("--compose-file", "@missing@"), {}, "compose file not found"),
        ((), {"FAKE_COMPOSE_BAD": "1"}, "compose file does not resolve"),
        (("--mode", "bogus"), {}, "--mode must be build or image"),
        (("--interval", "bogus"), {}, "--interval must look"),
        (("--interval", "0"), {}, "--interval must be positive"),
    ],
)
def test_bad_input_refuses_before_writing_units_or_crontab(
    world, schedule, args, overrides, needle
):
    if args == ("--compose-file", "@missing@"):
        args = ("--compose-file", str(world["tmp"] / "no-such-compose.yml"))
    if schedule == "cron":
        result = install_cron(world, "--no-first-run", *args, **overrides)
    else:
        result = install(world, "--no-first-run", *args, **overrides)
    assert result.returncode == 2, result.stderr
    assert needle in result.stderr
    assert list(world["units"].iterdir()) == []
    assert crontab_lines(world) == []
    assert ilog(world, "crontab.log") == []


def test_systemd_unit_content_matches_the_head_golden(world):
    result = install(world, "--no-first-run")
    assert result.returncode == 0, result.stderr
    repo, compose = world["repo"], world["compose"]
    service = (
        "[Unit]\n"
        "Description=ModelWatcher auto-update (testproj/modelwatcher)\n"
        f"Documentation=file://{repo}/docs/DEPLOYMENT.md\n"
        "Wants=network-online.target\n"
        "After=network-online.target docker.service\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "User=testuser\n"
        "Group=testuser\n"
        "SupplementaryGroups=docker\n"
        f"WorkingDirectory={repo}\n"
        f'Environment="MW_REPO={repo}"\n'
        f'Environment="MW_COMPOSE_FILE={compose}"\n'
        'Environment="MW_PROJECT=testproj"\n'
        'Environment="MW_SERVICE=modelwatcher"\n'
        'Environment="MW_MODE=build"\n'
        'Environment="MW_BRANCH=main"\n'
        'Environment="MW_HEALTH_URL="\n'
        'Environment="MW_REQUIRE_CI=0"\n'
        'Environment="MW_GITHUB_REPO="\n'
        f'ExecStart="{repo}/scripts/deploy/update.sh"\n'
        "TimeoutStartSec=20min\n"
        "Nice=10\n"
        "IOSchedulingClass=best-effort\n"
        "IOSchedulingPriority=7\n"
        "UMask=0022\n"
    )
    timer = (
        "[Unit]\n"
        "Description=Run the ModelWatcher auto-update periodically\n"
        "\n"
        "[Timer]\n"
        "# Activation-relative, not boot-relative: installing the timer on a host that\n"
        "# has been up for hours must still get the full delay after the installer\n"
        "# activates it.\n"
        "OnActiveSec=2min\n"
        "OnUnitActiveSec=5min\n"
        "RandomizedDelaySec=30\n"
        "AccuracySec=30s\n"
        "Unit=modelwatcher-update.service\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    assert (world["units"] / "modelwatcher-update.service").read_text() == service
    assert (world["units"] / "modelwatcher-update.timer").read_text() == timer
