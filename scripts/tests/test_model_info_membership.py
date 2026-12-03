"""The registry owns /api/model-info membership, not the metadata store.

``metrics.purge_removed_models: false`` deliberately keeps a removed model's
durable rows, so ``db.load_all_model_info()`` can return a key the registry no
longer contains. Startup used to load every row into ``model_info_cache``, and
the summary/detail projections iterated that cache, so
``GET /api/model-info`` republished a model that ``/api/providers`` and
``/api/metrics`` no longer serve. The startup load is now bounded to the
registry, the summary iterates the registry, and the detail returns ``None``
for an unregistered key (the route's existing 404). The durable row is *not*
deleted: retention of the store and membership of the API are separate facts.
"""
import asyncio

from fastapi.testclient import TestClient

from backend import db, main, stats
from backend import state as st
from backend.config import reload_config

ORPHAN = "Removed::gone"


def _seed(key: str, **fields) -> None:
    """Write an observation row exactly as the metadata fetch path stores one."""
    provider, model_id = key.split("::", 1)
    db.update_model_info(
        key,
        {"provider": provider, "model_id": model_id, **fields},
        overwrite=True,
    )


def _registered_keys() -> list[str]:
    return [entry["id"] for entry in st.model_registry]


def test_startup_bounds_model_info_cache_to_the_registry(tmp_path, monkeypatch):
    """A retained row for a removed model reaches neither cache nor API."""
    reload_config()
    registered_key = _registered_keys()[0]
    # ``_startup`` calls ``db.init()`` with no argument; point that at this
    # test's file so the seeded rows and the startup load share one store and
    # the session-wide data directory is untouched.
    dbfile = tmp_path / "membership.db"
    db.close()
    db.init(dbfile)
    monkeypatch.setattr(db, "SQLITE_PATH", dbfile)
    _seed(registered_key, description="registered observation", context_window=8192)
    _seed(ORPHAN, description="orphan observation", context_window=4096)

    async def scenario():
        await main._startup()
        try:
            # Startup loaded the registered row and skipped the retained one.
            assert registered_key in st.model_info_cache
            assert ORPHAN not in st.model_info_cache

            summary = stats.build_model_info_summary()
            assert summary[registered_key]["context_window"] == 8192
            assert ORPHAN not in summary
            assert stats.build_model_info_detail(ORPHAN) is None

            detail = stats.build_model_info_detail(registered_key)
            assert detail["description"] == "registered observation", detail
            assert detail["context_window"] == 8192, detail

            # Membership, not cached data, is the gate: a stale probe slot for
            # the removed key cannot resurrect it in either shape.
            st.model_cache[ORPHAN] = {
                "last_probe_result": {"success": True, "supports_tools": True},
            }
            assert ORPHAN not in stats.build_model_info_summary()
            assert stats.build_model_info_detail(ORPHAN) is None

            # The fix is a projection, never a deletion: the durable row the
            # default retention policy kept is still there for a future config
            # that names the model again.
            stored = db.load_all_model_info()
            assert stored[ORPHAN]["description"] == "orphan observation", stored
            assert stored[registered_key]["description"] == "registered observation", stored
        finally:
            await main._shutdown()

    asyncio.run(scenario())


def test_projection_refuses_an_unregistered_cache_entry():
    """The same gate holds without a restart: the cache is not membership."""
    reload_config()
    registered_key, probe_only_key = _registered_keys()[:2]
    st.model_info_cache[registered_key] = {"context_window": 4096}
    st.model_info_cache[ORPHAN] = {"context_window": 1}

    summary = stats.build_model_info_summary()
    assert registered_key in summary, summary
    assert ORPHAN not in summary, summary
    assert stats.build_model_info_detail(registered_key)["context_window"] == 4096
    assert stats.build_model_info_detail(ORPHAN) is None

    # The route already maps a None detail to 404; the gate makes it reachable.
    response = TestClient(main.app).get("/api/model-info", params={"model": ORPHAN})
    assert response.status_code == 404, response.text
    assert response.json() == {"error": "Model not found"}

    # A registered model with only a probe observation (no model_info row)
    # still appears in both API shapes.
    st.model_info_cache.pop(probe_only_key, None)
    st.model_cache[probe_only_key] = {
        "last_probe_result": {
            "success": True, "supports_tools": True, "served_by": "vllm",
        },
    }
    summary = stats.build_model_info_summary()
    assert summary[probe_only_key]["supports_tools"] is True, summary
    assert summary[probe_only_key]["served_by"] == "vllm", summary
    detail = stats.build_model_info_detail(probe_only_key)
    assert detail["supports_tools"] is True, detail
