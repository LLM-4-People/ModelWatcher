"""S3-2: a pre-header socket is outside every application limit.

``ConnectionLimiterMiddleware`` is ASGI middleware, so uvicorn has already
parsed the request headers before it runs. On the shipped httptools parser a
header that never completes is buffered without a bound; an incomplete header
therefore costs memory and consumes no ``server.max_connections`` slot. h11
would cap one incomplete event at 16 KiB, but it still leaves ~16 KiB per
unparsed socket in aggregate and cannot bound the population, so the parser is
not the fix. The fix is the deployment contract pinned here:

- both compose files publish the container port on ``127.0.0.1`` only;
- the documented nginx bounds request headers with
  ``large_client_header_buffers`` and ``client_header_timeout`` and buffers
  bodies;
- the Dockerfile names the requirement where the shipped invocation lives;
- publishing the container port directly, or proxying with unbounded headers,
  is unsupported.

The real-listener case records the shipped parser's actual pre-header
behaviour so this residual cannot quietly be re-described as bounded by the
application. No nginx is installed in the test environment, so the proxy
directives are asserted from the documented configuration, not executed; the
only executable proxy bound is the loopback publish, which is checked against
a real non-loopback interface when the host has one.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = ("compose.modelwatcher.yaml", "compose.modelwatcher.build.yaml")
REQUIRED_HEADER_BOUNDS = (
    "large_client_header_buffers 4 8k",
    "client_header_timeout 60s",
)
REQUIRED_NGINX_DIRECTIVES = tuple(f"{bound};" for bound in REQUIRED_HEADER_BOUNDS)


def _compose(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_compose_publishes_the_container_port_on_loopback_only():
    """A direct publish would put the pre-header socket on the public network."""
    for name in COMPOSE_FILES:
        service = _compose(ROOT / name)["services"]["modelwatcher"]
        assert service.get("network_mode") != "host", name
        ports = service["ports"]
        assert ports, name
        for published in ports:
            assert isinstance(published, str), (name, published)
            assert published.startswith("127.0.0.1:"), (
                f"{name} publishes {published!r}; the compose contract is "
                "loopback-only because the app cannot bound a pre-header socket")


def test_dockerfile_keeps_the_shipped_parser_and_warns_the_operator():
    """The image owns the invocation, so it must also own the warning."""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    cmd = next(line for line in dockerfile.splitlines()
               if line.startswith("CMD ["))
    assert "--http" not in cmd, (
        "the shipped parser is uvicorn's auto (httptools); changing it must "
        "come with a parser-contract review, not a silent CMD edit")
    for directive in REQUIRED_HEADER_BOUNDS:
        assert directive in dockerfile, (
            f"the Dockerfile must name the proxy requirement {directive!r}")
    assert "NEVER publish this port directly" in dockerfile, (
        "the operator warning must be explicit at the shipped invocation")
    assert "unsupported" in dockerfile.lower()


def test_deployment_guide_pins_the_hard_proxy_requirement():
    """The documented proxy is the aggregate bound; the directives are required."""
    text = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
    assert "hard requirement" in text
    assert "must never be published directly" in text
    blocks = re.findall(r"```nginx\n(.*?)```", text, re.DOTALL)
    assert blocks, "the deployment guide lost its nginx example"
    nginx = "\n".join(blocks)
    for directive in REQUIRED_NGINX_DIRECTIVES:
        assert directive in nginx, (
            f"the documented nginx is missing the hard header bound {directive!r}")
    assert "proxy_request_buffering on;" in nginx
    assert "client_max_body_size 1m;" in nginx


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _start_shipped_parser(work: Path) -> tuple[subprocess.Popen, int]:
    """Start uvicorn the way the image does (no ``--http``) with a cap of one.

    ``uvicorn[standard]`` installs httptools, so uvicorn's ``auto`` selects it;
    the Dockerfile contract test above pins that no ``--http`` flag changes it.
    The test owns the listening socket and passes it with ``--fd``: a
    free-port probe that closes before uvicorn binds can race another process
    onto the port, and the readiness ``/livez`` would then adopt a stranger's
    listener (503 at the cap, or connection-refused after it exits).
    """
    config_dir = work / "config"
    config_dir.mkdir()
    (config_dir / "audits.yaml").write_text("{}\n", encoding="utf-8")
    app_yaml = (ROOT / "config" / "app.yaml.example").read_text(encoding="utf-8")
    # The first max_connections is server.max_connections; the WS cap later in
    # the file keeps its own value.
    app_yaml, replaced = re.subn(
        r"(?m)^(\s*max_connections:\s*)10000\s*$", r"\g<1>1", app_yaml,
        count=1)
    assert replaced == 1, "the example lost its server.max_connections line"
    (config_dir / "app.yaml").write_text(app_yaml, encoding="utf-8")
    shutil.copyfile(ROOT / "config" / "models.yaml.example",
                    config_dir / "models.yaml")

    env = dict(os.environ)
    env.update({
        "MW_DATA_DIR": str(work / "data"),
        "MW_DISABLE_TESTS": "1",
        "MW_APP_YAML": str(config_dir / "app.yaml"),
        "MW_MODELS_YAML": str(config_dir / "models.yaml"),
        "MW_AUDITS_YAML": str(config_dir / "audits.yaml"),
        "PYTHONPATH": str(ROOT) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""),
    })

    # Own the port: the child inherits this bound/listening socket, so no
    # other process can take the port between the probe and the bind.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(2048)
    port = listener.getsockname()[1]
    log_path = work / "uvicorn.log"
    try:
        with open(log_path, "w", encoding="utf-8") as log:
            proc = subprocess.Popen(
                # No --http: this is the shipped parser selection. --fd keeps
                # the test-owned listener; uvicorn never re-binds.
                [sys.executable, "-m", "uvicorn", "backend.main:app",
                 "--fd", str(listener.fileno()), "--log-level", "warning"],
                cwd=str(ROOT), env=env, stdout=log,
                stderr=subprocess.STDOUT,
                pass_fds=(listener.fileno(),),
            )
    finally:
        listener.close()
    deadline = time.monotonic() + 40
    try:
        while True:
            if proc.poll() is not None:
                output = log_path.read_text(encoding="utf-8")
                raise AssertionError(
                    f"uvicorn exited before readiness:\n{output}")
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/livez", timeout=1) as ready:
                    if (ready.status == 200
                            and json.load(ready) == {"status": "alive"}):
                        return proc, port
            except (OSError, ValueError):
                pass
            if time.monotonic() > deadline:
                raise AssertionError(
                    "uvicorn did not start:\n"
                    + log_path.read_text(encoding="utf-8"))
            time.sleep(0.1)
    except BaseException:
        _stop(proc)
        raise


def _status(port: int, path: str = "/api/config") -> str:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.settimeout(5)
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Connection: close\r\n\r\n".encode())
        data = bytearray()
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data.extend(chunk)
    return bytes(data).split(b"\r\n", 1)[0].decode("latin-1")


def _read_until(sock: socket.socket, marker: bytes, deadline: float) -> bytes:
    """Read one frame header, bounded, without closing the connection."""
    data = bytearray()
    while marker not in data:
        sock.settimeout(max(0.01, deadline - time.monotonic()))
        chunk = sock.recv(4096)
        if not chunk:
            raise AssertionError(
                f"the server closed before {marker!r}: {bytes(data)!r}")
        data.extend(chunk)
    return bytes(data)


def _interface_ip() -> str | None:
    """A non-loopback IPv4 for this host, or None when it has none."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            ip = probe.getsockname()[0]
        except OSError:
            return None
    return None if ip.startswith("127.") or ip == "0.0.0.0" else ip


def test_shipped_parser_holds_a_preheader_socket_beside_the_connection_cap(tmp_path):
    """The residual is real, and the loopback publish is the executable bound.

    This is deliberately a characterisation of the shipped parser, not a pass:
    the 1 MiB incomplete header must still be held (if a future parser closes
    it, this assertion fails and the deployment contract is re-reviewed), the
    first parsed request must be admitted beside it, and a second parsed
    request must then see the one-slot cap. That is exactly why the compose
    mapping and the proxy directives above are hard requirements.
    """
    pytest.importorskip("uvicorn")
    pytest.importorskip("httptools")
    proc, port = _start_shipped_parser(tmp_path)
    held = None
    slow = None
    try:
        held = socket.create_connection(("127.0.0.1", port), timeout=5)
        held.sendall(
            b"GET /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Pad: "
            + b"a" * (1 << 20))
        time.sleep(1.0)
        held.settimeout(0.5)
        try:
            received = held.recv(4096)
            closed = received == b""
        except TimeoutError:
            received = b""
            closed = False
        assert not received, (
            "the shipped parser answered/started answering an incomplete "
            f"header: {received[:80]!r}; re-evaluate the S3-2 contract")
        assert not closed, (
            "the shipped httptools parser closed an incomplete 1 MiB header; "
            "re-evaluate the S3-2 deployment contract (h11 still leaves the "
            "per-socket aggregate, so a parser change alone is not the fix)")

        # The slot-holding POST must be the *first* parsed request. The
        # previous shape opened a completed probe first and then a slow POST;
        # it lost when the probe's ASGI ``finally`` still owned the one slot,
        # because uvicorn writes the response and closes the transport inside
        # ``send()`` before ``ConnectionLimiterMiddleware`` decrements, and no
        # client-visible event follows that decrement. ``Expect: 100-continue``
        # is emitted only from the running ASGI ``receive()``, so it is the
        # deterministic proof that this POST is the admitted slot holder.
        slow = socket.create_connection(("127.0.0.1", port), timeout=5)
        slow.sendall(
            b"POST /api/client-error HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\nContent-Length: 50\r\n"
            b"Expect: 100-continue\r\n\r\n{")
        interim = _read_until(slow, b"\r\n\r\n", time.monotonic() + 5)
        assert interim.startswith(b"HTTP/1.1 100 Continue"), (
            "the one slot was not held by the first parsed request: "
            f"{interim[:80]!r}")

        # The pre-header socket is outside the count while the POST holds the
        # single parsed-request slot, so the next parsed request is capped.
        assert _status(port) == "HTTP/1.1 503 Service Unavailable", (
            "the first parsed request did not hold the one-slot cap")

        # Prove the POST was admitted (not a rejected 503): complete its body
        # and read the handler's own response while it still held the slot.
        slow.sendall(b'"pad":"' + b"a" * 40 + b'"}')
        final = _read_until(slow, b"\r\n\r\n", time.monotonic() + 5)
        assert final.startswith(b"HTTP/1.1 422"), (
            f"the slot-holding POST was rejected: {final[:80]!r}")

        ip = _interface_ip()
        if ip is not None:
            with socket.socket() as probe:
                probe.settimeout(0.5)
                with pytest.raises(OSError):
                    probe.connect((ip, port))
    finally:
        for sock in (slow, held):
            if sock is not None:
                sock.close()
        _stop(proc)
