"""Publication contract for the /api/providers and /api/model-info caches.

Both routes rebuild a body in memory and then publish ``data``/``etag``/``raw``
plus the ``dirty`` flag. That publication used to happen outside
``state.RESPONSE_CACHE_LOCK``, so an invalidator could land between the version
read and the dirty store and be overwritten. These cases pin the locked
publication, the served pair's parity with the cached identity body, and
cross-thread invalidation during repeated rebuilds.
"""
from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from backend.main import app

PROVIDERS_BODY = {"P": {"models": [], "api_url": "https://p.example/v1",
                        "logo": None, "title": None}}
MODEL_INFO_BODY = {"P::a": {"supports_tools": True, "supports_vision": False}}

CASES = [
    pytest.param("providers", "/api/providers", PROVIDERS_BODY, id="providers"),
    pytest.param("model_info", "/api/model-info", MODEL_INFO_BODY, id="model-info"),
]
IDENTITY = {"Accept-Encoding": "identity"}


def _invalidator(case: str):
    from backend import state as st

    return (st.invalidate_providers_cache if case == "providers"
            else st.invalidate_model_info_response_cache)


def _install(monkeypatch, case: str, cache: dict) -> None:
    """Point the route and its cache at the test builder/cache."""
    from backend import routes
    from backend import state as st

    if case == "providers":
        monkeypatch.setattr(routes, "get_providers_grouped",
                            lambda *args, **kwargs: PROVIDERS_BODY)
        monkeypatch.setattr(st, "providers_cache", cache)
    else:
        monkeypatch.setattr(routes, "build_model_info_summary",
                            lambda *args, **kwargs: MODEL_INFO_BODY)
        monkeypatch.setattr(st, "model_info_response_cache", cache)


def _dirty_cache(version: int = 7) -> dict:
    from backend import state as st

    cache = st.response_cache()
    cache.update({"data": None, "dirty": True, "version": version})
    return cache


class _InvalidatingCache(dict):
    """A publication that triggers the cache's invalidator inside ``update``.

    ``update`` is the publisher's multi-field assignment, so the invalidation
    lands after the body fields are in place and before the route derives
    ``dirty`` - the window the shared lock now covers.
    """

    def __init__(self, source: dict, invalidate):
        super().__init__(source)
        self.invalidate = invalidate
        self.fired = False

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        if not self.fired:
            self.fired = True
            self.invalidate()


@pytest.mark.parametrize("case,path,body", CASES)
def test_publication_keeps_an_invalidation_that_lands_inside_it(
        monkeypatch, case, path, body):
    from backend import state as st

    cache = _InvalidatingCache(_dirty_cache(), _invalidator(case))
    _install(monkeypatch, case, cache)

    response = TestClient(app).get(path, headers=IDENTITY)

    assert response.status_code == 200
    assert cache.fired is True, "the interposed invalidation must have run"
    assert cache["version"] == 8, "the invalidation must have landed"
    assert cache["dirty"] is True, (
        "an invalidation inside the publication must survive the dirty derivation"
    )
    assert json.loads(response.content) == body
    with st.RESPONSE_CACHE_LOCK:
        assert response.content == cache["raw"]
        assert response.headers["etag"] == cache["etag"]


@pytest.mark.parametrize("case,path,body", CASES)
def test_served_etag_matches_the_published_identity_body(monkeypatch, case, path, body):
    from backend import state as st
    from backend.http_utils import compute_etag

    cache = _dirty_cache()
    _install(monkeypatch, case, cache)

    response = TestClient(app).get(path, headers=IDENTITY)

    assert response.status_code == 200
    with st.RESPONSE_CACHE_LOCK:
        raw, etag = cache["raw"], cache["etag"]
        assert cache["dirty"] is False
    assert response.content == raw
    assert response.headers["etag"] == etag == compute_etag(raw)
    assert json.loads(raw) == body


@pytest.mark.parametrize("case,path,body", CASES)
def test_concurrent_invalidations_stay_visible(monkeypatch, case, path, body):
    """Rebuilds under writer pressure never serve a mixed pair or hide a bump."""
    from backend import state as st

    cache = _dirty_cache()
    _install(monkeypatch, case, cache)
    invalidate = _invalidator(case)
    stop = threading.Event()

    def writer():
        # The stop Event is the synchronizer; the 1 ms pause only paces the
        # invalidator so a free-running loop cannot starve the request thread
        # of the (unfair) lock and turn this into a wall-clock test.
        while not stop.is_set():
            invalidate()
            time.sleep(0.001)

    threads = [threading.Thread(target=writer, daemon=True) for _ in range(2)]
    client = TestClient(app)
    deadline = time.monotonic() + 20
    last_version = cache["version"]
    try:
        for thread in threads:
            thread.start()
        for _ in range(20):
            assert time.monotonic() < deadline, "the request loop exceeded its bound"
            response = client.get(path, headers=IDENTITY)
            assert response.status_code == 200
            with st.RESPONSE_CACHE_LOCK:
                raw, etag = cache["raw"], cache["etag"]
                last_version = cache["version"]
            assert response.content == raw
            assert response.headers["etag"] == etag
    finally:
        stop.set()
        for thread in threads:
            thread.join(5)
    assert not any(thread.is_alive() for thread in threads), "writers must stop"

    with st.RESPONSE_CACHE_LOCK:
        final_version, final_dirty = cache["version"], cache["dirty"]
    assert final_version > 7, "the writers must have invalidated"
    if final_version != last_version:
        assert final_dirty is True, (
            "an invalidation that landed after the last publication must stay visible"
        )
