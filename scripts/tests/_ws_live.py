"""Live WebSocket listener helpers for the round-31 admission tests.

Each helper starts one private uvicorn listener on a free loopback port with the
shipped sans-io protocol and the shipped proxy-header path, then speaks raw
WebSocket framing so a test can hold an accepted socket open without a client
library reading the server's close. The listener is always stopped by its exact
Popen handle.
"""
from __future__ import annotations

import base64
import os
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

ALLOWED_ORIGIN = "http://allowed.invalid"
_BASE_DIR = Path(__file__).resolve().parents[2]

_APP_TEMPLATE = """\
import sys

import backend.state as st
import backend.websocket as ws_mod
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute

{settings}

app = Starlette(routes=[WebSocketRoute("/ws", ws_mod.websocket_endpoint)])

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        fd=int(sys.argv[1]),
        log_level="error",
        lifespan="off",
        ws="websockets-sansio",
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
    )
"""


def start_server(tmp_path: Path, **settings) -> tuple[subprocess.Popen, int, Path]:
    """Start one private listener; return ``(process, port, log_path)``."""
    assignments = "\n".join(
        f"st.c.{name} = {value!r}" for name, value in settings.items())
    script = tmp_path / "ws_live_app.py"
    script.write_text(_APP_TEMPLATE.format(settings=assignments), encoding="utf-8")
    # Bind the listener here and hand the fd to the child: the port is this
    # test's from the first bind, so a readiness probe can never talk to
    # another process that grabbed a free port in between.
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    port = listener.getsockname()[1]
    log_path = tmp_path / "ws_live.log"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_BASE_DIR) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        with open(log_path, "w", encoding="utf-8") as log:
            proc = subprocess.Popen(
                [sys.executable, str(script), str(listener.fileno())],
                env=env, stdout=log, stderr=subprocess.STDOUT,
                pass_fds=(listener.fileno(),),
            )
    finally:
        listener.close()
    deadline = time.monotonic() + 10
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5) as probe:
                probe.sendall(
                    b"GET /not-found HTTP/1.1\r\nHost: probe\r\nConnection: close\r\n\r\n")
                if probe.recv(64).startswith(b"HTTP/"):
                    break
        except OSError:
            pass
        if proc.poll() is not None or time.monotonic() > deadline:
            stop_server(proc)
            raise AssertionError(
                "uvicorn did not start:\n" + log_path.read_text(encoding="utf-8"))
        time.sleep(0.05)
    return proc, port, log_path


def stop_server(proc: subprocess.Popen) -> None:
    """Stop the exact process this test started (never a name match)."""
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _read_headers(sock: socket.socket) -> bytes:
    received = bytearray()
    while b"\r\n\r\n" not in received and len(received) <= 65536:
        data = sock.recv(4096)
        if not data:
            break
        received.extend(data)
    return bytes(received)


def open_ws(port: int, *, origin: str = ALLOWED_ORIGIN,
            forwarded_for: str | None = None,
            timeout: float = 5.0) -> tuple[socket.socket | None, bytes]:
    """Send one handshake; return ``(open socket, response)`` or ``(None, response)``.

    A 101 keeps the socket open for the caller (who is deliberately not reading
    the server's frames); a 403 closes it and returns the refusal response.
    """
    key = base64.b64encode(os.urandom(16)).decode()
    lines = [
        "GET /ws HTTP/1.1",
        f"Host: 127.0.0.1:{port}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {key}",
        "Sec-WebSocket-Version: 13",
        f"Origin: {origin}",
    ]
    if forwarded_for is not None:
        lines.append(f"X-Forwarded-For: {forwarded_for}")
    request = ("\r\n".join(lines) + "\r\n\r\n").encode()
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.sendall(request)
    response = _read_headers(sock)
    if b" 101 " in response.split(b"\r\n", 1)[0]:
        return sock, response
    sock.close()
    return None, response


def _masked_frame(opcode: int, payload: bytes) -> bytes:
    mask = os.urandom(4)
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack(">H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack(">Q", length))
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return bytes(header) + mask + masked


def send_text(sock: socket.socket, text: str) -> None:
    sock.sendall(_masked_frame(0x1, text.encode()))


def send_close(sock: socket.socket, code: int = 1000) -> None:
    sock.sendall(_masked_frame(0x8, struct.pack(">H", code)))
