"""Repository hygiene gates: generated output stays out of source control.

The repo uses a whitelist .gitignore (`*` then explicit `!` negations), so any
new pattern that un-ignores a directory silently makes every artifact inside it
committable. These tests pin the artifacts that must never be committed and the
lockfile that CI needs.
"""
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False,
    )


GIT_REPO = _git("rev-parse", "--is-inside-work-tree").returncode == 0
requires_git = pytest.mark.skipif(not GIT_REPO, reason="not a git checkout")

# Every path here is produced by a build, by the running app, or by a package
# manager. A tracked copy would be a stale duplicate of the real owner.
GENERATED_PATHS = (
    "frontend/tailwind.min.css",  # npm run build:css, owned by the deployment host
    "data/metrics.db",  # runtime SQLite database
    "data/vapid_private.pem",  # generated push key
    "data/favicons/example.png",  # favicon cache
    "node_modules/playwright/package.json",  # installed dependencies
    "tests/.artifacts/perf-test.json",  # harness output
)


@requires_git
@pytest.mark.parametrize("path", GENERATED_PATHS)
def test_generated_paths_are_ignored(path):
    """A generated path must be ignored by .gitignore, file present or not."""
    result = _git("check-ignore", "--no-index", "-q", path)
    assert result.returncode == 0, (
        f"{path} is not ignored; a build or a run would make it committable"
    )


@requires_git
def test_no_generated_artifacts_are_tracked():
    """Even if a file was added before the ignore rule, it must not be tracked."""
    tracked = set(_git("ls-files", "-z").stdout.split("\0"))
    offenders = sorted(
        name for name in tracked
        if name.startswith(("data/", "node_modules/", "tests/.artifacts/"))
        or name.endswith((".pyc", ".pyo"))
        or name == "frontend/tailwind.min.css"
    )
    assert not offenders, f"generated artifacts are tracked: {offenders}"


@requires_git
def test_lockfile_is_tracked():
    """CI runs `npm ci` in the CSS stage, which requires a committed lockfile."""
    tracked = set(_git("ls-files", "-z").stdout.split("\0"))
    assert "package-lock.json" in tracked
    assert "package.json" in tracked
