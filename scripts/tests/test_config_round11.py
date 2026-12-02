"""Round-11 configuration contracts: budgets, capacity keys, and the hot-add path.

The audit findings covered here:

* R6-1: the per-model history ceiling was never multiplied by the registry, so
  a valid 300-model document could hold ~459 MB of history against a 512 MB
  container. ``validate_history_budget`` rejects that product at load.
* R6-2: ``server.max_connections`` was one count for two populations, and an
  idle WebSocket measured ~31 KB of RSS. The WS caps are separate required
  keys, mapped to the runtime fields the WS manager consumes.
* R8-09: ``c.recent_history_max_records`` was assigned and read by nothing. The
  gate below catches the next dead runtime field.
* R4-1 (server half): a hot-added model must have a ``model_cache`` entry
  before its first test, or ``/api/metrics`` and ``/api/providers`` disagree;
  a removed model must leave ``model_info_cache`` too.
* R5-4: an ``OverflowError`` is a rejected save, not a consumed watcher restart.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import re
from pathlib import Path

import pytest

import backend.state as st
from backend import config, config_validation

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"


def _app_doc() -> dict:
    return copy.deepcopy(config._load_yaml("app.yaml"))


def _models_doc(count: int) -> dict:
    return {
        "providers": [{
            "name": "P",
            "api_url": "https://p.invalid/v1",
            "models": [{"id": f"m{index}"} for index in range(count)],
        }],
    }


def _patched(doc: dict, patch: dict) -> dict:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(doc.get(key), dict):
            _patched(doc[key], value)
        else:
            doc[key] = value
    return doc


# ── R6-1: the budget is the registry product, rejected at load ─────────────


def test_history_budget_rejects_one_model_past_the_product():
    from backend.state import history_cap

    doc = _app_doc()
    doc["metrics"]["recent_history_memory_budget_mb"] = 16
    metrics, testing = doc["metrics"], doc["testing"]
    cap = history_cap(
        config_validation.parse_duration(metrics["recent_history"]),
        testing["health_check"]["interval"],
        testing["benchmark"]["interval"],
        testing["health_check"]["enabled"],
    )
    fits = (16 * 1024 * 1024) // (cap * config_validation._HISTORY_RECORD_BYTES)
    config_validation.validate_history_budget(doc, _models_doc(fits))

    with pytest.raises(ValueError, match=r"recent_history_memory_budget_mb") as excinfo:
        config_validation.validate_history_budget(doc, _models_doc(fits + 1))
    message = str(excinfo.value)
    assert f"{fits + 1} models" in message
    assert f"{cap} records" in message
    assert f"{config_validation._HISTORY_RECORD_BYTES} B/record" in message
    assert "MB" in message


def test_the_budget_is_required_and_at_least_16_mb():
    doc = _app_doc()
    doc["metrics"].pop("recent_history_memory_budget_mb")
    with pytest.raises(ValueError, match=r"metrics\.recent_history_memory_budget_mb is required"):
        config_validation.validate_app_config(doc)

    doc = _app_doc()
    doc["metrics"]["recent_history_memory_budget_mb"] = 15
    with pytest.raises(ValueError, match=r"metrics\.recent_history_memory_budget_mb must be >= 16"):
        config_validation.validate_app_config(doc)


def test_reload_rejects_a_registry_over_the_budget_before_any_mutation(monkeypatch):
    doc = _app_doc()
    doc["metrics"]["recent_history_memory_budget_mb"] = 16
    # The stagger check runs first; this test isolates the registry budget.
    doc["testing"]["benchmark"]["stagger"] = False
    real_load = config._load_yaml

    def fake_load(name, *, required=True):
        if name == "models.yaml":
            return _models_doc(1000)
        if name == "app.yaml":
            return copy.deepcopy(doc)
        return real_load(name, required=required)

    monkeypatch.setattr(config, "_load_yaml", fake_load)
    before_c = copy.deepcopy(st.c.__dict__)
    with pytest.raises(ValueError, match=r"recent_history_memory_budget_mb") as excinfo:
        config.reload_config()

    assert "1000 models" in str(excinfo.value)
    assert st.c.__dict__ == before_c


# ── R6-2: WebSocket capacity keys are separate from the HTTP cap ───────────


@pytest.mark.parametrize("key", ["max_connections", "max_connections_per_ip"])
def test_websocket_capacity_keys_are_required(key):
    doc = _app_doc()
    doc["websocket"].pop(key)
    with pytest.raises(ValueError, match=rf"websocket\.{key} is required"):
        config_validation.validate_app_config(doc)


@pytest.mark.parametrize("key", ["max_connections", "max_connections_per_ip"])
def test_websocket_capacity_keys_are_positive_integers(key):
    doc = _app_doc()
    doc["websocket"][key] = 0
    with pytest.raises(ValueError, match=rf"websocket\.{key} must be >= 1"):
        config_validation.validate_app_config(doc)


def test_per_ip_capacity_cannot_exceed_the_global_ws_cap():
    doc = _app_doc()
    doc["websocket"]["max_connections"] = 10
    doc["websocket"]["max_connections_per_ip"] = 11
    with pytest.raises(ValueError, match=r"max_connections_per_ip must be <= websocket\.max_connections"):
        config_validation.validate_app_config(doc)


def test_websocket_capacity_keys_land_on_the_runtime_namespace():
    config.reload_config()
    doc = _app_doc()
    assert st.c.ws_max_connections == doc["websocket"]["max_connections"]
    assert st.c.ws_max_connections_per_ip == doc["websocket"]["max_connections_per_ip"]
    # The HTTP cap keeps its own owner; the WS values do not replace it.
    assert st.c.max_connections == doc["server"]["max_connections"]


# ── R8-09: no dead runtime field ───────────────────────────────────────────


def test_every_runtime_c_assignment_has_a_backend_reader():
    source = (BACKEND / "config.py").read_text(encoding="utf-8")
    assigned = re.findall(r"^\s*c\.([a-z_][a-z0-9_]*)\s*=", source, re.MULTILINE)
    assert assigned, "the assignment scan found no c.<name> lines"

    readers = {
        path.name: path.read_text(encoding="utf-8")
        for path in BACKEND.glob("*.py")
        if path.name != "config.py"
    }
    dead = []
    for name in assigned:
        pattern = re.compile(rf"\bc\.{re.escape(name)}\b")
        if not any(pattern.search(text) for text in readers.values()):
            dead.append(name)
    assert not dead, (
        "runtime config assigned but never read outside config.py: "
        f"{sorted(dead)} - delete the assignment or add its consumer in the same change"
    )


# ── R4-1 server half: hot add/remove keeps both registries agreeing ────────


def test_hot_add_creates_the_metrics_entry_and_hot_remove_prunes_model_info(
        fresh_db, monkeypatch):
    from backend.metrics import ensure_model
    from backend.stats import build_summary_response

    config.reload_config()
    old_key = st.model_registry[0]["id"]
    saved_info_cache = dict(st.model_info_cache)
    saved_model_cache = dict(st.model_cache)
    st.model_info_cache[old_key] = {"context_window": 1234}
    # Seed the pre-reload cache exactly as a running server holds it.
    ensure_model(old_key)

    hot_models = _models_doc(1)
    hot_models["providers"][0]["name"] = "Alpha"
    hot_models["providers"][0]["models"][0]["id"] = "hot"
    real_load = config._load_yaml

    def fake_load(name, *, required=True):
        if name == "models.yaml":
            return copy.deepcopy(hot_models)
        return real_load(name, required=required)

    async def no_metadata_fetch(keys):
        return None

    import backend.model_info as model_info
    monkeypatch.setattr(model_info, "fetch_model_info_for_keys", no_metadata_fetch)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(config, "_load_yaml", fake_load)
            result = config.reload_config()
        ok = asyncio.run(config.apply_db_changes(result))

        assert ok is True
        # /api/providers publishes the model immediately; /api/metrics must too.
        assert old_key in result["removed"]
        assert "Alpha::hot" in st.model_cache
        assert "Alpha::hot" in build_summary_response()
        # The removed model's metadata must not outlive it in /api/model-info.
        assert old_key not in st.model_info_cache
    finally:
        config.reload_config()
        st.model_info_cache.clear()
        st.model_info_cache.update(saved_info_cache)
        st.model_cache.clear()
        st.model_cache.update(saved_model_cache)


# ── Validation order: auto_archive follows stalls and precedes server ──────


def test_validation_order_reports_auto_archive_before_server():
    """The documented order is the executed order (A3): both invalid -> auto_archive."""
    doc = _app_doc()
    doc["auto_archive"]["enabled"] = "yes"
    doc["server"]["max_connections"] = 0
    with pytest.raises(ValueError, match=r"auto_archive\.enabled must be true or false"):
        config_validation.validate_app_config(doc)


# ── R5-4: an arithmetic overflow is a rejected save, not a crash ───────────


def test_watcher_rejects_an_overflowing_save_and_keeps_watching(monkeypatch, caplog):
    async def fake_awatch(*_args, **_kwargs):
        yield {(1, "config/app.yaml")}
        await asyncio.sleep(30)

    def overflowing_reload(**_kwargs):
        raise OverflowError("int too large to convert to float")

    monkeypatch.setattr(config, "awatch", fake_awatch)
    monkeypatch.setattr(config, "reload_config", overflowing_reload)

    async def run():
        task = asyncio.create_task(config.config_watcher())
        await asyncio.sleep(0.2)
        assert not task.done(), "the watcher exited instead of rejecting one save"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        asyncio.run(run())

    messages = [record.getMessage() for record in caplog.records]
    assert any("invalid config hot-reload rejected" in message for message in messages), messages
    assert not any("Config watcher crashed" in message for message in messages), messages
