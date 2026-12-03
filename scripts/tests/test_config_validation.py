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

import contextlib
import copy
import os
import re
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from backend import config, config_validation
from backend.main import app
from backend.models import get_provider_for
from backend.state import model_registry, models_cfg, parse_model_key

ROOT = Path(__file__).resolve().parents[2]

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
            model_keys = {key for key in body if key not in ("providers", "_snapshot_ts")}
            assert model_keys == {f"{name}::selectable-contract"}, name
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved_models)
        st.metrics_cache.clear()
        st.metrics_cache.update(saved_metrics)


# ── Round 9: score, webhook, log-level and time-range contracts ─────────────


def _app_doc():
    return copy.deepcopy(config._load_yaml("app.yaml"))


def test_score_weights_must_sum_to_one():
    doc = _app_doc()
    doc["scores"]["consistency"]["weights"]["stall_count"] = 0.5  # 0.5 + 0.30 + 0.20 + 0.15 = 1.15
    with pytest.raises(ValueError, match=r"scores\.consistency\.weights must sum to 1\.0"):
        config_validation.validate_app_config(doc)

    doc = _app_doc()
    doc["scores"]["reliability"] = {"availability_weight": 0.5, "quality_weight": 0.6}
    with pytest.raises(ValueError, match=r"scores\.reliability.*sum to 1\.0"):
        config_validation.validate_app_config(doc)


def test_all_zero_score_weights_are_rejected():
    doc = _app_doc()
    doc["scores"]["consistency"]["weights"] = dict.fromkeys(
        doc["scores"]["consistency"]["weights"], 0
    )
    with pytest.raises(ValueError, match=r"scores\.consistency\.weights must sum to 1\.0"):
        config_validation.validate_app_config(doc)


def test_exact_score_weight_sums_are_accepted():
    doc = _app_doc()
    doc["scores"]["reliability"] = {"availability_weight": 0.75, "quality_weight": 0.25}
    config_validation.validate_app_config(doc)


@pytest.mark.parametrize("section", ["consistency", "speed"])
def test_unit_score_weights_accept_float_roundoff(section):
    doc = _app_doc()
    weights = doc["scores"][section]["weights"]
    first = next(iter(weights))
    weights[first] = weights[first] + 1e-12
    config_validation.validate_app_config(doc)


@pytest.mark.parametrize("filters", [[], "off", {"provider": []}])
def test_webhook_filters_must_be_a_supported_mapping(filters):
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [{
        "name": "Broken", "url": "https://example.invalid/hook", "filters": filters,
    }]
    with pytest.raises(ValueError, match=r"webhooks\[0\]\.filters"):
        config_validation.validate_app_config(doc)


@pytest.mark.parametrize("events", ["off", [], {"offline": "yes"}])
def test_webhook_events_must_be_a_mapping_of_booleans(events):
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [{
        "name": "Broken", "url": "https://example.invalid/hook", "events": events,
    }]
    with pytest.raises(ValueError, match=r"webhooks\[0\]\.events"):
        config_validation.validate_app_config(doc)


def test_webhook_empty_filter_lists_mean_all_and_validate():
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [{
        "name": "All", "url": "https://example.invalid/hook",
        "filters": {"providers": [], "models": []},
        "events": {"offline": True, "recovered": False},
    }]
    config_validation.validate_app_config(doc)


def test_log_level_vocabulary_is_case_insensitive_and_enforced():
    from backend import state as st

    # The accepted names live in one owner; the validator receives that mapping
    # instead of importing backend.state (config_validation stays pure).
    config_validation.validate_log_level("INFO", st.CONSOLE_LOG_LEVELS)

    with pytest.raises(ValueError, match=r"app\.log_level must be one of debug, info, warning, error"):
        config_validation.validate_log_level("verbose", st.CONSOLE_LOG_LEVELS)


def test_served_html_log_level_matches_the_owner_for_every_accepted_level():
    """The injected window.__LOG_LEVEL__ is the owner's browser index.

    routes.index used to keep a second table (``_CONSOLE_LEVELS``); a level
    added to one and not the other made the browser logger disagree with the
    server. Every accepted level is checked through the real served HTML.
    """
    from backend import state as st

    saved = st.c.log_level
    try:
        client = TestClient(app)
        for name, level in st.CONSOLE_LOG_LEVELS.items():
            st.c.log_level = name
            html = client.get("/").text
            assert f"window.__LOG_LEVEL__={level}" in html, (name, level)
    finally:
        st.c.log_level = saved


def test_time_range_seconds_must_match_its_key():
    doc = _app_doc()
    entry = next(item for item in doc["time_ranges"] if item["key"] == "4h")
    entry["seconds"] = 60
    with pytest.raises(ValueError, match=r"time_ranges\[\d+\]\.seconds must equal.*14400s"):
        config_validation.validate_app_config(doc)

    entry["seconds"] = 14400
    config_validation.validate_app_config(doc)


# ── Strict key vocabulary: a key nothing reads is rejected ─────────────────


def _with_key(doc: dict, container, key: str, value=True) -> dict:
    node = doc
    for part in container:
        node = node[part]
    node[key] = value
    return doc


APP_UNKNOWN_KEYS = [
    ((), "bogus_section", "bogus_section"),
    (("app",), "bogus_option", "app.bogus_option"),
    (("server",), "bogus", "server.bogus"),
    (("testing",), "bogus", "testing.bogus"),
    (("testing", "benchmark"), "bogus", "testing.benchmark.bogus"),
    (("testing", "benchmark", "prompts"), "bogus", "testing.benchmark.prompts.bogus"),
    (("testing", "health_check"), "bogus", "testing.health_check.bogus"),
    (("testing", "probe"), "bogus", "testing.probe.bogus"),
    (("metrics",), "bogus", "metrics.bogus"),
    (("stalls",), "bogus", "stalls.bogus"),
    (("auto_archive",), "bogus", "auto_archive.bogus"),
    (("websocket",), "bogus", "websocket.bogus"),
    (("notifications",), "bogus", "notifications.bogus"),
    (("notifications", "events"), "bogus", "notifications.events.bogus"),
    (("notifications", "in_app"), "bogus", "notifications.in_app.bogus"),
    (("notifications", "push"), "bogus", "notifications.push.bogus"),
    (("notifications", "rate_limits"), "bogus", "notifications.rate_limits.bogus"),
    (("color_thresholds",), "bogus_metric", "color_thresholds.bogus_metric"),
    (("color_thresholds", "tiers", 0), "bogus", "color_thresholds.tiers[0].bogus"),
    (("color_thresholds", "tps"), "bogus", "color_thresholds.tps.bogus"),
    (("scores",), "bogus", "scores.bogus"),
    (("scores", "consistency"), "bogus", "scores.consistency.bogus"),
    (("scores", "speed"), "bogus", "scores.speed.bogus"),
    (("scores", "reliability"), "bogus", "scores.reliability.bogus"),
    (("time_ranges", 0), "bogus", "time_ranges[0].bogus"),
]


@pytest.mark.parametrize(("container", "key", "expected"), APP_UNKNOWN_KEYS)
def test_app_yaml_rejects_unknown_keys(container, key, expected):
    """Every shape has one key vocabulary; nothing outside it is accepted."""
    doc = _app_doc()
    _with_key(doc, container, key)
    with pytest.raises(ValueError, match=re.escape(expected)):
        config_validation.validate_app_config(doc)


def test_webhook_unknown_keys_are_rejected():
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [{"url": "https://example.invalid/hook"}]
    for path in (
        "notifications.webhooks[0].bogus",
        "notifications.webhooks[0].filters.provider",
        "notifications.webhooks[0].events.bogus_event",
    ):
        broken = copy.deepcopy(doc)
        target = broken["notifications"]["webhooks"][0]
        if ".filters." in path:
            target["filters"] = {"provider": []}
        elif ".events." in path:
            target["events"] = {"bogus_event": True}
        else:
            target["bogus"] = 1
        with pytest.raises(ValueError, match=re.escape(path)):
            config_validation.validate_app_config(broken)


def test_models_yaml_rejects_unknown_keys():
    doc = copy.deepcopy(_models_doc("P"))
    doc["providers"][0]["bogus"] = 1
    with pytest.raises(ValueError, match=re.escape("providers[0].bogus")):
        config_validation.validate_models_config(doc)

    doc = copy.deepcopy(_models_doc("P"))
    doc["providers"][0]["models"][0]["bogus"] = 1
    with pytest.raises(ValueError, match=re.escape("providers[0].models[0].bogus")):
        config_validation.validate_models_config(doc)

    doc = copy.deepcopy(_models_doc("P"))
    doc["extra"] = 1
    with pytest.raises(ValueError, match=re.escape("unknown key 'extra'")):
        config_validation.validate_models_config(doc)


def test_audits_yaml_rejects_unknown_keys():
    suite = {"enabled": True, "stream": True, "count": 1, "url": "https://example.invalid/synbad"}
    doc = {"audit": {"enabled": True, "interval": 60, "suites": {"synbad": dict(suite)}}}
    doc["audit"]["bogus"] = 1
    with pytest.raises(ValueError, match=re.escape("audit.bogus")):
        config_validation.validate_audits_config(doc)

    doc = {"audit": {"enabled": True, "interval": 60, "suites": {"synbad": {**suite, "bogus": 1}}}}
    with pytest.raises(ValueError, match=re.escape("audits.audit.suites.synbad.bogus")):
        config_validation.validate_audits_config(doc)

    doc = {"audit": {"enabled": False, "interval": 60}, "extra": 1}
    with pytest.raises(ValueError, match=re.escape("unknown key 'extra'")):
        config_validation.validate_audits_config(doc)


@pytest.mark.parametrize(("name", "rule"), [
    ("\ud800", "lone surrogate"),
    ("bad\nname", "must be a single line"),
    (1, "must be a string"),
    ("", "must not be empty"),
])
def test_audits_suite_names_are_json_safe_mapping_keys(name, rule):
    """A suite key reaches `/api/config` and the log lines that name a suite.

    The suite *values* were validated; the name was not, so a crafted key was
    accepted by the document validator and the preflight and then failed in
    ``orjson.dumps`` (lone surrogate) or with ``Dict key must be str`` (int).
    """
    suite = {"enabled": True, "stream": True, "count": 1,
             "url": "https://example.invalid/synbad"}
    doc = {"audit": {"enabled": True, "interval": 60, "suites": {name: dict(suite)}}}
    with pytest.raises(ValueError, match=rule):
        config_validation.validate_audits_config(doc)


def test_an_ordinary_audits_suite_name_is_still_accepted():
    suite = {"enabled": True, "stream": True, "count": 1,
             "url": "https://example.invalid/synbad"}
    cfg = config_validation.validate_audits_config(
        {"audit": {"enabled": True, "interval": 60, "suites": {"synbad-2": dict(suite)}}}
    )
    assert list(cfg["suites"]) == ["synbad-2"]


def test_unknown_key_errors_quote_a_non_string_key_safely():
    """A YAML mapping key is data: repr escapes quotes and control characters."""
    doc = _app_doc()
    doc["app"]["bad'key\n"] = True
    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_app_config(doc)
    message = str(excinfo.value)
    assert "unknown key" in message and "app.bad" in message
    assert "\\n" in message, "the newline must be escaped, not embedded in the log line"
    assert "\n" not in message


# ── Root type: every non-mapping root is a ValueError, not a TypeError ─────


NON_MAPPING_ROOTS = [
    ("list", []),
    ("list of mappings", [{"a": 1}]),
    ("string", "not a mapping"),
    ("int", 5),
    ("none", None),
]


@pytest.mark.parametrize(("label", "root"), NON_MAPPING_ROOTS)
def test_app_and_models_reject_non_mapping_roots(label, root):
    for validator, name in (
        (config_validation.validate_app_config, "app.yaml"),
        (config_validation.validate_models_config, "models.yaml"),
    ):
        with pytest.raises(ValueError, match=re.escape(f"{name}: root must be a mapping (got {type(root).__name__})")):
            validator(root)


@pytest.mark.parametrize(
    ("label", "root"),
    [item for item in NON_MAPPING_ROOTS if item[0] != "none"],
)
def test_audits_rejects_non_mapping_roots(label, root):
    with pytest.raises(ValueError, match=re.escape(f"audits.yaml: root must be a mapping (got {type(root).__name__})")):
        config_validation.validate_audits_config(root)


def test_audits_keeps_its_empty_document_contract():
    """Audits is optional: None (empty file) and {} mean "not configured"."""
    assert config_validation.validate_audits_config(None) == {}
    assert config_validation.validate_audits_config({}) == {}

    for empty in ({}, None):
        with pytest.raises(ValueError):
            config_validation.validate_app_config(empty)


# ── Boolean directives: bool("false") is True ──────────────────────────────


@pytest.mark.parametrize("flag", ["archived", "auto_archive", "reset_epoch"])
@pytest.mark.parametrize("bad", ["false", "no", 0, 1])
def test_provider_boolean_flags_reject_non_booleans(flag, bad):
    doc = copy.deepcopy(_models_doc("P"))
    doc["providers"][0][flag] = bad
    with pytest.raises(ValueError, match=re.escape(f"providers[0].{flag} must be true or false")):
        config_validation.validate_models_config(doc)


@pytest.mark.parametrize("flag", ["archived", "auto_archive", "reset_epoch"])
@pytest.mark.parametrize("bad", ["false", "no", 0, 1])
def test_model_boolean_flags_reject_non_booleans(flag, bad):
    doc = copy.deepcopy(_models_doc("P"))
    doc["providers"][0]["models"][0][flag] = bad
    with pytest.raises(ValueError, match=re.escape(f"providers[0].models[0].{flag} must be true or false")):
        config_validation.validate_models_config(doc)


@pytest.mark.parametrize("flag", ["archived", "auto_archive", "reset_epoch"])
@pytest.mark.parametrize("value", [True, False])
def test_boolean_flags_accept_real_booleans(flag, value):
    doc = copy.deepcopy(_models_doc("P"))
    doc["providers"][0][flag] = value
    doc["providers"][0]["models"][0][flag] = value
    config_validation.validate_models_config(doc)


def test_boolean_flags_are_optional_when_absent():
    doc = copy.deepcopy(_models_doc("P"))
    assert not ({"archived", "auto_archive", "reset_epoch"} & set(doc["providers"][0]))
    assert not ({"archived", "auto_archive", "reset_epoch"} & set(doc["providers"][0]["models"][0]))
    config_validation.validate_models_config(doc)


# ── Weight diagnostics: the printed total is the actual total ──────────────


@pytest.mark.parametrize("delta", [1e-8, -1e-8])
def test_weight_sum_error_reports_the_actual_total(delta):
    """``:g`` printed a 2e-9 violation as "(got 1)", hiding the fix."""
    doc = _app_doc()
    weights = doc["scores"]["reliability"]
    weights["availability_weight"] += delta
    total = sum(weights.values())
    assert repr(total) != "1"

    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_app_config(doc)
    message = str(excinfo.value)
    assert repr(total) in message, message
    assert "(got 1)" not in message


def test_consistency_weight_sum_error_reports_the_actual_total():
    doc = _app_doc()
    weights = doc["scores"]["consistency"]["weights"]
    first = next(iter(weights))
    weights[first] += 1e-8
    total = sum(weights.values())

    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_app_config(doc)
    assert repr(total) in str(excinfo.value)
    assert "(got 1)" not in str(excinfo.value)


# ── Allowed-key probes: every allowed key has a reader ─────────────────────


def test_every_allowed_provider_and_model_key_is_consumed():
    """Every accepted models.yaml key must reach a registry/provider consumer.

    ``reset_epoch`` is the one directive consumed by ``config.reload_config``
    (it is popped into the reset key set, pinned by
    ``test_docs_config_contract.py::test_reset_epoch_strips_the_loaded_override``).
    ``models`` is the nested list the registry iterates. Everything else must
    appear on the resolved provider config or the registry entry.
    """
    meta = {key: (True if key.startswith("supports_") else 7) for key in config_validation.MODEL_METADATA_KEYS}
    model = {
        "id": "m", "name": "M", "hf_id": "org/m", "api_url": "https://m.invalid/v1",
        "request_options": {"logprobs": False}, "archived": False,
        "auto_archive": False, "reset_epoch": False, **meta,
    }
    provider = {
        "name": "P", "api_url": "https://p.invalid/v1", "api_key": "k",
        "provider_url": "https://p.invalid", "models_url": "https://p.invalid/models",
        "model_info_url": "https://p.invalid/models/{model_id}",
        "concurrent_models": 2, "headers": {"X-Test": "1"},
        "request_options": {"token_param": "both"}, "archived": False,
        "auto_archive": False, "reset_epoch": False, "models": [model],
    }
    doc = {"providers": [provider]}
    config_validation.validate_models_config(doc)

    from backend import models as models_module
    from backend import state as st

    saved_cfg = copy.deepcopy(st.models_cfg)
    saved_registry = copy.deepcopy(st.model_registry)
    try:
        st.models_cfg.clear()
        st.models_cfg.update(copy.deepcopy(doc))
        registry = models_module.build_model_registry()
        assert len(registry) == 1
        entry = registry[0]
        unread_model_keys = set(model) - set(entry) - {"reset_epoch"}
        assert not unread_model_keys, f"allowed model keys with no registry consumer: {sorted(unread_model_keys)}"

        st.model_registry.clear()
        st.model_registry.extend(registry)
        models_module._rebuild_registry_index()
        models_module._rebuild_provider_index()
        resolved = get_provider_for("P::m")
        assert resolved is not None
        unread_provider_keys = set(provider) - set(resolved) - {"models", "reset_epoch"}
        assert not unread_provider_keys, (
            f"allowed provider keys with no consumer: {sorted(unread_provider_keys)}"
        )
    finally:
        st.models_cfg.clear()
        st.models_cfg.update(saved_cfg)
        st.model_registry.clear()
        st.model_registry.extend(saved_registry)
        models_module._rebuild_registry_index()
        models_module._rebuild_provider_index()


# ── `skip_reasoning: null` is the documented "auto-detect" spelling ─────────
#
# CONFIGURATION.md documents `bool|null` ("null (or omit) = auto-detect") and
# normalize_audit_suites() preserves None as that sentinel, but the validator
# demanded a real bool, so the documented spelling failed the load/hot reload.

_AUDIT_SUITE = {"enabled": True, "stream": True, "count": 1,
                "url": "https://example.invalid/synbad"}


def _validate_suite(**overrides):
    suite = {**_AUDIT_SUITE, **overrides}
    cfg = config_validation.validate_audits_config(
        {"audit": {"enabled": True, "interval": 60, "suites": {"synbad": suite}}}
    )
    return config_validation.normalize_audit_suites(cfg["suites"])["synbad"]


@pytest.mark.parametrize("value, expected", [(None, None), (True, True), (False, False)])
def test_skip_reasoning_accepts_its_documented_bool_or_null(value, expected):
    normalized = _validate_suite(skip_reasoning=value)

    assert normalized["skip_reasoning"] is expected


@pytest.mark.parametrize("value", ["false", "true", 0, 1, [], {}])
def test_skip_reasoning_still_rejects_a_non_boolean(value):
    """No coercion: `false` as a string would have become True."""
    with pytest.raises(ValueError, match=re.escape("audits.audit.suites.synbad.skip_reasoning")):
        _validate_suite(skip_reasoning=value)


def test_reasoning_effort_and_only_keep_their_null_sentinels():
    normalized = _validate_suite(reasoning_effort=None, only=None)

    assert normalized["reasoning_effort"] is None
    assert normalized["only"] is None


def test_every_allowed_audit_suite_key_is_consumed_by_the_normalizer():
    suite = {
        "url": "https://example.invalid/synbad", "enabled": True, "stream": True,
        "count": 1, "skip_reasoning": False, "reasoning_effort": "low", "only": "evals/reasoning",
    }
    assert set(suite) == set(config_validation.AUDIT_SUITE_KEYS.allowed)
    cfg = config_validation.validate_audits_config(
        {"audit": {"enabled": True, "interval": 60, "suites": {"synbad": suite}}}
    )
    normalized = config_validation.normalize_audit_suites(cfg["suites"])["synbad"]
    assert set(normalized) == set(config_validation.AUDIT_SUITE_KEYS.allowed)


def test_every_allowed_webhook_key_is_read_by_the_dispatcher():
    """Webhook keys are read with ``.get`` at dispatch time (source probe)."""
    source = (ROOT / "backend" / "notifications.py").read_text(encoding="utf-8")
    for key in config_validation.APP_KEYS["notifications.webhooks"].allowed:
        assert f'"{key}"' in source, f"webhook key {key!r} has no reader in notifications.py"


def test_every_webhook_event_name_is_the_notification_vocabulary():
    """``events`` keys are dynamic and owned by state.EVENT_LABELS."""
    from backend.state import EVENT_LABELS

    doc = _app_doc()
    doc["notifications"]["webhooks"] = [{
        "url": "https://example.invalid/hook",
        "events": dict.fromkeys(EVENT_LABELS, True),
    }]
    config_validation.validate_app_config(doc)


def test_every_allowed_app_key_appears_in_a_backend_reader():
    """Grep probe: no allowed app.yaml key is dead vocabulary."""
    source = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted((ROOT / "backend").glob("*.py"))
    )
    missing = [
        f"{shape}.{key}"
        for shape, spec in config_validation.APP_KEYS.items()
        for key in spec.allowed
        if f'"{key}"' not in source
    ]
    assert not missing, f"allowed app.yaml keys with no reader: {missing}"


# ── Model metadata overrides: the DB/registry consumer's contract ──────────
#
# models.build_model_registry() stores ``supports_*`` as 1/0 and the numeric
# metadata verbatim. The value is applied by the published projection
# (stats.build_model_info_*) and never persisted into the observation store, so
# an unchecked value is a published capability or price, and a quoted "false"
# is truthy in Python - the dangerous case.

_METADATA_BOOL = config_validation.MODEL_METADATA_BOOL_KEYS
_METADATA_COUNT = config_validation.MODEL_METADATA_COUNT_KEYS
_METADATA_PRICE = config_validation.MODEL_METADATA_PRICE_KEYS


def test_model_metadata_vocabulary_is_one_set():
    """The document vocabulary, its type groups, and the registry copy agree."""
    from backend import models as models_module

    assert set(_METADATA_BOOL) | set(_METADATA_COUNT) | set(_METADATA_PRICE) == set(
        config_validation.MODEL_METADATA_KEYS
    )
    assert set(models_module._META_KEYS) == set(config_validation.MODEL_METADATA_KEYS)


def _with_model_metadata(key, value):
    doc = copy.deepcopy(_models_doc("P"))
    doc["providers"][0]["models"][0][key] = value
    return doc


@pytest.mark.parametrize("key", _METADATA_BOOL)
@pytest.mark.parametrize("bad", ["false", "true", "yes", 0, 1])
def test_model_metadata_boolean_overrides_reject_non_booleans(key, bad):
    with pytest.raises(
        ValueError,
        match=re.escape(f"models.yaml: providers[0].models[0].{key} must be true or false"),
    ):
        config_validation.validate_models_config(_with_model_metadata(key, bad))


@pytest.mark.parametrize("key", _METADATA_COUNT)
@pytest.mark.parametrize("bad", ["8192", 0, -1, 1.5, True])
def test_model_metadata_count_overrides_reject_non_positive_integers(key, bad):
    with pytest.raises(
        ValueError, match=re.escape(f"models.yaml: providers[0].models[0].{key}"),
    ):
        config_validation.validate_models_config(_with_model_metadata(key, bad))


@pytest.mark.parametrize("key", _METADATA_PRICE)
@pytest.mark.parametrize("bad", ["1.5", -1, -1e-9, True, float("nan"), float("inf")])
def test_model_metadata_price_overrides_reject_non_finite_or_negative(key, bad):
    with pytest.raises(
        ValueError, match=re.escape(f"models.yaml: providers[0].models[0].{key}"),
    ):
        config_validation.validate_models_config(_with_model_metadata(key, bad))


@pytest.mark.parametrize("key", config_validation.MODEL_METADATA_KEYS)
def test_model_metadata_overrides_accept_null(key):
    config_validation.validate_models_config(_with_model_metadata(key, None))


@pytest.mark.parametrize(
    "key,value",
    [
        ("supports_vision", True),
        ("supports_cache", False),
        ("supports_tools", True),
        ("supports_structured_output", False),
        ("context_window", 1),
        ("output_context", 8192),
        ("input_price", 0),
        ("output_price", 2.5),
        ("cache_price", 0.15),
    ],
)
def test_model_metadata_overrides_accept_the_consumer_types(key, value):
    doc = _with_model_metadata(key, value)
    config_validation.validate_models_config(doc)

    from backend import models as models_module
    from backend import state as st

    saved_cfg = copy.deepcopy(st.models_cfg)
    try:
        st.models_cfg.clear()
        st.models_cfg.update(copy.deepcopy(doc))
        entry = models_module.build_model_registry()[0]
    finally:
        st.models_cfg.clear()
        st.models_cfg.update(saved_cfg)
        models_module._rebuild_provider_index()
    expected = (1 if value else 0) if key.startswith("supports_") else value
    assert entry[key] == expected


def test_supports_false_is_an_override_while_absent_stays_absent():
    """An explicit false is a real 0 (not dropped); an omitted key is absent."""
    from backend import models as models_module
    from backend import state as st

    doc = copy.deepcopy(_models_doc("P"))
    doc["providers"][0]["models"][0].update({"supports_vision": False, "supports_tools": True})
    saved_cfg = copy.deepcopy(st.models_cfg)
    try:
        st.models_cfg.clear()
        st.models_cfg.update(copy.deepcopy(doc))
        entry = models_module.build_model_registry()[0]
    finally:
        st.models_cfg.clear()
        st.models_cfg.update(saved_cfg)
        models_module._rebuild_provider_index()

    assert entry["supports_vision"] == 0
    assert entry["supports_tools"] == 1
    assert "supports_cache" not in entry
    assert "context_window" not in entry


def test_batch_sync_registry_keeps_metadata_as_observations(fresh_db):
    """The registry sync owns identity only, never a metadata config fact.

    ``model_info`` is the observation store. A ``models.yaml`` metadata value is
    applied by the published projection (``stats.build_model_info_*``), so the
    sync must neither overwrite a fetched observation with the declaration nor
    delete it when the declaration is removed. Pre-fix this wrote
    ``COALESCE(excluded.<k>, model_info.<k>)`` and left a removed override in
    the row forever.
    """
    entry = {"id": "P::m", "provider": "P", "model_id": "m", "name": "M"}
    providers = [{"name": "P", "api_url": "https://p.invalid/v1"}]
    fresh_db.batch_sync_registry([entry], providers)
    fresh_db.update_model_info(
        "P::m", {"supports_vision": 1, "context_window": 32000}, overwrite=True,
    )

    fresh_db.batch_sync_registry(
        [dict(entry, supports_vision=0, context_window=8192)], providers,
    )
    observed = fresh_db.load_all_model_info()["P::m"]
    assert observed["supports_vision"] == 1
    assert observed["context_window"] == 32000

    fresh_db.batch_sync_registry([entry], providers)
    kept = fresh_db.load_all_model_info()["P::m"]
    assert kept["supports_vision"] == 1
    assert kept["context_window"] == 32000
    # The identity row exists even for a model whose provider never answered.
    fresh_db.batch_sync_registry(
        [{"id": "P::new", "provider": "P", "model_id": "new", "name": "New"}], providers,
    )
    assert fresh_db.load_all_model_info()["P::new"]["display_name"] == "New"


# ── Numeric strictness: an out-of-range value is a path-named ValueError ───
# ``_validate_number`` used to call ``math.isfinite`` first, which raises
# ``OverflowError`` for an int outside float range. That escaped the watcher's
# rejection tuple (one save consumed a restart) and, for durations, passed
# validation into arithmetic (``history_cap`` division, retention cutoff) that
# failed forever on every cleanup cycle.

_OVERFLOW_APP_FIELDS = [
    ("testing.timeout", {"testing": {"timeout": 10**400}}),
    ("testing.initial_delay", {"testing": {"initial_delay": 10**400}}),
    ("testing.benchmark.interval", {"testing": {"benchmark": {"interval": 10**400}}}),
    ("testing.health_check.interval", {"testing": {"health_check": {"interval": 10**400}}}),
    ("metrics.uptime_window", {"metrics": {"uptime_window": 10**400}}),
    ("metrics.retention_days", {"metrics": {"retention_days": 10**400}}),
    ("metrics.cleanup_interval", {"metrics": {"cleanup_interval": 10**400}}),
    ("metrics.history_query_limit", {"metrics": {"history_query_limit": 10**400}}),
    ("metrics.recent_history", {"metrics": {"recent_history": 10**400}}),
    ("notifications.webhook_timeout", {"notifications": {"webhook_timeout": 10**400}}),
    ("websocket.send_timeout_seconds", {"websocket": {"send_timeout_seconds": 10**400}}),
    ("auto_archive.offline_duration", {"auto_archive": {"offline_duration": 10**400}}),
]


@pytest.mark.parametrize(("path", "patch"), _OVERFLOW_APP_FIELDS)
def test_an_unbounded_duration_or_count_is_rejected_with_its_path(path, patch):
    """Every value that reaches schedule arithmetic fails as ValueError, naming it."""
    with pytest.raises(ValueError, match=re.escape(path)) as excinfo:
        config_validation.validate_app_config(_patched(_app_doc(), patch))
    assert "must be" in str(excinfo.value)


def test_a_duration_above_the_bound_is_rejected_without_overflow():
    """A finite but 100-year+ window is a policy bound, not just an overflow guard."""
    with pytest.raises(ValueError, match=re.escape("metrics.uptime_window")):
        config_validation.validate_app_config(
            _patched(_app_doc(), {"metrics": {"uptime_window": 10**10}}))


@pytest.mark.parametrize("key", config_validation.MODEL_METADATA_COUNT_KEYS)
def test_model_metadata_counts_use_the_consumer_upper_bound(key):
    """``context_window: 10**30`` dies at load, before SQLite overflows."""
    with pytest.raises(
        ValueError, match=re.escape(f"models.yaml: providers[0].models[0].{key}"),
    ):
        config_validation.validate_models_config(_with_model_metadata(key, 10**30))

    _low, high = config_validation._metadata_numeric_bounds(key)
    config_validation.validate_models_config(_with_model_metadata(key, high))
    with pytest.raises(ValueError, match=re.escape(f".{key} must be <=")):
        config_validation.validate_models_config(_with_model_metadata(key, high + 1))


@pytest.mark.parametrize("key", config_validation.MODEL_METADATA_PRICE_KEYS)
def test_model_metadata_prices_use_the_consumer_upper_bound(key):
    with pytest.raises(
        ValueError, match=re.escape(f"models.yaml: providers[0].models[0].{key}"),
    ):
        config_validation.validate_models_config(_with_model_metadata(key, 10**30))

    _low, high = config_validation._metadata_numeric_bounds(key)
    config_validation.validate_models_config(_with_model_metadata(key, high))
    with pytest.raises(ValueError, match=re.escape(f".{key} must be <=")):
        config_validation.validate_models_config(_with_model_metadata(key, high + 1))


def test_model_metadata_numeric_vocabulary_is_the_consumer_owner():
    """Every count/price override has a bound in the consumer's numeric table."""
    from backend import model_info

    keys = set(config_validation.MODEL_METADATA_COUNT_KEYS)
    keys |= set(config_validation.MODEL_METADATA_PRICE_KEYS)
    assert keys <= set(model_info._CANONICAL_NUMERIC_BOUNDS)


def test_a_huge_parsed_duration_is_rejected_before_history_cap_divides():
    """The second overflow route from the recheck: a huge duration string."""
    with pytest.raises(ValueError, match=re.escape("metrics.recent_history")):
        config_validation.validate_app_config(
            _patched(_app_doc(), {"metrics": {"recent_history": "9" * 400 + "d"}}))


# ── Webhook headers: the same string-to-string rule as provider headers ────


@pytest.mark.parametrize("headers", ["X-Test: 1", ["X-Test", "1"]])
def test_webhook_headers_reject_a_non_mapping(headers):
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [
        {"url": "https://example.invalid/hook", "headers": headers},
    ]
    with pytest.raises(
        ValueError, match=re.escape("notifications.webhooks[0].headers must be a mapping"),
    ):
        config_validation.validate_app_config(doc)


@pytest.mark.parametrize("value", [1, True, None, ["a"], {"a": "b"}])
def test_webhook_headers_reject_non_string_values(value):
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [
        {"url": "https://example.invalid/hook", "headers": {"X-Test": value}},
    ]
    with pytest.raises(
        ValueError,
        match=re.escape("notifications.webhooks[0].headers.X-Test must be a string"),
    ):
        config_validation.validate_app_config(doc)


def test_webhook_headers_reject_a_non_string_name():
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [
        {"url": "https://example.invalid/hook", "headers": {1: "one"}},
    ]
    with pytest.raises(
        ValueError,
        match=re.escape("notifications.webhooks[0].headers header name must be a string"),
    ):
        config_validation.validate_app_config(doc)


@pytest.mark.parametrize("name", ["", "   "])
def test_webhook_headers_reject_a_blank_name(name):
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [
        {"url": "https://example.invalid/hook", "headers": {name: "x"}},
    ]
    with pytest.raises(
        ValueError,
        match=re.escape("notifications.webhooks[0].headers header names must not be blank"),
    ):
        config_validation.validate_app_config(doc)


def test_webhook_headers_accept_a_string_mapping():
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [{
        "url": "https://example.invalid/hook",
        "headers": {"X-Team": "infra", "Authorization": ""},
    }]
    config_validation.validate_app_config(doc)


# ── Header wire grammar: httpx/h11 refuses these before sending ────────────
#
# Provider ``headers`` (models.yaml) and ``notifications.webhooks[i].headers``
# (app.yaml) share one predicate. A name that is not an HTTP token or a value
# with CR/LF, NUL or another control character, non-ASCII text, or edge
# whitespace raises inside httpx before the request exists: the provider test
# fails and a webhook notification is silently lost. An interior HTAB is legal
# on the wire (h11 sends it) and is accepted.

_HEADER_REJECTS = [
    ("space in name", {"X Test": "1"}, "header name"),
    ("colon in name", {"X:Test": "1"}, "header name"),
    ("non-ascii name", {"X-Héader": "1"}, "header name"),
    ("cr in value", {"X-Test": "a\rb"}, "must not contain CR or LF"),
    ("lf in value", {"X-Test": "a\nb"}, "must not contain CR or LF"),
    ("crlf injection", {"X-Test": "a\r\nX-Evil: 1"}, "must not contain CR or LF"),
    ("non-ascii value", {"X-Test": "hé"}, "printable ASCII"),
    ("nul in value", {"X-Test": "a\x00b"}, "printable ASCII"),
    ("leading space", {"X-Test": " v"}, "leading or trailing whitespace"),
    ("trailing space", {"X-Test": "v "}, "leading or trailing whitespace"),
    ("leading tab", {"X-Test": "\tv"}, "leading or trailing whitespace"),
    ("trailing tab", {"X-Test": "v\t"}, "leading or trailing whitespace"),
]

_HEADER_ACCEPTS = [
    ("token name", {"X-Test": "1"}),
    ("full token punctuation", {"!#$%&'*+-.^_`|~0-9AZaz": "v"}),
    ("empty value", {"X-Test": ""}),
    ("printable punctuation value", {"X-Test": "a/b;c,d=e (f)"}),
    ("interior tab", {"X-Test": "a\tb"}),
]


@pytest.mark.parametrize("label,headers,rule", _HEADER_REJECTS)
def test_provider_headers_must_be_sendable(label, headers, rule):
    doc = copy.deepcopy(_models_doc("P"))
    doc["providers"][0]["headers"] = headers
    with pytest.raises(
        ValueError, match=re.escape("models.yaml: models.providers[0].headers"),
    ) as excinfo:
        config_validation.validate_models_config(doc)
    assert rule in str(excinfo.value), str(excinfo.value)


@pytest.mark.parametrize("label,headers,rule", _HEADER_REJECTS)
def test_webhook_headers_must_be_sendable(label, headers, rule):
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [
        {"url": "https://example.invalid/hook", "headers": headers},
    ]
    with pytest.raises(
        ValueError, match=re.escape("app.yaml: notifications.webhooks[0].headers"),
    ) as excinfo:
        config_validation.validate_app_config(doc)
    assert rule in str(excinfo.value), str(excinfo.value)


@pytest.mark.parametrize("label,headers", _HEADER_ACCEPTS)
def test_both_header_call_sites_accept_sendable_values(label, headers):
    doc = copy.deepcopy(_models_doc("P"))
    doc["providers"][0]["headers"] = headers
    config_validation.validate_models_config(doc)

    app = _app_doc()
    app["notifications"]["webhooks"] = [
        {"url": "https://example.invalid/hook", "headers": headers},
    ]
    config_validation.validate_app_config(app)
# ── In-memory history cap: validated against a ceiling, never clamped ───────
# ``metrics.recent_history`` had three unbounded inputs (the duration, the
# health interval and the benchmark interval), so a legal document could ask for
# 41k records/model (2d at a 5s health interval, ~819 MB traced at 64 models).
# A runtime ``min(computed, ceiling)`` is not the fix: it shortened the list
# while uptime and range eligibility still read the configured duration
# (measured 52% -> 100% uptime, and the 24h chart pill disappeared). The
# ceiling is therefore a validation bound on the computed record count.


def _patched(doc: dict, patch: dict) -> dict:
    """Deep-merge ``patch`` into ``doc`` (nested sections included)."""
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(doc.get(key), dict):
            _patched(doc[key], value)
        else:
            doc[key] = value
    return doc


@contextlib.contextmanager
def _reloading_app(patch: dict, path: Path):
    """Reload the real loader from a patched template copy, then restore it."""
    original = os.environ["MW_APP_YAML"]
    path.write_text(yaml.safe_dump(_patched(_app_doc(), patch)), encoding="utf-8")
    os.environ["MW_APP_YAML"] = str(path)
    try:
        yield config.reload_config()
    finally:
        os.environ["MW_APP_YAML"] = original
        config.reload_config()


def test_shipped_history_cap_needs_720_records_and_fits():
    from backend.state import history_cap

    cfg = _app_doc()
    config_validation.validate_app_config(cfg)
    metrics, health = cfg["metrics"], cfg["testing"]["health_check"]
    assert history_cap(config_validation.parse_duration(metrics["recent_history"]),
                       health["interval"], cfg["testing"]["benchmark"]["interval"],
                       health["enabled"]) == 720
    assert metrics["recent_history_max_records"] >= 720


@pytest.mark.parametrize(("patch", "cap"), [
    ({"metrics": {"recent_history": "1mo"}}, 10800),
    ({"testing": {"health_check": {"interval": 15}}}, 13852),
    ({"testing": {"health_check": {"interval": 5}}}, 41500),
])
def test_a_computed_cap_above_the_ceiling_is_rejected(patch, cap):
    """The shipped 1mo example and a faster health interval are rejected."""
    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_app_config(_patched(_app_doc(), patch))
    message = str(excinfo.value)
    assert "recent_history_max_records" in message
    assert f"needs {cap} in-memory records per model" in message, message
    assert "MB/model" in message


def test_a_ceiling_below_the_uptime_window_is_rejected():
    """The uptime contract is part of the same ceiling (see the validator)."""
    with pytest.raises(ValueError, match=r"recent_history_max_records"):
        config_validation.validate_app_config(
            _patched(_app_doc(), {"metrics": {"recent_history_max_records": 100}}))


def test_seven_days_at_the_default_intervals_is_accepted():
    doc = _patched(_app_doc(), {"metrics": {"recent_history": "7d"},
                                "testing": {"benchmark": {"interval": 14400}}})
    config_validation.validate_app_config(doc)


@pytest.mark.parametrize(("recent", "health_interval", "bench_interval"),
                         [("2d", 300, 14400), ("2d", 300, 7200),
                          ("7d", 300, 14400), ("1d", 60, 7200)])
def test_every_accepted_history_config_fits_the_ceiling(
        fresh_db, tmp_path, recent, health_interval, bench_interval):
    from backend import db as db_module
    from backend import state as st

    patch = {"metrics": {"recent_history": recent},
             "testing": {"health_check": {"interval": health_interval},
                         "benchmark": {"interval": bench_interval}}}
    path = tmp_path / f"app-{recent}-{health_interval}-{bench_interval}.yaml"
    with _reloading_app(patch, path):
        cap = db_module._effective_history_cap()
        # The ceiling is document-owned (the runtime c namespace has no copy).
        assert cap <= st.app_cfg["metrics"]["recent_history_max_records"]
        # One formula owner: the db wrapper is exactly state.history_cap(c.*).
        assert cap == st.history_cap(st.c.recent_history_seconds, st.c.health_interval,
                                     st.c.benchmark_interval, st.c.health_enabled)


def test_a_cap_changing_reload_trims_loaded_entries(fresh_db, tmp_path):
    """A faster health interval lowers the cap without changing the window."""
    from backend import state as st
    from backend.metrics import make_cache_entry

    # A registered key survives the reload's removed-model cache sweep.
    key = st.model_registry[0]["id"]
    base = {"metrics": {"recent_history": "1h"},
            "testing": {"health_check": {"interval": 300}}}
    saved_entry = st.model_cache.get(key)
    try:
        with _reloading_app(base, tmp_path / "app-cap-a.yaml"):
            entry = make_cache_entry(status="online")
            entry["recent_history"] = [{"ts_epoch": time.time()} for _ in range(12)]
            st.model_cache[key] = entry
            assert len(st.model_cache[key]["recent_history"]) == 12
            lowered = {"metrics": {"recent_history": "1h"},
                       "testing": {"health_check": {"interval": 1200}}}
            with _reloading_app(lowered, tmp_path / "app-cap-b.yaml"):
                assert len(st.model_cache[key]["recent_history"]) == 4
    finally:
        if saved_entry is None:
            st.model_cache.pop(key, None)
        else:
            st.model_cache[key] = saved_entry


# ── app.static_url_prefix: one canonical mount path ─────────────────────────
#
# The value is a FastAPI route prefix and a StaticFiles mount registered at
# import time. The validator used to accept "", "/", "/api", "/frontend/",
# "frontend" and "../frontend": the first four serve a 404 (or unstyle the
# page), the last two abort import inside Starlette with
# ``AssertionError: Routed paths must start with '/'`` instead of a config
# error. It also accepted "//frontend", "/frontend?x=1", "/front%65nd" and
# "/frontend#x", which Starlette mounts without complaint: the app boots,
# /livez answers 200, and every dashboard asset 404s (a release the updater
# would record as healthy). The accepted shape is exactly a path, and the
# rejected value is named.

BAD_STATIC_PREFIXES = [
    ("", "non-empty string"),
    ("/", "must not end with '/'"),
    ("/frontend/", "must not end with '/'"),
    ("/api", "reserved top-level path /api"),
    ("/api/v1", "reserved top-level path /api"),
    ("/ws", "reserved top-level path /ws"),
    ("/livez", "reserved top-level path /livez"),
    ("/health", "reserved top-level path /health"),
    ("/sw.js", "reserved top-level path /sw.js"),
    ("frontend", "must start with '/'"),
    ("../frontend", "must start with '/'"),
    (" /frontend", "must start with '/'"),
    ("//frontend", "must not contain '//'"),
    ("/a//b", "must not contain '//'"),
    ("/frontend?x=1", "[A-Za-z0-9._~-] segments"),
    ("/frontend#x", "[A-Za-z0-9._~-] segments"),
    ("/front%65nd", "[A-Za-z0-9._~-] segments"),
    ("/frontend.js?v=1", "[A-Za-z0-9._~-] segments"),
    ("/a/../b", "must not contain '.' or '..' path segments"),
    ("/./x", "must not contain '.' or '..' path segments"),
    ("/..", "must not contain '.' or '..' path segments"),
    ("/x y", "whitespace or control characters"),
    ("/x\ty", "whitespace or control characters"),
    ("/x\u200b", "whitespace or control characters"),
    (7, "non-empty string"),
    (None, "non-empty string"),
]


@pytest.mark.parametrize(("prefix", "rule"), BAD_STATIC_PREFIXES)
def test_static_url_prefix_shape_is_rejected(prefix, rule):
    doc = _app_doc()
    doc["app"]["static_url_prefix"] = prefix
    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_app_config(doc)
    message = str(excinfo.value)
    assert rule in message, message
    assert "app.static_url_prefix" in message, message
    assert repr(prefix) in message, message


@pytest.mark.parametrize("prefix", ["/frontend", "/static", "/assets/v2"])
def test_static_url_prefix_accepts_canonical_mount_paths(prefix):
    doc = _app_doc()
    doc["app"]["static_url_prefix"] = prefix
    config_validation.validate_app_config(doc)


def test_a_bad_static_prefix_hot_reload_is_refused_before_any_mutation(tmp_path):
    """Validation runs before mutation, so the live prefix and config survive."""
    from backend import state as st

    config.reload_config()
    before_app = copy.deepcopy(st.app_cfg)
    before_c = copy.deepcopy(st.c.__dict__)

    with (
        pytest.raises(ValueError, match=r"app\.static_url_prefix"),
        _reloading_app({"app": {"static_url_prefix": "/frontend/"}},
                       tmp_path / "app-bad-prefix.yaml"),
    ):
        pytest.fail("a trailing-slash prefix must not load")

    assert st.app_cfg == before_app
    assert st.c.__dict__ == before_c
    assert st.c.static_url_prefix == before_c["static_url_prefix"]


# ── Round 12: time-range identity and webhook URL shape ─────────────────────
#
# Two shapes loaded and then broke the consumer. Duplicate ``time_ranges``
# entries: the frontend marks every pill whose ``key`` matches the selected
# range ``active`` (``modal-ranges._rangePillsHTML``) and resolves clicks with
# ``querySelector``, so two entries for one key render two active pills and a
# saved range is ambiguous. Webhook ``url`` values were only checked for being
# a non-empty string, so a relative path, ``ftp://``, or a ``htps://`` typo
# loaded fine and then failed at send time with one warning while the event was
# lost.

_TIME_RANGE_DEFAULT_FLAGS = {
    "default_chart": True,
    "default_chart_mobile": True,
    "default_history": True,
    "default_history_mobile": True,
}


def _doc_with_ranges(*entries):
    """``app.yaml`` whose ``time_ranges`` are ``entries``, flags on the first.

    Every ``default_*`` slot is owned by the first entry so a caller that
    breaks one list rule cannot fail the unrelated flag rule first.
    """
    doc = _app_doc()
    ranges = [copy.deepcopy(entry) for entry in entries]
    ranges[0].update(_TIME_RANGE_DEFAULT_FLAGS)
    doc["time_ranges"] = ranges
    return doc


@pytest.mark.parametrize("field", ["key", "label"])
def test_duplicate_time_range_identity_is_rejected(field):
    first = {"key": "4h", "label": "4h"}
    middle = {"key": "8h", "label": "8h"}
    duplicate = {"key": "12h", "label": "12h"}
    duplicate[field] = first[field]
    doc = _doc_with_ranges(first, middle, duplicate)
    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_app_config(doc)
    message = str(excinfo.value)
    assert f"time_ranges[2].{field}" in message, message
    assert f"time_ranges[0].{field}" in message, message
    assert repr(first[field]) in message, message


def test_time_range_identity_is_case_sensitive_and_untrimmed():
    """The document is used verbatim, so only an exact repeat is a duplicate."""
    doc = _doc_with_ranges(
        {"key": "4h", "label": "4h"},
        {"key": "4H", "label": "4H"},
        {"key": "8h", "label": "4h "},
        {"key": "12h", "label": "4h."},
    )
    config_validation.validate_app_config(doc)


def test_duplicate_max_range_keeps_the_existing_message():
    """The one-``max`` rule still reports first: duplicates are equal there."""
    doc = _doc_with_ranges(
        {"key": "max", "label": "All"},
        {"key": "max", "label": "All"},
    )
    with pytest.raises(ValueError, match=r"only one 'max' entry"):
        config_validation.validate_app_config(doc)


def test_shipped_example_time_ranges_are_unique():
    doc = _app_doc()
    config_validation.validate_app_config(doc)
    keys = [entry["key"] for entry in doc["time_ranges"]]
    labels = [entry["label"] for entry in doc["time_ranges"]]
    assert len(keys) == len(set(keys))
    assert len(labels) == len(set(labels))


BAD_WEBHOOK_URLS = [
    ("ftp://hooks.example/x", "http or https"),
    ("/hook", "http or https"),
    ("htps://hooks.example/x", "http or https"),
    ("hooks.example/x", "http or https"),
    ("https://", "must name a host"),
    ("https://user:pass@hooks.example/x", "credentials"),
    ("https://user@hooks.example/x", "credentials"),
    ("https://hooks.example/a b", "whitespace or control characters"),
    ("https://hooks.example/a\tb", "whitespace or control characters"),
    ("https://hooks.example:abc/x", "port in 1-65535"),
    ("https://hooks.example:99999/x", "port in 1-65535"),
    # Host spellings ``urlsplit``/``idna`` let through: httpx raises
    # ``InvalidURL`` at request construction, or the resolver fails, before a
    # byte leaves, and ``send_webhook()`` drops the event behind one warning.
    ("https://ho\ud800st/x", "lone surrogate"),
    ("https://ho%6fks.example/x", "valid DNS host"),
    ("https://host\\evil/x", "valid DNS host"),
    ("https://ho|st/x", "valid DNS host"),
    ("https://ho{st}/x", "valid DNS host"),
    ("https://<>/x", "valid DNS host"),
    # Port 0 is not an error to httpx: it is falsy, so the connection targets
    # the scheme's default port while the Host header still carries ``:0``.
    ("https://hooks.example:0/x", "port in 1-65535"),
    ("https://hooks.example:/x", "empty port"),
    ("https://hooks.example./x", "without a trailing dot"),
    ("https://bücher.example./x", "without a trailing dot"),
    ("https://1.2.3.4./x", "without a trailing dot"),
    ("https://999.1.1.1/x", "dotted IPv4 address"),
    ("https://1.2.3.4.5/x", "dotted IPv4 address"),
    ("https://" + "a" * 64 + ".example/x", "valid DNS host"),
    ("https://" + "a." * 130 + "example/x", "valid DNS host"),
]


@pytest.mark.parametrize(("url", "rule"), BAD_WEBHOOK_URLS)
def test_webhook_url_must_be_an_absolute_http_target(url, rule):
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [{"name": "Broken", "url": url}]
    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_app_config(doc)
    message = str(excinfo.value)
    assert rule in message, message
    assert "notifications.webhooks[0].url" in message, message


@pytest.mark.parametrize(("url", "rule"), [
    ("https://alice:s3cr3t@hooks.example/x", "credentials"),
    # Credentials are reported first, so userinfo cannot reach the port rule's
    # message either.
    ("https://alice:s3cr3t@hooks.example:99999/x", "credentials"),
    ("https://hooks.example:99999/a-secret-path", "port in 1-65535"),
    # A host failure prints the (ASCII) host at most: the path/query, which is
    # the bearer capability, never reaches the message.
    ("https://ho%6fks.example/a-secret-path", "valid DNS host"),
    # A lone surrogate is now refused by the document-string rule before the
    # IDNA/DNS grammar sees it, with the same non-echo guarantee.
    ("https://ho\ud800st/a-secret-path", "lone surrogate"),
])
def test_webhook_url_error_never_echoes_the_value(url, rule):
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [{"name": "Broken", "url": url}]
    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_app_config(doc)
    message = str(excinfo.value)
    assert "notifications.webhooks[0].url" in message, message
    assert rule in message, message
    assert "s3cr3t" not in message, message
    assert "alice" not in message, message
    assert "a-secret-path" not in message, message
    assert "\ud800" not in message, message


@pytest.mark.parametrize("url", [
    "https://hooks.example/x",
    "http://localhost:9000/hook",
    "https://hooks.example:8443/x",
    "HTTPS://hooks.example/x",          # scheme is case-insensitive
    "https://hooks.example/api/hook?token=abc",
    # The shipped app.yaml.example's commented webhook shape (a Slack/Discord
    # style path, which the validator never prints).
    "https://discord.com/api/webhooks/122/abc",
    "https://hooks.example:65535/x",    # the highest representable port
    "https://hooks.example:1/x",        # and the lowest
    # A Unicode IDN domain is accepted through its ASCII (punycode) form, which
    # is what the resolver and TLS SNI see; httpx builds the same request URL.
    "https://bücher.example/x",
    "https://例え.テスト/hook",
    # IP literals: a dotted IPv4 and a bracketed IPv6 (the only legal spelling
    # of a colon-bearing host).
    "https://127.0.0.1:65535/x",
    "https://[::1]:9000/x",
    "https://[2001:db8::1]/x",
])
def test_webhook_url_accepts_absolute_http_targets(url):
    import httpx

    doc = _app_doc()
    doc["notifications"]["webhooks"] = [{"name": "OK", "url": url}]
    config_validation.validate_app_config(doc)
    # Every accepted value must survive request construction, which is where
    # the lone-surrogate host used to raise ``InvalidURL`` after load.
    assert httpx.Request("POST", url).url.host


def test_webhook_url_idn_is_validated_in_its_ascii_form():
    """An IDN label is checked after IDNA encoding, not before."""
    doc = _app_doc()
    doc["notifications"]["webhooks"] = [{"name": "OK", "url": "https://bücher.example/x"}]
    config_validation.validate_app_config(doc)
    assert "bücher.example".encode("idna").decode("ascii") == "xn--bcher-kva.example"
    # A label IDNA rejects (over 63 bytes) is refused, not passed to httpx.
    doc["notifications"]["webhooks"][0]["url"] = "https://" + "a" * 64 + ".example/x"
    with pytest.raises(ValueError, match="valid DNS host"):
        config_validation.validate_app_config(doc)


def test_the_host_httpx_could_not_build_is_never_accepted_by_the_loader(tmp_path):
    """The exact value that used to load and then raise ``InvalidURL`` at send.

    ``send_webhook()`` catches that exception, logs one warning, and drops the
    notification (fire-and-forget, no retry), so the document must be refused
    at load instead of losing every event for that channel.
    """
    with (
        pytest.raises(ValueError, match=r"notifications\.webhooks\[0\]\.url"),
        _reloading_app(
            {"notifications": {"webhooks": [{"name": "T", "url": "https://ho\ud800st/x"}]}},
            tmp_path / "app.yaml",
        ),
    ):
        pytest.fail("a host httpx cannot build must be refused at load")


# ── Round 12: deletion is an explicit opt-in ────────────────────────────────

RETENTION_GATES = (
    ("metrics", "purge_removed_models",
     "metrics.registry omissions may prune providers but never measurements."),
    ("auto_archive", "prune_failures",
     "auto_archive.an archive must not delete the failures that explain it."),
)


@pytest.mark.parametrize(("section", "key", "_reason"), RETENTION_GATES)
def test_retention_gates_default_to_false_in_the_shipped_example(section, key, _reason):
    """The template is the deployment default: both gates ship off."""
    doc = _app_doc()
    assert doc[section][key] is False, (section, key, doc[section])


@pytest.mark.parametrize(("section", "key", "_reason"), RETENTION_GATES)
@pytest.mark.parametrize("value", [True, False])
def test_retention_gates_accept_real_booleans(section, key, _reason, value):
    doc = _app_doc()
    doc[section][key] = value
    config_validation.validate_app_config(doc)


@pytest.mark.parametrize(("section", "key", "_reason"), RETENTION_GATES)
@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_retention_gates_reject_a_non_boolean(section, key, _reason, value):
    """``bool("false")`` is ``True``: a quoted string must not opt into deletion."""
    doc = _app_doc()
    doc[section][key] = value
    path = f"{section}.{key}"
    with pytest.raises(ValueError, match=re.escape(path)):
        config_validation.validate_app_config(doc)


@pytest.mark.parametrize(("section", "key", "_reason"), RETENTION_GATES)
def test_retention_gates_are_required_not_defaulted(section, key, _reason):
    doc = _app_doc()
    del doc[section][key]
    with pytest.raises(ValueError, match=rf"{section}\.{key} is required"):
        config_validation.validate_app_config(doc)


# ── Round 13: site_url grammar, tier palette, monotonic thresholds, and the
# ── models.yaml URL/hf_id vocabulary ───────────────────────────────────────


def _url_models_doc() -> dict:
    return {
        "providers": [{
            "name": "P",
            "api_url": "https://p.invalid/v1",
            "provider_url": "https://p.invalid",
            "models_url": "https://p.invalid/models",
            "model_info_url": "https://p.invalid/models/{model_id}",
            "models": [{
                "id": "m",
                "hf_id": "org/model",
                "api_url": "https://p.invalid/v1",
            }],
        }],
    }


BAD_SITE_URLS = [
    ("https://example.invalid\n", "whitespace or control characters"),
    ("https://example.invalid; default-src *", "whitespace or control characters"),
    ("https://example.invalid;script-src", "valid DNS host"),
    ("javascript:alert(1)", "http or https"),
    ("not a url", "whitespace or control characters"),
    ("not-a-url", "http or https"),
    ("https://example.invalid/", "must not end with '/'"),
    ("https://user:pass@example.invalid", "credentials"),
    ("https://example.invalid?x=1", "query string"),
    ("https://example.invalid#fragment", "fragment"),
    (42, "must be an absolute http(s) URL"),
]


@pytest.mark.parametrize(("value", "rule"), BAD_SITE_URLS)
def test_site_url_is_an_origin_shaped_absolute_http_url(value, rule):
    """The value becomes the CSP base-uri origin, so its shape is a header rule."""
    doc = _app_doc()
    doc["app"]["site_url"] = value
    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_app_config(doc)
    message = str(excinfo.value)
    assert "app.site_url" in message, message
    assert rule in message, message


@pytest.mark.parametrize("value", [
    "https://example.invalid",
    "http://localhost:8080",
    "https://stats.example.invalid:8443/dashboard",
    "https://bücher.example",
])
def test_site_url_accepts_an_absolute_http_url_without_a_trailing_slash(value):
    doc = _app_doc()
    doc["app"]["site_url"] = value
    config_validation.validate_app_config(doc)


def test_a_lone_surrogate_is_refused_before_it_reaches_storage_or_http():
    """``Cs`` is valid in Python, never in UTF-8.

    A YAML ``\\uD800`` passed every document check, then failed in
    ``orjson.dumps`` (registry sync, ``/api/config``) or ``HTMLResponse``
    (``/``), so a hot reload published a registry it could not serialise and a
    restore could refuse boot. The boundary now rejects it, and the same
    category is part of the identifier/URL grammar.
    """
    doc = _app_doc()
    doc["app"]["name"] = "MW\ud800"
    with pytest.raises(ValueError, match="lone surrogate"):
        config_validation.validate_app_config(doc)

    doc = _app_doc()
    doc["app"]["site_url"] = "https://example.invalid/\ud800"
    with pytest.raises(ValueError, match=r"app\.site_url.*control characters"):
        config_validation.validate_app_config(doc)

    with pytest.raises(ValueError, match="lone surrogate"):
        config_validation.validate_models_config(_models_doc("P", "\ud800"))

    models = _url_models_doc()
    models["providers"][0]["models"][0]["hf_id"] = "org/\ud800"
    with pytest.raises(ValueError, match=r"providers\[0\]\.models\[0\]\.hf_id"):
        config_validation.validate_models_config(models)


@pytest.mark.parametrize("value", [
    "MW\nFORGED",
    "MW\tFORGED",
    "MW\u2028FORGED",
    "MW\u200bFORGED",
])
def test_the_app_name_is_one_printable_line(value):
    """The name reaches the page title, logs, and the push fallback."""
    doc = _app_doc()
    doc["app"]["name"] = value
    with pytest.raises(ValueError, match=r"app\.name must be a single line"):
        config_validation.validate_app_config(doc)


def test_a_multiline_prompt_suffix_is_still_accepted():
    """The strict display-text rule must not leak into deliberately multi-line copy."""
    doc = _app_doc()
    doc["testing"]["benchmark"]["prompts"]["suffix"] = "first line\nsecond line"
    config_validation.validate_app_config(doc)


def test_csp_base_uri_is_the_validated_origin_not_the_raw_value(monkeypatch):
    from backend import state as st
    from backend.middleware import _csp

    monkeypatch.setattr(st.c, "site_url", "https://Stats.Example.invalid:8443/dashboard")
    csp = _csp("test-nonce")
    assert "base-uri https://stats.example.invalid:8443;" in csp, csp
    assert "/dashboard" not in csp, csp

    # Defense in depth: even a runtime value that bypassed validation cannot
    # inject a directive. ``urlsplit`` keeps the junk in the netloc, so the
    # origin predicate refuses it; a value with no usable origin falls back to
    # the page's own origin.
    monkeypatch.setattr(st.c, "site_url", "https://example.invalid\n; script-src *")
    csp = _csp("test-nonce")
    assert "base-uri 'self';" in csp, csp
    assert "\n" not in csp, csp
    assert "script-src *" not in csp, csp

    monkeypatch.setattr(st.c, "site_url", "javascript:alert(1)")
    csp = _csp("test-nonce")
    assert "base-uri 'self';" in csp, csp


def test_the_tier_palette_is_one_allowlist_across_python_and_javascript():
    source = (ROOT / "frontend" / "js" / "format.js").read_text(encoding="utf-8")
    match = re.search(r"const TIER_KEYS\s*=\s*\[(.*?)\];", source, re.DOTALL)
    assert match, "format.js no longer declares TIER_KEYS"
    js_keys = set(re.findall(r"'([^']+)'", match.group(1)))
    assert js_keys == set(config_validation.TIER_COLORS)


def test_every_tier_color_must_come_from_the_palette():
    doc = _app_doc()
    doc["color_thresholds"]["tiers"][0]["color"] = "blue-400"
    with pytest.raises(ValueError, match=r"color_thresholds\.tiers\[0\]\.color"):
        config_validation.validate_app_config(doc)

    for color in config_validation.TIER_COLORS:
        doc = _app_doc()
        doc["color_thresholds"]["tiers"][0]["color"] = color
        config_validation.validate_app_config(doc)


def test_thresholds_must_be_strictly_monotonic_in_the_severity_direction():
    doc = _app_doc()
    doc["color_thresholds"]["tps"]["thresholds"] = [100, 50, 60, 15, 0]
    with pytest.raises(ValueError, match=r"tps\.thresholds\[2\].*strictly decreasing"):
        config_validation.validate_app_config(doc)

    doc = _app_doc()
    doc["color_thresholds"]["ttft"]["thresholds"] = [1000, 3000, 2500, 10000, 0]
    with pytest.raises(ValueError, match=r"ttft\.thresholds\[2\].*strictly increasing"):
        config_validation.validate_app_config(doc)

    # Equality is not strict: a repeated boundary collapses two tiers.
    doc = _app_doc()
    doc["color_thresholds"]["tps"]["thresholds"] = [100, 50, 50, 15, 0]
    with pytest.raises(ValueError, match=r"tps\.thresholds\[2\]"):
        config_validation.validate_app_config(doc)


@pytest.mark.parametrize(
    ("metric", "thresholds", "index"),
    [
        # lower-is-better: the graded boundaries can still ascend, so only the
        # ordering-exempt sentinel can carry the latent negative
        ("ttft", [1000, 3000, 5000, 10000, -5], 4),
        # higher-is-better: a descending run of negatives passes the old order
        ("tps", [100, 50, -30, -60, -100], 2),
    ],
    ids=["lower-is-better-sentinel", "higher-is-better"],
)
def test_thresholds_must_be_non_negative(metric, thresholds, index):
    """Every metric in this map is a magnitude; a negative boundary is a glyph bug.

    `format.js` prints a negative latency as `--`, so the ordering-exempt
    sentinel `-5` became the tier chip `<-5ms` -> `<--ms`, and a descending run
    of negative TPS boundaries is a claim no observation can fall below. Zero
    remains legal as the shipped catch-all sentinel.
    """
    doc = _app_doc()
    doc["color_thresholds"][metric]["thresholds"] = thresholds
    with pytest.raises(
        ValueError,
        match=rf"color_thresholds\.{metric}\.thresholds\[{index}\] must be non-negative",
    ):
        config_validation.validate_app_config(doc)


def test_the_final_threshold_is_a_catch_all_sentinel_exempt_from_ordering():
    doc = _app_doc()
    # The last entry is only the fall-through boundary; ``tier_idx`` returns the
    # worst tier after it, so its magnitude is not part of the graded order.
    doc["color_thresholds"]["tps"]["thresholds"] = [100, 50, 30, 15, 999]
    config_validation.validate_app_config(doc)


BAD_MODEL_URLS = [
    ("providers[0].provider_url", 42, "must be an absolute http(s) URL"),
    ("providers[0].provider_url", "provider.example", "http or https"),
    ("providers[0].provider_url", "https://user:pass@p.invalid", "credentials"),
    ("providers[0].provider_url", "https://p.invalid?x=1", "query string"),
    ("providers[0].provider_url", "https://p.invalid/#x", "fragment"),
    ("providers[0].models_url", "ftp://p.invalid/models", "http or https"),
    ("providers[0].model_info_url", "https://p.invalid/{model_id}#x", "fragment"),
    ("providers[0].models[0].api_url", "javascript:alert(1)", "http or https"),
    ("providers[0].models[0].api_url", "not-a-url", "http or https"),
    # The provider api_url is a request base, not merely a string: the same
    # absolute-URL grammar model-level api_url uses applies here.
    ("providers[0].api_url", "ftp://p.invalid/v1", "http or https"),
    ("providers[0].api_url", "file:///etc/passwd", "http or https"),
    ("providers[0].api_url", "javascript:alert(1)", "http or https"),
    ("providers[0].api_url", "p.invalid/v1", "http or https"),
    ("providers[0].api_url", "https://user:pass@p.invalid/v1", "credentials"),
    ("providers[0].api_url", "https://p.invalid/v1#frag", "fragment"),
    ("providers[0].api_url", "https://p.invalid/v1\r\nX-Injected: 1",
     "whitespace or control characters"),
]


def _set_models_path(doc: dict, path: str, value) -> None:
    """Assign ``value`` at a ``providers[0]...`` path in a models document."""
    parts = re.findall(r"[^.\[\]]+|\[\d+\]", path)
    node = doc
    for part in parts[:-1]:
        node = node[int(part[1:-1])] if part.startswith("[") else node[part]
    last = parts[-1]
    assert not last.startswith("["), "a URL path never ends in an index"
    node[last] = value


@pytest.mark.parametrize(("path", "value", "rule"), BAD_MODEL_URLS)
def test_optional_models_urls_use_the_one_absolute_url_grammar(path, value, rule):
    doc = _url_models_doc()
    _set_models_path(doc, path, value)
    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_models_config(doc)
    message = str(excinfo.value)
    assert f"models.yaml: {path}" in message, message
    assert rule in message, message


def test_models_urls_may_carry_a_query_but_never_a_fragment():
    doc = _url_models_doc()
    doc["providers"][0]["models_url"] = "https://p.invalid/models?key=abc"
    doc["providers"][0]["model_info_url"] = "https://p.invalid/models/{model_id}?key=abc"
    doc["providers"][0]["models"][0]["api_url"] = "https://p.invalid/v1?key=abc"
    config_validation.validate_models_config(doc)


def test_provider_api_url_is_a_query_bearing_request_base():
    """The provider base keeps a query for the streaming client to preserve.

    Azure-style deployments put the API version in the query. The validator
    must accept that shape (and still refuse a fragment/credentials), because
    ``_build_stream_request`` appends the endpoint to the path before it.
    """
    doc = _url_models_doc()
    doc["providers"][0]["api_url"] = "https://p.invalid/v1?api-version=2024-06-01"
    config_validation.validate_models_config(doc)


BAD_HF_IDS = [
    "",
    "org",
    "org/",
    "/model",
    "org/model/extra",
    "org//model",
    "org/..",
    "../model",
    r"org\model",
    "org/mod el",
    "org/mod\nel",
]


@pytest.mark.parametrize("hf_id", BAD_HF_IDS)
def test_hf_id_is_exactly_one_namespace_and_one_repo_segment(hf_id):
    doc = _url_models_doc()
    doc["providers"][0]["models"][0]["hf_id"] = hf_id
    with pytest.raises(ValueError, match=r"providers\[0\]\.models\[0\]\.hf_id"):
        config_validation.validate_models_config(doc)


def test_hf_id_accepts_an_ordinary_namespace_repo_pair():
    doc = _url_models_doc()
    doc["providers"][0]["models"][0]["hf_id"] = "Qwen/Qwen3-32B"
    config_validation.validate_models_config(doc)


# ── Round 14: the VAPID subject grammar and falsy document roots ────────────

VAPID_ACCEPTED = (
    "mailto:you@example.com",
    "mailto:admin+tag@sub.example.co.uk",
    "mailto:a@localhost",
    "mailto:YOU@EXAMPLE.COM",
    "https://example.com",
    "https://stats.ai4fun.dev",
    "https://localhost",
    "https://127.0.0.1",
    "https://sub-domain.example.com",
)

# Every one of these is refused by ``py_vapid._check_sub`` as well; the
# contract test below executes that claim against the installed package.
VAPID_REJECTED = (
    "",
    "you@example.com",
    "mailto:",
    "mailto:@example.com",
    "mailto:a@b",
    "mailto:a@example..com",
    "https://example.com/path",
    "https://example.com/",
    "https://example.com?x=1",
    "https://example.com#f",
    "https://user:pass@example.com",
    "https://example",
    "https://example.com:8443",
    "https://[::1]",
    "ftp://example.com",
    "javascript:alert(1)",
)

# Our grammar is deliberately stricter than py_vapid's `.+` local part: these
# are refused here even though the consumer's regex would accept some of them.
VAPID_STRICTER_REJECTIONS = (
    "mailto:a b@example.com",
    "mailto:a@@example.com",
    "mailto:a@example.com extra",
    "https://example.com\n",
)


@pytest.mark.parametrize("value", VAPID_ACCEPTED)
def test_vapid_email_accepts_the_consumer_grammar(value):
    config_validation.validate_vapid_email(value)


@pytest.mark.parametrize("value", VAPID_REJECTED + VAPID_STRICTER_REJECTIONS)
def test_vapid_email_rejects_anything_py_vapid_would_refuse(value):
    with pytest.raises(ValueError, match=r"app\.vapid_email"):
        config_validation.validate_vapid_email(value)
    doc = _app_doc()
    doc["app"]["vapid_email"] = value
    with pytest.raises(ValueError, match=r"app\.vapid_email"):
        config_validation.validate_app_config(doc)


def test_vapid_email_contract_with_the_push_consumer():
    """Accepted values sign; rejected values cannot (the silent-push failure)."""
    py_vapid = pytest.importorskip("py_vapid")
    for value in VAPID_ACCEPTED:
        assert py_vapid._check_sub(value) is True, value
    for value in VAPID_REJECTED:
        assert py_vapid._check_sub(value) is False, value


FALSY_ROOTS = (
    ("false\n", "bool"),
    ("0\n", "int"),
    ("[]\n", "list"),
    ('""\n', "str"),
)


@pytest.mark.parametrize(("content", "type_name"), FALSY_ROOTS)
def test_load_yaml_keeps_a_falsy_root_for_the_validator(tmp_path, monkeypatch,
                                                        content, type_name):
    """``safe_load(...) or {}`` turned every falsy root into an empty document.

    For app.yaml/models.yaml that produced the ordinary missing-section error
    (or an empty namespace), and for the optional audits.yaml it silently
    disabled auditing: saving ``false`` looked like "audit: null".
    """
    path = tmp_path / "doc.yaml"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setenv("MW_APP_YAML", str(path))

    loaded = config._load_yaml("app.yaml")
    assert not isinstance(loaded, dict), loaded
    with pytest.raises(ValueError, match=re.escape(
            f"app.yaml: root must be a mapping (got {type_name})")):
        config_validation.validate_app_config(loaded)


@pytest.mark.parametrize("name,env_name,validator", [
    ("models.yaml", "MW_MODELS_YAML", "validate_models_config"),
    ("audits.yaml", "MW_AUDITS_YAML", "validate_audits_config"),
])
@pytest.mark.parametrize(("content", "type_name"), FALSY_ROOTS)
def test_every_optional_document_rejects_a_falsy_root(
        tmp_path, monkeypatch, name, env_name, validator, content, type_name):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    monkeypatch.setenv(env_name, str(path))

    loaded = config._load_yaml(name)
    with pytest.raises(ValueError, match=re.escape(
            f"{name}: root must be a mapping (got {type_name})")):
        getattr(config_validation, validator)(loaded)


def test_only_an_empty_file_maps_to_an_empty_document(tmp_path, monkeypatch):
    path = tmp_path / "audits.yaml"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("MW_AUDITS_YAML", str(path))
    assert config._load_yaml("audits.yaml") == {}

    path.write_text("audit: null\n", encoding="utf-8")
    assert config._load_yaml("audits.yaml") == {"audit": None}
    assert config_validation.validate_audits_config({"audit": None}) == {}
