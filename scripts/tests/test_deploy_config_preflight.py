"""Contract tests for scripts/deploy/check_config.py (the deploy config preflight).

The updater runs this checker inside the candidate image before stopping the
service, so a release whose documents the new image would refuse at startup
cannot take a healthy container down. These tests run the real script in a
subprocess against the tracked example documents: they prove the acceptance
rule is the image's own loader, that a missing required key is refused with one
bounded reason, and that the check leaves the isolated data directory empty (no
database, no VAPID keys).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "scripts" / "deploy" / "check_config.py"
CONFIG = ROOT / "config"


def _documents(tmp_path: Path) -> dict[str, Path]:
    documents: dict[str, Path] = {}
    for name in ("app.yaml", "models.yaml", "audits.yaml"):
        source = CONFIG / f"{name}.example"
        assert source.is_file(), f"tracked example is missing: {source}"
        destination = tmp_path / name
        destination.write_bytes(source.read_bytes())
        documents[name] = destination
    return documents


def _run(tmp_path: Path, documents: dict[str, Path]) -> subprocess.CompletedProcess:
    # No PYTHONPATH: the checker must find the image's app root on its own, the
    # way it does inside the candidate image (its working directory), otherwise
    # every real deployment would refuse with ModuleNotFoundError.
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "MW_DATA_DIR": str(tmp_path / "data"),
        "MW_APP_YAML": str(documents["app.yaml"]),
        "MW_MODELS_YAML": str(documents["models.yaml"]),
        "MW_AUDITS_YAML": str(documents["audits.yaml"]),
    }
    return subprocess.run(
        [sys.executable, str(CHECKER)],
        cwd=ROOT, env=env, text=True, capture_output=True, check=False, timeout=120,
    )


def test_checker_accepts_the_tracked_example_documents(tmp_path):
    documents = _documents(tmp_path)
    before = {path: path.read_bytes() for path in documents.values()}

    result = _run(tmp_path, documents)

    assert result.returncode == 0, result.stdout + result.stderr
    assert {path: path.read_bytes() for path in documents.values()} == before
    assert "config preflight failed" not in result.stderr


def test_checker_refuses_a_missing_required_key(tmp_path):
    """The round-10 incident: the live app.yaml lacked testing.max_stream_bytes."""
    documents = _documents(tmp_path)
    text = documents["app.yaml"].read_text()
    assert "max_stream_bytes" in text
    documents["app.yaml"].write_text(
        "\n".join(line for line in text.splitlines() if "max_stream_bytes" not in line) + "\n"
    )

    result = _run(tmp_path, documents)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "config preflight failed" in result.stderr
    assert "max_stream_bytes" in result.stderr
    assert "Traceback" not in result.stderr
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert lines[-1].startswith("config preflight failed:"), lines


def test_checker_refuses_an_unparseable_document(tmp_path):
    documents = _documents(tmp_path)
    documents["models.yaml"].write_text("providers: [\n")

    result = _run(tmp_path, documents)

    assert result.returncode == 1
    assert "config preflight failed" in result.stderr
    assert "models.yaml" in result.stderr
    assert "Traceback" not in result.stderr


def test_checker_never_initializes_the_database_or_writes_vapid_keys(tmp_path):
    documents = _documents(tmp_path)

    result = _run(tmp_path, documents)

    assert result.returncode == 0, result.stdout + result.stderr
    data = tmp_path / "data"
    assert data.is_dir(), "the isolated MW_DATA_DIR should be the only state path"
    assert list(data.iterdir()) == [], "the preflight must not write deployment state"
    assert not (data / "metrics.db").exists()
    assert not (data / "vapid_private.pem").exists()


def test_checker_refuses_a_data_dir_that_already_exists(tmp_path):
    """The deployment's data directory exists; a reused path must never be its."""
    documents = _documents(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    marker_file = data / "metrics.db"
    marker_file.write_bytes(b"deployment database")

    result = _run(tmp_path, documents)

    assert result.returncode == 1
    assert "config preflight failed" in result.stderr
    assert "already exists" in result.stderr
    assert "must not reuse deployment state" in result.stderr
    assert marker_file.read_bytes() == b"deployment database"
    assert sorted(path.name for path in data.iterdir()) == ["metrics.db"]


# ── Round 13: the preflight runs the same URL/hf_id validation as startup ──


def _set_path(document: dict, path: tuple, value) -> None:
    node = document
    for part in path[:-1]:
        node = node[part]
    node[path[-1]] = value


F10_CASES = [
    ("app.yaml", ("app", "site_url"), "javascript:alert(1)", "app.site_url"),
    ("app.yaml", ("app", "site_url"), "https://example.invalid/", "must not end with '/'"),
    ("models.yaml", ("providers", 0, "provider_url"), 42, "providers[0].provider_url"),
    ("models.yaml", ("providers", 0, "provider_url"), "provider.example", "http or https"),
    ("models.yaml", ("providers", 0, "models_url"), "ftp://api.example.com/models", "http or https"),
    ("models.yaml", ("providers", 0, "model_info_url"),
     "https://user:pass@api.example.com/models/{model_id}", "credentials"),
    ("models.yaml", ("providers", 0, "model_info_url"),
     "https://api.example.com/models/{model_id}#frag", "fragment"),
    ("models.yaml", ("providers", 0, "models", 0, "api_url"),
     "not-a-url", "http or https"),
    ("models.yaml", ("providers", 0, "models", 0, "hf_id"),
     "org/extra/repo", "hf_id"),
]


@pytest.mark.parametrize(("document_name", "path", "value", "expected"), F10_CASES)
def test_checker_refuses_every_new_url_or_type_error(tmp_path, document_name, path, value, expected):
    documents = _documents(tmp_path)
    document = yaml.safe_load(documents[document_name].read_text(encoding="utf-8"))
    _set_path(document, path, value)
    documents[document_name].write_text(
        yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
    )

    result = _run(tmp_path, documents)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "config preflight failed" in result.stderr
    assert expected in result.stderr, result.stderr
    assert "Traceback" not in result.stderr


def test_checker_accepts_absolute_api_urls_with_a_query_string(tmp_path):
    """The grammar allows a query on API/model-info URLs, never a fragment."""
    documents = _documents(tmp_path)
    document = yaml.safe_load(documents["models.yaml"].read_text(encoding="utf-8"))
    provider = document["providers"][0]
    provider["models_url"] = "https://api.example.com/v1/models?key=value"
    provider["model_info_url"] = "https://api.example.com/v1/models/{model_id}?key=value"
    provider["models"][0]["api_url"] = "https://api.example.com/v1?key=value"
    provider["models"][0]["hf_id"] = "org/Model-Name"
    documents["models.yaml"].write_text(
        yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
    )

    result = _run(tmp_path, documents)

    assert result.returncode == 0, result.stdout + result.stderr
