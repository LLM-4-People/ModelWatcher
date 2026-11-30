"""Documented figures and operational claims must match the tree.

Every number and every test-suite row in `docs/DEVELOPMENT.md` drifted from the
filesystem before (27 modules documented for 29, 23 rows for 33 suites), and
`docs/DEPLOYMENT.md` claimed a failing `/livez` restarts the container, which
Docker never does. These tests derive the figures from the tree, so a doc edit
that contradicts the code fails the build instead of a reader.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
TESTS = ROOT / "scripts" / "tests"
SCRIPTS = ROOT / "scripts"
DEVELOPMENT = ROOT / "docs" / "DEVELOPMENT.md"
DEPLOYMENT = ROOT / "docs" / "DEPLOYMENT.md"
README = SCRIPTS / "README.md"
COMPOSE_FILES = sorted(ROOT.glob("compose*.yaml"))

SUITE_RE = re.compile(r"`(test_[A-Za-z0-9_]+\.py)`")
VALID_RESTART = re.compile(r"^(no|always|unless-stopped|on-failure(:\d+)?)$")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _flat(path: Path) -> str:
    """Prose with line wrapping removed, so a reflow cannot hide a phrase."""
    return " ".join(_text(path).split())


def _tracked_suites() -> set[str]:
    result = subprocess.run(
        ["git", "ls-files", "scripts/tests/test_*.py"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        pytest.skip("not a git checkout")
    return {Path(line).name for line in result.stdout.splitlines() if line}


def _documented_suites() -> set[str]:
    return set(SUITE_RE.findall(_text(DEVELOPMENT)))


# --- DEVELOPMENT.md figures -------------------------------------------------


def test_documented_backend_module_count_matches_tree():
    """The structure block must count what `backend/` holds, not last month's."""
    match = re.search(r"\((\d+) functional modules", _text(DEVELOPMENT))
    assert match, "DEVELOPMENT.md no longer states the backend module count"
    actual = len([p for p in BACKEND.glob("*.py") if p.name != "__init__.py"])
    assert int(match.group(1)) == actual, (
        f"DEVELOPMENT.md says {match.group(1)} functional modules; backend/ has {actual}"
    )


def test_every_tracked_suite_has_a_row_in_the_table():
    """A suite nobody documents is a gate nobody can discover."""
    missing = sorted(_tracked_suites() - _documented_suites())
    assert not missing, f"tracked suites missing from docs/DEVELOPMENT.md: {missing}"


def test_no_documented_suite_is_missing_from_the_tree():
    """A stale row sends the reader to a file that no longer exists."""
    ghosts = sorted(name for name in _documented_suites() if not (TESTS / name).is_file())
    assert not ghosts, f"docs/DEVELOPMENT.md names deleted suites: {ghosts}"


def test_development_names_the_tracked_architecture_reference():
    """ARCHITECTURE.md is reviewable; AGENTS.md is a deliberately local briefing."""
    text = _text(DEVELOPMENT)
    assert "docs/ARCHITECTURE.md" in text
    assert "deliberately local operator briefing" in text
    assert "not tracked" in text.split("deliberately local operator briefing")[1][:200]


def test_harness_target_is_not_a_hardcoded_deployment():
    """The harness runs against any reachable origin; no host is claimed live."""
    text = _text(DEVELOPMENT)
    flat = _flat(DEVELOPMENT)
    assert "tst-stats.ai4fun.dev" not in text, (
        "the harness section still points at a deployment that is not the test contract"
    )
    assert "`MW_TEST_URL` overrides that" in flat
    assert "staging host is optional" in flat
    assert 'curl -fsS "$MW_TEST_URL/livez"' in text


# --- DEPLOYMENT.md health/restart contract ----------------------------------


def test_deployment_does_not_claim_health_restarts_the_container():
    """Docker's restart policy acts on exit status; health is advisory."""
    text = _text(DEPLOYMENT)
    flat = _flat(DEPLOYMENT)
    assert "can restart the container" not in text
    assert "acts on the container's process exit status, not on health" in flat
    assert "a failing `/livez` restarts nothing" in flat
    # The fix must name a mechanism that actually consumes health.
    assert "Kubernetes liveness probe" in flat
    assert "`WatchdogSec`" in flat


def test_compose_files_are_present_to_audit():
    """The parametrized restart gate below must never pass vacuously."""
    assert COMPOSE_FILES, "no compose*.yaml file found at the repository root"


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.name)
def test_compose_restart_policy_never_consults_health(path):
    """No compose service may express a health-based restart condition."""
    text = _text(path)
    assert not re.search(
        r"restart\s*:.*(health|healthy|unhealthy)", text, re.IGNORECASE,
    ), f"{path.name} wires health into a restart policy"

    services = (yaml.safe_load(text) or {}).get("services", {})
    for name, service in services.items():
        restart = service.get("restart")
        if restart is None:
            continue
        value = str(restart).strip()
        if value.startswith("$"):
            continue  # "${restart}" from .env; the value is a plain policy there
        assert VALID_RESTART.match(value), (
            f"{path.name}:{name} restart={value!r} is not a process-exit policy"
        )


# --- scripts/README.md ------------------------------------------------------


def test_scripts_readme_points_at_the_canonical_testing_section():
    """The page is a pointer, not a second (stale) description of the suite."""
    text = _text(README)
    flat = " ".join(text.lower().split())
    assert "DEVELOPMENT.md#testing" in text
    assert "no database" not in flat, (
        "the suite opens a real temporary SQLite database through fresh_db"
    )
    assert "pure unit tests" not in flat
    assert "fresh_db" in text


def test_whitespace_normalisation_catches_a_wrapped_claim():
    """The original README wrapped 'no database' across a line break."""
    wrapped = "The tests are pure unit tests. No API keys, no network, no\ndatabase."
    assert "no database" not in wrapped.lower()
    assert "no database" in " ".join(wrapped.lower().split())


def test_scripts_readme_names_only_existing_files():
    """A README that references a deleted script is worse than no README."""
    text = _text(README)
    referenced = [
        token for token in re.findall(r"`([^`]+)`", text)
        if token.startswith(("util/", "tests/")) and token.endswith((".py", ".sh"))
    ]
    assert referenced, "scripts/README.md no longer links any script"
    missing = sorted(token for token in referenced if not (SCRIPTS / token).is_file())
    assert not missing, f"scripts/README.md names missing files: {missing}"


def test_scripts_readme_keeps_the_standalone_gates():
    """The three tools that exist only here must stay discoverable."""
    text = _text(README)
    for name in ("_check_imports.py", "check_brand_assets.py", "scale_test_db.py"):
        assert name in text
