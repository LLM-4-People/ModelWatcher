"""Shared registry fixture for tests that need a fake model to be a member.

``stats.build_model_info_summary()``/``build_model_info_detail()`` take API
membership from ``state.model_registry``, and the declared-metadata authority
(``models.registry_metadata_overrides()``) reads ``models._registry_by_id``, the
index derived from it: a ``model_info_cache``/``model_cache`` row for a model
absent from ``models.yaml`` is not published. A test that seeds such a row
appends the minimal registry entry through ``register_models()``.

``conftest.restore_shared_state`` snapshots and restores both the registry and
the index after every test, so no module-local cleanup fixture is needed.

Not a test module: pytest ignores it because the name does not start with
``test_``.
"""

from backend import models
from backend import state as st


def register_models(*keys: str) -> None:
    """Append a minimal registry entry for each unregistered model key.

    The index is rebuilt through the production owner after the append, so a
    caller cannot leave a registry member that ``get_provider_for()`` and the
    declared-metadata overlay cannot resolve.
    """
    known = {entry.get("id") for entry in st.model_registry}
    for key in keys:
        if key in known:
            continue
        provider, model_id = key.split("::", 1)
        st.model_registry.append({
            "id": key,
            "provider": provider,
            "model_id": model_id,
            "name": model_id,
        })
        known.add(key)
    models._rebuild_registry_index()
