"""Test: all rate limits come from config, none hardcoded.

Catches bug family #2: push_routes had subscribe=20, validate=30
hardcoded; routes had client-error=10 hardcoded - bypassing config.
"""
import pathlib

BACKEND = pathlib.Path(__file__).resolve().parents[2] / "backend"


def test_no_hardcoded_rate_limits_in_push_routes():
    """push_routes.py should not have hardcoded numeric rate limits."""
    src = (BACKEND / "push_routes.py").read_text()
    # Find all check_rate_limit CALLS (not the def) and check they use c.notif_rate_limit_*
    for line in src.splitlines():
        if "check_rate_limit(" in line and "def check_rate_limit" not in line:
            assert "c.notif_rate_limit_" in line, \
                f"Hardcoded rate limit in push_routes.py: {line.strip()}"


def test_no_hardcoded_rate_limits_in_routes():
    """routes.py should not have hardcoded numeric rate limits."""
    src = (BACKEND / "routes.py").read_text()
    for line in src.splitlines():
        if "check_rate_limit(" in line and "def check_rate_limit" not in line:
            assert "st.c.notif_rate_limit_" in line, \
                f"Rate limit must read config via st.c in routes.py: {line.strip()}"


def test_config_has_all_rate_limit_keys():
    """config.py validates and loads all 5 rate-limit keys."""
    src = (BACKEND / "config.py").read_text()
    # Validation
    for key in ("prefs_per_minute", "push_test_per_minute",
                "subscribe_per_minute", "validate_per_minute",
                "client_error_per_minute"):
        assert f'"{key}"' in src, f"config.py missing validation for {key}"
    # Assignment to c
    for field in ("notif_rate_limit_prefs", "notif_rate_limit_push_test",
                  "notif_rate_limit_subscribe", "notif_rate_limit_validate",
                  "notif_rate_limit_client_error"):
        assert f"c.{field}" in src, f"config.py missing c.{field} assignment"


def test_rate_limit_key_bound_is_small():
    """Ten floats per entry at 1000 keys is ~0.5 MB, ~2.5 MB across all five dicts."""
    from backend import http_utils

    assert http_utils.RATE_LIMIT_MAX_KEYS == 1_000


def test_key_flood_keeps_hot_victim_and_global_bucket(monkeypatch):
    """A 5000-key flood must not evict a regularly seen key or the global bucket."""
    from backend import http_utils

    monkeypatch.setattr(http_utils, "RATE_LIMIT_MAX_KEYS", 1_000)
    buckets: dict[str, list[float]] = {}
    victim = "192.0.2.1"
    try:
        assert http_utils.check_rate_limit(buckets, victim, 60, 2) is None
        assert http_utils.check_rate_limit(buckets, victim, 60, 2) is None

        for i in range(5_000):
            http_utils.check_rate_limit(buckets, f"10.{i // 256}.{i % 256}.1", 60, 100)
            if i % 100 == 0:
                # Over-limit hits still refresh the key's LRU position.
                assert http_utils.check_rate_limit(buckets, victim, 60, 2) is not None

        assert len(buckets) <= 1_000
        assert victim in buckets, "a regularly seen key must survive the flood"
        assert http_utils.check_rate_limit(buckets, victim, 60, 2) is not None

        # Bucket-wide storage is outside the per-key dict, so it is unaffected.
        for _ in range(2):
            assert http_utils.check_rate_limit(
                buckets, http_utils.GLOBAL_RATE_LIMIT_KEY, 60, 2) is None
        assert http_utils.check_rate_limit(
            buckets, http_utils.GLOBAL_RATE_LIMIT_KEY, 60, 2) is not None
        assert len(buckets) <= 1_000
    finally:
        http_utils._global_buckets.pop(id(buckets), None)


def test_all_rate_limit_fields_exist_on_c():
    """All 5 rate-limit fields are accessible on the c namespace after load."""
    # We can't call reload_config without a real config, but we can verify
    # the field names are referenced in config.py
    src = (BACKEND / "config.py").read_text()
    for field in ("notif_rate_limit_prefs", "notif_rate_limit_push_test",
                  "notif_rate_limit_subscribe", "notif_rate_limit_validate",
                  "notif_rate_limit_client_error"):
        assert f"c.{field} = " in src, f"config.py does not assign c.{field}"


# ── /api/notifications history polling is rate-limited per IP ───────────────
#
# The history route was unauthenticated and unthrottled: a client could poll it
# in a tight loop and force the full history serialisation each time.


def test_notifications_history_is_rate_limited_per_ip(monkeypatch):
    """validate_per_minute + 1 requests from one IP is a 429; another IP is free."""
    from fastapi.testclient import TestClient

    from backend import http_utils, state
    from backend import main as backend_main

    monkeypatch.setattr(state.c, "notif_rate_limit_validate", 2)
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})

    client = TestClient(backend_main.app, client=("198.51.100.10", 5000))
    first = client.get("/api/notifications")
    second = client.get("/api/notifications")
    limited = client.get("/api/notifications")

    assert first.status_code == 200
    assert second.status_code == 200
    assert limited.status_code == 429
    assert limited.json() == {"error": "Rate limited"}

    # The undated response body is still the documented config + history shape.
    assert set(first.json()) == {"app_name", "enabled", "in_app", "history"}

    # The budget is keyed by client IP: a different caller is unaffected.
    other = TestClient(backend_main.app, client=("198.51.100.11", 5000))
    assert other.get("/api/notifications").status_code == 200


def test_notifications_and_push_validate_share_one_client_id_budget(fresh_db, monkeypatch):
    """Mixed traffic consumes one per-IP budget, not one budget per route.

    Both routes perform the same client_id -> subscription lookup, so an
    attacker could otherwise alternate between them for double the ceiling.
    """
    from fastapi.testclient import TestClient

    from backend import http_utils, push_routes, state
    from backend import main as backend_main

    monkeypatch.setattr(state.c, "notif_rate_limit_validate", 2)
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})
    monkeypatch.setattr(push_routes, "push_available", True)

    ip = ("198.51.100.20", 5000)
    client = TestClient(backend_main.app, client=ip)
    assert client.get("/api/notifications").status_code == 200
    assert client.get("/api/push/validate?client_id=c_deadbeef").status_code == 200
    mixed = client.get("/api/push/validate?client_id=c_deadbeef")
    assert mixed.status_code == 429
    assert mixed.json() == {"error": "Rate limited"}
    # The shared budget is exhausted for the other route too.
    assert client.get("/api/notifications").status_code == 429
    # A different IP still has its own full budget.
    other = TestClient(backend_main.app, client=("198.51.100.21", 5000))
    assert other.get("/api/notifications").status_code == 200
    assert other.get("/api/push/validate?client_id=c_deadbeef").status_code == 200


def test_client_id_lookup_budget_has_one_owner():
    """Both routes call the shared helper; neither keeps a private bucket."""
    from backend import routes

    routes_src = (BACKEND / "routes.py").read_text()
    push_src = (BACKEND / "push_routes.py").read_text()
    assert "check_client_id_lookup(request, st.c.notif_rate_limit_validate)" in routes_src
    assert "check_client_id_lookup(request, c.notif_rate_limit_validate)" in push_src
    assert "_notifications_times" not in routes_src
    assert "_validate_times" not in push_src
    assert not hasattr(routes, "_notifications_times")


def test_global_rate_limit_key_has_one_owner(monkeypatch):
    """`http_utils.GLOBAL_RATE_LIMIT_KEY` owns the bucket-wide key spelling.

    Regression: `handle_push_test` passed the literal `"_g"` while the owner
    defined the same name, so the two spellings could drift.
    """
    import asyncio

    from backend import http_utils, push_routes
    from backend.schemas import PushTestBody

    src = (BACKEND / "push_routes.py").read_text()
    assert '"_g"' not in src, "the global-bucket spelling is restated in push_routes.py"
    assert "GLOBAL_RATE_LIMIT_KEY" in src, "push_routes does not import the owner constant"

    monkeypatch.setattr(push_routes, "push_available", True)
    monkeypatch.setattr(push_routes.push_service, "vapid_private", "test-key")
    monkeypatch.setattr(push_routes.c, "notif_rate_limit_push_test", 2)
    buckets: dict[str, list[float]] = {}
    monkeypatch.setattr(push_routes, "_push_test_times", buckets)

    def call():
        return asyncio.run(push_routes.handle_push_test(None, PushTestBody(endpoint="")))

    try:
        # Calls 1-2 pass the limiter and fail later (no endpoint/subscription).
        assert call().status_code == 400
        assert call().status_code == 400
        limited = call()
        assert limited.status_code == 429
        assert limited.body == b'{"error":"Rate limited - max test pushes per minute exceeded"}'
        # The limiter spent the bucket-wide store, not a per-key entry.
        assert id(buckets) in http_utils._global_buckets
        assert buckets == {}
    finally:
        http_utils._global_buckets.pop(id(buckets), None)


# ── Push fan-out has its own executor ──────────────────────────────────────
#
# `send_push` awaited `asyncio.to_thread(_send_push_sync)`, so the whole dispatch
# budget (20 s by default) occupied a default-executor worker that DB writes and
# metrics builds share, and `run_test` held the provider gate until it returned.


def test_push_dispatch_does_not_occupy_the_default_executor(monkeypatch):
    """24 slow notifications must not delay an unrelated `asyncio.to_thread` job.

    The default pool is pinned to two workers and the test waits until all 24
    deliveries are actually running: on a host with >= 24 default workers (or
    with a no-op delivery) the previous version passed without proving anything.
    """
    import asyncio
    import concurrent.futures
    import threading
    import time

    from backend import push_service
    from backend import state as st
    from backend.config import reload_config

    reload_config()
    # This test shuts the pools down at the end; shutdown is terminal, so use a
    # holder of its own instead of poisoning the module-global one.
    pools = push_service._PushPools()
    monkeypatch.setattr(push_service, "_push_pools", pools)
    monkeypatch.setattr(st.c, "notif_push_dispatch_concurrency", 24)
    monkeypatch.setattr(st.c, "notif_push_dispatch_timeout", 10)
    monkeypatch.setattr(push_service, "push_available", True)
    monkeypatch.setattr(push_service, "vapid_private", "test-key")
    monkeypatch.setattr(push_service, "push_subscribers", lambda: [{
        "endpoint": "https://fcm.googleapis.com/fcm/send/one",
        "keys": {"p256dh": "x", "auth": "y"},
        "prefs": None,
    }])

    total_pushes = 24
    delivered = 0
    started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()

    def slow_webpush(**kwargs):
        nonlocal delivered
        with lock:
            delivered += 1
            if delivered == total_pushes:
                started.set()
        assert release.wait(10), "the test never released the deliveries"
        return True

    monkeypatch.setattr(st, "webpush", slow_webpush, raising=False)

    async def scenario():
        loop = asyncio.get_running_loop()
        default_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        loop.set_default_executor(default_pool)
        try:
            pushes = [asyncio.create_task(push_service.send_push("t", "b"))
                      for _ in range(total_pushes)]
            all_started = await asyncio.wait_for(
                asyncio.to_thread(started.wait, 2), timeout=3)
            assert all_started, f"only {delivered} of {total_pushes} deliveries started"
            began = time.monotonic()
            await asyncio.wait_for(asyncio.to_thread(lambda: None), timeout=2)
            elapsed = time.monotonic() - began
            release.set()
            await asyncio.gather(*pushes)
            return elapsed
        finally:
            release.set()
            default_pool.shutdown(wait=False, cancel_futures=True)

    try:
        elapsed = asyncio.run(scenario())
    finally:
        push_service.shutdown_push_executor()

    assert delivered == total_pushes, (
        f"only {delivered} of {total_pushes} pushes were delivered")
    assert elapsed < 0.15, (
        f"a default-executor job waited {elapsed * 1000:.0f} ms while pushes ran")
