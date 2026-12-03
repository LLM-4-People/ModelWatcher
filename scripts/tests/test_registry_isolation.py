"""Ordered guard: a test's fake registry entry cannot outlive its test.

The pair must run in this order inside this module. The first registers a fake
model through the shared helper; ``conftest.restore_shared_state`` must put
both ``state.model_registry`` and the index derived from it
(``models._registry_by_id``) back, or the second test - and every later module -
observes a model no config declares. Removing either restore from conftest
makes the second test fail.
"""

from _registry_fixtures import register_models

from backend import models
from backend import state as st

_FAKE = "RegistryGuard::fake-model"


def test_registers_a_fake_registry_member():
    register_models(_FAKE)

    assert _FAKE in {entry["id"] for entry in st.model_registry}
    assert models._registry_by_id[_FAKE]["model_id"] == "fake-model"


def test_next_test_sees_no_derived_registry_state():
    registry_ids = {entry["id"] for entry in st.model_registry}

    assert _FAKE not in registry_ids
    assert _FAKE not in models._registry_by_id
    assert set(models._registry_by_id) == registry_ids
