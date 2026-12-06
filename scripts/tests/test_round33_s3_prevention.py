"""Round-33 S3 prevention tests - every finding fails on the audited tree.

These pin the five S3 audit findings and the adjacent recheck finding N1:
the late-success WebSocket drain, the custom CSS ``?v=`` mismatch, the
``python -m backend.main`` transport-env gap, the validate OpenAPI budget
sentence, the documented push-auth key length, and the mtime-preserving bundle
replacement. Controls keep the stalled-close hold, the late-success-after-
normal-window hold, and the legal ``UVICORN_WS_PING_INTERVAL=0`` behaviour.

The tests assert observable contracts, not one implementation: the WS cases
drive the public manager, the CSS cases drive the served route and generated
URL, and the runner cases start the documented module entry point.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import re
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import backend.state as st
import backend.websocket as ws_mod
from backend import main as backend_main
from backend import routes
from backend.http_utils import short_hash
from backend.main import app
from backend.validation import canonical_b64url
from backend.websocket import AdmissionReject, WSManager

ROOT = Path(__file__).resolve().parents[2]
IMMUTABLE = "public, max-age=31536000, immutable"
DOCS_ALLOWED_ORIGIN = "https://your-domain.example.com"
CANONICAL_AUTH = "MDEyMzQ1Njc4OWFiY2RlZg"


# ── S3-R33-1: a parked close that succeeds holds the transport window ───────


def _ws_world(monkeypatch, *, transport: float, stalled: float, send_timeout: float,
              per_ip: int = 1):
    monkeypatch.setattr(ws_mod, "WS_TRANSPORT_CLOSE_TIMEOUT", transport)
    monkeypatch.setattr(ws_mod, "WS_STALLED_CLOSE_TIMEOUT", stalled)
    monkeypatch.setattr(st.c, "ws_send_timeout", send_timeout, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections", 10, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", per_ip, raising=False)


class _ParkedCloseWS:
    def __init__(self, park: float):
        self.park = park
        self.finished: float | None = None

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        await asyncio.sleep(self.park)
        self.finished = asyncio.get_running_loop().time()


class _StuckCloseWS:
    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        await asyncio.sleep(5.0)


def _own(mgr: WSManager, ws, bucket: str = "v4:127.0.0.1") -> None:
    mgr.connections.append(ws)
    mgr._ips[ws] = bucket
    mgr._live_by_ip[bucket] = 1


def test_ws_late_success_close_holds_until_the_transport_window(monkeypatch):
    """S3-R33-1: success at close_finished must hold through the transport window."""
    _ws_world(monkeypatch, transport=0.4, stalled=2.0, send_timeout=1.0)

    async def scenario():
        loop = asyncio.get_running_loop()
        mgr = WSManager()
        ws = _ParkedCloseWS(0.15)
        _own(mgr, ws)
        mgr._begin_drain(ws)
        assert await mgr.close_bounded(ws, 1009, "message too big") is True
        assert ws.finished is not None
        # The close queued at ws.finished; the transport window starts there.
        await asyncio.sleep(max(0.0, ws.finished + 0.37 - loop.time()))
        held = mgr._charged()
        over = mgr._over_cap("127.0.0.1")
        await asyncio.sleep(max(0.0, ws.finished + 0.50 - loop.time()))
        return held, over, mgr._charged()

    held, over, released = asyncio.run(scenario())
    assert held == 1, "the drain released the slot before close_finished + window"
    assert over is AdmissionReject.MAX_CONNECTIONS_PER_IP, (
        "a same-source handshake was admitted over the per-source cap")
    assert released == 0, "the slot never released after the transport window"


def test_ws_timed_out_close_still_holds_to_the_stalled_deadline(monkeypatch):
    """Control: a close that never reached the wire keeps its charge."""
    _ws_world(monkeypatch, transport=0.2, stalled=1.5, send_timeout=0.05)

    async def scenario():
        loop = asyncio.get_running_loop()
        mgr = WSManager()
        ws = _StuckCloseWS()
        _own(mgr, ws)
        mgr._begin_drain(ws)
        assert await mgr.close_bounded(ws, 1013, "send timeout") is False
        await asyncio.sleep(max(0.0, loop.time() + 0.30 - loop.time()))
        held = mgr._charged()
        armed = ws in mgr._drains
        mgr._release_drains()
        return held, armed

    held, armed = asyncio.run(scenario())
    assert held == 1, "a stalled close released before the stalled deadline"
    assert armed, "the stalled close lost its drain timer"


def test_ws_success_after_the_normal_window_keeps_the_stalled_deadline(monkeypatch):
    """Control: a success that arrives after the normal timer cannot shorten it."""
    _ws_world(monkeypatch, transport=0.2, stalled=1.0, send_timeout=1.0)

    async def scenario():
        loop = asyncio.get_running_loop()
        mgr = WSManager()
        ws = _ParkedCloseWS(0.35)
        _own(mgr, ws)
        start = loop.time()
        mgr._begin_drain(ws)
        assert await mgr.close_bounded(ws, 1009, "message too big") is True
        # The normal timer fired at start+0.2 and re-armed to start+1.2. The
        # 0.35 s success is too late to replace that stalled deadline.
        await asyncio.sleep(max(0.0, start + 0.55 - loop.time()))
        held = mgr._charged()
        await asyncio.sleep(max(0.0, start + 1.35 - loop.time()))
        return held, mgr._charged()

    held, released = asyncio.run(scenario())
    assert held == 1, "a late success shortened the stalled deadline"
    assert released == 0, "the slot never released after the stalled deadline"


# ── S3-R33-2 / N1: one bundle owns both the body and its ?v= ───────────────


def _css_world(tmp_path, monkeypatch):
    repo_dir = tmp_path / "frontend"
    repo_dir.mkdir()
    (repo_dir / "tailwind.min.css").write_bytes(b"/* repo copy */\nbody{color:black}\n")
    custom = tmp_path / "custom-tailwind.min.css"
    monkeypatch.setattr(st, "FRONTEND_DIR", repo_dir)
    monkeypatch.setattr(st, "BUILT_CSS_PATH", custom)
    routes._file_version_cache.clear()
    return custom


def test_built_css_override_serves_and_versions_the_same_bundle(
        tmp_path, monkeypatch, fresh_db):
    """S3-R33-2: generated and validated ?v= name the served custom bundle."""
    custom = _css_world(tmp_path, monkeypatch)
    first_bytes = b"/* custom A */\nbody{color:red}\n"
    custom.write_bytes(first_bytes)
    version = routes._file_version("tailwind.min.css")
    assert version == short_hash(first_bytes), (
        "the generated ?v= names the repo file, not the served BUILT_CSS_PATH")

    url = routes.static_asset_url("tailwind.min.css")
    assert url.endswith(f"?v={version}")
    client = TestClient(app)
    first = client.get(url, headers={"Accept-Encoding": "identity"})
    assert first.status_code == 200
    assert first.content == first_bytes
    assert first.headers["cache-control"] == IMMUTABLE

    stat = custom.stat()
    replacement = b"/* custom B */\nbody{color:blu}\n"
    assert len(replacement) == len(first_bytes)
    custom.write_bytes(replacement)
    os.utime(custom, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert custom.stat().st_mtime_ns == stat.st_mtime_ns
    assert custom.stat().st_size == stat.st_size

    second = client.get(url, headers={"Accept-Encoding": "identity"})
    assert second.status_code == 200
    assert second.content == replacement
    assert second.headers["cache-control"] == "no-cache", (
        "the old immutable URL served different bytes after replacement")
    fresh_version = routes._file_version("tailwind.min.css")
    assert fresh_version == short_hash(replacement)
    assert routes.static_asset_url("tailwind.min.css").endswith(
        f"?v={fresh_version}")
    assert fresh_version != version


def test_built_css_version_detects_mtime_preserving_replacement(tmp_path, monkeypatch):
    """S3-R33-N1: same mtime and size still invalidate when the bytes change."""
    custom = _css_world(tmp_path, monkeypatch)
    first_bytes = b"/* custom A */\nbody{color:red}\n"
    replacement = b"/* custom B */\nbody{color:blu}\n"
    assert len(replacement) == len(first_bytes)
    custom.write_bytes(first_bytes)
    v1 = routes._file_version("tailwind.min.css")
    assert v1 == short_hash(first_bytes)

    stat = custom.stat()
    custom.write_bytes(replacement)
    os.utime(custom, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert custom.stat().st_mtime_ns == stat.st_mtime_ns
    assert custom.stat().st_size == stat.st_size
    v2 = routes._file_version("tailwind.min.css")
    assert v2 == short_hash(replacement), (
        "an mtime-preserving, same-size replacement kept the old immutable URL")
    assert v1 != v2


# ── S3-R33-3: the runner forwards the image-owned transport bounds ─────────


def _free_port() -> int:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def _runner_env(port: int, **extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update({"HOST": "127.0.0.1", "PORT": str(port), "PYTHONUNBUFFERED": "1"})
    env.update(extra)
    return env


def _wait_live(port: int, proc: subprocess.Popen, log_path: Path) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(
                f"runner exited before /livez:\n{log_path.read_text(encoding='utf-8')}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5) as sock:
                sock.sendall(b"GET /livez HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                if b"200" in sock.recv(256).split(b"\r\n", 1)[0]:
                    return
        except OSError:
            pass
        time.sleep(0.1)
    raise AssertionError(
        f"runner did not serve /livez:\n{log_path.read_text(encoding='utf-8')}")


def _handshake(port: int) -> tuple[socket.socket, bytes]:
    key = base64.b64encode(os.urandom(16)).decode()
    request = (
        "GET /ws HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        f"Origin: {DOCS_ALLOWED_ORIGIN}\r\n\r\n"
    ).encode()
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    sock.sendall(request)
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 65_536:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return sock, data


def _send_binary(sock: socket.socket, size: int) -> None:
    mask = os.urandom(4)
    header = bytearray([0x82])
    if size < 126:
        header.append(0x80 | size)
    elif size < 65_536:
        header.append(0x80 | 126)
        header += struct.pack("!H", size)
    else:
        header.append(0x80 | 127)
        header += struct.pack("!Q", size)
    header += mask
    payload = bytearray(os.urandom(size))
    for index in range(size):
        payload[index] ^= mask[index % 4]
    sock.sendall(bytes(header) + bytes(payload))


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def test_runner_forwards_ws_max_size_env(tmp_path):
    """S3-R33-3: UVICORN_WS_MAX_SIZE must reach uvicorn before the app cap."""
    port = _free_port()
    log_path = tmp_path / "runner_ws_max.log"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "backend.main"],
            cwd=str(ROOT),
            env=_runner_env(port, UVICORN_WS_MAX_SIZE="65536"),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            _wait_live(port, proc, log_path)
            sock, response = _handshake(port)
            try:
                assert b"101" in response, response
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    _send_binary(sock, 1024 * 1024)
                    sock.settimeout(8.0)
                    with contextlib.suppress(OSError):
                        sock.recv(65_536)
            finally:
                sock.close()
            time.sleep(0.5)
            text = log_path.read_text(encoding="utf-8")
            assert "WS oversized binary message" not in text, (
                "the runner ignored UVICORN_WS_MAX_SIZE; the app saw the 1 MiB frame")
        finally:
            _stop(proc)


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("UVICORN_WS_MAX_SIZE", "0", "UVICORN_WS_MAX_SIZE must be at least 40960"),
        ("UVICORN_WS_PING_INTERVAL", "-1", "UVICORN_WS_PING_INTERVAL must be at least 0"),
        ("UVICORN_WS_MAX_SIZE", "not-an-int", "UVICORN_WS_MAX_SIZE must be a valid int"),
        ("UVICORN_WS_PING_TIMEOUT", "not-a-float", "UVICORN_WS_PING_TIMEOUT must be a valid float"),
    ],
)
def test_runner_fails_loudly_on_invalid_transport_env(tmp_path, name, value, message):
    """S3-R33-3: typed conversion and range guards fail instead of being ignored."""
    log_path = tmp_path / f"runner_{name}_{value}.log"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "backend.main"],
            cwd=str(ROOT),
            env=_runner_env(_free_port(), **{name: value}),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            try:
                code = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                raise AssertionError(
                    f"{name}={value!r} started instead of failing") from None
        finally:
            _stop(proc)
    assert code != 0, f"{name}={value!r} exited successfully"
    assert message in log_path.read_text(encoding="utf-8")


def test_runner_allows_zero_ping_interval(tmp_path):
    """Control: ping interval 0 legally disables keepalive."""
    port = _free_port()
    log_path = tmp_path / "runner_ping_zero.log"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "backend.main"],
            cwd=str(ROOT),
            env=_runner_env(port, UVICORN_WS_PING_INTERVAL="0",
                            UVICORN_WS_MAX_SIZE="65536"),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            _wait_live(port, proc, log_path)
            assert proc.poll() is None
        finally:
            _stop(proc)


# ── S3-R33-4: validate publishes the shared per-source lookup budget ───────


def test_push_validate_publishes_the_per_source_lookup_bucket():
    """S3-R33-4: every address-keyed operation names the one source constant."""
    spec = backend_main.app.openapi()
    description = spec["paths"]["/api/push/validate"]["get"]["description"]
    assert "per client source" in description, description
    assert "IPv6 /64" in description, description
    assert "validate_per_minute" in description, description
    for path in ("/api/push/subscribe", "/api/push/preferences",
                 "/api/notifications", "/api/push/validate", "/api/client-error"):
        for method, operation in spec["paths"][path].items():
            assert backend_main._PER_SOURCE_RATE_LIMIT in operation.get(
                "description", ""), (method, path)


# ── S3-R33-5: every published auth example is a 16-byte key ────────────────


def test_docs_push_auth_examples_are_16_byte_keys():
    """S3-R33-5: every X-Push-Auth and JSON auth example passes the route owner."""
    text = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
    header_values = re.findall(r"X-Push-Auth:\s*([A-Za-z0-9_=-]+)", text)
    body_values = re.findall(r'"auth":\s*"([^"]+)"', text)
    # `"keys": {"p256dh": "...", "auth": "..."}` is a shape sketch, not an example.
    values = [value for value in header_values + body_values if value != "..."]
    assert len(values) >= 4, values
    assert CANONICAL_AUTH in values
    bad = {}
    for value in set(values):
        canonical, error = canonical_b64url(value, 16, "auth")
        if error:
            bad[value] = error
        else:
            assert canonical == value, (value, canonical)
    assert not bad, bad
