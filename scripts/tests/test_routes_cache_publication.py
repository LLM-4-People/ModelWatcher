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


# ── Filtered /api/metrics bodies are labelled with the generation they were
#    built from, never with a version read after an invalidation ──────────────
#
# The filtered branch used to read ``dirty`` and then, in a separate statement,
# ``version``. A writer invalidating between those reads made the (still old)
# cached body get filed under the new version, so the following rebuild
# published that same version and ``_observe_metrics_version`` never dropped the
# entry: every later filtered poll served the pre-write body until the next
# invalidation. The two cases below interpose the write at those two boundaries.

FILTER_URL = "/api/metrics?providers=P"
FILTER_CACHE_KEY = (("P",), ("P",), False, False)


def _metrics_body(extra: str | None) -> dict:
    body = {
        "providers": {"P": {"models": [{"id": "P::m1"}], "api_url": None,
                            "logo": None, "title": None},
                      "Q": {"models": [{"id": "Q::q1"}], "api_url": None,
                            "logo": None, "title": None},
                      "R": {"models": [{"id": "R::r1"}], "api_url": None,
                            "logo": None, "title": None}},
        "P::m1": {"id": "P::m1", "provider": "P", "model_id": "m1"},
        "Q::q1": {"id": "Q::q1", "provider": "Q", "model_id": "q1"},
        "R::r1": {"id": "R::r1", "provider": "R", "model_id": "r1"},
    }
    if extra is not None:
        body["providers"]["P"]["models"].append({"id": extra})
        body[extra] = {"id": extra, "provider": "P", "model_id": extra.split("::")[1]}
    return body


class _InvalidateOnVersionRead(dict):
    """A cache whose version read lands a writer's invalidation first.

    ``arm()`` makes the next read of ``version`` behave exactly like a writer
    that ran between the filtered branch's dirty check and its version read:
    the invalidation is complete before the value is returned.
    """

    def __init__(self, source: dict, invalidate):
        super().__init__(source)
        self.invalidate = invalidate
        self._armed = False

    def arm(self) -> None:
        self._armed = True

    def get(self, key, default=None):
        if key == "version" and self._armed:
            self._armed = False
            self.invalidate()
        return super().get(key, default)


def _install_metrics(monkeypatch) -> tuple[dict, dict, TestClient]:
    from backend import routes
    from backend import state as st

    cache = _InvalidateOnVersionRead(st.response_cache(), st.invalidate_metrics_cache)
    monkeypatch.setattr(st, "metrics_cache", cache)
    monkeypatch.setattr(routes, "_filtered_metrics_cache", {})
    monkeypatch.setattr(routes, "_filtered_metrics_version", -1)
    source = {"extra": None}
    monkeypatch.setattr(routes, "build_summary_response",
                        lambda **kwargs: _metrics_body(source["extra"]))
    return cache, source, TestClient(app)


def test_filtered_poll_after_a_rebuild_cannot_serve_the_pre_write_body(monkeypatch):
    from backend import state as st

    cache, source, client = _install_metrics(monkeypatch)

    first = client.get(FILTER_URL, headers=IDENTITY)
    assert first.status_code == 200
    assert "P::m2" not in json.loads(first.content)

    # A result write lands: the source gains a model, and the invalidation is
    # placed between the route's dirty check and its version read.
    source["extra"] = "P::m2"
    cache.arm()
    second = client.get(FILTER_URL, headers=IDENTITY)
    assert second.status_code == 200

    # The rebuild below publishes the version the racy request mis-filed the
    # pre-write body under. The entry must not be servable after it.
    third = client.get(FILTER_URL, headers=IDENTITY)
    assert third.status_code == 200
    assert "P::m2" in json.loads(third.content), (
        "a filtered body built before the invalidation was served after the "
        "rebuild that published its version"
    )
    with st.RESPONSE_CACHE_LOCK:
        assert cache["dirty"] is False


def test_invalidation_during_filtering_is_not_stored_under_the_old_version(monkeypatch):
    """A write that lands while the filtered body is being built must not be filed."""
    from backend import routes
    from backend import state as st

    cache, _source, client = _install_metrics(monkeypatch)
    assert client.get(FILTER_URL, headers=IDENTITY).status_code == 200
    assert FILTER_CACHE_KEY in routes._filtered_metrics_cache

    real_etag = routes.compute_etag
    # A second filter shape misses the memo, so this request builds and stores
    # its own entry. The write lands at the serialisation boundary.
    second_key = (("P", "Q"), ("P", "Q"), False, False)

    def etag_after_invalidation(body):
        # The version was read; the write lands before the entry is stored.
        st.invalidate_metrics_cache()
        return real_etag(body)

    monkeypatch.setattr(routes, "compute_etag", etag_after_invalidation)
    response = client.get("/api/metrics?providers=P,Q", headers=IDENTITY)
    assert response.status_code == 200
    with st.RESPONSE_CACHE_LOCK:
        assert cache["version"] == 1
    assert second_key not in routes._filtered_metrics_cache, (
        "a body built at version 0 was stored after version 1 was published"
    )


# ── /api/config: the TTL body is published with a compare-and-set, never
#    last-writer-wins ─────────────────────────────────────────────────────────
#
# ``get_config`` used to read ``body`` and ``expires`` in two separate
# statements and then assign both. Two requests that both missed the TTL could
# finish in either order, so a build that sampled the previous config replaced a
# newer one and every later reader got that superseded body for the whole TTL.
# ``config.reload_config`` invalidates by setting ``expires = 0``; the same
# last-writer-wins store swallowed an invalidation that landed mid-build. The
# route now takes one locked snapshot of the pair and publishes only onto the
# entry it sampled.

class _ConfigRequest:
    """Minimal request surface for a direct ``get_config`` call."""

    class _Headers:
        @staticmethod
        def getlist(_name):
            return []

        @staticmethod
        def get(_name, _default=""):
            return _default

    headers = _Headers()


def _config_name(body: bytes) -> str:
    return json.loads(body)["app_name"]


def _pausing_etag(routes, real_etag, thread_holder, entered, release, paused):
    """compute_etag that parks the designated builder until ``release``."""

    def pausing(body):
        if threading.current_thread() is thread_holder[0] and not paused:
            paused.append(True)
            entered.set()
            release.wait(5)
        return real_etag(body)

    return pausing


def test_a_superseded_config_build_cannot_replace_a_newer_publication(monkeypatch):
    """The cache must keep the newer generation, not whoever wrote last."""
    from backend import routes
    from backend import state as st

    saved_name = st.c.app_name
    saved_cache = dict(routes._config_cache)
    real_etag = routes.compute_etag
    entered, release = threading.Event(), threading.Event()
    a_thread, paused = [], []
    served = {}

    def run_a():
        served["A"] = routes.get_config(_ConfigRequest())

    monkeypatch.setattr(
        routes, "compute_etag",
        _pausing_etag(routes, real_etag, a_thread, entered, release, paused))
    try:
        st.c.app_name = "CFG-OLD"
        routes._config_cache.update({"body": None, "expires": 0.0})
        thread = threading.Thread(target=run_a)
        a_thread.append(thread)
        thread.start()
        assert entered.wait(5), "thread A never reached compute_etag"

        # A config reload lands while A is mid-build: the newer generation is
        # built and published by B before A can publish.
        st.c.app_name = "CFG-NEW"
        routes._config_cache["expires"] = 0.0
        served["B"] = routes.get_config(_ConfigRequest())
        assert _config_name(served["B"].body) == "CFG-NEW"

        release.set()
        thread.join(5)
        assert not thread.is_alive()

        after = routes.get_config(_ConfigRequest())
    finally:
        release.set()
        st.c.app_name = saved_name
        routes._config_cache.update(saved_cache)

    assert _config_name(served["A"].body) == "CFG-OLD", (
        "A must answer with the generation it read")
    assert _config_name(after.body) == "CFG-NEW", (
        "the superseded build replaced the newer publication")
    assert after.headers["etag"] == real_etag(after.body)


def test_an_invalidation_during_a_config_build_is_not_swallowed(monkeypatch):
    """``reload_config()``'s ``expires = 0`` must survive a concurrent build."""
    from backend import routes
    from backend import state as st

    saved_name = st.c.app_name
    saved_cache = dict(routes._config_cache)
    real_etag = routes.compute_etag
    entered, release = threading.Event(), threading.Event()
    a_thread, paused = [], []
    served = {}

    def run_a():
        served["A"] = routes.get_config(_ConfigRequest())

    monkeypatch.setattr(
        routes, "compute_etag",
        _pausing_etag(routes, real_etag, a_thread, entered, release, paused))
    try:
        stale = json.dumps({"app_name": "CFG-OLD"}).encode()
        st.c.app_name = "CFG-OLD"
        # A populated but expired entry: the sampled expiry is non-zero, so the
        # reload's write is observable.
        routes._config_cache.update(
            {"body": (stale, real_etag(stale)), "expires": time.monotonic() - 100})
        thread = threading.Thread(target=run_a)
        a_thread.append(thread)
        thread.start()
        assert entered.wait(5), "thread A never reached compute_etag"

        st.c.app_name = "CFG-NEW"
        routes._config_cache["expires"] = 0.0  # config.reload_config's hook

        release.set()
        thread.join(5)
        assert not thread.is_alive()

        after = routes.get_config(_ConfigRequest())
    finally:
        release.set()
        st.c.app_name = saved_name
        routes._config_cache.update(saved_cache)

    assert _config_name(served["A"].body) == "CFG-OLD", (
        "A must answer with the generation it read")
    assert _config_name(after.body) == "CFG-NEW", (
        "the build published over an invalidation that landed while it ran")


def test_a_build_from_the_invalidation_sentinel_is_revalidated(monkeypatch):
    """Even an unobservable invalidation cannot buy the built body a full TTL.

    ``reload_config()`` invalidates by writing ``expires = 0``. When the build
    already sampled that same sentinel, a second reload mid-build writes the
    identical value and a compare-and-set cannot see it. The publication is
    therefore left already due, so the next request revalidates instead of
    serving a body that may straddle the reload for ten seconds.
    """
    from backend import routes
    from backend import state as st

    saved_name = st.c.app_name
    saved_cache = dict(routes._config_cache)
    real_etag = routes.compute_etag
    entered, release = threading.Event(), threading.Event()
    a_thread, paused = [], []
    served = {}

    def run_a():
        served["A"] = routes.get_config(_ConfigRequest())

    monkeypatch.setattr(
        routes, "compute_etag",
        _pausing_etag(routes, real_etag, a_thread, entered, release, paused))
    try:
        st.c.app_name = "CFG-OLD"
        routes._config_cache.update({"body": None, "expires": 0.0})
        thread = threading.Thread(target=run_a)
        a_thread.append(thread)
        thread.start()
        assert entered.wait(5), "thread A never reached compute_etag"

        # The reload lands while A builds, but the cache already held the
        # invalidation sentinel, so its write is indistinguishable.
        st.c.app_name = "CFG-NEW"
        routes._config_cache["expires"] = 0.0

        release.set()
        thread.join(5)
        assert not thread.is_alive()

        after = routes.get_config(_ConfigRequest())
    finally:
        release.set()
        st.c.app_name = saved_name
        routes._config_cache.update(saved_cache)

    assert _config_name(served["A"].body) == "CFG-OLD", (
        "A must answer with the generation it read")
    assert _config_name(after.body) == "CFG-NEW", (
        "an unobservable invalidation was trusted for the full TTL")
