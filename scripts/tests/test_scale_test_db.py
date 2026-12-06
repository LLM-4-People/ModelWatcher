"""The documented scale-test generator must run from any working directory.

`scripts/util/scale_test_db.py` resolved its project root one level too high
(`<repo>/scripts`), so the documented invocation died with
`sqlite3.OperationalError: unable to open database file` before writing a row,
and its usage block named paths that do not exist. These tests pin the root,
the default output locations, and a real end-to-end run into a throwaway tree.
"""
from __future__ import annotations

import contextlib
import importlib.util
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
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
    """Every path under the deployment's config/ and data/ directories.

    Directories are included: the bug this guards against creates an empty
    `<repo>/data`, which a file-only walk cannot see.
    """
    names: set[str] = set()
    for sub in ("config", "data"):
        root = ROOT / sub
        if not root.exists():
            continue
        names.add(sub)
        for path in root.rglob("*"):
            names.add(str(path.relative_to(ROOT)))
    return names


def _generator_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The subprocess environment without the test runner's MW_* overrides.

    conftest.py sets MW_DATA_DIR for the in-process suites. A generator test
    that inherited it would redirect the import-time backend state away from the
    repository, hiding the very `<repo>/data` side effect these tests guard.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("MW_")}
    if extra:
        env.update(extra)
    return env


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


def _assert_generator_writes_only_into_the_given_dirs(
    tmp_path: Path, script: Path = SCRIPT
) -> subprocess.CompletedProcess:
    """Run 1x1 for a tenth of a month with both outputs redirected.

    The isolation guard is the ``_live_tree()`` comparison: it proves the
    generator added no path to the deployment tree. A pre-existing ``data/`` is
    legal (the README's ``mkdir -p config data`` and any bare-metal run create
    it), so its absolute existence is not a generator write.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copy(ROOT / "config" / "app.yaml.example", config_dir / "app.yaml")
    data_dir = tmp_path / "data"
    before = _live_tree()
    data_dir_existed = (ROOT / "data").exists()

    result = subprocess.run(
        [
            sys.executable, str(script),
            "--providers", "1", "--models-per", "1", "--months", "0.1",
            "--data-dir", str(data_dir), "--config-dir", str(config_dir),
        ],
        capture_output=True, text=True, timeout=180, env=_generator_env(),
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
    if not data_dir_existed:
        assert not (ROOT / "data").exists(), (
            "the generator created the repository's deployment data directory "
            "even though --data-dir was redirected"
        )
    return result


def test_generator_writes_only_into_the_given_dirs(tmp_path):
    _assert_generator_writes_only_into_the_given_dirs(tmp_path)


def test_generator_isolation_tolerates_a_pre_existing_data_directory(tmp_path):
    """A legal checkout with ``data/`` must not be accused of a generator write."""
    data_dir = ROOT / "data"
    created = not data_dir.exists()
    try:
        data_dir.mkdir(exist_ok=True)
        _assert_generator_writes_only_into_the_given_dirs(tmp_path)
        assert data_dir.is_dir(), "the isolation check removed a pre-existing data/"
    finally:
        if created:
            with contextlib.suppress(OSError):
                data_dir.rmdir()


def test_generator_isolation_rejects_a_generator_that_creates_repo_data(tmp_path):
    """Negative control: the ``_live_tree()`` guard still catches the write."""
    marker = ROOT / "data" / ".isolation-negative-control"
    data_dir_existed = (ROOT / "data").exists()
    script = tmp_path / "writes-repo-data.py"
    script.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        f"marker = Path({str(marker)!r})\n"
        "marker.parent.mkdir(parents=True, exist_ok=True)\n"
        "marker.write_text('x', encoding='utf-8')\n"
        f"os.execv(sys.executable, [sys.executable, {str(SCRIPT)!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    try:
        with pytest.raises(AssertionError, match="wrote into the deployment tree"):
            _assert_generator_writes_only_into_the_given_dirs(tmp_path, script=script)
    finally:
        marker.unlink(missing_ok=True)
        if not data_dir_existed:
            with contextlib.suppress(OSError):
                (ROOT / "data").rmdir()


def test_generator_fails_fast_without_an_app_template(tmp_path):
    """A missing template is a clear error, not a stack trace after the inserts."""
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "--providers", "1", "--models-per", "1", "--months", "0.1",
            "--data-dir", str(tmp_path / "data"),
            "--config-dir", str(tmp_path / "missing-config"),
        ],
        capture_output=True, text=True, timeout=60, env=_generator_env(),
    )
    assert result.returncode != 0
    assert "no app template" in (result.stdout + result.stderr)


def _config_with_example(tmp_path: Path) -> Path:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copy(ROOT / "config" / "app.yaml.example", config_dir / "app.yaml")
    return config_dir


@pytest.mark.parametrize(
    "args",
    [
        ("--providers", "0"),
        ("--providers", "-1"),
        ("--models-per", "0"),
        ("--models-per", "-1"),
        ("--bench-interval", "0"),
        ("--bench-interval", "-1"),
        ("--health-interval", "0"),
        ("--health-interval", "-1"),
        ("--months", "-1"),
        ("--months", "nope"),
        ("--history-window", "nope"),
        ("--history-window", "0"),
    ],
)
def test_impossible_inputs_exit_2_without_writing_files(tmp_path, args):
    """The argparse boundary refuses a value the long insert loop cannot honour."""
    config_dir = _config_with_example(tmp_path)
    data_dir = tmp_path / "data"
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT), *args,
            "--data-dir", str(data_dir), "--config-dir", str(config_dir),
        ],
        capture_output=True, text=True, timeout=60, env=_generator_env(),
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert lines and "error:" in lines[-1], lines
    assert not data_dir.exists() or list(data_dir.iterdir()) == []
    assert sorted(path.name for path in config_dir.iterdir()) == ["app.yaml"]


@pytest.mark.parametrize("months", ["1e308", "1e10"])
def test_huge_finite_months_is_refused_before_output(tmp_path, months):
    """A finite but unbounded history is an argparse refusal, not a partial DB."""
    config_dir = _config_with_example(tmp_path)
    data_dir = tmp_path / "data"
    data_dir_existed = (ROOT / "data").exists()
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "--providers", "1", "--models-per", "1", "--months", months,
            "--data-dir", str(data_dir), "--config-dir", str(config_dir),
        ],
        capture_output=True, text=True, timeout=60, env=_generator_env(),
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert lines and "error:" in lines[-1], lines
    assert "scale-test maximum" in lines[-1], lines
    assert not (data_dir / "metrics-scale-test.db").exists()
    assert sorted(path.name for path in config_dir.iterdir()) == ["app.yaml"]
    if not data_dir_existed:
        assert not (ROOT / "data").exists()


def test_data_dir_wins_over_an_inherited_mw_data_dir(tmp_path):
    """--data-dir is this generator's output owner; the inherited env is replaced."""
    config_dir = _config_with_example(tmp_path)
    inherited = tmp_path / "inherited-data"
    requested = tmp_path / "requested-data"
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "--providers", "1", "--models-per", "1", "--months", "0.001",
            "--data-dir", str(requested), "--config-dir", str(config_dir),
        ],
        capture_output=True, text=True, timeout=120,
        env=_generator_env({"MW_DATA_DIR": str(inherited)}),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (requested / "metrics-scale-test.db").is_file()
    assert not inherited.exists(), (
        "the generator honoured the inherited MW_DATA_DIR instead of --data-dir"
    )


@pytest.mark.parametrize("months", ["0", "0.001"])
def test_zero_months_is_a_valid_non_negative_input(tmp_path, months):
    """The boundary is non-negative, not positive: zero history is explicit."""
    config_dir = _config_with_example(tmp_path)
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "--providers", "1", "--models-per", "1", "--months", months,
            "--data-dir", str(tmp_path / "data"), "--config-dir", str(config_dir),
        ],
        capture_output=True, text=True, timeout=120, env=_generator_env(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (config_dir / "models-scale-test.yaml").is_file()
    assert (config_dir / "app-scale-test.yaml").is_file()


def test_validation_runs_before_the_database_or_yaml_are_written(tmp_path):
    """A pair the deployment refuses is never emitted, even after a valid parse."""
    config_dir = _config_with_example(tmp_path)
    app = yaml.safe_load((config_dir / "app.yaml").read_text(encoding="utf-8"))
    app["app"]["site_url"] = "javascript:alert(1)"
    (config_dir / "app.yaml").write_text(
        yaml.safe_dump(app, sort_keys=False), encoding="utf-8"
    )
    data_dir = tmp_path / "data"
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "--providers", "1", "--models-per", "1", "--months", "0.001",
            "--data-dir", str(data_dir), "--config-dir", str(config_dir),
        ],
        capture_output=True, text=True, timeout=60, env=_generator_env(),
    )
    assert result.returncode != 0
    assert "does not pass the deployment preflight" in result.stderr
    assert "site_url" in result.stderr
    assert not (data_dir / "metrics-scale-test.db").exists()
    assert sorted(path.name for path in config_dir.iterdir()) == ["app.yaml"]


def test_an_unadmittable_history_is_refused_before_the_first_row(tmp_path):
    """The owner-derived model bound refuses the fleet before the document."""
    config_dir = _config_with_example(tmp_path)
    data_dir = tmp_path / "data"
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "--providers", "100", "--models-per", "50", "--months", "0.001",
            "--history-window", "2d",
            "--data-dir", str(data_dir), "--config-dir", str(config_dir),
        ],
        capture_output=True, text=True, timeout=180, env=_generator_env(),
    )
    assert result.returncode != 0
    # The deployment preflight's own container-derived limit, applied before the
    # O(models) document is built. Derive the expected bound through the
    # generator's own template owner (it derives the fleet interval and history
    # window) and the same container constant, instead of pinning a literal.
    import argparse

    from backend.config_validation import history_model_limit
    module = _load()
    app_cfg = module._load_app_template(
        config_dir, 100 * 50, "2d", argparse.ArgumentParser())
    limit = history_model_limit(
        app_cfg, container_mib=module.SCALE_TEST_CONTAINER_MIB)
    assert f"container's derived limit of {limit} models" in result.stderr
    assert not (data_dir / "metrics-scale-test.db").exists()
    assert sorted(path.name for path in config_dir.iterdir()) == ["app.yaml"]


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
        capture_output=True, text=True, timeout=180, env=_generator_env(),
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
