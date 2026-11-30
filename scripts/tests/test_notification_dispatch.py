"""Notification delivery must not block the result pipeline or the pools.

Push is the only notification channel with a network budget. It is dispatched
fire-and-forget through the tracked task set (the webhook contract), so a
``BroadcastBatcher.flush`` returns and a test releases its concurrency gates
without waiting for the fan-out. Rebuilding the shared push pools (a hot reload
of ``notifications.push.dispatch_concurrency``) may only affect new
notifications: a live fan-out keeps delivering and queued dispatch work drains.
"""
import asyncio
import threading
import time

import pytest

import backend.push_service as push_service
from backend import notifications
from backend import scheduler as sch
from backend import state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry


class _FakeWS:
    def __init__(self):
        self.messages = []

    async def broadcast(self, msg, filter_fn=None):
        self.messages.append(msg)


async def _drain_background_tasks(timeout: float = 5.0):
    pending = [task for task in st._background_tasks if not task.done()]
    if pending:
        await asyncio.wait(pending, timeout=timeout)


def _blocked_push(monkeypatch):
    """Replace the delivered fan-out with one that blocks on an Event."""
    started, release = threading.Event(), threading.Event()
    calls = []

    def blocked(*args, **kwargs):
        calls.append((args, kwargs))
        started.set()
        assert release.wait(10), "the test never released the push"

    monkeypatch.setattr(push_service, "_send_push_sync", blocked)
    return started, release, calls


@pytest.fixture
def notif_env(fresh_db, monkeypatch):
    """One isolated notification world: fake WS, no webhooks, no history."""
    reload_config()
    ws = _FakeWS()
    monkeypatch.setattr(sch, "ws_mgr", ws)
    monkeypatch.setattr(st, "_background_tasks", set())
    monkeypatch.setattr(st.c, "notif_enabled", True)
    monkeypatch.setattr(
        st.c, "notif_events", {**st.c.notif_events, "offline": True, "recovered": True})
    monkeypatch.setattr(st.c, "notif_in_app_enabled", False)
    monkeypatch.setattr(st.c, "notif_webhooks", [])
    monkeypatch.setattr(st.c, "notif_status_cooldown_seconds", 0)
    monkeypatch.setattr(notifications, "_notif_history",
                        type(notifications._notif_history)())
    return ws


# ── A result batch does not wait for push delivery ─────────────────────────


def test_broadcast_flush_does_not_wait_for_push_delivery(notif_env, monkeypatch):
    """``BroadcastBatcher.flush`` used to await five models' push fan-outs.

    The next ``result_batch`` waited behind them for the whole dispatch budget.
    Now the flush returns after the broadcast, the push task is tracked, and a
    second batch is delivered while the first fan-out is still blocked.
    """
    started, release, calls = _blocked_push(monkeypatch)
    key = "Notify::flush"
    st.model_cache[key] = make_cache_entry(
        status="error", uptime_pct=50.0, degraded_since=time.time() - 100)
    batcher = sch.BroadcastBatcher(flush_interval=3600)
    batcher.add(
        key,
        {"type": "result", "model": key, "uptime_pct": 50.0,
         "record": {"test_type": "benchmark"}, "status": "error"},
        changed="offline",
        degradation={"prev_status": "online", "new_status": "error"},
    )

    async def scenario():
        flush = asyncio.create_task(batcher.flush())
        assert await asyncio.to_thread(started.wait, 5), "push was never dispatched"
        assert flush.done(), "flush waited for the push fan-out"
        assert release.is_set() is False
        assert any(task.get_name() == f"push:{key}" for task in st._background_tasks), \
            "the fire-and-forget push must be tracked for shutdown"

        batcher.add("Notify::second",
                    {"type": "result", "model": "Notify::second"}, changed=None)
        await asyncio.wait_for(batcher.flush(), 2)
        kinds = [message["type"] for message in notif_env.messages]
        assert kinds == ["result_batch", "result_batch"]
        assert release.is_set() is False

        release.set()
        await _drain_background_tasks()
        return len(calls)

    try:
        assert asyncio.run(scenario()) == 1
    finally:
        release.set()
        st.model_cache.pop(key, None)


# ── A test releases both gates before the push fan-out ─────────────────────


def test_run_test_does_not_hold_the_gates_for_push_delivery(notif_env, monkeypatch):
    """``notify_status_change`` awaited ``send_push`` inside the gate scope.

    A slow push therefore held the global and the provider gate for the whole
    ``dispatch_timeout``. With the delivery scheduled instead of awaited,
    ``run_test`` returns and both gates are free while the fan-out is blocked.
    """
    started, release, calls = _blocked_push(monkeypatch)
    provider = "NotifyProv"
    key = f"{provider}::m"
    monkeypatch.setattr(st, "model_registry", [
        {"id": key, "provider": provider, "model_id": "m", "name": "m"},
    ])
    monkeypatch.setattr(st, "_archived_model_keys", {})
    for name in ("running_tests", "running_health", "running_audit", "running_probe"):
        monkeypatch.setattr(st, name, set())
    monkeypatch.setattr(st.c, "max_concurrent_tests", 4)
    monkeypatch.setattr(sch, "_global_gate", None)
    monkeypatch.setattr(sch, "_provider_gates", {})
    monkeypatch.setattr(sch, "broadcast_batcher", None)
    monkeypatch.setattr(sch, "get_provider_for", lambda model_key: {
        "name": provider,
        "api_url": "https://notify.example/v1",
        "api_key": "",
        "headers": {},
        "model_id": "m",
        "concurrent_models": 1,
    })
    monkeypatch.setattr(sch, "get_provider_concurrency", lambda name: 1)

    async def fake_stream(provider_cfg, prompt, test_type=st.TEST_BENCHMARK):
        return {
            "success": True,
            "available": True,
            "test_type": test_type,
            "ttft_ms": 50.0,
            "tps": 100.0,
            "token_count": 1000,
            "completion_tokens": 1000,
            "stall_count": 0,
        }

    monkeypatch.setattr(sch, "stream_test", fake_stream)
    st.model_cache[key] = make_cache_entry(
        status="error", degraded_since=time.time() - 60)

    async def scenario():
        result = await asyncio.wait_for(
            sch.run_test(key, test_type=st.TEST_HEALTH), 5)
        assert await asyncio.to_thread(started.wait, 5), "the notification did not reach push"
        assert release.is_set() is False
        counters = (
            sch._get_global_gate().active,
            sch._get_provider_gate(provider).active,
        )
        release.set()
        await _drain_background_tasks()
        return result, counters

    try:
        result, counters = asyncio.run(scenario())
    finally:
        release.set()
        st.model_cache.pop(key, None)

    assert result.get("success") is True
    assert counters == (0, 0), "run_test held a gate for the push dispatch budget"
    assert len(calls) == 1


# ── A pool rebuild retires, never cancels, live work ──────────────────────


def test_concurrency_rebuild_does_not_cancel_a_live_fanout(monkeypatch, caplog):
    """A hot reload of ``dispatch_concurrency`` must only affect new fan-outs.

    The old getter shut the previous delivery pool down with
    ``cancel_futures=True`` from inside an unrelated fan-out: queued deliveries
    were cancelled, the fan-out waited out the whole budget and logged them
    unfinished, and a later submit could raise "cannot schedule new futures".
    """
    import logging

    reload_config()
    monkeypatch.setattr(push_service, "push_available", True)
    monkeypatch.setattr(push_service, "vapid_private", "test-key")
    monkeypatch.setattr(push_service, "should_notify",
                        lambda prefs, event_type, model_key, degradation=None: True)
    monkeypatch.setattr(push_service, "log_push_error", lambda *a, **k: None)
    local = threading.local()
    delivered = {}
    lock = threading.Lock()

    def subscriber_count():
        label, count = local.label
        return [{"endpoint": f"https://push.example/{label}/{i}", "keys": {}} for i in range(count)]

    def deliver(subscription_info, **kwargs):
        label = subscription_info["endpoint"].split("/")[-2]
        time.sleep(0.05)
        with lock:
            delivered.setdefault(label, []).append(subscription_info["endpoint"])
        return True

    monkeypatch.setattr(push_service, "push_subscribers", subscriber_count)
    monkeypatch.setattr(st, "webpush", deliver, raising=False)

    def fanout(label, count):
        local.label = (label, count)
        started = time.monotonic()
        push_service._send_push_sync(
            "title", "body", tag="tag", event_type="offline", model_key="P::m")
        return time.monotonic() - started, len(delivered.get(label, []))

    monkeypatch.setattr(st.c, "notif_push_dispatch_concurrency", 4)
    monkeypatch.setattr(st.c, "notif_push_dispatch_timeout", 2.0)
    out_a, out_b = {}, {}

    try:
        with caplog.at_level(logging.WARNING, logger="modelwatcher"):
            thread_a = threading.Thread(target=lambda: out_a.update(
                {"a": fanout("a", 12)}), name="fanout-a")
            thread_a.start()
            deadline = time.monotonic() + 5
            while not delivered.get("a") and time.monotonic() < deadline:
                time.sleep(0.005)
            assert delivered.get("a"), "the first fan-out never started"
            # Hot reload while A is still delivering; a second fan-out starts.
            st.c.notif_push_dispatch_concurrency = 2
            thread_b = threading.Thread(target=lambda: out_b.update(
                {"b": fanout("b", 4)}), name="fanout-b")
            thread_b.start()
            thread_a.join(10)
            thread_b.join(10)
    finally:
        push_service.shutdown_push_executor()

    elapsed_a, count_a = out_a["a"]
    _elapsed_b, count_b = out_b["b"]
    assert count_a == 12, "the rebuild cancelled queued deliveries of a live fan-out"
    assert elapsed_a < 1.5, f"the fan-out stalled out the budget ({elapsed_a:.2f}s)"
    assert count_b == 4
    assert "unfinished" not in caplog.text, "the fan-out reported unfinished futures"
    assert "budget" not in caplog.text, "the fan-out exhausted its dispatch budget"


def test_dispatch_pool_rebuild_runs_queued_notifications(monkeypatch):
    """One-worker dispatch pool: queued work must survive a resize.

    The rebuild used to shut the old pool down with ``cancel_futures=True``, so
    the second notification was cancelled before it ever ran.
    """
    reload_config()
    monkeypatch.setattr(st.c, "notif_push_dispatch_concurrency", 1)
    gate = threading.Event()
    order = []

    def first():
        gate.wait(5)
        order.append("first")

    def second():
        order.append("second")

    async def scenario():
        loop = asyncio.get_running_loop()
        f1 = push_service._push_pools.run_in_executor(loop, first)
        await asyncio.sleep(0.05)  # first occupies the only worker
        f2 = push_service._push_pools.run_in_executor(loop, second)
        await asyncio.sleep(0.05)  # second is queued behind it
        st.c.notif_push_dispatch_concurrency = 2
        await push_service._push_pools.run_in_executor(loop, lambda: None)
        gate.set()
        await asyncio.wait_for(asyncio.gather(f1, f2), 5)
        return f1.cancelled(), f2.cancelled()

    try:
        cancelled = asyncio.run(scenario())
    finally:
        gate.set()
        push_service.shutdown_push_executor()

    assert order == ["first", "second"], "the rebuild cancelled queued dispatch work"
    assert cancelled == (False, False)
