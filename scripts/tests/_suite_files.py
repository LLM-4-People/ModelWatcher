"""One owner for the test modules pytest actually collects.

pytest's default ``python_files`` is ``test_*.py`` **and** ``*_test.py``, and it
collects each pattern recursively under ``testpaths``. Every suite-wide scanner
must enumerate that same set: a top-level ``test_*.py`` glob silently skipped
nested modules and every suffix-named module, so a throughput ceiling, a
duplicate name, an undocumented suite, an ``MW_INTEGRATION_URL`` reader, or a
browser suite could pass its gate while pytest collected and ran the module.

``pyproject.toml`` does not override ``python_files``; the patterns below are
pytest's defaults, and ``test_pytest_config.py`` fails if the config starts
naming a different set. The docs suite table consumes the same name pattern so
a collected file and its required row cannot disagree.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = ROOT / "scripts" / "tests"
TESTS_RELATIVE = TESTS_DIR.relative_to(ROOT)
TEST_FILE_PATTERNS = ("test_*.py", "*_test.py")
# The two globs as one name predicate for the docs table and the git-tracked
# enumeration. Both spellings are pytest-collected test modules, recursively.
SUITE_FILE_NAME_PATTERN = r"(?:test_[A-Za-z0-9_]+|[A-Za-z0-9_]+_test)\.py"
TEST_FILE_NAME_RE = re.compile(rf"^{SUITE_FILE_NAME_PATTERN}$")


def is_test_module(path: Path) -> bool:
    """Whether ``path``'s file name is collected as a test module."""
    return bool(TEST_FILE_NAME_RE.fullmatch(path.name))


def suite_module_paths(directory: Path = TESTS_DIR) -> list[Path]:
    """Every pytest-collectible module under ``directory``, recursively.

    The shipped suite has one conftest and helper modules, none of which match
    either pattern, so the name predicate is the only exclusion needed: a file
    is enumerated exactly when pytest would import it as a test module.
    """
    return sorted(
        path for path in Path(directory).rglob("*")
        if path.is_file() and is_test_module(path)
    )


def tracked_test_module_names(root: Path = ROOT) -> set[str] | None:
    """File names of the git-tracked test modules under the suite.

    ``None`` means this is not a git checkout (the docs-row gate skips there,
    as it did with the old pathspec). The whole directory is listed, not a
    one-level ``test_*.py`` pathspec, so nested and suffix-named tracked
    modules are visible to the row contract.
    """
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files", str(TESTS_RELATIVE)],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        return None
    return {
        Path(line).name
        for line in result.stdout.splitlines()
        if is_test_module(Path(line))
    }
