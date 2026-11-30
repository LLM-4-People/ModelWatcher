"""Provider-name grammar: a model key must identify exactly one registry entry.

A model key is ``provider + "::" + model_id``. The validator used to accept a
provider name containing ``::`` (and names padded with spaces), so ``A`` +
model ``B::m`` and ``A::B`` + model ``m`` both composed ``A::B::m``: two
registry entries collapsed to one id, the scheduler dispatched it twice, and
``get_provider_for`` resolved one provider's URL and model id for both. Padded
names were listed by ``/api/providers`` but could never be selected through
``?providers=`` because that filter trims tokens.

These tests cover the grammar table, the pre-mutation boot path, and the
end-to-end invariant that every provider the API publishes is selectable.
"""
from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from backend import config, config_validation
from backend.main import app
from backend.models import get_provider_for
from backend.state import model_registry, models_cfg, parse_model_key

# The same document the validator sees at boot. ``A`` + ``B::m`` is legal: once
# no provider name may contain "::", the first separator is exact and the rest
# is the complete model id.
LEGAL_DOC = {
    "providers": [
        {"name": "A", "api_url": "https://a.invalid/v1", "models": [{"id": "B::m"}]},
        {"name": "A:B", "api_url": "https://ab.invalid/v1", "models": [{"id": "m"}]},
    ]
}
COLLIDING_DOC = {
    "providers": [
        {"name": "A", "api_url": "https://a.invalid/v1", "models": [{"id": "B::m"}]},
        {"name": "A::B", "api_url": "https://b.invalid/v1", "models": [{"id": "m"}]},
    ]
}


def _models_doc(name: str, model_id: str = "m") -> dict:
    return {"providers": [{"name": name, "api_url": "https://x.invalid/v1",
                           "models": [{"id": model_id}]}]}


REJECTED = [
    ("A::B", "no model-key separator"),
    ("A::B::C", "no model-key separator"),
    (" A", "no surrounding whitespace"),
    ("A ", "no surrounding whitespace"),
    (" A ", "no surrounding whitespace"),
    ("A,B", "no comma"),
    ("A/B", "no path separators"),
    ("A\\B", "no path separators"),
    ("..", "no parent traversal"),
    ("A..B", "no parent traversal"),
    ("A*", "no glob metacharacters"),
    ("A?B", "no glob metacharacters"),
    ("A[B]", "no glob metacharacters"),
    ("A\x00B", "no control characters"),
    ("", "empty"),
]

ACCEPTED = [
    "A",
    "A B",
    "A:B",
    "A.B",
    "Ünicode",
    "Kimi Coding Plan",
    "Nano GPT v1.2",
]


@pytest.mark.parametrize(("name", "rule"), REJECTED)
def test_provider_name_rejects_key_ambiguity(name, rule):
    with pytest.raises(ValueError, match=rule):
        config_validation.validate_models_config(_models_doc(name))


@pytest.mark.parametrize("name", ACCEPTED)
def test_provider_name_accepts_real_names(name):
    config_validation.validate_models_config(_models_doc(name))


def test_colliding_pair_is_rejected_by_the_document_validator():
    """The colliding pair must fail before anything is applied."""
    with pytest.raises(ValueError, match="no model-key separator"):
        config_validation.validate_models_config(COLLIDING_DOC)


def _reload_with_models(monkeypatch, doc: dict):
    """Run the real reload path with a substituted models.yaml document."""
    real_load = config._load_yaml

    def fake_load(name, *, required=True):
        if name == "models.yaml":
            return copy.deepcopy(doc)
        return real_load(name, required=required)

    monkeypatch.setattr(config, "_load_yaml", fake_load)
    return config.reload_config()


def test_boot_rejects_a_colliding_document_without_mutating_state(monkeypatch):
    """The startup loader rejects the pair and leaves the running config alone."""
    before_cfg = copy.deepcopy(models_cfg)
    before_registry = [dict(entry) for entry in model_registry]

    with pytest.raises(ValueError, match="no model-key separator"):
        _reload_with_models(monkeypatch, COLLIDING_DOC)

    assert models_cfg == before_cfg, "a rejected document mutated the live models config"
    assert model_registry == before_registry, "a rejected document mutated the registry"


def test_legal_model_id_with_separator_round_trips(monkeypatch):
    """Provider ``A`` + model ``B::m`` stays one key that resolves to A."""
    try:
        with monkeypatch.context() as scoped:
            _reload_with_models(scoped, LEGAL_DOC)

            keys = {entry["id"]: entry for entry in model_registry}
            assert set(keys) == {"A::B::m", "A:B::m"}

            entry = keys["A::B::m"]
            assert entry["provider"] == "A"
            assert entry["model_id"] == "B::m"
            assert parse_model_key("A::B::m") == ("A", "B::m")

            provider = get_provider_for("A::B::m")
            assert provider is not None
            assert provider["name"] == "A"
            assert provider["model_id"] == "B::m"
            assert provider["api_url"] == "https://a.invalid/v1"
    finally:
        # Restore the deployment example the rest of the suite runs against.
        config.reload_config()


def test_registry_ids_are_injective_and_round_trip():
    """Every published key parses back to its own provider and complete id."""
    ids = [entry["id"] for entry in model_registry]
    assert len(ids) == len(set(ids)), "two registry entries share one model key"
    for entry in model_registry:
        assert parse_model_key(entry["id"]) == (entry["provider"], entry["model_id"])


def test_example_config_passes_the_provider_name_contract():
    doc = config._load_yaml("models.yaml")
    config_validation.validate_models_config(doc)


def _seed_registry_models():
    """One online model per configured provider, so both endpoints have data."""
    from backend import state as st
    from backend.metrics import make_cache_entry

    names = sorted({entry["provider"] for entry in st.model_registry})
    assert names, "the example config has no providers"
    saved_models = dict(st.model_cache)
    saved_metrics = dict(st.metrics_cache)
    # Another test may have reloaded a different registry; never serve its
    # cached provider body here.
    st.invalidate_providers_cache()
    st.model_cache.clear()
    for name in names:
        st.model_cache[f"{name}::selectable-contract"] = make_cache_entry(
            status="online",
            last_test={"success": True, "tps": 1.0},
            last_benchmark_epoch=1.0,
            first_ts_epoch=1.0,
            recent_history=[],
        )
    st.invalidate_metrics_cache()
    return names, saved_models, saved_metrics


def test_every_published_provider_is_selectable_through_the_filter(fresh_db):
    """`/api/providers` and `?providers=` must agree on the exact same names.

    A name with a leading/trailing space was listed here but never selectable:
    ``parse_provider_filter`` trims each token, so the padded name could not
    match itself. A name containing ``::`` was listed but the filter split the
    key differently. Both are rejected at config load now, and this test pins
    the end-to-end invariant for whatever the registry does publish.
    """
    from backend import state as st

    names, saved_models, saved_metrics = _seed_registry_models()
    try:
        client = TestClient(app)
        published = client.get("/api/providers").json()
        assert set(published) == set(names)

        for name in names:
            response = client.get("/api/metrics", params={"providers": name})
            assert response.status_code == 200, (name, response.text)
            body = response.json()
            assert name in body["providers"], (
                f"provider {name!r} was published by /api/providers but its own "
                "exact name selected no summary"
            )
            model_keys = {key for key in body if key != "providers"}
            assert model_keys == {f"{name}::selectable-contract"}, name
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved_models)
        st.metrics_cache.clear()
        st.metrics_cache.update(saved_metrics)
