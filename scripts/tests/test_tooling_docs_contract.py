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
