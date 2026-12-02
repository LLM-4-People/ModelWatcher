"""Only the declared, marked module may react to ``MW_INTEGRATION_URL``.

Regression: ``test_api_errors.py`` skipped its whole 40-case matrix whenever
the variable was set, so a developer or CI job that exported it silently lost
46 % of the suite's only uniform-error-shape contract. The variable is now an
additive switch: the in-process matrix always runs, and only the explicitly
marked integration module is skippable.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parents[1]
INTEGRATION_MODULE = "test_api_errors_integration.py"


def test_only_the_declared_integration_module_reads_the_env_var():
    read = re.compile(r"os\.environ(?:\.get)?[\[(]\s*[\"']MW_INTEGRATION_URL")
    readers = sorted(
        path.name
        for path in TESTS.glob("test_*.py")
        if read.search(path.read_text(encoding="utf-8"))
    )
    assert readers == [], (
        "an in-process module reads MW_INTEGRATION_URL; only the marked "
        f"integration module may: {readers}"
    )
    imports = re.compile(r"(?m)^from _integration import")
    importers = sorted(
        path.name
        for path in TESTS.glob("test_*.py")
        if imports.search(path.read_text(encoding="utf-8"))
    )
    assert importers == [INTEGRATION_MODULE], (
        f"only the marked integration module may import _integration: {importers}"
    )
    text = (TESTS / INTEGRATION_MODULE).read_text(encoding="utf-8")
    assert "pytest.mark.integration" in text or "INTEGRATION" in text


def test_the_env_var_cannot_skip_an_in_process_case(tmp_path):
    """Run the in-process matrix with the variable set and require zero skips."""
    env = {
        **os.environ,
        "MW_INTEGRATION_URL": "http://127.0.0.1:9",
        "PYTHONPATH": str(ROOT),
    }
    result = subprocess.run(
        [
            sys.executable, "-m", "pytest",
            str(TESTS / "test_api_errors.py"),
            "-q", "-o", "addopts=", "-p", "no:warnings",
        ],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "skipped" not in result.stdout, (
        "MW_INTEGRATION_URL removed an in-process case:\n" + result.stdout
    )
