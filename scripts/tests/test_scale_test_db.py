"""The documented scale-test generator must run from any working directory.

`scripts/util/scale_test_db.py` resolved its project root one level too high
(`<repo>/scripts`), so the documented invocation died with
`sqlite3.OperationalError: unable to open database file` before writing a row,
and its usage block named paths that do not exist. These tests pin the root,
the default output locations, and a real end-to-end run into a throwaway tree.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "util" / "scale_test_db.py"
NAME = "scale_test_db"


def _load():
    spec = importlib.util.spec_from_file_location(NAME, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _live_tree() -> set[str]:
    """Every file name under the deployment's config/ and data/ directories."""
    names: set[str] = set()
    for sub in ("config", "data"):
        for path in (ROOT / sub).rglob("*"):
            if path.is_file():
                names.add(str(path.relative_to(ROOT)))
    return names


def test_project_root_is_the_repository_root():
    """One helper owns the root; `parents[1]` silently resolved to scripts/."""
    assert _load().project_root() == ROOT


def test_default_outputs_live_under_the_repository_root():
    """A default run writes into <repo>/data, never into scripts/data."""
    module = _load()
    assert module.db_path(module.project_root() / "data").parent == ROOT / "data"


def test_usage_block_names_the_real_script_path():
    """The docstring is the only usage documentation; it must be copy-pasteable."""
    docstring = SCRIPT.read_text(encoding="utf-8").split('"""')[1]
    assert "python3 scripts/util/scale_test_db.py" in docstring
    assert "python scripts/scale_test_db.py" not in docstring


def test_generator_writes_only_into_the_given_dirs(tmp_path):
    """End-to-end: 1x1 for a tenth of a month, with both outputs redirected."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copy(ROOT / "config" / "app.yaml.example", config_dir / "app.yaml")
    data_dir = tmp_path / "data"
    before = _live_tree()

    result = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "--providers", "1", "--models-per", "1", "--months", "0.1",
            "--data-dir", str(data_dir), "--config-dir", str(config_dir),
        ],
        capture_output=True, text=True, timeout=180,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    db_file = data_dir / "metrics-scale-test.db"
    assert db_file.is_file(), result.stdout
    assert (config_dir / "models-scale-test.yaml").is_file()
    assert (config_dir / "app-scale-test.yaml").is_file()

    with sqlite3.connect(db_file) as conn:
        rows = conn.execute("SELECT COUNT(*) FROM test_results").fetchone()[0]
    assert rows > 0

    assert _live_tree() == before, "the generator wrote into the deployment tree"


def test_generator_fails_fast_without_an_app_template(tmp_path):
    """A missing template is a clear error, not a stack trace after the inserts."""
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "--providers", "1", "--models-per", "1", "--months", "0.1",
            "--data-dir", str(tmp_path / "data"),
            "--config-dir", str(tmp_path / "missing-config"),
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode != 0
    assert "no app template" in (result.stdout + result.stderr)


def test_default_100x50_scale_config_passes_its_own_preflight(tmp_path):
    """The documented default must emit a document the deployment accepts.

    The tracked example's 2-day window keeps 720 records per model, which no
    5,000-model registry can hold; the generator derives a 30-minute window and
    the matching budget from the admission owners. Validate through
    ``validate_documents`` (the same sequence the deploy preflight calls), not a
    copied literal.
    """
    from backend.config_validation import validate_documents

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copy(ROOT / "config" / "app.yaml.example", config_dir / "app.yaml")
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "--providers", "100", "--models-per", "50", "--months", "0.001",
            "--data-dir", str(tmp_path / "data"), "--config-dir", str(config_dir),
        ],
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    app = yaml.safe_load((config_dir / "app-scale-test.yaml").read_text(encoding="utf-8"))
    models = yaml.safe_load((config_dir / "models-scale-test.yaml").read_text(encoding="utf-8"))
    assert app["metrics"]["recent_history"] == "30m"
    assert app["testing"]["benchmark"]["stagger"] is False
    validate_documents(app, models, {})

    # The deploy preflight is the real consumer, not the validator call above:
    # run the shipped checker against the emitted pair with the same absolute
    # MW_*_YAML overrides a deployment uses.
    audits = tmp_path / "audits.yaml"
    audits.write_bytes((ROOT / "config" / "audits.yaml.example").read_bytes())
    data = tmp_path / "check-data"
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "MW_DATA_DIR": str(data),
        "MW_APP_YAML": str(config_dir / "app-scale-test.yaml"),
        "MW_MODELS_YAML": str(config_dir / "models-scale-test.yaml"),
        "MW_AUDITS_YAML": str(audits),
    }
    check = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "deploy" / "check_config.py")],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False, timeout=120,
    )
    assert check.returncode == 0, check.stdout + check.stderr
