"""WebSocket sends, admission, and close are all bounded.

``WSManager.broadcast`` awaited ``send_text`` with no timeout, and ``gather``
completes at its slowest task, so one client that stops reading parked the
caller forever. ``run_test`` awaits the ``testing`` pulse *inside* the global
and provider gates, so every parked test start leaked one global permit and
pinned its provider's only slot: after ``max_concurrent_tests`` parkings no
test type dispatched again. The uvicorn keepalive ping does not bound it (the
ping awaits the same paused drain), so only the peer's TCP termination does.

The same socket outlives the failed send. A timed-out connection moves to
``_closing`` and stays charged against ``websocket.max_connections`` (and its
per-IP cap) until its endpoint task calls ``disconnect``; the ASGI close parks
behind the unread buffer, so releasing the count at the timeout admitted new
sockets while the old buffers were resident. ``close_all`` closes every socket
concurrently under ONE aggregate deadline instead of N per-connection budgets.

On the pre-fix tree the broadcast test raises ``TimeoutError`` from its own
``wait_for``, the ``run_test`` test never reaches the stubbed stream, the
timed-out send has already been uncounted, and 20 parked closes spend ~2.0 s.
"""
from __future__ import annotations

import asyncio
import copy
import logging
from types import SimpleNamespace

import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

import backend.models as models_mod
import backend.scheduler as sch
import backend.state as st
from backend.metrics import make_cache_entry
from backend.websocket import AdmissionReject, WSManager, ws_mgr

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


class _StuckWS:
    """A client whose receive window is full: sends never complete."""

    def __init__(self, gate: asyncio.Event):
        self.gate = gate
        self.sent: list[str] = []
        self.closed: list[tuple[int, str]] = []

    async def send_text(self, text: str):
        await self.gate.wait()
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append((code, reason))


class _OkWS:
    def __init__(self):
        self.sent: list[str] = []
        self.closed: list[tuple[int, str]] = []

    async def send_text(self, text: str):
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append((code, reason))


class _RaisingWS:
    def __init__(self):
        self.closed: list[tuple[int, str]] = []

    async def send_text(self, _text: str):
        raise RuntimeError("cannot call 'send' once a close message has been sent")

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append((code, reason))


class _StuckCloseWS:
    def __init__(self):
        self.gate = asyncio.Event()

    async def send_text(self, _text: str):
        pass

    async def close(self, code: int = 1000, reason: str = ""):
        await self.gate.wait()


class _PausedWS:
    """A registered connection whose send and close both never complete."""

    def __init__(self, ip: str):
        self.client = SimpleNamespace(host=ip)
        self.ip = ip
        self.close_gate = asyncio.Event()
        self.closed: list[tuple[int, str]] = []
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def send_text(self, _text: str):
        await self.close_gate.wait()

    async def close(self, code: int = 1000, reason: str = ""):
        await self.close_gate.wait()
        self.closed.append((code, reason))


class _FastWS:
    """A registered connection that accepts, receives, and closes immediately."""

    def __init__(self, ip: str):
        self.client = SimpleNamespace(host=ip)
        self.ip = ip
        self.sent: list[str] = []
        self.closed: list[tuple[int, str]] = []
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def send_text(self, text: str):
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append((code, reason))


class _SlowCloseWS:
    """close() parks for ``delay`` seconds, like a peer that cannot drain."""

    def __init__(self, delay: float):
        self.delay = delay
        self.calls = 0

    async def send_text(self, _text: str):
        pass

    async def close(self, code: int = 1000, reason: str = ""):
        self.calls += 1
        await asyncio.sleep(self.delay)


class _ScriptedWS:
    """A registered connection that replays a fixed frame script."""

    def __init__(self, frames):
        self.client = SimpleNamespace(host="203.0.113.7")
        self.headers = {}
        self.accepted = False
        self.closed: list[tuple[int, str]] = []
        self.received = 0
        self._frames = list(frames)

    async def accept(self):
        self.accepted = True

    async def receive(self):
        self.received += 1
        if self._frames:
            return self._frames.pop(0)
        return {"type": "websocket.disconnect", "code": 1000}

    async def send_text(self, _text: str):
        pass

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append((code, reason))


def _admitted(mgr: WSManager) -> int:
    """The population admission charges: live + closing + handshaking."""
    return len(mgr.connections) + len(mgr._closing) + mgr._reservations


async def _settle(predicate, timeout: float = 2.0) -> bool:
    """Yield until ``predicate()`` is true or ``timeout`` elapses."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


def test_stuck_send_does_not_block_the_broadcast(monkeypatch, caplog):
    """1 stuck + 99 fast: the caller returns, 99 delivered, stuck closed 1013."""
    monkeypatch.setattr(st.c, "ws_send_timeout", 0.2, raising=False)

    async def scenario():
        mgr = WSManager()
        gate = asyncio.Event()
        stuck = _StuckWS(gate)
        fast = [_OkWS() for _ in range(99)]
        mgr.connections.extend([stuck, *fast])
        with caplog.at_level(logging.WARNING, logger="modelwatcher"):
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            # Pre-fix this raises TimeoutError instead of hanging the suite.
            await asyncio.wait_for(mgr.broadcast({"type": "result_batch"}), 2)
            elapsed = loop.time() - t0
            await _settle(lambda: bool(stuck.closed))
        return mgr, stuck, fast, elapsed

    mgr, stuck, fast, elapsed = asyncio.run(scenario())

    assert elapsed < 1.0, f"one stuck client held the broadcast for {elapsed:.3f}s"
    assert all(len(w.sent) == 1 for w in fast), "a healthy client missed the message"
    assert stuck not in mgr.connections, "the stuck connection was left registered"
    assert any(code == 1013 for code, _reason in stuck.closed), stuck.closed
    timeouts = [r for r in caplog.records if "timed out" in r.getMessage().lower()]
    assert len(timeouts) == 1, [r.getMessage() for r in caplog.records]
    assert "result_batch" not in timeouts[0].getMessage(), "the log line must not carry the payload"


def test_raising_connection_is_removed_and_healthy_clients_still_get_the_message(
    monkeypatch,
):
    monkeypatch.setattr(st.c, "ws_send_timeout", 0.2, raising=False)

    async def scenario():
        mgr = WSManager()
        raising = _RaisingWS()
        ok = _OkWS()
        mgr.connections.extend([raising, ok])
        await asyncio.wait_for(mgr.broadcast({"type": "result"}), 2)
        return mgr, raising, ok

    mgr, raising, ok = asyncio.run(scenario())

    assert raising not in mgr.connections
    assert len(ok.sent) == 1


def test_close_all_with_a_stuck_close_returns(monkeypatch, caplog):
    """close_all is the last unbounded await in shutdown; bound each close."""
    monkeypatch.setattr(st.c, "ws_send_timeout", 0.1, raising=False)

    async def scenario():
        mgr = WSManager()
        stuck = _StuckCloseWS()
        ok = _OkWS()
        mgr.connections.extend([stuck, ok])
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await asyncio.wait_for(mgr.close_all(), 2)
        elapsed = loop.time() - t0
        stuck.gate.set()
        return elapsed, ok.closed

    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        elapsed, ok_closed = asyncio.run(scenario())

    assert elapsed < 1.0, f"one stuck close held close_all for {elapsed:.3f}s"
    assert ok_closed, "a healthy connection was not closed"
    summaries = [r for r in caplog.records if "close_all" in r.getMessage()]
    assert len(summaries) == 1, [r.getMessage() for r in caplog.records]
    assert "TimeoutError" in summaries[0].getMessage(), "the failure class must be reported"


def test_timed_out_send_stays_charged_until_the_endpoint_exits(monkeypatch):
    """A dropped-but-open socket still costs a slot; only endpoint exit frees it.

    Pre-fix ``broadcast`` called ``disconnect`` at the send timeout, so the
    manager counted 0 while the socket, its queued frame, and its endpoint task
    stayed alive. New clients were admitted over the memory budget.
    """
    monkeypatch.setattr(st.c, "ws_send_timeout", 0.05, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections", 1, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", 1, raising=False)

    async def scenario():
        mgr = WSManager()
        paused = _PausedWS("198.51.100.4")
        assert await mgr.connect(paused, "198.51.100.4") is paused
        await asyncio.wait_for(mgr.broadcast({"type": "result"}), 1)
        assert paused not in mgr.connections, "the timeout did not drop the connection"
        assert _admitted(mgr) == 1, "a dropped-but-open socket stopped being charged"
        assert await mgr.connect(
            _FastWS("198.51.100.5"), "198.51.100.5",
        ) is AdmissionReject.MAX_CONNECTIONS, "admission ignored the closing socket"
        # Let the scheduled 1013 close time out; that is not endpoint exit.
        await asyncio.sleep(0.12)
        assert _admitted(mgr) == 1, "a timed-out close task released the charge"

        mgr.disconnect(paused)  # the ASGI endpoint task's finally
        assert _admitted(mgr) == 0
        fresh = _FastWS("198.51.100.5")
        assert await mgr.connect(fresh, "198.51.100.5") is fresh

    asyncio.run(scenario())


def test_per_ip_cap_counts_live_and_closing_sockets(monkeypatch):
    """One peer cannot fill the WS population, and a closing socket still counts."""
    monkeypatch.setattr(st.c, "ws_send_timeout", 0.05, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections", 10, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", 2, raising=False)

    async def scenario():
        mgr = WSManager()
        a1, a2 = _PausedWS("A"), _FastWS("A")
        assert await mgr.connect(a1, "A") is a1
        assert await mgr.connect(a2, "A") is a2
        assert await mgr.connect(
            _FastWS("A"), "A",
        ) is AdmissionReject.MAX_CONNECTIONS_PER_IP, "the per-IP cap was bypassed"
        b1 = _FastWS("B")
        assert await mgr.connect(b1, "B") is b1, "another IP was refused"

        await asyncio.wait_for(mgr.broadcast({"type": "result"}), 1)  # a1 times out
        assert _admitted(mgr) == 3
        assert await mgr.connect(
            _FastWS("A"), "A",
        ) is AdmissionReject.MAX_CONNECTIONS_PER_IP, \
            "a closing socket was not counted against its IP"
        b2 = _FastWS("B")
        assert await mgr.connect(b2, "B") is b2, "another IP was blocked by A's closing socket"

        mgr.disconnect(a1)
        a3 = _FastWS("A")
        assert await mgr.connect(a3, "A") is a3, "the IP was not released on endpoint exit"
        await asyncio.sleep(0.12)

    asyncio.run(scenario())


def test_oversized_binary_frame_closes_1009_and_exits(monkeypatch):
    """One bound for both frame kinds (round-12 M2).

    Pre-fix the handler continued past the binary branch before the size check,
    so this 1 MiB frame was neither warned about nor closed.
    """
    import backend.websocket as ws_mod

    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda _origin: True)
    ws = _ScriptedWS([
        {"type": "websocket.receive", "bytes": b"x" * (1024 * 1024)},
        {"type": "websocket.receive", "text": '{"type": "sync_prefs"}'},
    ])
    asyncio.run(ws_mod.websocket_endpoint(ws))

    assert [code for code, _reason in ws.closed] == [1009], ws.closed
    assert ws.received == 1, "the receive loop kept reading after the oversized frame"


def test_small_binary_frame_is_skipped_not_closed(monkeypatch):
    """An undersized binary frame stays tolerated, not redefined as a command."""
    import backend.websocket as ws_mod

    seen = []
    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda _origin: True)
    monkeypatch.setattr(ws_mod.ws_mgr, "set_prefs", lambda _ws, prefs: seen.append(prefs))
    ws = _ScriptedWS([
        {"type": "websocket.receive", "bytes": b"x" * 1024},
        {"type": "websocket.receive",
         "text": '{"type": "sync_prefs", "prefs": {"enabled": true}}'},
        {"type": "websocket.disconnect", "code": 1000},
    ])
    asyncio.run(ws_mod.websocket_endpoint(ws))

    assert ws.closed == [], "an undersized binary frame must not close the socket"
    assert seen and seen[0].get("enabled") is True, seen


@pytest.mark.parametrize(
    "rejection",
    [AdmissionReject.MAX_CONNECTIONS, AdmissionReject.MAX_CONNECTIONS_PER_IP],
)
def test_admission_refusal_names_the_cap_it_hit(monkeypatch, rejection):
    """The close reason distinguishes global saturation from one noisy peer."""
    import backend.websocket as ws_mod

    closed = {}

    class _RejectWS:
        def __init__(self):
            self.headers = {}
            self.client = SimpleNamespace(host="203.0.113.9")
            self.accepted = False

        async def accept(self):
            self.accepted = True

        async def close(self, code, reason):
            closed.update(code=code, reason=reason)

    async def refuse(_ws, _ip):
        return rejection

    monkeypatch.setattr(ws_mod.ws_mgr, "connect", refuse)
    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda origin: True)
    ws = _RejectWS()
    asyncio.run(ws_mod.websocket_endpoint(ws))

    assert ws.accepted, "the refused handshake was never accepted for its close frame"
    assert closed == {"code": 4403, "reason": rejection.value}
    assert (AdmissionReject.MAX_CONNECTIONS.value
            != AdmissionReject.MAX_CONNECTIONS_PER_IP.value)


def test_rejected_handshake_releases_both_caps(monkeypatch):
    monkeypatch.setattr(st.c, "ws_max_connections", 1, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", 1, raising=False)

    class _Failing(_FastWS):
        async def accept(self):
            raise RuntimeError("simulated handshake failure")

    async def scenario():
        mgr = WSManager()
        with pytest.raises(RuntimeError):
            await mgr.connect(_Failing("A"), "A")
        assert mgr._reservations == 0
        assert mgr._charged_for("A") == 0, "a failed accept leaked a per-IP reservation"
        ok = _FastWS("A")
        assert await mgr.connect(ok, "A") is ok

    asyncio.run(scenario())


def test_close_all_uses_one_aggregate_deadline(monkeypatch):
    """20 parked peers at a 0.1 s budget must close in ~0.1 s, not 20 x 0.1 s.

    The sequential loop spent one full per-connection budget per socket, so a
    large paused population could consume the whole shutdown grace before the
    write batcher drained.
    """
    monkeypatch.setattr(st.c, "ws_send_timeout", 0.1, raising=False)

    async def scenario():
        mgr = WSManager()
        slow = [_SlowCloseWS(0.1) for _ in range(20)]
        mgr.connections.extend(slow)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await asyncio.wait_for(mgr.close_all(), 1.0)
        return mgr, loop.time() - t0, slow

    mgr, elapsed, slow = asyncio.run(scenario())
    assert elapsed < 0.35, f"close_all spent {elapsed:.2f}s for 20 peers at a 0.1s budget"
    assert mgr.connections == []
    assert len(mgr._closing) == 20, "closing sockets were released before endpoint exit"
    assert all(ws.calls for ws in slow), "a connection was never asked to close"


def _clean_result(test_type: str) -> dict:
    return {
        "success": True,
        "available": True,
        "error": None,
        "error_trace": None,
        "degraded": False,
        "test_type": test_type,
        "ttft_ms": 50.0,
        "tps": 100.0,
        "completion_tokens": 1000,
        "token_count": 1000,
        "stall_count": 0,
        "raw_p99_itl_ms": 1.0,
        "raw_median_itl_ms": 1.0,
        "chunk_token_ratio": 1.0,
        "chunk_token_cv": 0.01,
        "burst_arrival_pct": 0.0,
        "effective_itl_tail_ratio": 1.0,
    }


async def _noop_async(*_args, **_kwargs):
    return None


def test_run_test_is_not_parked_by_a_stuck_client(fresh_db, monkeypatch):
    """The ``testing`` pulse is awaited under both gates; its send must be bounded.

    Pre-fix ``stream_test`` is never reached and the provider/global permits
    stay held for as long as the stuck client keeps its socket.
    """
    key = "WSBounds::m"
    provider_name = "WSBounds"
    monkeypatch.setattr(st.c, "ws_send_timeout", 0.2, raising=False)
    monkeypatch.setattr(st.c, "max_retries", 0)
    monkeypatch.setattr(st.c, "retry_delay", 0)
    monkeypatch.setattr(st, "_archived_model_keys", {})
    for name in ("running_tests", "running_health", "running_audit", "running_probe"):
        monkeypatch.setattr(st, name, set())
    monkeypatch.setattr(sch, "_global_gate", None)
    monkeypatch.setattr(sch, "_provider_gates", {})
    monkeypatch.setattr(sch, "broadcast_batcher", None)
    monkeypatch.setattr(st, "_shutting_down", False)
    monkeypatch.setattr(st, "_wake_event", None)
    monkeypatch.setattr(sch, "_DISPATCH_BACKOFF", {})
    monkeypatch.setattr(sch, "notify_status_change", _noop_async)
    monkeypatch.setattr(sch, "check_tps_degradation", lambda *_a, **_k: None)
    monkeypatch.setattr(sch, "check_ttft_degradation", lambda *_a, **_k: None)

    saved_models = copy.deepcopy(st.models_cfg)
    saved_registry = [dict(entry) for entry in st.model_registry]
    saved_cache = dict(st.model_cache)
    saved_conns = list(ws_mgr.connections)
    saved_prefs = dict(ws_mgr._prefs)
    try:
        st.models_cfg.clear()
        st.models_cfg.update({"providers": [{
            "name": provider_name,
            "api_url": "https://ws-bounds.example/v1",
            "api_key": "",
            "concurrent_models": 1,
            "models": [{"id": "m"}],
        }]})
        st.model_registry.clear()
        st.model_registry.extend(models_mod.build_model_registry())
        models_mod._rebuild_registry_index()
        st.model_cache.clear()
        st.model_cache[key] = make_cache_entry(
            status="online", last_benchmark_epoch=1.0,
        )

        stream_started = asyncio.Event()

        async def fake_stream(provider, prompt, test_type=st.TEST_BENCHMARK):
            stream_started.set()
            return _clean_result(test_type)

        monkeypatch.setattr(sch, "stream_test", fake_stream)

        async def scenario():
            gate = asyncio.Event()
            stuck = _StuckWS(gate)
            ws_mgr.connections[:] = [stuck]
            ws_mgr._prefs.clear()
            task = asyncio.create_task(sch.run_test(key))
            try:
                # Pre-fix: the pulse parks and this raises TimeoutError.
                await asyncio.wait_for(stream_started.wait(), timeout=2)
            finally:
                # Unblock a pre-fix parked send so cancellation can settle.
                gate.set()
            result = await asyncio.wait_for(task, timeout=5)
            await _settle(lambda: bool(stuck.closed))
            return result, stuck, sch._global_gate.active, sch._provider_gates[provider_name].active

        result, stuck, global_active, provider_active = asyncio.run(scenario())
    finally:
        ws_mgr.connections[:] = saved_conns
        ws_mgr._prefs.clear()
        ws_mgr._prefs.update(saved_prefs)
        st.model_cache.clear()
        st.model_cache.update(saved_cache)
        st.models_cfg.clear()
        st.models_cfg.update(saved_models)
        st.model_registry.clear()
        st.model_registry.extend(saved_registry)
        models_mod._rebuild_registry_index()
        models_mod._rebuild_provider_index()

    assert result.get("success") is True, result
    assert stream_started.is_set(), "the stubbed stream never ran"
    assert global_active == 0, "the global permit was not released"
    assert provider_active == 0, "the provider permit was not released"
    assert key not in st.running_tests
    assert any(code == 1013 for code, _reason in stuck.closed), stuck.closed
