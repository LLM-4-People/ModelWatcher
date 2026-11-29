"""Shared test isolation.

Every test runs against a temporary data directory and temporary config
copies, never the deployment's config/ or data/ directories. This keeps the
suite deterministic and prevents a test from opening (or writing to) the live
SQLite database.

Environment variables are set before any backend module is imported, because
backend.state computes DATA_DIR at import time.
"""
import os
import shutil
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_CONFIG_FILES = ("app", "models")


def _bootstrap_environment() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mw-tests-"))
    os.environ["MW_DATA_DIR"] = str(tmp / "data")
    os.environ["MW_DISABLE_TESTS"] = "1"
    cfg_dir = tmp / "config"
    cfg_dir.mkdir()
    for stem in _CONFIG_FILES:
        # Always the tracked template. A developer's or deployment's live
        # config/<stem>.yaml carries real endpoints, keys, and site settings;
        # copying it would make the suite depend on the machine it runs on.
        example = REPO_ROOT / "config" / f"{stem}.yaml.example"
        if not example.exists():  # pragma: no cover - repository invariant
            raise RuntimeError(f"missing config template for {stem}")
        target = cfg_dir / f"{stem}.yaml"
        shutil.copy(example, target)
        os.environ[f"MW_{stem.upper()}_YAML"] = str(target)
    return tmp


_TMP_ROOT = _bootstrap_environment()


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


@pytest.fixture
def fresh_db(tmp_path):
    """Initialize the global DB singleton on a throwaway file, then close it."""
    from backend import db

    db.close()
    db.init(tmp_path / "test.db")
    try:
        yield db
    finally:
        db.close()
