"""S3-R31-2: an accepted server close stays charged through the transport drain.

Uvicorn's pinned sans-io protocol queues ``websocket.disconnect`` when the app
queues the close and closes the transport ``close_timeout`` later. The endpoint
therefore exits while the accepted socket and its buffer are still resident, so
the manager transfers every server-closed socket to a timer-owned drain. These
tests cover every accepted close path, the capability pin on the timeout, the
one release owner, and the live churn/refusal/normal-disconnect cases.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

import backend.state as st
import backend.websocket as ws_mod
from backend.websocket import AdmissionReject, WSManager


class _ScriptedWS:
    """A registered connection that replays a fixed receive script."""

    def __init__(self, frames=None, host: str = "203.0.113.7", *, fail=False,
                 accept_state=None):
        self.client = SimpleNamespace(host=host)
        self.headers = {}
        self.accepted = False
        self.closed: list[tuple[int, str]] = []
        self.received = 0
        self._frames = list(frames or [])
        self._fail = fail
        self.client_state = accept_state

    async def accept(self):
        self.accepted = True
        if self.client_state is not None:
            raise RuntimeError("simulated accept failure after the 101")

    async def receive(self):
        self.received += 1
        if self._fail:
            raise RuntimeError("simulated handler failure")
        if self._frames:
            return self._frames.pop(0)
        return {"type": "websocket.disconnect", "code": 1000}

    async def send_text(self, _text: str):
        pass

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append((code, reason))


def _oversized_frame() -> dict:
    return {"type": "websocket.receive", "bytes": b"x" * (10 * 1024 + 1)}


def _frame_budget_frames() -> list[dict]:
    return [{"type": "websocket.receive", "text": "{}"} for _ in range(121)]


def _invalid_json_frames() -> list[dict]:
    return [{"type": "websocket.receive", "text": "{"} for _ in range(33)]


@pytest.fixture
def fast_drain(monkeypatch):
    monkeypatch.setattr(ws_mod, "WS_TRANSPORT_CLOSE_TIMEOUT", 0.05)
    monkeypatch.setattr(st.c, "ws_send_timeout", 0.05, raising=False)


def test_installed_sansio_close_timeout_is_within_the_pin():
    """The pinned constant is a capability claim about the shipped protocol."""
    uvicorn = pytest.importorskip("uvicorn")
    auto = pytest.importorskip("uvicorn.protocols.websockets.auto")
    sansio = pytest.importorskip(
        "uvicorn.protocols.websockets.websockets_sansio_impl")

    assert auto.AutoWebSocketsProtocol is sansio.WebSocketsSansIOProtocol, (
        "the shipped default protocol is no longer the sans-io implementation "
        "this drain pin describes")
    config = uvicorn.Config(
        app=lambda _scope, _receive, _send: None,
        ws="websockets-sansio", log_level="critical",
    )
    server_state = SimpleNamespace(connections=set(), tasks=set(), default_headers=[])
    loop = asyncio.new_event_loop()
    try:
        protocol = sansio.WebSocketsSansIOProtocol(config, server_state, {}, loop)
    finally:
        loop.close()
    assert protocol.close_timeout <= ws_mod.WS_TRANSPORT_CLOSE_TIMEOUT, (
        f"installed uvicorn close_timeout={protocol.close_timeout}s exceeds "
        f"the drain pin {ws_mod.WS_TRANSPORT_CLOSE_TIMEOUT}s; raise the pin "
        "so an accepted socket stays charged through the transport close")


@pytest.mark.parametrize(("kind", "frames", "fail", "origin_ok", "code"), [
    ("oversized", [_oversized_frame()], False, True, 1009),
    ("frame-rate", _frame_budget_frames(), False, True, 1013),
    ("invalid-json", _invalid_json_frames(), False, True, 1008),
    ("handler-error", [], True, True, 1011),
    ("forbidden-origin", [], False, False, 4403),
])
def test_every_endpoint_server_close_is_drain_owned(
    monkeypatch, fast_drain, kind, frames, fail, origin_ok, code,
):
    monkeypatch.setattr(st.c, "ws_max_connections", 10, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", 10, raising=False)
    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda _origin: origin_ok)
    mgr = WSManager()
    monkeypatch.setattr(ws_mod, "ws_mgr", mgr)
    ws = _ScriptedWS(frames, fail=fail)

    async def scenario():
        await ws_mod.websocket_endpoint(ws)
        assert ws in mgr._closing, f"{kind}: the server close was not charged"
        assert ws in mgr._drains, f"{kind}: the drain timer does not own the release"
        assert [closed for closed, _reason in ws.closed] == [code], ws.closed
        mgr.disconnect(ws)  # the endpoint's finally must not release a drain
        assert mgr._charged() == 1, f"{kind}: endpoint exit released the socket"
        await asyncio.sleep(0.1)
        assert mgr._charged() == 0, f"{kind}: the drain timer never released it"
        assert mgr._drains == {} and mgr._closing == {}

    asyncio.run(scenario())


def test_an_accept_failure_after_the_101_is_drain_owned(monkeypatch, fast_drain):
    monkeypatch.setattr(st.c, "ws_max_connections", 10, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", 10, raising=False)
    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda _origin: True)
    mgr = WSManager()
    monkeypatch.setattr(ws_mod, "ws_mgr", mgr)
    ws = _ScriptedWS(accept_state=SimpleNamespace(name="CONNECTED"))

    async def scenario():
        with pytest.raises(RuntimeError, match="simulated accept failure"):
            await ws_mod.websocket_endpoint(ws)
        assert ws in mgr._drains and mgr._charged() == 1
        mgr.disconnect(ws)
        assert mgr._charged() == 1
        await asyncio.sleep(0.1)
        assert mgr._charged() == 0

    asyncio.run(scenario())


def test_ordinary_client_disconnect_releases_immediately(monkeypatch):
    monkeypatch.setattr(st.c, "ws_max_connections", 10, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", 10, raising=False)
    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda _origin: True)
    mgr = WSManager()
    monkeypatch.setattr(ws_mod, "ws_mgr", mgr)
    ws = _ScriptedWS([])

    async def scenario():
        await ws_mod.websocket_endpoint(ws)
        assert mgr._charged() == 0, "a client disconnect waited for a timer"
        assert mgr._drains == {}

    asyncio.run(scenario())


def test_a_reconnecting_peer_is_refused_until_its_old_socket_drains(monkeypatch, fast_drain):
    monkeypatch.setattr(st.c, "ws_max_connections", 1, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", 1, raising=False)

    async def scenario():
        mgr = WSManager()
        first = _ScriptedWS([])
        assert await mgr.connect(first, "198.51.100.4") is first
        mgr._retire(first, 1013, "send timeout")
        second = _ScriptedWS([])
        assert await mgr.connect(
            second, "198.51.100.4",
        ) is AdmissionReject.MAX_CONNECTIONS, \
            "a reconnecting peer was admitted while its old socket drained"
        await asyncio.sleep(0.1)
        assert await mgr.connect(second, "198.51.100.4") is second
        mgr.disconnect(second)
        assert mgr._charged() == 0

    asyncio.run(scenario())


def test_close_all_cancels_drains_without_closing_them_again(monkeypatch, fast_drain):
    monkeypatch.setattr(st.c, "ws_send_timeout", 0.1, raising=False)

    async def scenario():
        mgr = WSManager()
        peers = [_ScriptedWS([]) for _ in range(2)]
        for ws in peers:
            assert await mgr.connect(ws, "198.51.100.4") is ws
            mgr._begin_drain(ws)
        assert mgr._charged() == 2 and len(mgr._drains) == 2
        await asyncio.wait_for(mgr.close_all(), 1)
        assert mgr._charged() == 0
        assert mgr._drains == {} and mgr._closing == {}
        assert all(ws.closed == [] for ws in peers), \
            "shutdown sent a second close to a drain-owned socket"
        await asyncio.sleep(0.1)
        assert mgr._charged() == 0, "a cancelled timer released a second charge"

    asyncio.run(scenario())


def test_live_churn_keeps_the_per_ip_cap_full(tmp_path):
    """32 accepted sockets x 3 cycles: every later handshake is 403."""
    from _ws_live import ALLOWED_ORIGIN, open_ws, send_text, start_server, stop_server

    proc, port, log = start_server(
        tmp_path,
        ws_max_connections=32,
        ws_max_connections_per_ip=32,
        ws_send_timeout=5.0,
        allowed_ws_origins={ALLOWED_ORIGIN},
    )
    sockets = []
    try:
        for index in range(32):
            sock, response = open_ws(port)
            assert sock is not None and b" 101 " in response.split(b"\r\n", 1)[0], (
                index, response)
            sockets.append(sock)
        for sock in sockets:
            send_text(sock, "x" * (10 * 1024 + 1))
        time.sleep(0.2)  # let uvicorn queue every 1009 close

        for cycle in range(2, 4):
            for index in range(32):
                refused, response = open_ws(port)
                assert refused is None and b" 403 " in response.split(b"\r\n", 1)[0], (
                    cycle, index, response, log.read_text(encoding="utf-8"))
        fresh, response = open_ws(port)
        assert fresh is None and b" 403 " in response.split(b"\r\n", 1)[0], (
            "the 33rd handshake was admitted while 32 closes drained: " + repr(response))
    finally:
        for sock in sockets:
            sock.close()
        stop_server(proc)


def test_live_forbidden_origin_refusals_stay_charged(tmp_path):
    """Accepted 4403 refusals hold their slots through the transport drain."""
    from _ws_live import ALLOWED_ORIGIN, open_ws, start_server, stop_server

    proc, port, log = start_server(
        tmp_path,
        ws_max_connections=10,
        ws_max_connections_per_ip=2,
        ws_send_timeout=0.5,
        allowed_ws_origins={ALLOWED_ORIGIN},
    )
    sockets = []
    try:
        first, first_response = open_ws(port, origin="http://evil.invalid")
        second, second_response = open_ws(port, origin="http://evil.invalid")
        sockets.extend(sock for sock in (first, second) if sock is not None)
        assert b" 101 " in first_response.split(b"\r\n", 1)[0], first_response
        assert b" 101 " in second_response.split(b"\r\n", 1)[0], second_response

        for index in range(4):
            refused, response = open_ws(port, origin="http://evil.invalid")
            assert refused is None and b" 403 " in response.split(b"\r\n", 1)[0], (
                index, response, log.read_text(encoding="utf-8"))
    finally:
        for sock in sockets:
            sock.close()
        stop_server(proc)


def test_live_client_close_releases_the_slot_immediately(tmp_path):
    from _ws_live import ALLOWED_ORIGIN, open_ws, send_close, start_server, stop_server

    proc, port, log = start_server(
        tmp_path,
        ws_max_connections=10,
        ws_max_connections_per_ip=1,
        ws_send_timeout=0.5,
        allowed_ws_origins={ALLOWED_ORIGIN},
    )
    first = None
    try:
        first, response = open_ws(port)
        assert first is not None and b" 101 " in response.split(b"\r\n", 1)[0], response
        send_close(first, 1000)

        deadline = time.monotonic() + 3
        while True:
            second, second_response = open_ws(port)
            if second is not None and b" 101 " in second_response.split(b"\r\n", 1)[0]:
                second.close()
                break
            assert time.monotonic() < deadline, (
                "a clean client close did not release its slot: "
                + repr(second_response) + log.read_text(encoding="utf-8"))
            time.sleep(0.05)
    finally:
        if first is not None:
            first.close()
        stop_server(proc)
