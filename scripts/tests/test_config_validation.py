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
import re
from pathlib import Path

import pytest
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
            model_keys = {key for key in body if key != "providers"}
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
