"""A model id is an identifier, not free text.

Reproduction: ``models.yaml`` accepted ``id: "m\\nFORGED"``. The id is one half
of every model key, so the newline reached the model registry, WebSocket
envelopes, query parameters, and every log sink that echoed the key - one
configured value could forge extra log lines. The provider-name contract
already rejected control/format/line-separator characters; the id half was only
checked for "non-empty string".

The rule lives in ``backend/config_validation.py``
(``validate_model_identifiers``, called from ``validate_models_config``), so
startup, hot reload, and the deploy preflight all run it through the one shared
validation sequence. It runs before the first mutation, so a rejected hot
reload leaves the live registry untouched. It used to live in
``backend/models.py`` and be called by ``config.py`` after validation; a
fast-forward writes ``config.py`` before ``models.py``, so the bind-mounted
reload could briefly import a symbol that module did not have yet.
"""
from __future__ import annotations

import os

import pytest
import yaml

from backend import config, config_validation
from backend import state as st

UNSAFE_IDS = [
    "m\nFORGED",
    "m\rFORGED",
    "m\x00FORGED",
    "m\x1bFORGED",
    "m\u2028FORGED",
    "m\u2029FORGED",
    "m\u202eforged",
]

SAFE_IDS = ["m", "org/model.name", "model-1.5", "模型"]


def _write_models(path, model_id: str) -> None:
    path.write_text(yaml.safe_dump({
        "providers": [{
            "name": "Boundary",
            "api_url": "https://example.invalid/v1",
            "models": [{"id": model_id}],
        }],
    }, sort_keys=False), encoding="utf-8")


@pytest.fixture
def models_file(tmp_path, monkeypatch):
    original = os.environ["MW_MODELS_YAML"]
    path = tmp_path / "models.yaml"
    monkeypatch.setenv("MW_MODELS_YAML", str(path))
    try:
        yield path
    finally:
        os.environ["MW_MODELS_YAML"] = original
        config.reload_config()


@pytest.mark.parametrize("model_id", UNSAFE_IDS)
def test_a_model_id_with_unsafe_characters_is_rejected(models_file, model_id):
    _write_models(models_file, model_id)
    with pytest.raises(ValueError) as excinfo:
        config.reload_config()
    message = str(excinfo.value)
    assert "providers[0].models[0].id" in message, message
    assert "control/format/line-separator" in message, message
    # The rejected value is named by path, never echoed into the error.
    assert "FORGED" not in message, message


@pytest.mark.parametrize("model_id", SAFE_IDS)
def test_an_ordinary_model_id_still_loads(models_file, model_id):
    _write_models(models_file, model_id)
    result = config.reload_config()
    assert f"Boundary::{model_id}" in {entry["id"] for entry in st.model_registry}
    assert result["added"] == [f"Boundary::{model_id}"]


def test_a_rejected_id_leaves_the_live_registry_untouched(models_file):
    _write_models(models_file, "good")
    config.reload_config()
    before = [entry["id"] for entry in st.model_registry]
    before_configured = st.models_cfg["providers"][0]["models"][0]["id"]

    _write_models(models_file, "m\nFORGED")
    with pytest.raises(ValueError):
        config.reload_config()

    assert [entry["id"] for entry in st.model_registry] == before
    assert st.models_cfg["providers"][0]["models"][0]["id"] == before_configured
    assert st.model_registry[0]["id"].endswith("::good")


@pytest.mark.parametrize("model_id", UNSAFE_IDS)
def test_the_shared_document_validator_owns_the_identifier_rule(models_file, model_id):
    """The deploy preflight calls ``validate_models_config``; it must catch this."""
    _write_models(models_file, model_id)
    document = yaml.safe_load(models_file.read_text(encoding="utf-8"))
    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_models_config(document)
    message = str(excinfo.value)
    assert "providers[0].models[0].id" in message, message
    assert "control/format/line-separator" in message, message
    assert "FORGED" not in message, message


def test_models_module_no_longer_owns_a_second_implementation():
    """One implementation: the pure document validator, not the registry module."""
    import backend.models as models

    assert not hasattr(models, "validate_model_identifiers")
    assert config_validation.validate_model_identifiers
