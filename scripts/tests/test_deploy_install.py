"""Contract tests for install.sh's no-sudo cron scheduling mode.

The systemd path is covered by test_deploy_update.py. These tests drive the
same installer through ``--schedule cron`` with a fake ``crontab`` and a fake
``update.sh`` recorder, so no real crontab, systemd unit, Docker daemon, or
service is touched.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import unquote

import pytest
from _deploy_harness import (
    INSTALL,
    calls,
    compose_env_listing,
    crontab_lines,
    env,
    failure_fields,
    ilog,
    install,
    install_cron,
    make_world,
    record_update,
    recorded_update_env,
    write_compose,
)

BEGIN = "# >>> modelwatcher-update >>>"
END = "# <<< modelwatcher-update <<<"
IMAGE = "ghcr.io/llm-4-people/modelwatcher:latest"
DIGEST_A = f"{IMAGE}@sha256:aaa"
DIGEST_B = f"{IMAGE}@sha256:bbb"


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


def _min_gap_minutes(expression: str) -> int:
    """Minimum gap between two firings, from the emitted cron fields.

    The installer's ladder emits only these shapes: a minute step (``*``,
    ``*/N``, or a fixed minute under ``*`` hours), an hour step (``0 */N``), a
    fixed hour (daily), a weekly weekday (``0 0 * * W``), and the monthly first
    (``0 0 1 * *``). February is the shortest month, so a monthly schedule's
    minimum gap is 28 days.
    """
    minute, hour, dom, month, dow = expression.split()
    assert month == "*"
    if dow != "*":
        assert (minute, hour, dom, dow) == ("0", "0", "*", "0"), expression
        return 7 * 24 * 60
    if dom != "*":
        assert (minute, hour, dow) == ("0", "0", "*"), expression
        assert dom == "1", expression
        return 28 * 24 * 60
    if hour == "*":
        if minute == "*":
            return 1
        if minute.startswith("*/"):
            step = int(minute[2:])
            assert 60 % step == 0, expression
            return step
        assert minute.isdigit(), expression
        return 60
    if hour.startswith("*/"):
        step = int(hour[2:])
        assert 24 % step == 0, expression
        return step * 60
    assert hour.isdigit() and minute.isdigit(), expression
    return 24 * 60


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


@pytest.mark.parametrize(
    ("interval", "requested_minutes", "schedule"),
    [
        # The ladder: a minute step that divides 60, an hour step that divides
        # 24, weekly, then monthly. A request always lands on the first exact
        # cadence at or above it, never on a `*/N` that wraps early.
        ("30s", 1, "* * * * *"),
        ("5min", 5, "*/5 * * * *"),
        ("7min", 7, "*/10 * * * *"),
        ("45min", 45, "0 * * * *"),
        ("2h", 2 * 60, "0 */2 * * *"),
        ("5h", 5 * 60, "0 */6 * * *"),
        ("8h", 8 * 60, "0 */8 * * *"),
        ("25h", 25 * 60, "0 0 * * 0"),
        ("7d", 7 * 24 * 60, "0 0 * * 0"),
        ("8d", 8 * 24 * 60, "0 0 1 * *"),
        ("28d", 28 * 24 * 60, "0 0 1 * *"),
    ],
)
def test_cron_schedule_rounds_up_to_an_exact_cadence(
    world, interval, requested_minutes, schedule
):
    result = install_cron(world, "--no-first-run", "--interval", interval)
    assert result.returncode == 0, result.stderr

    emitted = _schedule(_cron_line(world))
    assert emitted == schedule
    # The one promise: the installed cadence never runs more often than asked.
    assert _min_gap_minutes(emitted) >= requested_minutes, emitted


@pytest.mark.parametrize("interval", ["29d", "60d", "5w"])
def test_cron_refuses_intervals_above_the_28_day_ceiling(world, interval):
    result = install_cron(world, "--no-first-run", "--interval", interval)

    assert result.returncode == 2, result.stderr
    assert len(result.stderr.strip().splitlines()) == 1, result.stderr
    assert "cron mode cannot guarantee" in result.stderr
    assert "28 days" in result.stderr
    assert "systemd" in result.stderr
    assert crontab_lines(world) == []
    assert ilog(world, "crontab.log") == []


@pytest.mark.parametrize(
    "interval",
    [
        "576460752303423488d",
        "18446744073709551616s",
        "9223372036854775807s",
        "9999999999999999999s",
    ],
)
def test_cron_refuses_intervals_that_overflow_the_supported_range(world, interval):
    result = install_cron(world, "--no-first-run", "--interval", interval)

    assert result.returncode == 2, result.stderr
    assert len(result.stderr.strip().splitlines()) == 1, result.stderr
    assert "--interval is too large" in result.stderr
    assert "18446744073708s" in result.stderr
    assert crontab_lines(world) == []
    assert ilog(world, "crontab.log") == []


def test_cron_refuses_an_interval_just_over_the_supported_ceiling(world):
    result = install_cron(
        world, "--no-first-run", "--interval", "18446744073709s"
    )

    assert result.returncode == 2, result.stderr
    assert "--interval is too large" in result.stderr
    assert "18446744073708s" in result.stderr
    assert crontab_lines(world) == []
    assert ilog(world, "crontab.log") == []


def test_systemd_accepts_the_largest_representable_interval(world):
    result = install(world, "--no-first-run", "--interval", "18446744073708s")

    assert result.returncode == 0, result.stderr
    timer_path = world["units"] / "modelwatcher-update.timer"
    timer = timer_path.read_text()
    assert "OnUnitActiveSec=18446744073708s" in timer
    assert "18446744073709s" not in timer

    analyze = shutil.which("systemd-analyze")
    if analyze:
        check = subprocess.run(
            [analyze, "verify", str(timer_path)],
            text=True, capture_output=True, check=False,
        )
        output = check.stdout + check.stderr
        assert "Failed to parse timer value" not in output, output


def test_cron_applies_its_28_day_ceiling_to_the_largest_interval(world):
    result = install_cron(
        world, "--no-first-run", "--interval", "18446744073708s"
    )

    assert result.returncode == 2, result.stderr
    assert "cron mode cannot guarantee" in result.stderr
    assert "28 days" in result.stderr
    assert crontab_lines(world) == []
    assert ilog(world, "crontab.log") == []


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


def test_cron_refuses_a_reversed_block_without_rewriting(world):
    """End-before-begin has equal marker counts but is not a block.

    The count-only check passed it, and the stripper then skipped from the
    stray begin to EOF, silently deleting unrelated entries after it.
    """
    original = (
        "0 1 * * * /usr/bin/unrelated-before\n"
        f"{END}\n"
        "*/5 * * * * echo stale\n"
        f"{BEGIN}\n"
        "0 2 * * * /usr/bin/unrelated-after\n"
    )
    _crontab_path(world).write_text(original)
    for args in (("--no-first-run",), ("--uninstall",)):
        result = install_cron(world, *args)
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
    assert "bash" in result.stderr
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
        f'Environment="MW_GITHUB_REPO="\nEnvironment="PATH={world["env"]["MW_CRON_PATH"]}"\n'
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


def test_systemd_documentation_url_percent_encodes_space_hash_and_query(tmp_path):
    """A space splits the URI list; '#' and '?' start a fragment and a query."""
    base = tmp_path / "srv space#1q?x"
    base.mkdir()
    world = make_world(base)

    result = install(world, "--no-first-run")
    assert result.returncode == 0, result.stderr

    repo = str(world["repo"])
    # The URL encoding order is the installer's: '%' first, then space, '#',
    # and '?'. systemd expands '%' specifiers in Documentation=, so the unit
    # file itself must double each encoded percent to publish the URL unchanged.
    encoded = repo.replace("%", "%25").replace(" ", "%20").replace("#", "%23")
    encoded = encoded.replace("?", "%3F")
    unit_encoded = encoded.replace("%", "%%")
    service = (world["units"] / "modelwatcher-update.service").read_text()
    documentation = next(
        line for line in service.splitlines() if line.startswith("Documentation=")
    )
    assert documentation == f"Documentation=file://{unit_encoded}/docs/DEPLOYMENT.md"
    assert " " not in documentation
    expanded = documentation.split("file://", 1)[1].replace("%%", "%")
    assert unquote(expanded) == f"{repo}/docs/DEPLOYMENT.md"

    # The generated URI is loadable by the installed systemd, when present.
    analyze = shutil.which("systemd-analyze")
    if analyze:
        probe = base / "documentation-probe.service"
        probe.write_text(
            "[Unit]\nDescription=probe\n"
            f"{documentation}\n"
            "[Service]\nExecStart=/bin/true\n"
        )
        check = subprocess.run(
            [analyze, "verify", str(probe)],
            text=True, capture_output=True, check=False,
        )
        output = check.stdout + check.stderr
        assert "Failed to resolve unit specifiers" not in output, output
        assert "Invalid URL" not in output, output


# ---------------------------------------------------------------------------
# systemd unit: the primary group is systemd's lookup, not an assumption
# ---------------------------------------------------------------------------


def test_systemd_unit_uses_the_users_primary_group(world):
    """Group= is omitted, so systemd resolves the account's primary group.

    The harness models testuser with primary group `users` (a different name),
    which is the case Group=testuser would break. No Group= line is written, so
    the unit cannot name a group that does not exist.
    """
    result = install(world, "--no-first-run")
    assert result.returncode == 0, result.stderr
    service = (world["units"] / "modelwatcher-update.service").read_text()
    assert "User=testuser" in service
    assert "Group=" not in service
    assert "SupplementaryGroups=docker" in service


def test_systemd_unit_accepts_a_user_whose_group_name_differs(world):
    """nobody's primary group is nogroup, so the old Group=nobody was unstattable."""
    result = install(world, "--no-first-run", "--user", "nobody")
    assert result.returncode == 0, result.stderr
    service = (world["units"] / "modelwatcher-update.service").read_text()
    assert "User=nobody" in service
    assert "Group=" not in service


def test_install_refuses_a_nonexistent_user_before_writing_units(world):
    result = install(world, "--no-first-run", "--user", "modelwatcher-no-such-user")
    assert result.returncode == 2
    assert "user does not exist: modelwatcher-no-such-user" in result.stderr
    assert list(world["units"].iterdir()) == []


# ---------------------------------------------------------------------------
# systemd unit: `%` is a specifier in every value the unit interpolates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["100%", "%n", "%Q"])
def test_systemd_refuses_a_percent_in_an_interpolated_path(tmp_path, value):
    """systemd expands `%` in Environment=, WorkingDirectory= and ExecStart=.

    `%Q` drops the variable (the updater then dies on its required-value check)
    and `%n` silently rewrites the path to a different directory than the one
    the installer printed. The installer must refuse before writing a unit.
    """
    base = tmp_path / f"srv {value}"
    base.mkdir()
    world = make_world(base)

    result = install(world, "--no-first-run")

    assert result.returncode == 2, result.stderr
    assert "percent sign" in result.stderr
    assert "MW_REPO" in result.stderr
    # The refusal names the field, never the value: the path could be a
    # credential-bearing URL and an operator log must not echo it.
    assert f"srv {value}" not in result.stderr
    assert list(world["units"].iterdir()) == []
    assert ilog(world, "systemctl.log") == []


def test_systemd_refuses_a_percent_in_a_non_path_value(world):
    """Description= interpolates --project, so the guard covers it too."""
    result = install(world, "--no-first-run", "--project", "proj%n")
    assert result.returncode == 2, result.stderr
    assert "percent sign" in result.stderr
    assert "MW_PROJECT" in result.stderr
    assert "proj%n" not in result.stderr
    assert list(world["units"].iterdir()) == []


def test_a_value_without_a_percent_still_installs(world):
    result = install(world, "--no-first-run")
    assert result.returncode == 0, result.stderr
    assert (world["units"] / "modelwatcher-update.service").exists()


# ---------------------------------------------------------------------------
# cron line: every interpolated value shares one newline/percent guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("suffix", "needle"),
    [
        (":%/nonexistent", "percent sign"),
        (":/tmp/a\n/tmp/b", "newline"),
    ],
)
def test_cron_refuses_a_percent_or_newline_in_the_cron_path(world, suffix, needle):
    result = install_cron(
        world,
        "--no-first-run",
        MW_CRON_PATH=world["env"]["MW_CRON_PATH"] + suffix,
    )
    assert result.returncode == 2, result.stderr
    assert needle in result.stderr
    assert crontab_lines(world) == []
    assert ilog(world, "crontab.log") == []


def test_cron_persists_but_never_echoes_a_credentialed_health_url(world):
    """The scheduled job needs the working URL; the install log must not."""
    secret = "s3cr3t-health"
    url = f"https://user:{secret}@health.test/livez?token={secret}"
    result = install_cron(world, "--no-first-run", "--branch", "-", "--health-url", url)
    assert result.returncode == 0, result.stderr
    values = _assignments(_command(_cron_line(world)))
    assert values["MW_HEALTH_URL"] == url
    combined = result.stdout + result.stderr
    assert secret not in combined
    assert "https://health.test" in result.stdout
    assert "health URL is stored in the installed schedule entry" in result.stdout


# ---------------------------------------------------------------------------
# git remote rendering: never print a credential
# ---------------------------------------------------------------------------


def _deploy_url_scrub() -> Path:
    return INSTALL.parent / "url_scrub.sh"


def _remote_origin(tmp_path: Path, value: str) -> str:
    """Run the shared deploy helper's real remote_origin() against one value."""
    script = tmp_path / "remote-origin.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f". {shlex.quote(str(_deploy_url_scrub()))}\n"
        'remote_origin "$1"\n'
    )
    result = subprocess.run(
        ["bash", str(script), value], text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.rstrip("\n")


def _scrub_urls(tmp_path: Path, text: str) -> str:
    """Run the shared deploy helper's real scrub_urls() over free text."""
    script = tmp_path / "scrub-urls.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f". {shlex.quote(str(_deploy_url_scrub()))}\n"
        "scrub_urls\n"
    )
    result = subprocess.run(
        ["bash", str(script)], input=text, text=True,
        capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "fatal: unable to access "
            "'https://user:token@host.example/repo.git?token=secret': SSL\n",
            "fatal: unable to access 'https://host.example': SSL\n",
        ),
        (
            "see https://user:pw@host:8443/a/b?c=d#e, and https://host2/x.\n",
            "see https://host:8443, and https://host2.\n",
        ),
        (
            "HTTPS://user:token@HOST/path?token=secret\n",
            "HTTPS://HOST\n",
        ),
        # Every scheme a remote can use, not only http(s): git:// and ssh://
        # userinfo must be removed by the same parser.
        (
            "fatal: unable to access 'git://user:S3CRET-GITPROTO@host/x': no\n",
            "fatal: unable to access 'git://host': no\n",
        ),
        (
            "ssh://user:S3CRET-SSH@[2001:db8::1]:2222/x failed\n",
            "ssh://[2001:db8::1]:2222 failed\n",
        ),
        # Git's git:// transport prints the authority without any scheme.
        (
            "fatal: unable to look up S3CRET-ONLYTOKEN@invalid.invalid (port 9418)\n",
            "fatal: unable to look up invalid.invalid (port 9418)\n",
        ),
        # A quote inside the URL path/query is part of the run, so the tail
        # after it is replaced with the origin instead of being printed.
        (
            "fatal: unable to access "
            "'https://invalid.invalid/repo.git?token=AAA'BBB': SSL\n",
            "fatal: unable to access 'https://invalid.invalid': SSL\n",
        ),
        ("plain text with no url\n", "plain text with no url\n"),
    ],
)
def test_deploy_scrub_urls_keeps_text_and_renders_only_the_origin(
    tmp_path, text, expected
):
    assert _scrub_urls(tmp_path, text) == expected


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        ("https://user:token@host/path", "https://host"),
        ("https://user@host:8443/path", "https://host:8443"),
        ("ssh://user@host:2222/path", "ssh://host:2222"),
        ("ssh://user@[::1]/repo", "ssh://[::1]"),
        ("git@host:path", "host"),
        ("git@host:path with space", "host"),
        ("git@[::1]:repo.git", "[::1]"),
        ("git@[2001:db8::1]:repo.git", "[2001:db8::1]"),
        # The host/path split is bracket-aware and happens before userinfo is
        # stripped: a no-user bracketed IPv6 host keeps its whole address, and
        # an '@' in the path is never read as an authority.
        ("[2001:db8::1]:org/repo.git", "[2001:db8::1]"),
        ("[::1]:org/repo.git", "[::1]"),
        ("host:org/repo@SECRET-TOKEN:backup.git", "host"),
        ("host:org/repo.git", "host"),
        ("git@host:org/repo@SECRET-TOKEN:backup.git", "host"),
        ("/srv/git/repo.git", "/srv/git/repo.git"),
        ("../relative/repo.git", "../relative/repo.git"),
        ("origin", "origin"),
        ("https://host/path?token=abc#frag", "https://host"),
        ("https://user:token@host/path?token=abc#frag", "https://host"),
        ("https://user:pw@[2001:db8::1]:8443/x?y#z", "https://[2001:db8::1]:8443"),
    ],
)
def test_remote_origin_never_renders_userinfo_query_or_fragment(
    tmp_path, remote, expected
):
    assert _remote_origin(tmp_path, remote) == expected


def test_install_never_prints_a_credentialed_remote(world):
    token = "s3cr3t-oauth-token"
    query_token = "s3cr3t-query-token"
    path_token = "private-path-token"
    subprocess.run(
        [
            "git", "remote", "set-url", "origin",
            f"https://oauth2:{token}@127.0.0.1:9/{path_token}/nope.git"
            f"?token={query_token}",
        ],
        cwd=world["repo"], check=True, text=True, capture_output=True,
    )
    result = install(world, "--no-first-run", MW_PREFLIGHT_TIMEOUT="2")
    assert result.returncode == 2, result.stderr
    combined = result.stdout + result.stderr
    assert token not in combined
    assert query_token not in combined
    assert path_token not in combined
    assert "oauth2" not in combined
    assert "127.0.0.1:9" in result.stderr
    assert "cannot read origin/main" in result.stderr
    assert list(world["units"].iterdir()) == []


def test_install_scrubs_git_stderr_urls(world):
    query_token = "s3cr3t-query-token"
    path_token = "private-path-token"
    stderr = (
        "fatal: unable to access "
        f"'https://user:{query_token}@nonexistent.invalid/{path_token}/repo.git"
        f"?token={query_token}': SSL certificate problem"
    )

    result = install(world, "--no-first-run", FAKE_GIT_STDERR=stderr)

    assert result.returncode == 2, result.stderr
    combined = result.stdout + result.stderr
    assert query_token not in combined
    assert path_token not in combined
    assert "nonexistent.invalid" in result.stderr
    assert "https://nonexistent.invalid" in result.stderr
    assert "cannot read origin/main" in result.stderr
    assert list(world["units"].iterdir()) == []


def test_install_scrubs_schemeless_git_protocol_userinfo(world):
    """git:// fails without a URL in the message; the authority still leaks."""
    token = "S3CRET-ONLYTOKEN"
    stderr = f"fatal: unable to look up {token}@invalid.invalid (port 9418)"

    result = install(world, "--no-first-run", FAKE_GIT_STDERR=stderr)

    assert result.returncode == 2, result.stderr
    combined = result.stdout + result.stderr
    assert token not in combined
    assert "invalid.invalid" in result.stderr
    assert "cannot read origin/main" in result.stderr


def test_install_scrubs_a_git_quoted_url_containing_a_quote(world):
    """A quote in the path/query is part of the run, not the end of the URL."""
    secret = "S3CRET-QUOTED-TAIL"
    stderr = (
        "fatal: unable to access "
        f"'https://invalid.invalid/repo.git?token=AAA'{secret}': SSL"
    )

    result = install(world, "--no-first-run", FAKE_GIT_STDERR=stderr)

    assert result.returncode == 2, result.stderr
    combined = result.stdout + result.stderr
    assert secret not in combined
    assert "https://invalid.invalid" in result.stderr


# ---------------------------------------------------------------------------
# image mode: the compose env_file holding provider keys must be private
# ---------------------------------------------------------------------------


def _secret_env_file(directory: Path, name: str, mode: int = 0o600) -> Path:
    path = directory / name
    path.write_text("DS_API_KEY=secret\n")
    path.chmod(mode)
    return path


def test_image_mode_refuses_a_group_readable_env_file(world):
    envfile = _secret_env_file(world["compose"].parent, ".env.modelwatcher", 0o644)

    result = install(world, "--no-first-run", "--mode", "image")

    assert result.returncode == 2, result.stderr
    assert str(envfile) in result.stderr
    assert "644" in result.stderr
    assert f"chmod 0600 {envfile}" in result.stderr
    assert list(world["units"].iterdir()) == []
    # Discovery came from Compose's normalized listing, not the raw document.
    assert any(
        " config --no-env-resolution" in f" {call} " for call in calls(world)
    ), calls(world)


def test_image_mode_accepts_a_private_env_file(world):
    envfile = _secret_env_file(world["compose"].parent, ".env.modelwatcher", 0o600)

    result = install(world, "--no-first-run", "--mode", "image")

    assert result.returncode == 0, result.stderr
    assert (envfile.stat().st_mode & 0o777) == 0o600
    assert len(list(world["units"].iterdir())) == 2


def test_image_mode_checks_every_entry_of_a_block_list(world):
    private = _secret_env_file(world["compose"].parent, ".env.one", 0o600)
    exposed = _secret_env_file(world["compose"].parent, ".env.two", 0o640)

    result = install(world, "--no-first-run", "--mode", "image")

    assert result.returncode == 2, result.stderr
    assert str(exposed) in result.stderr
    assert str(private) not in result.stderr
    assert list(world["units"].iterdir()) == []


def test_image_mode_checks_a_path_mapping_entry(world):
    envfile = _secret_env_file(world["compose"].parent, ".env.modelwatcher", 0o604)

    result = install(world, "--no-first-run", "--mode", "image")

    assert result.returncode == 2, result.stderr
    assert str(envfile) in result.stderr
    assert "604" in result.stderr
    assert f"chmod 0600 {envfile}" in result.stderr


def test_image_mode_resolves_an_absolute_env_file(world):
    envfile = _secret_env_file(world["tmp"], "absolute.env", 0o604)

    result = install(
        world, "--no-first-run", "--mode", "image",
        FAKE_COMPOSE_ENV_FILES=compose_env_listing(mapping=[str(envfile)]),
    )

    assert result.returncode == 2, result.stderr
    assert str(envfile) in result.stderr


def test_image_mode_uses_compose_resolved_paths_not_the_raw_document(world):
    """The raw YAML is not a source of truth: Compose resolves the paths.

    The raw document's env_file points at a harmless missing file, while
    Compose's normalized output names the real (exposed) file. A YAML parser
    would miss it; the install must refuse.
    """
    write_compose(
        world,
        "services:\n"
        "  modelwatcher:\n"
        "    image: testproj-modelwatcher\n"
        "    env_file: .env.one\n",
    )
    exposed = _secret_env_file(world["compose"].parent, ".env.resolved", 0o644)

    result = install(
        world, "--no-first-run", "--mode", "image",
        FAKE_COMPOSE_ENV_FILES=compose_env_listing(mapping=[str(exposed)]),
    )

    assert result.returncode == 2, result.stderr
    assert str(exposed) in result.stderr
    assert "chmod 0600" in result.stderr
    assert list(world["units"].iterdir()) == []


def test_image_mode_treats_no_env_file_as_a_noop(world):
    result = install(
        world, "--no-first-run", "--mode", "image",
        FAKE_COMPOSE_ENV_FILES=compose_env_listing(),
    )

    assert result.returncode == 0, result.stderr
    assert len(list(world["units"].iterdir())) == 2


def test_image_mode_refuses_a_compose_without_no_env_resolution(world):
    """Compose < 2.24 cannot report the paths; skipping would hide the check."""
    result = install(
        world, "--no-first-run", "--mode", "image",
        FAKE_COMPOSE_NO_ENV_RESOLUTION="1",
    )

    assert result.returncode == 2, result.stderr
    assert "Docker Compose >= 2.24" in result.stderr
    assert "no-env-resolution" in result.stderr
    assert list(world["units"].iterdir()) == []


def test_build_mode_also_refuses_a_group_readable_env_file(world):
    """A build-mode compose can read provider keys from an env_file too."""
    envfile = _secret_env_file(world["compose"].parent, ".env.modelwatcher", 0o644)

    result = install(world, "--no-first-run")

    assert result.returncode == 2, result.stderr
    assert str(envfile) in result.stderr
    assert "644" in result.stderr
    assert f"chmod 0600 {envfile}" in result.stderr
    assert list(world["units"].iterdir()) == []
    assert any(
        " config --no-env-resolution" in f" {call} " for call in calls(world)
    ), calls(world)


def test_build_mode_accepts_a_private_env_file(world):
    envfile = _secret_env_file(world["compose"].parent, ".env.modelwatcher", 0o600)

    result = install(world, "--no-first-run")

    assert result.returncode == 0, result.stderr
    assert (envfile.stat().st_mode & 0o777) == 0o600
    assert len(list(world["units"].iterdir())) == 2
    assert any(
        " config --no-env-resolution" in f" {call} " for call in calls(world)
    ), "build mode must discover the declared env_file paths"


# ---------------------------------------------------------------------------
# env_file names: Compose escapes a literal '$' as '$$' in its config output
# ---------------------------------------------------------------------------


def _compose_env_paths(tmp_path: Path, listing: str) -> list[str]:
    """Run install.sh's real compose_env_paths() against one Compose listing."""
    text = INSTALL.read_text()
    match = re.search(r"^compose_env_paths\(\) \{\n(?:.*\n)*?^\}\n", text, re.M)
    assert match, "install.sh no longer defines compose_env_paths()"
    script = tmp_path / "compose-env-paths.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n" + match.group(0) + "compose_env_paths\n"
    )
    result = subprocess.run(
        ["bash", str(script)], text=True, capture_output=True, check=False,
        env={**os.environ, "env_file_listing": listing},
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


@pytest.mark.parametrize(
    ("declared", "resolved"),
    [
        ("/srv/deploy/secrets/dollar$$.env", "/srv/deploy/secrets/dollar$.env"),
        ("/srv/deploy/secrets/two$$$$.env", "/srv/deploy/secrets/two$$.env"),
    ],
)
def test_compose_env_paths_unescapes_a_literal_dollar(tmp_path, declared, resolved):
    """One inverse pass at the parser: every consumer gets a real path."""
    assert _compose_env_paths(tmp_path, compose_env_listing(block=[declared])) == [resolved]


def test_image_mode_checks_an_env_file_whose_name_contains_a_dollar(world):
    secrets = world["compose"].parent / "secrets"
    secrets.mkdir()
    exposed = _secret_env_file(secrets, "dollar$.env", 0o644)
    # Compose serializes the literal '$' as '$$' in its normalized output.
    listing = compose_env_listing(block=[str(secrets / "dollar$$.env")])

    result = install(
        world, "--no-first-run", "--mode", "image", FAKE_COMPOSE_ENV_FILES=listing,
    )

    assert result.returncode == 2, result.stderr
    assert str(exposed) in result.stderr
    assert "must not be group/other-readable" in result.stderr
    assert f"chmod 0600 {exposed}" in result.stderr
    assert list(world["units"].iterdir()) == []


def test_image_mode_checks_an_env_file_name_with_two_literal_dollars(world):
    secrets = world["compose"].parent / "secrets"
    secrets.mkdir()
    exposed = _secret_env_file(secrets, "two$$.env", 0o644)
    listing = compose_env_listing(block=[str(secrets / "two$$$$.env")])

    result = install(
        world, "--no-first-run", "--mode", "image", FAKE_COMPOSE_ENV_FILES=listing,
    )

    assert result.returncode == 2, result.stderr
    assert str(exposed) in result.stderr
    assert "must not be group/other-readable" in result.stderr
    assert list(world["units"].iterdir()) == []


# ---------------------------------------------------------------------------
# .env repair: never follow a symlink, never assume a group name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("unreadable", ["1", "0"])
def test_installer_refuses_a_symlinked_top_level_env(world, unreadable):
    """chown/chmod dereference; repairing through a link would retarget root files."""
    victim = world["tmp"] / "victim.env"
    victim.write_text("ROOT_SECRET=1\n")
    victim.chmod(0o640)
    before = (victim.stat().st_uid, victim.stat().st_gid, victim.stat().st_mode)
    link = world["compose"].parent / ".env"
    link.symlink_to(victim)

    result = install(world, "--no-first-run", FAKE_ENV_UNREADABLE=unreadable)

    assert result.returncode == 2, (result.returncode, result.stdout, result.stderr)
    assert "symlink" in result.stderr
    assert "refusing to change the ownership or mode" in result.stderr
    assert ilog(world, "chown.log") == []
    after = (victim.stat().st_uid, victim.stat().st_gid, victim.stat().st_mode)
    assert after == before
    assert link.is_symlink() and link.resolve() == victim
    assert list(world["units"].iterdir()) == []


# ---------------------------------------------------------------------------
# unit files: a failed write never destroys the previous unit
# ---------------------------------------------------------------------------


def _cat_stub(world) -> Path:
    """A cat that fails after emitting half a unit when FAKE_CAT_FAIL=1."""
    bindir = Path(world["env"]["PATH"].split(os.pathsep)[0])
    real = shutil.which("cat") or "/bin/cat"
    stub = bindir / "cat"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${FAKE_CAT_FAIL:-0}" = 1 ] && [ "$#" -eq 0 ]; then\n'
        "  printf '[Unit]\\nDescription=replacement\\n'\n"
        "  exit 1\n"
        "fi\n"
        f"exec {shlex.quote(real)} \"$@\"\n"
    )
    stub.chmod(0o755)
    return stub


def test_failed_unit_write_keeps_both_previous_units(world):
    service = world["units"] / "modelwatcher-update.service"
    timer = world["units"] / "modelwatcher-update.timer"
    service.write_text("[Unit]\nDescription=previous-service\n")
    timer.write_text("[Unit]\nDescription=previous-timer\n")
    before = (service.read_bytes(), timer.read_bytes())
    _cat_stub(world)

    result = install(world, "--no-first-run", FAKE_CAT_FAIL="1")

    assert result.returncode != 0
    assert (service.read_bytes(), timer.read_bytes()) == before
    # No temp file survived the failed render.
    assert sorted(path.name for path in world["units"].iterdir()) == [
        "modelwatcher-update.service", "modelwatcher-update.timer",
    ]


# ---------------------------------------------------------------------------
# first run: a failed image deploy leaves the durable backoff record
# ---------------------------------------------------------------------------


def test_cron_first_run_failure_installs_the_backoff_record(world):
    result = install_cron(
        world,
        "--mode", "image",
        FAKE_IMAGES=DIGEST_B,
        FAKE_DIGEST=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A,
        FAKE_UP_FAIL_TIMES="1",
        MW_RETRY_BASE_SECONDS="600",
        MW_RETRY_MAX_SECONDS="3600",
    )
    assert result.returncode == 2, result.stderr
    assert "first update failed; the cron entry stays installed" in result.stderr
    assert len(_cron_entries(world)) == 1

    record = world["repo"] / ".git" / "modelwatcher-update.deployed.failed"
    assert record.exists(), result.stdout + result.stderr
    fields = failure_fields(record)
    assert fields["target_digest"] == DIGEST_B
    assert fields["attempts"] == "1"
    assert int(fields["next_eligible_epoch"]) > int(time.time())

    # The installed entry retries, but the failed target is backed off first:
    # the tick exits 0 without stopping or starting the service.
    before = len(calls(world))
    ran = subprocess.run(
        ["sh", "-c", _command(_cron_line(world))],
        env=env(
            world,
            FAKE_UID="1000",
            FAKE_IMAGES=DIGEST_B,
            FAKE_DIGEST=DIGEST_B,
            FAKE_CONTAINER_IMAGE=DIGEST_A,
            FAKE_UP_FAIL_TIMES="1",
            MW_RETRY_BASE_SECONDS="600",
            MW_RETRY_MAX_SECONDS="3600",
        ),
        text=True, capture_output=True, check=False,
    )
    assert ran.returncode == 0, ran.stderr
    log = world["tmp"] / "state" / "modelwatcher" / "update.log"
    log_text = log.read_text()
    assert "backing off" in log_text
    assert DIGEST_B in log_text
    assert not any(
        re.search(r" (stop|up|tag)( |$)", f" {call} ")
        for call in calls(world)[before:]
    )


# ---------------------------------------------------------------------------
# GitHub owner/repo derivation: never persist a remote's path or query
# ---------------------------------------------------------------------------


def _github_slug(tmp_path: Path, value: str) -> str:
    """Run the shared deploy helper's real github_slug() against one remote."""
    script = tmp_path / "github-slug.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f". {shlex.quote(str(_deploy_url_scrub()))}\n"
        'github_slug "$1"\n'
    )
    result = subprocess.run(
        ["bash", str(script), value], text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.rstrip("\n")


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        ("https://github.com/org/repo.git", "org/repo"),
        ("https://github.com/org/repo", "org/repo"),
        ("https://www.github.com/org/repo/", "org/repo"),
        ("https://github.com/org/repo.git/", "org/repo"),
        ("https://alice:secret@github.com/org/repo.git?token=query#frag", "org/repo"),
        ("git@github.com:org/repo.git", "org/repo"),
        ("ssh://git@github.com/org/repo.git", "org/repo"),
        # Host case, a default port, and the www. alias are the same repo; the
        # CI gate must not silently disable itself for a spelling GitHub serves.
        ("https://GitHub.com/org/repo", "org/repo"),
        ("HTTPS://GITHUB.COM/org/repo.git", "org/repo"),
        ("https://github.com:443/org/repo", "org/repo"),
        ("ssh://git@github.com:22/org/repo", "org/repo"),
        ("git@GitHub.com:org/repo.git", "org/repo"),
        ("git@www.github.com:org/repo.git", "org/repo"),
        ("github.com:org/repo.git", "org/repo"),
        ("GitHub.com:org/repo", "org/repo"),
        ("www.github.com:org/repo", "org/repo"),
        # Anything that is not exactly owner/repo yields nothing: an extra path
        # segment, a lone owner, or unsafe characters cannot be persisted.
        ("https://github.com/org/extra/repo.git?token=query", ""),
        ("https://github.com/org?token=query", ""),
        ("https://github.com/org/repo.git/extra", ""),
        ("https://github.com/org/private-token/repo", ""),
        ("https://evil.example/github.com/org/repo", ""),
        ("https://notgithub.com/org/repo", ""),
        ("https://github.com.evil.example/org/repo", ""),
        ("notgithub.com:org/repo", ""),
        ("evil.example/github.com:org/repo", ""),
        # A path containing '@' is not userinfo; reading from the right used to
        # derive a slug from the path suffix.
        ("github.com:org/repo@github.com/x", ""),
        ("C:\\repo", ""),
        ("https://github.com/org/re po", ""),
        ("https://github.com/org/repo;rm", ""),
        ("https://github.com/", ""),
        # A bare '.'/'..' segment would normalize the CI API URL to another
        # resource (`/repos/a/..` -> `/repos/`), so it is not a repository.
        ("https://github.com/a/..", ""),
        ("https://github.com/a/.", ""),
        ("github.com:a/..", ""),
        ("github.com:./repo", ""),
        ("git@github.com:../repo.git", ""),
        ("/srv/git/repo.git", ""),
        ("", ""),
    ],
)
def test_github_slug_accepts_only_a_two_segment_github_path(tmp_path, remote, expected):
    assert _github_slug(tmp_path, remote) == expected


def test_origin_derived_github_slug_never_persists_path_or_query(world):
    repo = world["repo"]
    secret = "s3cr3t-query-token"
    # A valid owner/repo survives the query and userinfo; the query is dropped.
    subprocess.run(
        ["git", "-C", str(repo), "remote", "set-url", "origin",
         f"https://alice:pw-{secret}@github.com/org/repo.git?token={secret}"],
        check=True, capture_output=True,
    )
    result = install_cron(world, "--no-first-run", "--branch", "-")
    assert result.returncode == 0, result.stderr
    line = _cron_line(world)
    values = _assignments(_command(line))
    assert values["MW_GITHUB_REPO"] == "org/repo"
    assert values["MW_REQUIRE_CI"] == "1"
    combined = result.stdout + result.stderr + line
    assert secret not in combined
    assert "alice" not in combined

    # An extra path segment (the reported leak) is rejected: the installer
    # prints a reason without the remote text and persists an empty slug.
    subprocess.run(
        ["git", "-C", str(repo), "remote", "set-url", "origin",
         f"https://alice:pw-{secret}@github.com/org/private-{secret}/repo.git"
         f"?token={secret}"],
        check=True, capture_output=True,
    )
    result = install_cron(world, "--no-first-run", "--branch", "-")
    assert result.returncode == 0, result.stderr
    line = _cron_line(world)
    values = _assignments(_command(line))
    assert values["MW_GITHUB_REPO"] == ""
    assert values["MW_REQUIRE_CI"] == "0"
    assert "CI gate disabled" in result.stdout
    combined = result.stdout + result.stderr + line
    assert secret not in combined
    assert "private-" not in combined
    assert "alice" not in combined


def test_systemd_unit_never_persists_origin_path_or_query(world):
    repo = world["repo"]
    secret = "s3cr3t-query-token"
    subprocess.run(
        ["git", "-C", str(repo), "remote", "set-url", "origin",
         f"https://alice:pw-{secret}@github.com/org/repo.git?token={secret}"],
        check=True, capture_output=True,
    )
    result = install(world, "--no-first-run", "--branch", "-")
    assert result.returncode == 0, result.stderr
    service = (world["units"] / "modelwatcher-update.service").read_text()
    unit_env = _unit_env(service)
    assert unit_env["MW_GITHUB_REPO"] == "org/repo"
    assert unit_env["MW_REQUIRE_CI"] == "1"
    combined = result.stdout + result.stderr + service
    assert secret not in combined
    assert "alice" not in combined

    subprocess.run(
        ["git", "-C", str(repo), "remote", "set-url", "origin",
         f"https://alice:pw-{secret}@github.com/org/private-{secret}/repo.git"
         f"?token={secret}"],
        check=True, capture_output=True,
    )
    result = install(world, "--no-first-run", "--branch", "-")
    assert result.returncode == 0, result.stderr
    service = (world["units"] / "modelwatcher-update.service").read_text()
    unit_env = _unit_env(service)
    assert unit_env["MW_GITHUB_REPO"] == ""
    assert unit_env["MW_REQUIRE_CI"] == "0"
    combined = result.stdout + result.stderr + service
    assert secret not in combined
    assert "private-" not in combined
    assert "alice" not in combined


def test_scp_origin_without_a_user_still_derives_the_slug(world):
    subprocess.run(
        ["git", "-C", str(world["repo"]), "remote", "set-url", "origin",
         "github.com:org/repo.git"],
        check=True, capture_output=True,
    )
    result = install_cron(world, "--no-first-run", "--branch", "-")
    assert result.returncode == 0, result.stderr
    values = _assignments(_command(_cron_line(world)))
    assert values["MW_GITHUB_REPO"] == "org/repo"
    assert values["MW_REQUIRE_CI"] == "1"


def test_explicit_invalid_github_repo_is_discarded_not_persisted(world):
    # An explicit --github-repo never comes from a remote, but it is persisted
    # into the same unit/cron environment, so it obeys the same slug rule.
    result = install_cron(
        world, "--no-first-run", "--branch", "-",
        "--github-repo", "org/repo?token=explicit-secret",
    )
    assert result.returncode == 0, result.stderr
    line = _cron_line(world)
    values = _assignments(_command(line))
    assert values["MW_GITHUB_REPO"] == ""
    assert values["MW_REQUIRE_CI"] == "0"
    assert "explicit-secret" not in result.stdout + result.stderr + line


def test_explicit_dot_segment_github_repo_is_not_persisted(world):
    """`a/..` passes the character class but normalizes the CI URL away."""
    result = install_cron(
        world, "--no-first-run", "--branch", "-",
        "--github-repo", "a/..",
    )
    assert result.returncode == 0, result.stderr
    line = _cron_line(world)
    values = _assignments(_command(line))
    assert values["MW_GITHUB_REPO"] == ""
    assert values["MW_REQUIRE_CI"] == "0"
    assert "not a valid owner/repo slug" in result.stdout
    assert "a/.." not in result.stdout + result.stderr + line


def test_credentialed_github_repo_is_discarded_before_the_percent_guard(world):
    """A URL-valued --github-repo must not be echoed by the interpolation guard."""
    secret = "S3CRET-PCT-TOKEN"
    result = install_cron(
        world, "--no-first-run", "--branch", "-",
        "--github-repo", f"https://alice:{secret}%40x@github.com/org/repo",
    )
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr + _cron_line(world)
    assert secret not in combined
    assert "percent sign" not in result.stderr
    assert "not a valid owner/repo slug" in result.stdout
    values = _assignments(_command(_cron_line(world)))
    assert values["MW_GITHUB_REPO"] == ""
    assert values["MW_REQUIRE_CI"] == "0"


def test_cron_percent_refusal_names_the_field_not_the_value(world):
    """A refused value can be a credential, so the message names its owner."""
    secret = "S3CRET-CRON-PATH"
    result = install_cron(
        world, "--no-first-run",
        MW_CRON_PATH=world["env"]["MW_CRON_PATH"] + f":{secret}%40",
    )
    assert result.returncode == 2, result.stderr
    assert secret not in result.stdout + result.stderr
    assert "MW_CRON_PATH" in result.stderr
    assert "percent sign" in result.stderr
    assert crontab_lines(world) == []
