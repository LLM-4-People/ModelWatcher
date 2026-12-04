"""The updater owns the one required-tool list; the installer runs it exactly.

A scheduled PATH used to be checked against a short installer-local list
(``docker flock git``), so an install could exit 0 and the first tick could die
on ``dirname`` before the lock. These tests pin the updater's ``--check-tools``
mode, the installer's refusal under the scheduled PATH, the fail-closed
``url_scrub.sh`` include, and a drift detector over every command a tick runs.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from _deploy_harness import (
    UPDATE,
    calls,
    env,
    ilog,
    install_cron,
    make_world,
)

DIGEST_A = "ghcr.io/llm-4-people/modelwatcher:latest@sha256:aaa"
DIGEST_B = "ghcr.io/llm-4-people/modelwatcher:latest@sha256:bbb"


@pytest.fixture()
def world(tmp_path: Path):
    return make_world(tmp_path)


def _crontab_path(world) -> Path:
    return Path(world["env"]["FAKE_CRONTAB_FILE"])


def _minimal_bin(world, names: list[str], label: str = "minimal-bin") -> Path:
    """A PATH holding exactly ``names`` (symlinks), and nothing else."""
    bindir = world["tmp"] / label
    bindir.mkdir(exist_ok=True)
    for name in names:
        target = shutil.which(name, path=world["env"]["PATH"])
        assert target, f"{name} is not installed for the test"
        link = bindir / name
        if not link.exists():
            link.symlink_to(target)
    return bindir


def test_cron_refuses_a_minimal_path_before_writing_the_crontab(world):
    """The installer's checked set is not enough: the updater owns the full list.

    A PATH that satisfies the old ``docker flock git`` list (plus the interpreter
    and the CI/health helpers) still cannot run a tick. The installer must run
    update.sh --check-tools under that PATH and refuse before writing a crontab.
    """
    bindir = _minimal_bin(
        world, ["bash", "docker", "flock", "git", "python3", "curl"]
    )
    result = install_cron(world, "--no-first-run", MW_CRON_PATH=str(bindir))
    assert result.returncode == 2, result.stderr
    assert "missing required tool" in result.stderr
    assert "dirname" in result.stderr
    assert not _crontab_path(world).exists()
    assert ilog(world, "crontab.log") == []


def test_update_check_tools_succeeds_on_the_complete_path(world):
    """The one declared list passes on the harness PATH, and the check is inert."""
    result = subprocess.run(
        ["bash", str(UPDATE), "--check-tools"],
        env=env(world, MW_MODE="image", MW_BRANCH="-"),
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "" and result.stderr == ""
    assert calls(world) == []
    assert not Path(world["env"]["MW_STATE_FILE"]).exists()


def _declared_tools() -> set[str]:
    """Run only the updater's declared-list function and return its union."""
    text = UPDATE.read_text()
    start = text.index("updater_required_tools()")
    end = text.index("\n}\n", start) + 3
    snippet = text[start:end] + "\nupdater_required_tools\n"
    result = subprocess.run(
        ["bash", "-c", snippet],
        env={
            **os.environ,
            "MW_MODE": "build",
            "MW_BRANCH": "main",
            "MW_HEALTH_URL": "http://health.test/livez",
            "MW_REQUIRE_CI": "1",
            "MW_GITHUB_REPO": "org/repo",
        },
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    return set(result.stdout.split())


SHELL_WORDS = {
    "!", ".", ":", "[", "[[", "]]", "]", "alias", "bg", "break", "builtin",
    "case", "cd", "command", "continue", "declare", "do", "done", "echo",
    "elif", "else", "esac", "eval", "exec", "exit", "export", "false", "fi",
    "for", "function", "if", "in", "local", "mapfile", "printf", "pwd",
    "read", "readonly", "return", "select", "set", "shift", "shopt",
    "source", "test", "then", "time", "times", "trap", "true", "type",
    "typeset", "ulimit", "umask", "unalias", "unset", "until", "wait",
    "while", "{", "}", "(", ")", "((", "))",
}


def _traced_commands(stderr: str) -> set[str]:
    """External command names a ``bash -x`` trace actually executed."""
    functions = set()
    for source in (UPDATE, UPDATE.parent / "url_scrub.sh"):
        functions |= set(
            re.findall(r"^([a-z_][a-z0-9_]*)\(\)", source.read_text(), re.MULTILINE)
        )
    assignment = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
    used: set[str] = set()
    for raw in stderr.splitlines():
        if not raw.startswith("+"):
            continue
        line = raw.lstrip("+").strip()
        if not line:
            continue
        token = line.split(None, 1)[0].strip("'\"")
        if assignment.match(token):
            # An assignment's command substitution is traced on its own `++`
            # line; the assignment value is not a command.
            continue
        if token in {"command", "exec", "builtin"}:
            parts = line.split(None, 2)
            if len(parts) < 2:
                continue
            token = parts[1].strip("'\"")
            if token.startswith(("-", "=", "<", ">")):
                continue
        name = os.path.basename(token)
        if name in SHELL_WORDS or name in functions:
            continue
        if token.startswith((">", "<", "2>", "&>", "|", "=")):
            continue
        used.add(name)
    return used


def _trace_tick(world, **overrides):
    merged = env(world, **overrides)
    Path(merged["FAKE_UP_COUNT"]).unlink(missing_ok=True)
    return subprocess.run(
        ["bash", "-x", str(UPDATE)], env=merged, text=True,
        capture_output=True, check=False,
    )


def test_declared_list_covers_every_command_a_tick_runs(world):
    """Drift detector: an undeclared external command fails this test.

    The scenarios exercise the success, refused-preflight, failed-start and
    rollback paths, plus build mode, the CI gate, and the health check. Every
    command the trace shows must be in the one declared list (which includes the
    conditional git/python3/curl rows), or be a shell builtin/function.
    """
    declared = _declared_tools()
    config = world["tmp"] / "config"
    config.mkdir()
    (config / "app.yaml").write_text("notifications:\n  push:\n    max_per_client: 3\n")
    (config / "models.yaml").write_text("providers: []\n")

    first = _trace_tick(
        world,
        MW_MODE="image", MW_BRANCH="-",
        FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=DIGEST_A,
        FAKE_IMAGE_ID="", FAKE_CONTAINER_ID="container-a",
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_CONFIG_DIR=str(config),
        FAKE_UP_IMAGE_ID="sha256:" + "a" * 64,
        MW_HEALTH_URL="http://health.test/livez",
        MW_REQUIRE_CI="1", MW_GITHUB_REPO="org/repo",
    )
    assert first.returncode == 0, first.stderr

    refused = _trace_tick(
        world,
        MW_MODE="image", MW_BRANCH="-",
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_CONFIG_CHECK="invalid",
    )
    assert refused.returncode == 1, refused.stderr

    failed = _trace_tick(
        world,
        MW_MODE="image", MW_BRANCH="-",
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
        FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_UP_FAIL_TIMES="1",
    )
    assert failed.returncode == 1, failed.stderr

    (world["seed"] / "app.txt").write_text("two\n")
    subprocess.run(
        ["git", "-C", str(world["seed"]), "add", "app.txt"],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(world["seed"]), "commit", "-m", "two"],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(world["seed"]), "push", "origin", "main"],
        check=True, capture_output=True,
    )
    build = _trace_tick(world, FAKE_CONFIG_DIR=str(config))
    assert build.returncode == 0, build.stderr

    used = set()
    for result in (first, refused, failed, build):
        used |= _traced_commands(result.stderr)
    undeclared = used - declared - SHELL_WORDS
    assert not undeclared, (
        f"update.sh runs {sorted(undeclared)} but does not declare them; "
        f"add them to updater_required_tools or make them explicitly optional"
    )
    assert {"dirname", "timeout", "flock", "docker"} <= used


def test_update_refuses_a_missing_url_scrub_include_before_running(world):
    """The include is fail-closed, and a same-named file in the CWD is never sourced."""
    isolated = world["tmp"] / "isolated-deploy"
    isolated.mkdir()
    shutil.copy2(UPDATE, isolated / "update.sh")
    result = subprocess.run(
        ["bash", str(isolated / "update.sh")],
        env=env(world), text=True, capture_output=True, check=False,
    )
    assert result.returncode == 2
    assert "url_scrub.sh is missing" in result.stderr
    assert calls(world) == []

    decoy = world["tmp"] / "decoy-cwd"
    decoy.mkdir()
    marker_file = world["tmp"] / "decoy-sourced"
    (decoy / "url_scrub.sh").write_text(
        f"#!/usr/bin/env bash\n: > {shlex.quote(str(marker_file))}\n"
    )
    bindir = _minimal_bin(world, ["bash"], label="bash-only-bin")
    result = subprocess.run(
        ["bash", str(UPDATE)],
        cwd=decoy,
        env=env(world, PATH=str(bindir)),
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 2
    assert "dirname" in result.stderr
    assert not marker_file.exists(), "the CWD url_scrub.sh was sourced"
    assert calls(world) == []
