"""Developer indexes and the brand gate must cover every tool they claim to.

Round 8 added ``scripts/deploy/`` (the zero-touch updater) while both developer
indexes still listed only ``tests/`` and ``util/``, and the README gate could
only see the two directories it hard-coded. The brand composer also leaked one
``mw-brand-*`` temp directory per card.

These contracts fail without the fixes: the brand gate leaves three temp
directories behind, removing the deploy row from a README copy leaves a gap,
and the DEVELOPMENT utility table omits ``pin_structure.py``.
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
DEVELOPMENT = ROOT / "docs" / "DEVELOPMENT.md"
DOCS_GATE = SCRIPTS / "tests" / "test_docs_contract.py"
BRAND_CHECKER = SCRIPTS / "util" / "check_brand_assets.py"
README = SCRIPTS / "README.md"


def _docs_gate():
    spec = importlib.util.spec_from_file_location("round9_docs_contract", DOCS_GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _development_section(heading: str) -> str:
    text = DEVELOPMENT.read_text(encoding="utf-8")
    start = text.index(heading) + len(heading)
    match = re.search(r"\n## ", text[start:])
    return text[start:start + match.start()] if match else text[start:]


def test_brand_gate_leaves_no_temp_directory_behind(tmp_path):
    """The gate compares decoded pixels and must clean its own font instances."""
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    env = dict(os.environ, TMPDIR=str(tmpdir))
    result = subprocess.run(
        [sys.executable, str(BRAND_CHECKER)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Brand asset check passed" in result.stdout
    leftovers = sorted(path.name for path in tmpdir.iterdir())
    assert leftovers == [], f"brand run left temp directories behind: {leftovers}"


def test_readme_gate_rejects_a_missing_or_phantom_script():
    """Both directions: a removed deploy row and an invented path must fail."""
    gate = _docs_gate()
    text = README.read_text(encoding="utf-8")
    assert gate._readme_script_gaps(text) == []
    assert gate._readme_index_gaps(text) == []

    without_install = "\n".join(
        line for line in text.splitlines() if "deploy/install.sh" not in line
    )
    assert "deploy/install.sh" in gate._readme_index_gaps(without_install)
    assert "deploy/missing.sh" in gate._readme_script_gaps(text + "\n`deploy/missing.sh`\n")


def test_docs_gate_covers_every_deploy_util_and_test_script():
    """The gate must be derived from scripts/, not from a two-directory list."""
    gate = _docs_gate()
    text = README.read_text(encoding="utf-8")
    named = set(re.findall(r"(?:scripts/)?((?:deploy|tests|util)/[\w./-]+\.(?:py|sh))", text))
    expected = {
        f"deploy/{path.name}" for path in (SCRIPTS / "deploy").glob("*.sh")
    } | {f"util/{path.name}" for path in (SCRIPTS / "util").glob("*.py")}
    assert expected <= named, f"scripts/README.md omits: {sorted(expected - named)}"
    assert gate._readme_index_gaps(text) == []


def test_development_structure_names_the_deploy_scripts():
    section = _development_section("## Project structure")
    for name in ("deploy/", "install.sh", "update.sh"):
        assert name in section, f"docs/DEVELOPMENT.md structure block omits {name}"


def test_development_utility_table_lists_every_util_script():
    """Every scripts/util/*.py is a first-class tool, including pin_structure."""
    section = _development_section("## Utility scripts")
    named = set(re.findall(r"scripts/util/[\w.-]+\.py", section))
    actual = {f"scripts/util/{path.name}" for path in (SCRIPTS / "util").glob("*.py")}
    assert actual <= named, f"docs/DEVELOPMENT.md utility table omits: {sorted(actual - named)}"
    assert "scripts/util/pin_structure.py" in named


TESTS = SCRIPTS / "tests"
NODE_HARNESS = TESTS / "_frontend_harness.py"
NODE_LITERAL = re.compile(r"""["']node["']""")
NODE_BUDGET = re.compile(r"^\s*NODE_TIMEOUT\s*=", re.M)


def _node_offenders(root: Path) -> list[str]:
    """Modules under ``root`` that hand-roll a node call or a private budget.

    The one owner is ``_frontend_harness.py``; every other module (including
    this gate) must spend ``run_node_script`` and its shared ``NODE_TIMEOUT``.
    The scan is a function so the negative control below can feed it a known
    offender instead of asserting a regex on a fabricated string.
    """
    offenders = []
    for path in sorted(root.glob("*.py")):
        if path.name == NODE_HARNESS.name:
            continue
        text = path.read_text(encoding="utf-8")
        if NODE_LITERAL.search(text) or NODE_BUDGET.search(text):
            offenders.append(path.name)
    return offenders


def test_one_node_runner_owns_every_budget():
    """A second ``node`` runner is a defect, not a style drift.

    Four call sites (``test_error_logging.py`` and three in
    ``test_measurement_parity.py``) invoked the node binary through
    ``subprocess.run`` directly, three of them with a private 60 s budget on a
    runner that is the suite's slowest, and none went through
    ``require_node()`` so a host without Node failed instead of skipping.
    ``_frontend_harness`` is the one owner; this gate fails when a test module
    grows its own invocation or budget.
    """
    harness = NODE_HARNESS.read_text(encoding="utf-8")
    assert NODE_LITERAL.search(harness), "the harness must still be the one node runner"
    assert harness.count("NODE_TIMEOUT = 120") == 1, (
        "the shared budget must be declared exactly once")
    assert harness.count("timeout=NODE_TIMEOUT") == 1, (
        "every node invocation must spend the shared budget")

    offenders = _node_offenders(TESTS)
    assert not offenders, (
        "these modules bypass the one node runner/budget in "
        f"_frontend_harness.py: {offenders}")


def test_the_node_runner_gate_rejects_a_second_invocation(tmp_path):
    """Negative control: the real scan reports a hand-rolled call and budget."""
    # Spelled by concatenation so this module does not itself contain the
    # literal its own gate scans for.
    binary = "no" + "de"
    (tmp_path / "_frontend_harness.py").write_text(
        f'subprocess.run(["{binary}", str(script)], timeout=NODE_TIMEOUT)\n'
        "NODE_TIMEOUT = 120\n",
        encoding="utf-8",
    )
    (tmp_path / "test_clean.py").write_text("TIMEOUT = 60\n", encoding="utf-8")
    (tmp_path / "test_fake.py").write_text(
        f'subprocess.run(["{binary}", str(script)], timeout=60)\n',
        encoding="utf-8",
    )

    assert _node_offenders(tmp_path) == ["test_fake.py"], (
        "the scan must report an offender and skip the one harness owner")

    (tmp_path / "test_budget.py").write_text("NODE_TIMEOUT = 60\n", encoding="utf-8")

    assert _node_offenders(tmp_path) == ["test_budget.py", "test_fake.py"], (
        "a private budget declaration is an offender even with no node call")
    assert _node_offenders(TESTS) == []
