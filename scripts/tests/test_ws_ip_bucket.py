"""S3-R31-1: WS admission is keyed by the canonical source bucket.

``WSManager`` used the raw ``ws.client.host`` for ``_live_by_ip`` and
``_reserved_by_ip``, so one IPv6 /64 got a fresh per-IP allowance for every
interface address. The manager now keys both maps through the same
``ip_bucket`` the HTTP limiters use and keeps the raw address only for the log
word. The live case drives a private uvicorn listener through the shipped
trusted-loopback proxy-header path.
"""
from __future__ import annotations

import asyncio

import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

import backend.state as st
from backend.ipbucket import ip_bucket
from backend.websocket import AdmissionReject, WSManager

V6_1 = "2001:db8:1:2::1"
V6_2 = "2001:db8:1:2::2"
V6_3 = "2001:db8:1:2::3"
V6_BUCKET = "v6:2001:db8:1:2::/64"


class _FakeWS:
    def __init__(self):
        self.accepted = False
        self.closed: list[tuple[int, str]] = []

    async def accept(self):
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append((code, reason))


def _caps(monkeypatch, per_ip: int, global_cap: int = 100):
    monkeypatch.setattr(st.c, "ws_max_connections", global_cap, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", per_ip, raising=False)


@pytest.mark.parametrize(("host", "expected"), [
    ("203.0.113.9", "v4:203.0.113.9"),
    ("203.0.113.10", "v4:203.0.113.10"),
    (V6_1, V6_BUCKET),
    (V6_2, V6_BUCKET),
    ("::ffff:203.0.113.9", "v4:203.0.113.9"),
    ("", "raw:"),
    (None, "raw:"),
    ("not-an-address", "raw:not-an-address"),
])
def test_the_ws_source_bucket_is_the_canonical_address_bucket(host, expected):
    assert ip_bucket(host) == expected


def test_one_ipv6_64_spends_one_per_ip_allowance(monkeypatch):
    """Three interface addresses in one /64: the third hits the cap of two."""
    _caps(monkeypatch, per_ip=2)

    async def scenario():
        mgr = WSManager()
        peers = [_FakeWS() for _ in range(3)]
        results = [
            await mgr.connect(ws, host)
            for ws, host in zip(peers, (V6_1, V6_2, V6_3), strict=True)
        ]
        return mgr, peers, results

    mgr, peers, results = asyncio.run(scenario())
    assert results[0] is peers[0] and results[1] is peers[1]
    assert results[2] is AdmissionReject.MAX_CONNECTIONS_PER_IP
    assert mgr._charged_for(V6_1) == 2
    assert mgr._charged_for(V6_2) == 2
    assert mgr._charged_for(V6_3) == 2
    assert list(mgr._live_by_ip) == [V6_BUCKET], "the raw /128 leaked into the cap"
    assert mgr._ips[peers[0]] == V6_BUCKET, "only the log word keeps the raw address"


def test_ipv4_addresses_keep_separate_buckets_and_mapped_v6_collapses(monkeypatch):
    _caps(monkeypatch, per_ip=1)

    async def scenario():
        mgr = WSManager()
        first, second = _FakeWS(), _FakeWS()
        assert await mgr.connect(first, "203.0.113.9") is first
        assert await mgr.connect(second, "203.0.113.10") is second
        mapped = _FakeWS()
        assert await mgr.connect(
            mapped, "::ffff:203.0.113.9",
        ) is AdmissionReject.MAX_CONNECTIONS_PER_IP, "mapped v6 got a second allowance"
        return mgr, first

    mgr, _first = asyncio.run(scenario())
    assert mgr._live_by_ip == {"v4:203.0.113.9": 1, "v4:203.0.113.10": 1}


def test_absent_and_unparseable_peers_use_raw_spellings(monkeypatch):
    """A missing peer is one shared unknown bucket, not a fresh allowance."""
    _caps(monkeypatch, per_ip=1)

    async def scenario():
        mgr = WSManager()
        absent = _FakeWS()
        assert await mgr.connect(absent, None) is absent
        empty = await mgr.connect(_FakeWS(), "")
        unparsable = _FakeWS()
        assert await mgr.connect(unparsable, "not-an-address") is unparsable
        same_unparsable = await mgr.connect(_FakeWS(), "not-an-address")
        return mgr, empty, same_unparsable

    mgr, empty, same_unparsable = asyncio.run(scenario())
    assert empty is AdmissionReject.MAX_CONNECTIONS_PER_IP
    assert same_unparsable is AdmissionReject.MAX_CONNECTIONS_PER_IP
    assert mgr._live_by_ip == {"raw:": 1, "raw:not-an-address": 1}


def test_a_retired_socket_stays_charged_to_its_bucket(monkeypatch):
    _caps(monkeypatch, per_ip=2)

    async def scenario():
        mgr = WSManager()
        ws = _FakeWS()
        assert await mgr.connect(ws, V6_2) is ws
        mgr._retire(ws, 1013, "send timeout")
        assert mgr._closing[ws] == V6_BUCKET
        assert mgr._charged_for(V6_1) == 1
        mgr.disconnect(ws)  # the endpoint's finally: not the release owner
        assert mgr._charged() == 1
        mgr._release_drains()
        assert mgr._charged() == 0
        assert mgr._live_by_ip == {}

    asyncio.run(scenario())


def test_live_ipv6_64_gets_one_per_ip_allowance(tmp_path):
    """Three distinct /128 addresses in one /64 trip a live per-IP cap of two."""
    from _ws_live import ALLOWED_ORIGIN, open_ws, start_server, stop_server

    proc, port, _log = start_server(
        tmp_path,
        ws_max_connections=2000,
        ws_max_connections_per_ip=2,
        ws_send_timeout=0.5,
        allowed_ws_origins={ALLOWED_ORIGIN},
    )
    sockets = []
    try:
        first, first_response = open_ws(port, forwarded_for=V6_1)
        second, second_response = open_ws(port, forwarded_for=V6_2)
        third, third_response = open_ws(port, forwarded_for=V6_3)
        sockets.extend(sock for sock in (first, second, third) if sock is not None)

        assert b" 101 " in first_response.split(b"\r\n", 1)[0], first_response
        assert b" 101 " in second_response.split(b"\r\n", 1)[0], second_response
        assert b" 403 " in third_response.split(b"\r\n", 1)[0], (
            "a third address in the same /64 was admitted: " + repr(third_response))

        outside, outside_response = open_ws(port, forwarded_for="2001:db8:1:3::1")
        if outside is not None:
            sockets.append(outside)
        assert b" 101 " in outside_response.split(b"\r\n", 1)[0], outside_response
    finally:
        for sock in sockets:
            sock.close()
        stop_server(proc)
