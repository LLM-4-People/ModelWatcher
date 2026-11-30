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
    # Audits are optional and CI has no audits.yaml at all. A file containing
    # only `{}` keeps the loader inside the temp tree and audits disabled,
    # exactly like CI. Copying the tracked example would enable the synbad
    # suite, and leaving MW_AUDITS_YAML unset would read the deployment's live
    # config/audits.yaml. Tests that need audit config set it on `st.c`.
    audits_path = cfg_dir / "audits.yaml"
    audits_path.write_text("{}\n", encoding="utf-8")
    os.environ["MW_AUDITS_YAML"] = str(audits_path)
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


# Process globals a startup/shutdown test mutates. `main._shutdown()` sets
# `_shutting_down` and the scheduler creates its task/event handles, so a test
# that ran either path left the next test reading a shutting-down process: the
# liveness route answered 503 and `run_test` broke before its first stream.
# The values are snapshotted before the test and restored after it, never reset
# before it, so a test that deliberately asserts shutdown behaviour still sees
# the state its own code produced.
_PROCESS_GLOBALS = (
    "_shutting_down",
    "_scheduler_task",
    "_config_watcher_task",
    "config_changed",
    "_wake_event",
)


@pytest.fixture(autouse=True)
def isolate_process_globals():
    """Restore the process-wide startup/shutdown globals around every test."""
    from backend import state as st

    saved = {name: getattr(st, name) for name in _PROCESS_GLOBALS}
    yield
    for name, value in saved.items():
        setattr(st, name, value)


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
