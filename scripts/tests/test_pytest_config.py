"""The strict-config/strict-markers guarantee is owned by the CI command line.

R12-F1: ``--strict-config`` and ``--strict-markers`` sat in
``[tool.pytest.ini_options] addopts``, and ``docs/DEVELOPMENT.md`` claimed they
made an unknown option (or marker) a hard error. On pytest 9 that is inert:
``Config.parse()`` calls ``determine_setup(override_ini=...)`` **before** it
appends the ``addopts`` arguments, so a strictness flag that arrives through
``addopts`` never reaches the ini ``_validate_config_options()`` reads. An
unknown ini key warned and exited 0, and an unregistered marker warned and
exited 0 - the exact failure the comment promised to prevent.

The guarantee is only real on the command line, so this module pins both halves:
the CLI flags really fail a bad ini, and the CI invocation really carries them.
It fails if CI drops a flag, which is the regression the comment cannot catch.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"

_TRIVIAL_TEST = "def test_ok():\n    assert True\n"
_MARKED_TEST = textwrap.dedent(
    """\
    import pytest

    @pytest.mark.bogus_marker_zzz
    def test_marked():
        assert True
    """
)


def _run_pytest(tmp_path: Path, ini: str, filename: str = "test_ok.py",
                source: str = _TRIVIAL_TEST, *extra: str) -> subprocess.CompletedProcess:
    """Run a throwaway pytest project; ``extra`` are the command-line flags."""
    project = tmp_path / "project"
    project.mkdir(parents=True, exist_ok=True)
    (project / "pyproject.toml").write_text(ini, encoding="utf-8")
    (project / filename).write_text(source, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    return subprocess.run(
        [sys.executable, "-m", "pytest", filename, "-p", "no:cacheprovider", *extra],
        cwd=project, capture_output=True, text=True, timeout=60, env=env,
    )


def test_unknown_ini_key_fails_only_from_the_command_line(tmp_path):
    """``addopts`` alone warns; the same flag on the CLI is exit 4."""
    ini = textwrap.dedent(
        """\
        [tool.pytest.ini_options]
        addopts = "-q --strict-config"
        bogus_key_xyz = 1
        """
    )
    addopts_only = _run_pytest(tmp_path / "addopts", ini)
    assert addopts_only.returncode == 0, addopts_only.stdout + addopts_only.stderr
    assert "Unknown config option: bogus_key_xyz" in addopts_only.stdout + addopts_only.stderr, (
        "the fixture did not reproduce the ignored unknown key")

    from_cli = _run_pytest(tmp_path / "cli", ini, "test_ok.py", _TRIVIAL_TEST,
                           "--strict-config")
    assert from_cli.returncode == 4, from_cli.stdout + from_cli.stderr
    assert "Unknown config option: bogus_key_xyz" in from_cli.stdout + from_cli.stderr


def test_unregistered_marker_fails_only_from_the_command_line(tmp_path):
    """The same ordering defect applies to marker strictness (exit 2, not 0)."""
    ini = '[tool.pytest.ini_options]\naddopts = "-q --strict-markers"\n'
    addopts_only = _run_pytest(tmp_path / "addopts", ini, "test_ok.py", _MARKED_TEST)
    assert addopts_only.returncode == 0, addopts_only.stdout + addopts_only.stderr
    assert "PytestUnknownMarkWarning" in addopts_only.stdout + addopts_only.stderr

    from_cli = _run_pytest(tmp_path / "cli", ini, "test_ok.py", _MARKED_TEST,
                           "--strict-markers")
    assert from_cli.returncode == 2, from_cli.stdout + from_cli.stderr


def _ci_test_commands() -> list[str]:
    document = yaml.safe_load(CI.read_text(encoding="utf-8"))
    return [
        line
        for job in document["jobs"].values()
        for step in job.get("steps", [])
        for line in str(step.get("run", "")).splitlines()
        if line.strip().startswith(("python -m pytest", "pytest "))
    ]


def test_ci_runs_the_suite_with_the_strict_flags():
    """The command that runs the suite owns the guarantee; losing it fails here."""
    commands = _ci_test_commands()
    suite_commands = [line for line in commands if "scripts/tests" in line]
    assert len(suite_commands) == 1, f"expected one CI suite command, found {commands}"
    command = suite_commands[0]
    assert re.search(r"--timeout=\d+", command), command
    assert "--strict-config" in command, (
        "CI no longer passes --strict-config; an unknown ini option would pass "
        f"silently (pytest 9 ignores it through addopts): {command}")
    assert "--strict-markers" in command, (
        "CI no longer passes --strict-markers; an unregistered marker would pass "
        f"silently (pytest 9 ignores it through addopts): {command}")
