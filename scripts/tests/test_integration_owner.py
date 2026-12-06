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

from _suite_files import suite_module_paths

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parents[1]
INTEGRATION_MODULE = "test_api_errors_integration.py"
_INTEGRATION_READ = re.compile(
    r"os\.environ(?:\.get)?[\[(]\s*[\"']MW_INTEGRATION_URL")
_INTEGRATION_IMPORT = re.compile(r"(?m)^from _integration import")


def _readers(directory: Path = TESTS) -> list[str]:
    return sorted(
        path.name for path in suite_module_paths(directory)
        if _INTEGRATION_READ.search(path.read_text(encoding="utf-8"))
    )


def _importers(directory: Path = TESTS) -> list[str]:
    return sorted(
        path.name for path in suite_module_paths(directory)
        if _INTEGRATION_IMPORT.search(path.read_text(encoding="utf-8"))
    )


def test_only_the_declared_integration_module_reads_the_env_var():
    assert _readers() == [], (
        "an in-process module reads MW_INTEGRATION_URL; only the marked "
        f"integration module may: {_readers()}"
    )
    assert _importers() == [INTEGRATION_MODULE], (
        f"only the marked integration module may import _integration: {_importers()}"
    )
    text = (TESTS / INTEGRATION_MODULE).read_text(encoding="utf-8")
    assert "pytest.mark.integration" in text or "INTEGRATION" in text


def test_the_integration_gate_scans_nested_and_suffix_modules(tmp_path):
    """A nested or suffix-named reader is collected, so the gate must see it."""
    for relative in ("nested/round35_nested_reader_test.py",
                     "round35_suffix_reader_test.py"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "import os\n"
            "URL = os.environ.get(\"MW_INTEGRATION_URL\")\n",
            encoding="utf-8",
        )
    assert _readers(tmp_path) == [
        "round35_nested_reader_test.py", "round35_suffix_reader_test.py"]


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
