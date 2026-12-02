"""One config-validation sequence for the server and the deploy preflight.

The defect this locks: ``backend.config.reload_config()`` ran six checks
(``app.yaml``, the console log-level vocabulary, ``models.yaml``,
``audits.yaml``, the benchmark-stagger invariant, then the history-budget
invariant), while ``scripts/deploy/check_config.py`` restated five of them and
omitted ``validate_history_budget``. The preflight therefore accepted a
document the server refuses at startup - the exact outage it exists to prevent -
and every newly added validator reintroduced the drift.

Both consumers now call ``config_validation.validate_documents()`` and nothing
else. These tests prove the shared sequence, the identical first error, the
pre-fix acceptance gap, and the no-restated-validator rule mechanically.
"""
from __future__ import annotations

import ast
import copy
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import backend.state as st
from backend import config, config_validation

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
CHECKER = ROOT / "scripts" / "deploy" / "check_config.py"

# The validators the checker used to import and restate. Calling one of these
# directly is the drift this change removes: a consumer must go through the
# shared sequence so a newly added check is never skipped.
DIRECT_VALIDATORS = frozenset({
    "validate_app_config",
    "validate_models_config",
    "validate_audits_config",
    "validate_log_level",
    "validate_benchmark_stagger",
    "validate_history_budget",
})


# ── fixtures / helpers ─────────────────────────────────────────────────────


def _documents(tmp_path: Path) -> dict[str, Path]:
    documents: dict[str, Path] = {}
    for name in ("app.yaml", "models.yaml", "audits.yaml"):
        source = ROOT / "config" / f"{name}.example"
        assert source.is_file(), f"tracked example is missing: {source}"
        destination = tmp_path / name
        destination.write_bytes(source.read_bytes())
        documents[name] = destination
    return documents


def _budget_documents(tmp_path: Path) -> dict[str, Path]:
    """Documents that fail only the newest cross-document rule.

    ``metrics.recent_history_memory_budget_mb`` is lowered to its minimum
    (16 MB), the registry is padded one model past what that budget admits, and
    ``testing.benchmark.stagger`` is disabled so the earlier cross-document
    check cannot be the one that fires.
    """
    documents = _documents(tmp_path)
    app_cfg = yaml.safe_load(documents["app.yaml"].read_text(encoding="utf-8"))
    app_cfg["testing"]["benchmark"]["stagger"] = False
    app_cfg["metrics"]["recent_history_memory_budget_mb"] = 16
    documents["app.yaml"].write_text(
        yaml.safe_dump(app_cfg, sort_keys=False), encoding="utf-8"
    )

    models_cfg = yaml.safe_load(documents["models.yaml"].read_text(encoding="utf-8"))
    metrics = app_cfg["metrics"]
    testing = app_cfg["testing"]
    cap = st.history_cap(
        config_validation.parse_duration(metrics["recent_history"]),
        testing["health_check"]["interval"],
        testing["benchmark"]["interval"],
        testing["health_check"]["enabled"],
    )
    budget_bytes = metrics["recent_history_memory_budget_mb"] * 1024 * 1024
    fits = budget_bytes // (cap * config_validation._HISTORY_RECORD_BYTES)
    provider = models_cfg["providers"][0]
    index = 0
    while sum(len(p["models"]) for p in models_cfg["providers"]) <= fits:
        provider["models"].append({"id": f"budget-probe-{index}"})
        index += 1
    documents["models.yaml"].write_text(
        yaml.safe_dump(models_cfg, sort_keys=False), encoding="utf-8"
    )
    return documents


def _pre_fix_checker_sequence(app_cfg: dict, models_cfg: dict, audits_doc: dict) -> None:
    """The five calls the checker made before the shared sequence existed.

    ``validate_history_budget`` is deliberately absent: that omission is the
    reproduced acceptance gap, and this helper is the executable record of it.
    """
    config_validation.validate_app_config(app_cfg)
    config_validation.validate_log_level(app_cfg["app"]["log_level"], st.CONSOLE_LOG_LEVELS)
    config_validation.validate_models_config(models_cfg)
    config_validation.validate_audits_config(audits_doc)
    config_validation.validate_benchmark_stagger(app_cfg, models_cfg)


def _use_documents(monkeypatch, documents: dict[str, Path]) -> None:
    for name, variable in (
        ("app.yaml", "MW_APP_YAML"),
        ("models.yaml", "MW_MODELS_YAML"),
        ("audits.yaml", "MW_AUDITS_YAML"),
    ):
        monkeypatch.setenv(variable, str(documents[name]))


def _reload_message(monkeypatch, documents: dict[str, Path]) -> str:
    _use_documents(monkeypatch, documents)
    with pytest.raises(ValueError) as excinfo:
        config.reload_config()
    return str(excinfo.value)


def _run_checker(documents: dict[str, Path], data_dir: Path) -> subprocess.CompletedProcess:
    assert not data_dir.exists(), "the preflight refuses a data directory that already exists"
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "MW_DATA_DIR": str(data_dir),
        "MW_APP_YAML": str(documents["app.yaml"]),
        "MW_MODELS_YAML": str(documents["models.yaml"]),
        "MW_AUDITS_YAML": str(documents["audits.yaml"]),
    }
    return subprocess.run(
        [sys.executable, str(CHECKER)],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=120,
    )


def _called_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            func = child.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


# ── the reproduced defect: the pre-fix checker accepted the budget document ─


def test_pre_fix_checker_sequence_accepts_the_document_the_server_refuses(tmp_path):
    documents = _budget_documents(tmp_path)
    app_cfg = yaml.safe_load(documents["app.yaml"].read_text(encoding="utf-8"))
    models_cfg = yaml.safe_load(documents["models.yaml"].read_text(encoding="utf-8"))

    _pre_fix_checker_sequence(app_cfg, models_cfg, {})

    with pytest.raises(ValueError, match=r"recent_history_memory_budget_mb") as excinfo:
        config_validation.validate_documents(app_cfg, models_cfg, {})
    assert "recent_history_memory_budget_mb" in str(excinfo.value)


def test_budget_document_is_refused_by_the_server_and_the_preflight_identically(
    tmp_path, monkeypatch
):
    documents = _budget_documents(tmp_path)

    server_message = _reload_message(monkeypatch, documents)
    assert server_message.startswith("app.yaml: metrics.recent_history_memory_budget_mb")
    assert "models x" in server_message

    result = _run_checker(documents, tmp_path / "checker-data")

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"config preflight failed: ValueError: {server_message}" in result.stderr
    assert "Traceback" not in result.stderr
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert lines[-1].startswith("config preflight failed:"), lines


# ── order: the documented first error is the same through both paths ───────


def test_two_bad_sections_report_the_documented_first_error_in_both_paths(
    tmp_path, monkeypatch
):
    documents = _documents(tmp_path)
    app_cfg = yaml.safe_load(documents["app.yaml"].read_text(encoding="utf-8"))
    # auto_archive is validated before server in the documented section order.
    app_cfg["auto_archive"]["enabled"] = "yes"
    app_cfg["server"]["max_connections"] = 0
    documents["app.yaml"].write_text(
        yaml.safe_dump(app_cfg, sort_keys=False), encoding="utf-8"
    )

    server_message = _reload_message(monkeypatch, documents)
    assert server_message.startswith("app.yaml: auto_archive.enabled")

    result = _run_checker(documents, tmp_path / "checker-data")

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"config preflight failed: ValueError: {server_message}" in result.stderr
    assert "server.max_connections" not in result.stderr


# ── the shared sequence itself ─────────────────────────────────────────────


def test_shared_sequence_runs_every_step_in_the_loader_order(monkeypatch):
    calls: list[str] = []

    def recorder(name, result=None):
        def step(*_args, **_kwargs):
            calls.append(name)
            return copy.deepcopy(result)
        return step

    for name, result in (
        ("validate_app_config", None),
        ("validate_log_level", None),
        ("validate_models_config", None),
        ("validate_audits_config", {"enabled": False}),
        ("validate_benchmark_stagger", None),
        ("validate_history_budget", None),
    ):
        monkeypatch.setattr(config_validation, name, recorder(name, result))

    returned = config_validation.validate_documents(
        {"app": {"log_level": "info"}}, {}, {}
    )

    assert calls == [
        "validate_app_config",
        "validate_log_level",
        "validate_models_config",
        "validate_audits_config",
        "validate_benchmark_stagger",
        "validate_history_budget",
    ], calls
    assert returned == {"enabled": False}


def test_shared_sequence_returns_none_when_audits_are_not_configured():
    app_cfg = config._load_yaml("app.yaml")
    models_cfg = config._load_yaml("models.yaml")

    assert config_validation.validate_documents(app_cfg, models_cfg, {}) is None


def test_shared_sequence_defaults_to_the_console_log_level_owner(monkeypatch):
    app_cfg = config._load_yaml("app.yaml")
    models_cfg = config._load_yaml("models.yaml")
    monkeypatch.setattr(
        st, "CONSOLE_LOG_LEVELS", {**st.CONSOLE_LOG_LEVELS, "trace": 4}
    )
    # Only the injected default map can accept this level; no backend import at
    # module load is required for it.
    app_cfg["app"]["log_level"] = "trace"

    assert config_validation.validate_documents(app_cfg, models_cfg, {}) is None


# ── mechanical prevention: no consumer restates an individual validator ────


def test_the_preflight_calls_only_the_shared_sequence():
    names = _called_names(ast.parse(CHECKER.read_text(encoding="utf-8")))

    assert "validate_documents" in names, "the preflight lost the shared sequence"
    assert not (names & DIRECT_VALIDATORS), (
        "scripts/deploy/check_config.py calls an individual validator directly: "
        f"{sorted(names & DIRECT_VALIDATORS)} - call validate_documents() instead"
    )


def test_reload_config_calls_only_the_shared_sequence():
    tree = ast.parse((BACKEND / "config.py").read_text(encoding="utf-8"))
    reload_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "reload_config"
    )
    names = _called_names(reload_fn)

    assert "validate_documents" in names, "reload_config lost the shared sequence"
    assert not (names & DIRECT_VALIDATORS), (
        "reload_config calls an individual validator directly: "
        f"{sorted(names & DIRECT_VALIDATORS)} - call validate_documents() instead"
    )
