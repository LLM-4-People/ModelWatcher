"""One owner for a `models.yaml` metadata fact.

`model_info` / `model_info_cache` are the **observation store** (provider API,
HuggingFace, probe). `models.registry_metadata_overrides()` is the sole
authority for an explicit config value, applied last by
`stats.build_model_info_summary()` / `build_model_info_detail()`. These tests
pin the contract from both ends: a declaration cannot be contradicted by a
probe, adding one is live without a metadata write, removing one reveals the
observation underneath, and every write reports the row it actually stored.
"""

import asyncio
import copy

import pytest

import backend.state as st
from backend import model_info, models, stats


def _install_registry(doc: dict) -> None:
    st.models_cfg.clear()
    st.models_cfg.update(copy.deepcopy(doc))
    registry = models.build_model_registry()
    st.model_registry.clear()
    st.model_registry.extend(registry)
    models._rebuild_registry_index()
    models._rebuild_provider_index()


def _reload_observation_cache(db_mod) -> None:
    """Mirror a process restart: the cache is rebuilt from the durable rows."""
    loaded = db_mod.load_all_model_info()
    st.model_info_cache.clear()
    st.model_info_cache.update(loaded)


@pytest.fixture
def registry_snapshot():
    saved_cfg = copy.deepcopy(st.models_cfg)
    saved_registry = copy.deepcopy(st.model_registry)
    saved_info = copy.deepcopy(st.model_info_cache)
    saved_models = copy.deepcopy(st.model_cache)
    try:
        yield
    finally:
        st.models_cfg.clear()
        st.models_cfg.update(saved_cfg)
        st.model_registry.clear()
        st.model_registry.extend(saved_registry)
        st.model_info_cache.clear()
        st.model_info_cache.update(saved_info)
        st.model_cache.clear()
        st.model_cache.update(saved_models)
        models._rebuild_registry_index()
        models._rebuild_provider_index()


def _doc(model_extra: dict | None = None) -> dict:
    model = {"id": "m"}
    model.update(model_extra or {})
    return {"providers": [{
        "name": "P",
        "api_url": "https://p.invalid/v1",
        "models": [model],
    }]}


# ── (a) a declared capability beats a probe observation, both directions ────


@pytest.mark.parametrize("field", sorted(stats._PROBE_BOOL_FIELDS))
@pytest.mark.parametrize("declared", [False, True], ids=["declared-false", "declared-true"])
def test_a_declared_capability_is_the_effective_value_everywhere(
    fresh_db, registry_snapshot, field, declared,
):
    """The inverse of the "prose does not clear declared tools" test.

    A positive probe against a declared `false` (and a negative probe against a
    declared `true`) must not reach the stored row, the cache, the summary, or
    the detail. Pre-fix the writer persisted the declaration (or re-asserted it)
    instead of refusing the key, and the read merge applied probe booleans after
    the declaration, so both API shapes published the observation.
    """
    key = "P::m"
    observed = 1 if declared else 0
    probe_value = not declared

    # The row the pre-upgrade sync left behind: the operator's chosen value.
    fresh_db.update_model_info(key, {field: observed, "description": "observed"},
                               overwrite=True)
    _install_registry(_doc({field: declared}))
    _reload_observation_cache(fresh_db)
    # The probe observation as the runtime caches it (stats reads this slot).
    st.model_cache[key] = {"last_probe_result": {field: probe_value, "success": True}}

    # The probe writer path: an authoritative write of the opposite observation.
    # (The scheduler reaches this through model_info.write_model_info, which
    # additionally mirrors the stored row; test_the_probe_writer_mirrors_the_
    # stored_row covers that layer.)
    fresh_db.update_model_info(key, {field: probe_value}, overwrite=True)

    row = fresh_db.load_all_model_info()[key]
    assert bool(row[field]) is declared, row
    assert bool(st.model_info_cache[key][field]) is declared, st.model_info_cache[key]
    summary = stats.build_model_info_summary()[key]
    assert summary[field] is declared, summary
    detail = stats.build_model_info_detail(key)
    assert detail[field] is declared, detail


# ── (b) an override is live on add and reveals the observation on remove ────


@pytest.mark.parametrize(
    ("field", "observation", "override"),
    [("context_window", 555, 1234), ("input_price", 5.5, 9.9)],
)
def test_adding_then_removing_an_override_is_live_and_reveals_the_observation(
    fresh_db, registry_snapshot, field, observation, override,
):
    """Removing an override used to leave the copied value served forever.

    The declaration must not be persisted (so a removed one cannot linger), and
    it must be applied by the read projection (so adding one is live without
    waiting for a metadata write or a restart).
    """
    key = "P::m"
    fresh_db.update_model_info(key, {field: observation, "description": "observed"},
                               overwrite=True)
    _reload_observation_cache(fresh_db)

    _install_registry(_doc())
    fresh_db.batch_sync_registry(list(st.model_registry), st.models_cfg["providers"])
    _reload_observation_cache(fresh_db)
    assert stats.build_model_info_detail(key)[field] == observation

    # Add the override: live immediately, and absent from the observation row.
    _install_registry(_doc({field: override}))
    fresh_db.batch_sync_registry(list(st.model_registry), st.models_cfg["providers"])
    _reload_observation_cache(fresh_db)
    stored = fresh_db.load_all_model_info()[key]
    assert stored.get(field) == observation, stored
    summary = stats.build_model_info_summary()[key]
    assert summary.get(field) == override, summary
    assert stats.build_model_info_detail(key)[field] == override

    # Remove it: the override disappears and the observation is served again.
    _install_registry(_doc())
    fresh_db.batch_sync_registry(list(st.model_registry), st.models_cfg["providers"])
    _reload_observation_cache(fresh_db)
    summary_entry = stats.build_model_info_summary().get(key, {})
    detail = stats.build_model_info_detail(key)
    assert summary_entry.get(field) != override, summary_entry
    assert detail.get(field) != override, detail
    assert detail[field] == observation, detail
    assert fresh_db.load_all_model_info()[key][field] == observation


# ── (c) a write returns the row it stored, not the payload it attempted ─────


def test_a_fill_only_write_returns_the_stored_row(fresh_db):
    """`db.update_model_info` is the persistence contract R8-02 got wrong.

    A fill-only write reports the value the COALESCE kept. Comparing the return
    value with the row must ignore `last_fetched_at` and coerce the bool columns
    SQLite stores as 0/1.
    """
    key = "P::m"
    fresh_db.update_model_info(
        key, {"context_window": 100, "supports_vision": 1, "description": "first"},
        overwrite=True,
    )
    attempted = {"context_window": 200, "supports_vision": True, "description": "second"}
    returned = fresh_db.update_model_info(key, attempted, overwrite=False)
    stored = fresh_db.load_all_model_info()[key]

    assert returned is not None
    for field in attempted:
        if field in st.MODEL_INFO_BOOL_FIELDS:
            assert bool(returned[field]) == bool(stored[field]), (field, returned, stored)
        else:
            assert returned[field] == stored[field], (field, returned, stored)
    assert returned["context_window"] == 100
    assert returned["description"] == "first"

    # The cache mirrors that returned row, so /api/model-info cannot advertise
    # the 200 the database rejected.
    st.model_info_cache.clear()
    st.model_info_cache.update(fresh_db.load_all_model_info())
    asyncio.run(model_info._write_model_info_guarded(
        key, {"context_window": 200, "supports_vision": True}, overwrite=False))
    assert st.model_info_cache[key]["context_window"] == 100
    assert st.model_info_cache[key]["description"] == "first"
    assert bool(st.model_info_cache[key]["supports_vision"]) is True


# ── (d) the HF placeholder replacement is a real replacement ────────────────


def test_a_placeholder_description_is_replaced_in_the_observation_store(fresh_db):
    """The caller owns the replacement intent, and a fill-only write must say so.

    `_share_hf_descriptions` deliberately replaces the HuggingFace placeholder
    with a borrowed real description. That write is fill-only, so without a
    bounded `force` field set the COALESCE keeps the placeholder in SQLite while
    the cache (pre-fix) advertised the replacement. A short but real description
    is not replaced: the rule is placeholder-or-empty, not a length ratio.
    """
    long_desc = "GLM-5.1 is a large bilingual language model. " * 4
    placeholder = "\U0001F4D6 Check out the model card for details."
    seeds = {
        "P::base": long_desc,
        "Q::m": placeholder,
        "R::m": "A real short description.",
    }
    for key, desc in seeds.items():
        st.model_info_cache[key] = {"description": desc, "provider": key.split("::")[0], "model_id": "m"}
        # The rows a completed metadata pass leaves behind; the replacement
        # below must overwrite an existing non-NULL column to be real.
        fresh_db.update_model_info(key, {"description": desc}, overwrite=True)
    entries = [{"id": key, "model_id": "m"} for key in seeds]
    try:
        shared = asyncio.run(model_info._share_hf_descriptions(entries))
        assert shared == 1
        stored = fresh_db.load_all_model_info()
        assert stored["Q::m"]["description"] == long_desc
        assert st.model_info_cache["Q::m"]["description"] == long_desc
        # The short real description was left untouched (no write at all).
        assert stored["R::m"]["description"] == "A real short description."
    finally:
        for key in seeds:
            st.model_info_cache.pop(key, None)


# ── a bounded `force` set never reopens the registry-owned path ─────────────


def test_a_forced_write_cannot_reopen_the_registry_owned_path(fresh_db, registry_snapshot):
    """`force` exists for the HF placeholder, not to override configuration.

    A caller that names a registry-owned field in `force` still gets nothing
    written: the override path stays closed to every writer.
    """
    key = "P::m"
    fresh_db.update_model_info(key, {"supports_vision": 0}, overwrite=True)
    _install_registry(_doc({"supports_vision": False}))
    returned = fresh_db.update_model_info(
        key, {"supports_vision": True}, overwrite=False, force=("supports_vision",))
    assert returned is None
    assert fresh_db.load_all_model_info()[key]["supports_vision"] == 0


# ── (f) display_name is a prefix column, never a duplicate ──────────────────


def test_update_model_info_never_lists_display_name_twice(fresh_db):
    """A duplicate column is accepted by SQLite and hides which value wins.

    `display_name` is in `MODEL_INFO_FIELDS`, so a caller that passes it used to
    put it in both the fixed prefix and the dynamic column list. SQLite accepts
    the duplicate, which turns the SQL builder into another "returned !=
    applied" trap for the first caller that hits it.
    """
    statements = []

    def trace(sql):
        if "INSERT INTO model_info" in sql:
            statements.append(sql)

    fresh_db._write_conn.set_trace_callback(trace)
    try:
        returned = fresh_db.update_model_info(
            "P::m", {"display_name": "New Name", "context_window": 123}, overwrite=True)
    finally:
        fresh_db._write_conn.set_trace_callback(None)

    assert statements, "the model_info insert was not traced"
    for sql in statements:
        column_list = sql.split("(", 1)[1].split(")", 1)[0]
        names = [name.strip() for name in column_list.split(",")]
        assert names.count("display_name") == 1, sql
    assert returned["display_name"] == "New Name"
    assert returned["context_window"] == 123
    stored = fresh_db.load_all_model_info()["P::m"]
    assert stored["display_name"] == "New Name"
    assert stored["context_window"] == 123
