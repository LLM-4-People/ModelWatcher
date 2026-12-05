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

A refused handshake is an admission too. Every refusal used to be ``accept()``ed
and then charged, with no cap check around the refusal itself: an unauthenticated
forbidden-origin flood could accept sockets without bound, and on the legacy
``--ws websockets`` backend four charged refusals from one IP filled ``_closing``
until a real client from that IP was refused. A refusal now takes a slot only
while both caps can hold one; otherwise it is closed before ``accept()`` (HTTP
403, immediate EOF, no accepted socket). The in-budget path keeps the 4403 close.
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


@pytest.fixture
def fast_drain(monkeypatch):
    """Use short transport and stalled-close windows so assertions stay fast.

    A close that is still parked when the normal window expires is held to the
    stalled-close deadline, so the fixture must shorten both for a test whose
    fake ``close()`` never completes.
    """
    import backend.websocket as ws_mod

    monkeypatch.setattr(ws_mod, "WS_TRANSPORT_CLOSE_TIMEOUT", 0.5)
    monkeypatch.setattr(ws_mod, "WS_STALLED_CLOSE_TIMEOUT", 0.05)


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


def test_timed_out_send_stays_charged_through_the_transport_drain(
    monkeypatch, fast_drain,
):
    """A dropped-but-open socket still costs a slot through its transport drain.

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
        assert paused in mgr._drains, "the endpoint exit stole the drain release"
        assert _admitted(mgr) == 1, "the endpoint exit released a draining socket"
        await asyncio.sleep(0.6)
        assert _admitted(mgr) == 0, "the drain timer never released the socket"
        fresh = _FastWS("198.51.100.5")
        assert await mgr.connect(fresh, "198.51.100.5") is fresh

    asyncio.run(scenario())


def test_per_ip_cap_counts_live_and_closing_sockets(monkeypatch, fast_drain):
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
        assert await mgr.connect(
            _FastWS("A"), "A",
        ) is AdmissionReject.MAX_CONNECTIONS_PER_IP, \
            "endpoint exit released a draining socket"
        await asyncio.sleep(0.6)
        a3 = _FastWS("A")
        assert await mgr.connect(a3, "A") is a3, "the drain did not release the IP"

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


def test_an_oversized_frame_close_is_bounded_by_the_send_budget(monkeypatch):
    """The endpoint's own closes spend ``ws_send_timeout`` too.

    A peer that trips the frame cap and then stops reading parks ``close()`` on
    the same write drain as a failed broadcast send. Before this owner existed,
    only broadcast and shutdown closes were bounded; the endpoint task (and its
    admission slot) stayed for the transport's 90 s ping timeout.
    """
    import backend.websocket as ws_mod

    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda _origin: True)
    monkeypatch.setattr(st.c, "ws_send_timeout", 0.1, raising=False)
    gate = asyncio.Event()
    closed: list[tuple[int, str]] = []

    class _StuckCloseScripted(_ScriptedWS):
        async def close(self, code: int = 1000, reason: str = ""):
            closed.append((code, reason))
            await gate.wait()

    ws = _StuckCloseScripted([
        {"type": "websocket.receive", "bytes": b"x" * (1024 * 1024)},
    ])

    async def scenario():
        loop = asyncio.get_running_loop()
        started = loop.time()
        await asyncio.wait_for(ws_mod.websocket_endpoint(ws), 1.0)
        return loop.time() - started

    elapsed = asyncio.run(scenario())
    assert [code for code, _reason in closed] == [1009], closed
    assert elapsed < 0.5, f"the endpoint waited {elapsed:.2f}s on an unbounded close"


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


class _RejectedWS:
    """An accepted socket whose close parks until the test releases it."""

    def __init__(self, host: str):
        self.headers = {}
        self.client = SimpleNamespace(host=host)
        self.accepted = False
        self.closing = asyncio.Event()
        self.release = asyncio.Event()

    async def accept(self):
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = ""):
        self.closing.set()
        await self.release.wait()


class _AcceptFailsAfter101(_RejectedWS):
    """accept() raises after the 101 left the server."""

    client_state = SimpleNamespace(name="CONNECTED")

    async def accept(self):
        self.accepted = True
        raise RuntimeError("simulated accept failure")


@pytest.mark.parametrize("kind", ["origin", "admission", "accept-failure"])
def test_a_rejected_handshake_is_charged_through_its_transport_drain(
    monkeypatch, kind, fast_drain,
):
    """An accepted-then-refused socket costs a slot through its close drain.

    The endpoint accepts before it can send a 4403 close frame, and
    ``close_bounded`` waits for the peer. Those sockets used to exist outside
    both admission caps for up to ``websocket.send_timeout_seconds``, so a peer
    that never completed the closing handshake could hold accepted sockets
    over the memory budget.
    """
    import backend.websocket as ws_mod

    monkeypatch.setattr(st.c, "ws_send_timeout", 0.05, raising=False)
    mgr = WSManager()
    monkeypatch.setattr(ws_mod, "ws_mgr", mgr)
    ws = _AcceptFailsAfter101("203.0.113.7") if kind == "accept-failure" else _RejectedWS("203.0.113.7")

    async def refuse(_ws, _ip):
        return AdmissionReject.MAX_CONNECTIONS

    if kind == "origin":
        monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda origin: False)
    else:
        monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda origin: True)
    if kind == "admission":
        monkeypatch.setattr(mgr, "connect", refuse)

    async def scenario():
        task = asyncio.create_task(ws_mod.websocket_endpoint(ws))
        await asyncio.wait_for(ws.closing.wait(), 1)
        assert mgr._charged() == 1, "a parked rejection was not charged globally"
        assert mgr._charged_for("203.0.113.7") == 1, "a parked rejection was not charged to its IP"
        ws.release.set()
        if kind == "accept-failure":
            with pytest.raises(RuntimeError, match="simulated accept failure"):
                await asyncio.wait_for(task, 1)
        else:
            await asyncio.wait_for(task, 1)
        assert mgr._charged() == 1, "a draining rejection was released on endpoint exit"
        assert mgr._charged_for("203.0.113.7") == 1
        await asyncio.sleep(0.6)
        assert mgr._charged() == 0, "the drain timer never released the rejection"
        assert mgr._charged_for("203.0.113.7") == 0

    asyncio.run(scenario())


def test_refusal_flood_cannot_accept_past_either_cap(monkeypatch, fast_drain):
    """16 forbidden-origin refusals from one IP occupy at most one cap's worth.

    Pre-fix every refusal called ``accept()`` and was charged afterwards with no
    cap check, so a peer whose closes never completed grew the accepted
    population without bound. A refusal is now measured against both caps:
    handshakes over budget are closed before ``accept()`` (HTTP 403 in
    production), occupy no slot, and never reach the close-parking path.
    """
    import backend.websocket as ws_mod

    monkeypatch.setattr(st.c, "ws_send_timeout", 2, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections", 4, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", 4, raising=False)
    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda _origin: False)
    mgr = WSManager()
    monkeypatch.setattr(ws_mod, "ws_mgr", mgr)
    ip = "203.0.113.7"

    async def scenario():
        peers = [_RejectedWS(ip) for _ in range(16)]
        tasks = {ws: asyncio.create_task(ws_mod.websocket_endpoint(ws)) for ws in peers}
        observed: list[tuple[int, int, int]] = []
        try:
            for _ in range(1000):
                await asyncio.sleep(0)
                observed.append(
                    (mgr._charged(), mgr._charged_for(ip), len(mgr._closing))
                )
                if all(ws.closing.is_set() for ws in peers):
                    break
            assert all(ws.closing.is_set() for ws in peers), \
                "not every refusal reached its close"

            accepted = [ws for ws in peers if ws.accepted]
            assert len(accepted) == 4, \
                f"{len(accepted)} of 16 refusals accepted past the cap"
            assert mgr._charged() == 4
            assert mgr._charged_for(ip) == 4
            assert len(mgr._closing) == 4
            for ws in peers:
                if ws.accepted:
                    continue
                assert ws not in mgr._closing and ws not in mgr.connections, \
                    "an over-cap refusal was charged"

            # Completing the close does not release the transport's slot; the
            # drain timer owns it, so the global cap stays full until it fires.
            first = accepted[0]
            first.release.set()
            await asyncio.wait_for(tasks[first], 2)
            assert mgr._charged() == 4, "a finished refusal released its transport charge"
            await asyncio.sleep(0.6)
            assert mgr._charged() == 0, "the drain timers never released the refusals"
            legit = _FastWS("198.51.100.9")
            assert await mgr.connect(legit, "198.51.100.9") is legit, \
                "a legitimate handshake was refused after the drains released"
            assert mgr._charged() == 1
            mgr.disconnect(legit)
        finally:
            for ws in peers:
                ws.release.set()
            await asyncio.gather(*tasks.values(), return_exceptions=True)

        assert mgr._charged() == 0, "the refusal charge outlived the transport drain"
        assert mgr.connections == [] and mgr._closing == {}
        assert mgr._live_by_ip == {} and mgr._reserved_by_ip == {}
        assert mgr._reservations == 0
        assert max(global_n for global_n, _ip_n, _closing_n in observed) <= 4
        assert max(ip_n for _global_n, ip_n, _closing_n in observed) <= 4
        assert max(closing_n for _global_n, _ip_n, closing_n in observed) <= 4

    asyncio.run(scenario())


def test_per_ip_refusal_budget_is_isolated(monkeypatch, fast_drain):
    """One peer's refusals cannot spend another peer's per-IP refusal budget."""
    import backend.websocket as ws_mod

    monkeypatch.setattr(st.c, "ws_send_timeout", 2, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections", 10, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", 2, raising=False)
    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda _origin: False)
    mgr = WSManager()
    monkeypatch.setattr(ws_mod, "ws_mgr", mgr)

    async def scenario():
        a = [_RejectedWS("198.51.100.1") for _ in range(4)]
        b = [_RejectedWS("198.51.100.2") for _ in range(4)]
        tasks = {
            ws: asyncio.create_task(ws_mod.websocket_endpoint(ws))
            for ws in [*a, *b]
        }
        try:
            for _ in range(1000):
                await asyncio.sleep(0)
                if all(ws.closing.is_set() for ws in [*a, *b]):
                    break
            assert [ws.accepted for ws in a] == [True, True, False, False]
            assert [ws.accepted for ws in b] == [True, True, False, False]
            assert mgr._charged_for("198.51.100.1") == 2
            assert mgr._charged_for("198.51.100.2") == 2
            assert mgr._charged() == 4
            assert await mgr.connect(
                _FastWS("198.51.100.1"), "198.51.100.1",
            ) is AdmissionReject.MAX_CONNECTIONS_PER_IP, \
                "A's extra refusals did not count against A"
            assert await mgr.connect(
                _FastWS("198.51.100.2"), "198.51.100.2",
            ) is AdmissionReject.MAX_CONNECTIONS_PER_IP
            other = _FastWS("198.51.100.3")
            assert await mgr.connect(other, "198.51.100.3") is other, \
                "a third IP was blocked by two saturated peers"
            mgr.disconnect(other)
        finally:
            for ws in [*a, *b]:
                ws.release.set()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            await asyncio.sleep(0.6)

        assert mgr._charged() == 0
        assert mgr._live_by_ip == {} and mgr._reserved_by_ip == {}
        assert mgr._closing == {} and mgr._reservations == 0
        assert mgr._drains == {}

    asyncio.run(scenario())


_SUBPROCESS_APP = """
import sys

import backend.state as st
import backend.websocket as ws_mod
from backend.websocket import WSManager
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute

mgr = WSManager()


class _Charge:
    client = None


# One charged refusal already occupies the global cap: every later refusal is
# over budget and must be denied before accept.
mgr.charge_rejected(_Charge(), "198.51.100.1")
ws_mod.ws_mgr = mgr

st.c.ws_max_connections = 1
st.c.ws_max_connections_per_ip = 1
st.c.ws_send_timeout = 0.5
st.c.allowed_ws_origins = {"http://allowed.invalid"}

app = Starlette(routes=[WebSocketRoute("/ws", ws_mod.websocket_endpoint)])

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(sys.argv[1]),
        log_level="error",
        lifespan="off",
        ws="websockets-sansio",
    )
"""


def _ws_handshake(port: int, origin: str) -> bytes:
    import base64
    import os
    import socket

    key = base64.b64encode(os.urandom(16)).decode()
    request = (
        "GET /ws HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        f"Origin: {origin}\r\n"
        "\r\n"
    ).encode()
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        received = bytearray()
        try:
            while len(received) <= 65536:
                data = sock.recv(4096)
                if not data:
                    break
                received.extend(data)
        except TimeoutError:
            # A 101 that never closes is the pre-fix behaviour; keep what
            # arrived so the assertion reports it instead of a bare timeout.
            pass
    return bytes(received)


def test_uvicorn_denies_over_cap_refusals_before_accept(tmp_path):
    """Pinned uvicorn answers an over-cap refusal with 403, never 101.

    The pre-accept close is the whole point of the fix - an accepted refusal's
    transport outlives the endpoint task on uvicorn 0.55, so accepting it is
    exactly the unbounded socket the cap is meant to refuse. This runs the real
    handler over a real socket to pin the platform's framing (HTTP 403 + EOF),
    which a fake ``accept``/``close`` cannot prove.
    """
    import os
    import socket
    import subprocess
    import sys
    import time
    from pathlib import Path

    pytest.importorskip("uvicorn")
    pytest.importorskip("websockets")
    pytest.importorskip("uvicorn.protocols.websockets.websockets_sansio_impl")

    script = tmp_path / "ws_refusal_app.py"
    script.write_text(_SUBPROCESS_APP, encoding="utf-8")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    log_path = tmp_path / "uvicorn.log"
    repo_root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_root + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, str(script), str(port)],
            env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        break
                except OSError:
                    if proc.poll() is not None or time.monotonic() > deadline:
                        raise AssertionError(
                            "uvicorn did not start:\n" + log_path.read_text(encoding="utf-8")
                        ) from None
                    time.sleep(0.05)

            responses = [_ws_handshake(port, "http://evil.invalid") for _ in range(5)]
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    first_lines = [response.split(b"\r\n", 1)[0] for response in responses]
    assert all(b" 403 " in line for line in first_lines), first_lines
    assert not any(b" 101 " in line for line in first_lines), first_lines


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


@pytest.mark.parametrize(
    ("frame", "unit"),
    [
        ({"text": "\u00e9" * 10241}, "characters"),
        ({"bytes": b"x" * 10241}, "bytes"),
    ],
)
def test_oversized_frame_warning_names_the_measured_unit(monkeypatch, caplog, frame, unit):
    """The text cap counts characters; the binary cap counts bytes.

    A text frame of 10,241 `é` characters is 20,482 UTF-8 bytes. The old
    warning always said "bytes", so the operator read a byte count the handler
    never measured. The cap and the 1009 close were already correct.
    """
    import backend.websocket as ws_mod

    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda _origin: True)
    monkeypatch.setattr(st.c, "ws_send_timeout", 0.1, raising=False)
    ws = _ScriptedWS([{"type": "websocket.receive", **frame}])

    with caplog.at_level(logging.WARNING, logger=st.log.name):
        asyncio.run(ws_mod.websocket_endpoint(ws))

    assert [code for code, _reason in ws.closed] == [1009]
    offset = 10241
    if unit == "characters":
        assert offset == len(frame["text"])
        assert len(frame["text"].encode()) == 2 * offset
        expected = f"oversized text message ({offset} characters"
    else:
        expected = f"oversized binary message ({offset} bytes"
    message = next(record.getMessage() for record in caplog.records
                   if "oversized" in record.getMessage())
    assert expected in message
