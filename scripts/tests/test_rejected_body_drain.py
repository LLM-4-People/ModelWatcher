"""Round-29 S3-7: a rejected body must not reset its documented JSON answer.

``docs/API.md`` promises that an over-cap request (and an ambiguous framing
pair) returns its JSON error body. The middleware decides from the headers,
then drains only a bounded prefix; without that drain the transport can still
hold request bytes when it closes, the kernel turns that close into RST, and
the client loses the response it was promised. These tests pin the wire
behaviour of the real app under both shipped parsers:

- headers-only over-cap still gets the 413 body;
- an over-cap body written in the same call as its headers gets the 413 body on
  every trial (the exact case that failed 4-6/8 before the drain);
- a pipelined request after a rejection is never served;
- the CL+TE 400 keeps its body on h11 (httptools refuses the pair itself);
- an under-cap keep-alive request is still forwarded and reusable.

Every request is written whole and the answer is read to EOF; no sleep orders
the request against the response.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("uvicorn")

ROOT = Path(__file__).resolve().parents[2]

# The recheck measured the regression at 4-6/8 trials for one write. Twenty
# trials make an accidental pass by luck (~(1/2)**20) impossible.
_TRIALS = 20
_GET_LIVEZ = b"GET /livez HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"


_LIVEZ_BODY = {"status": "alive"}


def _stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _start_server(parser, work, env):
    """Start uvicorn and wait until *this* process answers the liveness probe.

    The probe socket is closed before uvicorn binds, so a concurrent test run
    can claim the ephemeral port in that window; uvicorn then exits on bind.
    Retry only that race instead of accepting a stranger's listener, and
    require the exact liveness body rather than any 200.
    """
    for attempt in range(5):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        log_path = work / f"uvicorn-{attempt}.log"
        with open(log_path, "w", encoding="utf-8") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "backend.main:app",
                 "--host", "127.0.0.1", "--port", str(port),
                 "--http", parser, "--log-level", "warning"],
                cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
            )
        deadline = time.monotonic() + 40
        try:
            while True:
                if proc.poll() is not None:
                    output = log_path.read_text(encoding="utf-8")
                    if "address already in use" in output.lower():
                        break
                    raise AssertionError(
                        f"uvicorn {parser} exited before readiness:\n{output}")
                try:
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/livez",
                            timeout=1) as ready:
                        if (ready.status == 200
                                and json.load(ready) == _LIVEZ_BODY):
                            return proc, port
                except (OSError, ValueError):
                    pass
                if time.monotonic() > deadline:
                    raise AssertionError(
                        f"uvicorn {parser} did not start:\n"
                        + log_path.read_text(encoding="utf-8"))
                time.sleep(0.1)
        except BaseException:
            _stop(proc)
            raise
        _stop(proc)
    raise AssertionError(f"uvicorn {parser}: no free port after 5 attempts")


@pytest.fixture(scope="module", params=["h11", "httptools"])
def server(request, tmp_path_factory):
    """A real uvicorn listener for one parser, on a throwaway config tree."""
    parser = request.param
    pytest.importorskip(parser)

    work = tmp_path_factory.mktemp(f"reject-drain-{parser}")
    config_dir = work / "config"
    config_dir.mkdir()
    (config_dir / "audits.yaml").write_text("{}\n", encoding="utf-8")
    for stem in ("app", "models"):
        shutil.copyfile(ROOT / "config" / f"{stem}.yaml.example",
                        config_dir / f"{stem}.yaml")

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

    proc, port = _start_server(parser, work, env)
    try:
        yield parser, port
    finally:
        _stop(proc)


def _request(port, method, path, headers=(), body=b""):
    """One HTTP/1.1 request with no Connection header (keep-alive default)."""
    return b"\r\n".join([
        f"{method} {path} HTTP/1.1".encode(),
        f"Host: 127.0.0.1:{port}".encode(),
        *headers,
    ]) + b"\r\n\r\n" + body


def _chunked(payload):
    """Frame ``payload`` as chunked transfer data plus the terminator."""
    framed = bytearray()
    for i in range(0, len(payload), 65536):
        piece = payload[i:i + 65536]
        framed += f"{len(piece):x}".encode() + b"\r\n" + piece + b"\r\n"
    framed += b"0\r\n\r\n"
    return bytes(framed)


def _read_until_close(port, request):
    """Write ``request`` whole and read to EOF; return ``(data, closed)``.

    The reader starts before the write, so the server can answer while the
    client is still sending. A reset is recorded as a close and the bytes
    received before it are returned for the assertions.
    """
    received = bytearray()
    state = {"closed": False}

    def reader(sock):
        try:
            while True:
                data = sock.recv(65536)
                if not data:
                    state["closed"] = True
                    return
                received.extend(data)
        except (ConnectionResetError, BrokenPipeError):
            state["closed"] = True
        except TimeoutError:
            pass

    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.settimeout(5.0)
        thread = threading.Thread(target=reader, args=(sock,), daemon=True)
        thread.start()
        with contextlib.suppress(OSError):
            sock.sendall(request)
        thread.join(timeout=10)
        assert not thread.is_alive(), "server never finished the rejection"
    return bytes(received), state["closed"]


def _parse_one_response(data):
    """Parse one response; return ``(status_line, headers, body, rest)``."""
    head, _, remainder = data.partition(b"\r\n\r\n")
    assert head, f"no response headers in {data[:120]!r}"
    lines = head.split(b"\r\n")
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        headers[name.strip().lower().decode("latin-1")] = (
            value.strip().decode("latin-1"))
    length = int(headers.get("content-length", "0"))
    assert len(remainder) >= length, (
        f"short response body: {len(remainder)} < {length}: {data[:160]!r}")
    return (lines[0].decode("latin-1"), headers, remainder[:length],
            remainder[length:])


def _assert_rejection(port, request, status, error, *, trials=1):
    for trial in range(trials):
        raw, closed = _read_until_close(port, request)
        status_line, headers, body, rest = _parse_one_response(raw)
        assert status_line == status, (trial, status_line, raw[:160])
        assert headers.get("connection") == "close", (trial, headers)
        assert json.loads(body) == {"error": error}, (trial, body, raw[:160])
        assert not rest, (
            f"trial {trial}: a follow-up request was served: {rest[:80]!r}")
        assert closed, f"trial {trial}: connection was left open"


def test_declared_over_cap_with_body_in_flight_keeps_the_json_413(server):
    """The exact regression: headers and the whole body are one client write."""
    from backend.middleware import BODY_TOO_LARGE_413_MESSAGE
    from backend.state import MAX_REQUEST_BODY_BYTES

    _, port = server
    body = b"x" * (MAX_REQUEST_BODY_BYTES + 1)
    request = _request(
        port, "POST", "/api/client-error",
        [f"Content-Length: {len(body)}".encode(),
         b"Content-Type: application/json"],
        body)
    _assert_rejection(port, request, "HTTP/1.1 413 Content Too Large",
                      BODY_TOO_LARGE_413_MESSAGE, trials=_TRIALS)


def test_declared_over_cap_headers_only_keeps_the_json_413(server):
    """A declared over-cap request with no body still gets the documented body."""
    from backend.middleware import BODY_TOO_LARGE_413_MESSAGE
    from backend.state import MAX_REQUEST_BODY_BYTES

    _, port = server
    request = _request(
        port, "POST", "/api/client-error",
        [f"Content-Length: {MAX_REQUEST_BODY_BYTES + 1}".encode(),
         b"Content-Type: application/json"])
    _assert_rejection(port, request, "HTTP/1.1 413 Content Too Large",
                      BODY_TOO_LARGE_413_MESSAGE, trials=2)


def test_expect_100_continue_is_never_solicited(server):
    """The 413 must not send 100 Continue and invite the body it refuses.

    Draining a request that advertised ``Expect: 100-continue`` would make the
    server send the interim response and ask for the over-cap body; the drain
    therefore skips that request entirely, and the client sees only the 413.
    """
    from backend.middleware import BODY_TOO_LARGE_413_MESSAGE
    from backend.state import MAX_REQUEST_BODY_BYTES

    _, port = server
    request = _request(
        port, "POST", "/api/client-error",
        [f"Content-Length: {MAX_REQUEST_BODY_BYTES + 1}".encode(),
         b"Expect: 100-continue",
         b"Content-Type: application/json"])
    raw, closed = _read_until_close(port, request)
    status_line, headers, body, rest = _parse_one_response(raw)
    assert status_line == "HTTP/1.1 413 Content Too Large", raw[:160]
    assert headers.get("connection") == "close"
    assert json.loads(body) == {"error": BODY_TOO_LARGE_413_MESSAGE}
    assert not rest, "a 100 Continue or a follow-up response was sent"
    assert closed


def test_pipelined_get_after_a_declared_413_is_never_served(server):
    """The drain must stop at the rejected body, not consume the next request."""
    from backend.middleware import BODY_TOO_LARGE_413_MESSAGE
    from backend.state import MAX_REQUEST_BODY_BYTES

    _, port = server
    body = b"x" * (MAX_REQUEST_BODY_BYTES + 1)
    request = _request(
        port, "POST", "/api/client-error",
        [f"Content-Length: {len(body)}".encode(),
         b"Content-Type: application/json"],
        body) + _GET_LIVEZ
    _assert_rejection(port, request, "HTTP/1.1 413 Content Too Large",
                      BODY_TOO_LARGE_413_MESSAGE, trials=8)


def test_chunked_over_cap_with_body_in_flight_keeps_the_json_413(server):
    """A streamed over-cap body is closed cleanly too, without a follow-up."""
    from backend.middleware import BODY_TOO_LARGE_413_MESSAGE
    from backend.state import MAX_REQUEST_BODY_BYTES

    _, port = server
    body = _chunked(b"x" * (MAX_REQUEST_BODY_BYTES + 1))
    request = _request(
        port, "POST", "/api/client-error",
        [b"Transfer-Encoding: chunked", b"Content-Type: application/json"],
        body)
    _assert_rejection(port, request, "HTTP/1.1 413 Content Too Large",
                      BODY_TOO_LARGE_413_MESSAGE, trials=5)


def test_cl_te_400_with_body_in_flight_keeps_the_json_answer(server):
    """h11 forwards the ambiguous pair; its JSON 400 must survive the close.

    httptools rejects the pair in its own parser before the app sees it (the
    shipped deployment's front proxy does the same), so this app-level contract
    is pinned on the parser that reaches the middleware.
    """
    parser, port = server
    if parser != "h11":
        pytest.skip("httptools rejects CL+TE before the app middleware")
    from backend.middleware import AMBIGUOUS_FRAMING_400_MESSAGE

    request = _request(
        port, "POST", "/api/client-error",
        [b"Content-Length: 2", b"Transfer-Encoding: chunked",
         b"Content-Type: application/json"],
        _chunked(b'{"message":"x"}'))
    _assert_rejection(port, request, "HTTP/1.1 400 Bad Request",
                      AMBIGUOUS_FRAMING_400_MESSAGE, trials=_TRIALS)


def test_pipelined_get_after_cl_te_400_is_never_served(server):
    """The CL+TE drain stops at the chunked terminator, not the next request."""
    parser, port = server
    if parser != "h11":
        pytest.skip("httptools rejects CL+TE before the app middleware")
    from backend.middleware import AMBIGUOUS_FRAMING_400_MESSAGE

    request = _request(
        port, "POST", "/api/client-error",
        [b"Content-Length: 2", b"Transfer-Encoding: chunked",
         b"Content-Type: application/json"],
        _chunked(b'{"message":"x"}') + _GET_LIVEZ)
    _assert_rejection(port, request, "HTTP/1.1 400 Bad Request",
                      AMBIGUOUS_FRAMING_400_MESSAGE, trials=8)


def test_healthy_keep_alive_requests_are_unaffected(server):
    """The drain belongs to rejections only; a forwarded request stays reusable."""
    _, port = server
    buffered = bytearray()

    def read_one(sock):
        while b"\r\n\r\n" not in buffered:
            data = sock.recv(65536)
            assert data, "connection closed during a healthy request"
            buffered.extend(data)
        head, _, remainder = bytes(buffered).partition(b"\r\n\r\n")
        buffered.clear()
        buffered.extend(remainder)
        length = 0
        for line in head.split(b"\r\n")[1:]:
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        while len(buffered) < length:
            data = sock.recv(65536)
            assert data, "connection closed before a healthy body"
            buffered.extend(data)
        body = bytes(buffered[:length])
        del buffered[:length]
        return head.split(b"\r\n", 1)[0].decode("latin-1"), body

    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.settimeout(10)
        sock.sendall(_request(
            port, "POST", "/api/client-error",
            [b"Content-Length: 15", b"Content-Type: application/json"],
            b'{"message":"x"}'))
        status, body = read_one(sock)
        assert status == "HTTP/1.1 200 OK", status
        assert json.loads(body) == {"ok": True}
        sock.sendall(_request(port, "GET", "/livez"))
        status, body = read_one(sock)
        assert status == "HTTP/1.1 200 OK", status
        assert json.loads(body) == {"status": "alive"}
