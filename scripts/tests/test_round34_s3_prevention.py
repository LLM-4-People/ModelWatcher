"""Round-34 S3 prevention tests - every finding fails on the v1.2.9 tree.

The five S3 audit findings and the adjacent recheck finding:

- ``HOST`` empty/whitespace must mean the documented loopback default, never
  uvicorn's all-interface empty value; an explicit ``0.0.0.0``/``::`` opt-in
  and the container's ``${HOST:-0.0.0.0}`` entrypoint stay valid.
- ``serve_js`` must key its rewrite cache on the same content identity as the
  served ``?v=`` (mtime, size, ctime and the whole JS tree), so an
  mtime+size-preserving replacement serves the new body at the new immutable
  URL, and a changed child invalidates its parent rewrite.
- The runner must reject non-finite ping values and a zero pong timeout;
  ``PING_INTERVAL=0`` remains the documented keepalive disable.
- The runner's ``UVICORN_WS_MAX_SIZE`` floor is the app owner's worst-case
  legal text frame (``WS_MIN_TRANSPORT_FRAME_BYTES``, 40 960 bytes), and a
  legal 10 240-character frame passes at exactly that floor.
- ``PORT`` is an absent default or an ASCII decimal port in ``1..65535``;
  empty, whitespace, non-numeric, out-of-range, and ``0`` are named errors
  before uvicorn can bind an ephemeral port.

The runner cases execute the documented ``python -m backend.main`` block with
``uvicorn.run`` captured before it can bind, so the observations are the
forwarded values and startup refusals without opening a listener. The live
frame case runs the real module on ``127.0.0.1:0`` and is stopped by exact PID.
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_round33_s3_prevention import (
    _free_port,
    _handshake,
    _stop,
    _wait_live,
)

from backend import main as backend_main
from backend import routes
from backend import state as st
from backend import websocket as ws_mod

ROOT = Path(__file__).resolve().parents[2]
IMMUTABLE = "public, max-age=31536000, immutable"

# ``backend/main.py``'s __main__ block is the runner owner: capturing
# ``uvicorn.run`` observes the exact forwarded host/port and proves a refusal
# happened before any bind. The block is executed through runpy, not imported.
_CAPTURE_RUNNER = """
import runpy
import uvicorn


def _capture(app, **kwargs):
    print(f"host={kwargs['host']!r}")
    print(f"port={kwargs['port']!r}")
    raise SystemExit(0)


uvicorn.run = _capture
runpy.run_module("backend.main", run_name="__main__")
"""


def _runner_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    """A private production-config runner env with reload disabled."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "audits.yaml").write_text("{}\n", encoding="utf-8")
    app_yaml = (ROOT / "config" / "app.yaml.example").read_text(encoding="utf-8")
    app_yaml = app_yaml.replace("  debug: true", "  debug: false", 1)
    assert "  debug: false" in app_yaml, "the example lost its debug switch"
    (config_dir / "app.yaml").write_text(app_yaml, encoding="utf-8")
    shutil.copyfile(ROOT / "config" / "models.yaml.example",
                    config_dir / "models.yaml")
    env = dict(os.environ)
    env.update({
        "MW_DATA_DIR": str(tmp_path / "data"),
        "MW_DISABLE_TESTS": "1",
        "MW_APP_YAML": str(config_dir / "app.yaml"),
        "MW_MODELS_YAML": str(config_dir / "models.yaml"),
        "MW_AUDITS_YAML": str(config_dir / "audits.yaml"),
        "PYTHONPATH": str(ROOT) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""),
        "PYTHONUNBUFFERED": "1",
        "HOST": "127.0.0.1",
        "PORT": str(_free_port()),
    })
    env.update(extra)
    return env


def _capture_runner(env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _CAPTURE_RUNNER], cwd=str(ROOT), env=env,
        capture_output=True, text=True, timeout=60,
    )


# ── S3-R34-1: empty HOST is the loopback default, never all interfaces ─────


@pytest.mark.parametrize(("host", "remove", "expected"), [
    (None, True, "127.0.0.1"),
    ("", False, "127.0.0.1"),
    ("   ", False, "127.0.0.1"),
    ("0.0.0.0", False, "0.0.0.0"),
    ("127.0.0.2", False, "127.0.0.2"),
], ids=["absent", "empty", "whitespace", "explicit-wildcard", "specific"])
def test_runner_never_forwards_an_empty_all_interfaces_host(
        tmp_path, host, remove, expected):
    env = _runner_env(tmp_path)
    if remove:
        env.pop("HOST", None)
    else:
        env["HOST"] = host
    result = _capture_runner(env)
    assert result.returncode == 0, result.stderr
    assert f"host={expected!r}" in result.stdout, result.stdout


def _dockerfile_command() -> str:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    return next(line for line in dockerfile.splitlines() if line.startswith("CMD ["))


def test_container_entrypoint_keeps_the_explicit_all_interface_opt_in():
    """The image binds 0.0.0.0 by default; the bare-metal default stays loopback."""
    command = _dockerfile_command()
    assert "--host ${HOST:-0.0.0.0}" in command, command
    build = (ROOT / "compose.modelwatcher.build.yaml").read_text(encoding="utf-8")
    assert "--host ${HOST:-0.0.0.0}" in build, (
        "the build compose command lost the container's explicit bind opt-in")
    source = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    assert "host=_runner_bind_host()" in source
    assert 'os.environ.get("HOST", DEFAULT_HOST)' not in source, (
        "the runner still forwards an empty HOST through the old get() default")


def test_container_entrypoint_expands_empty_host_to_all_interfaces():
    """The shell default is the container opt-in; it cannot be an empty bind."""
    expansion = 'printf %s "${HOST:-0.0.0.0}"'
    for host, expected in ((None, "0.0.0.0"), ("", "0.0.0.0"),
                           ("127.0.0.2", "127.0.0.2")):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if host is not None:
            env["HOST"] = host
        result = subprocess.run(
            ["sh", "-c", expansion], env=env, capture_output=True, text=True,
            check=True,
        )
        assert result.stdout == expected, (host, result.stdout)


# ── S3-R34-R1: PORT is an absent default or a decimal port in 1..65535 ─────


@pytest.mark.parametrize(("environ", "expected"), [
    ({}, 8080),
    ({"PORT": "8080"}, 8080),
    ({"PORT": " 8080 "}, 8080),
    ({"PORT": "00080"}, 80),
    ({"PORT": "65535"}, 65535),
], ids=["absent", "default", "padded", "leading-zeros", "max"])
def test_bind_port_accepts_only_a_decimal_port(environ, expected):
    assert backend_main._runner_bind_port(environ) == expected


@pytest.mark.parametrize(("value", "message"), [
    ("", "PORT must be an integer"),
    ("   ", "PORT must be an integer"),
    ("abc", "PORT must be an integer"),
    ("8080.0", "PORT must be an integer"),
    ("+8080", "PORT must be an integer"),
    ("1_000", "PORT must be an integer"),
    ("１２", "PORT must be an integer"),
    ("0", "PORT must be between 1 and 65535"),
    ("-1", "PORT must be between 1 and 65535"),
    ("65536", "PORT must be between 1 and 65535"),
    ("1" * 4300, "PORT must be between 1 and 65535"),
    ("1" * 4301, "PORT must be between 1 and 65535"),
], ids=["empty", "whitespace", "text", "float-text", "plus", "underscore",
        "non-ascii", "zero", "negative", "too-large", "digit-limit-under",
        "digit-limit-over"])
def test_bind_port_refuses_a_bad_value(value, message):
    with pytest.raises(SystemExit) as excinfo:
        backend_main._runner_bind_port({"PORT": value})
    assert message in str(excinfo.value)


@pytest.mark.parametrize(("value", "message"), [
    ("", "PORT must be an integer"),
    ("   ", "PORT must be an integer"),
    ("abc", "PORT must be an integer"),
    ("0", "PORT must be between 1 and 65535"),
    ("70000", "PORT must be between 1 and 65535"),
    ("1" * 4301, "PORT must be between 1 and 65535"),
], ids=["empty", "whitespace", "text", "zero", "too-large", "digit-limit"])
def test_runner_refuses_a_bad_port_before_uvicorn(tmp_path, value, message):
    result = _capture_runner(_runner_env(tmp_path, PORT=value))
    assert result.returncode != 0, (
        f"PORT={value!r} reached uvicorn instead of failing:\n{result.stdout}")
    combined = result.stdout + result.stderr
    assert message in combined, combined
    assert "host=" not in result.stdout, "uvicorn.run was reached before the PORT refusal"


# ── S3-R34-4: the runner's frame floor is the app's worst legal frame ──────


def test_ws_frame_floor_is_owned_by_the_app_cap():
    assert ws_mod._MAX_WS_MESSAGE_SIZE == 10 * 1024
    assert ws_mod.WS_MIN_TRANSPORT_FRAME_BYTES == 4 * ws_mod._MAX_WS_MESSAGE_SIZE == 40_960


@pytest.mark.parametrize(("environ", "expected"), [
    ({}, {}),
    ({"UVICORN_WS_PING_INTERVAL": "0"}, {"ws_ping_interval": 0.0}),
    ({"UVICORN_WS_PING_INTERVAL": "30"}, {"ws_ping_interval": 30.0}),
    ({"UVICORN_WS_PING_TIMEOUT": "90"}, {"ws_ping_timeout": 90.0}),
    ({"UVICORN_WS_MAX_SIZE": "40960"}, {"ws_max_size": 40960}),
    ({"UVICORN_WS_MAX_SIZE": "65536"}, {"ws_max_size": 65536}),
], ids=["absent", "interval-zero-disables", "interval", "timeout", "floor", "image"])
def test_ws_options_accept_legal_values(environ, expected):
    assert backend_main._ws_options(environ) == expected


@pytest.mark.parametrize(("environ", "message"), [
    ({"UVICORN_WS_PING_TIMEOUT": "0"}, "must be greater than 0"),
    ({"UVICORN_WS_PING_TIMEOUT": "nan"}, "must be a finite number"),
    ({"UVICORN_WS_PING_TIMEOUT": "inf"}, "must be a finite number"),
    ({"UVICORN_WS_PING_TIMEOUT": "-inf"}, "must be a finite number"),
    ({"UVICORN_WS_PING_INTERVAL": "nan"}, "must be a finite number"),
    ({"UVICORN_WS_PING_INTERVAL": "inf"}, "must be a finite number"),
    ({"UVICORN_WS_PING_INTERVAL": "-inf"}, "must be a finite number"),
    ({"UVICORN_WS_PING_INTERVAL": "-1"}, "must be at least 0"),
    ({"UVICORN_WS_MAX_SIZE": "2048"}, "must be at least 40960"),
    ({"UVICORN_WS_MAX_SIZE": "40959"}, "must be at least 40960"),
    ({"UVICORN_WS_MAX_SIZE": "1.5"}, "must be a valid int"),
    ({"UVICORN_WS_PING_TIMEOUT": "abc"}, "must be a valid float"),
], ids=["timeout-zero", "timeout-nan", "timeout-inf", "timeout-neg-inf",
        "interval-nan", "interval-inf", "interval-neg-inf", "interval-negative",
        "max-2048", "max-40959", "max-not-int", "timeout-not-float"])
def test_ws_options_reject_non_finite_or_below_contract(environ, message):
    with pytest.raises(SystemExit) as excinfo:
        backend_main._ws_options(environ)
    assert message in str(excinfo.value)


@pytest.mark.parametrize(("name", "value", "message"), [
    ("UVICORN_WS_MAX_SIZE", "2048", "UVICORN_WS_MAX_SIZE must be at least 40960"),
    ("UVICORN_WS_PING_TIMEOUT", "0", "UVICORN_WS_PING_TIMEOUT must be greater than 0"),
    ("UVICORN_WS_PING_TIMEOUT", "nan", "UVICORN_WS_PING_TIMEOUT must be a finite number"),
    ("UVICORN_WS_PING_INTERVAL", "inf", "UVICORN_WS_PING_INTERVAL must be a finite number"),
], ids=["below-floor", "zero-timeout", "nan-timeout", "inf-interval"])
def test_runner_refuses_an_invalid_ws_transport_before_uvicorn(
        tmp_path, name, value, message):
    result = _capture_runner(_runner_env(tmp_path, **{name: value}))
    assert result.returncode != 0, (
        f"{name}={value!r} reached uvicorn instead of failing:\n{result.stdout}")
    combined = result.stdout + result.stderr
    assert message in combined, combined
    assert "host=" not in result.stdout, "uvicorn.run was reached before the WS refusal"


def _send_text_frame(sock: socket.socket, text: str) -> int:
    payload = text.encode("utf-8")
    mask = os.urandom(4)
    header = bytearray([0x81])
    if len(payload) < 126:
        header.append(0x80 | len(payload))
    elif len(payload) < 65_536:
        header.append(0x80 | 126)
        header += struct.pack("!H", len(payload))
    else:
        header.append(0x80 | 127)
        header += struct.pack("!Q", len(payload))
    header += mask
    sock.sendall(bytes(header) + bytes(
        value ^ mask[index % 4] for index, value in enumerate(payload)))
    return len(payload)


def _recv_frame(sock: socket.socket) -> tuple[int, bytes]:
    def exact(count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = sock.recv(count - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    first, second = exact(2)
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", exact(8))[0]
    mask = exact(4) if second & 0x80 else b""
    payload = exact(length) if length else b""
    if mask:
        payload = bytes(value ^ mask[index % 4]
                        for index, value in enumerate(payload))
    return first & 0x0F, payload


def _assert_no_close(sock: socket.socket, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        sock.settimeout(max(0.01, deadline - time.monotonic()))
        try:
            opcode, payload = _recv_frame(sock)
        except TimeoutError:
            return
        assert opcode != 8, (
            "the transport closed a legal 10 240-character frame before the "
            f"app cap: {payload[:80]!r}")


def test_runner_at_the_frame_floor_accepts_a_legal_max_text_frame(tmp_path):
    """The 40 960-byte floor must carry the worst-case legal text frame."""
    port = _free_port()
    env = _runner_env(tmp_path, UVICORN_WS_MAX_SIZE=str(ws_mod.WS_MIN_TRANSPORT_FRAME_BYTES))
    env["PORT"] = str(port)
    log_path = tmp_path / "runner.log"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "backend.main"], cwd=str(ROOT), env=env,
            stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            _wait_live(port, proc, log_path)
            sock, response = _handshake(port)
            try:
                assert b"101" in response, response
                ascii_frame = "a" * ws_mod._MAX_WS_MESSAGE_SIZE
                worst_case = "\U0001F600" * ws_mod._MAX_WS_MESSAGE_SIZE
                assert _send_text_frame(sock, ascii_frame) == ws_mod._MAX_WS_MESSAGE_SIZE
                assert _send_text_frame(sock, worst_case) == 4 * ws_mod._MAX_WS_MESSAGE_SIZE
                _assert_no_close(sock, 1.0)
            finally:
                sock.close()
            time.sleep(0.3)
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
            assert "WS oversized" not in log_text, log_text[-2000:]
            assert "exceeds limit" not in log_text, log_text[-2000:]
        finally:
            _stop(proc)


# ── S3-R34-R2: the preheader test must own the listener it starts ──────────


def test_preheader_parser_owns_the_listener_it_starts(tmp_path, monkeypatch):
    """S3-R34-R2 control: the test's uvicorn inherits one bound listener.

    A free-port probe that closes before uvicorn binds lets a peer adopt or
    steal the port; readiness then probes a stranger's identical ``/livez``.
    The shipped helper must pass its own listening fd with ``--fd`` and
    ``pass_fds`` instead.
    """
    import test_preheader_bound_contract as preheader

    captured = {}

    class _Captured(Exception):
        pass

    def fake_popen(command, **kwargs):
        captured["command"] = list(command)
        captured["pass_fds"] = kwargs.get("pass_fds")
        if "--fd" in command:
            fd = int(command[command.index("--fd") + 1])
            duplicate = socket.fromfd(fd, socket.AF_INET, socket.SOCK_STREAM)
            try:
                captured["address"] = duplicate.getsockname()
            finally:
                duplicate.close()
        raise _Captured

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    with pytest.raises(_Captured):
        preheader._start_shipped_parser(tmp_path)
    command = captured["command"]
    assert "--fd" in command, command
    fd = int(command[command.index("--fd") + 1])
    assert captured["pass_fds"] == (fd,)
    assert captured["address"][0] == "127.0.0.1"
    assert captured["address"][1] > 0
    assert "--host" not in command and "--port" not in command, (
        "the preheader test still probes a free port instead of owning its listener")


# ── S3-R34-2: the new immutable JS URL names the served rewrite bytes ─────


def _reset_asset_caches() -> None:
    routes._file_version_cache.clear()
    routes._js_rewrite_cache.clear()
    routes._module_preload_cache = None
    routes._asset_fingerprint_cache = None


def _replace_same_identity(path: Path, old: bytes, new: bytes) -> None:
    before = path.stat()
    data = path.read_bytes()
    assert data.count(old) == 1, (path, data.count(old))
    assert len(old) == len(new)
    path.write_bytes(data.replace(old, new))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert after.st_size == before.st_size
    assert after.st_mtime_ns == before.st_mtime_ns
    assert after.st_ctime_ns != before.st_ctime_ns, (
        "the filesystem did not change ctime; the identity probe cannot run")


def _index_js_version(client: TestClient, name: str) -> str:
    prefix = re.escape(st.c.static_url_prefix)
    match = re.search(rf"{prefix}/js/{re.escape(name)}\?v=([0-9a-f]+)", client.get("/").text)
    assert match, f"the index carries no versioned js/{name}"
    return match.group(1)


def test_serve_js_new_immutable_url_names_the_replaced_bytes(tmp_path, monkeypatch):
    """S3-R34-2: an mtime+size-preserving app.js replacement serves new bytes."""
    frontend = tmp_path / "frontend"
    shutil.copytree(ROOT / "frontend", frontend)
    monkeypatch.setattr(st, "FRONTEND_DIR", frontend)
    monkeypatch.setattr(st, "BUILT_CSS_PATH", frontend / "tailwind.min.css")
    _reset_asset_caches()
    try:
        client = TestClient(backend_main.app)
        first_version = _index_js_version(client, "app.js")
        first = client.get(f"{st.c.static_url_prefix}/js/app.js?v={first_version}")
        assert first.status_code == 200
        assert first.headers["cache-control"] == IMMUTABLE
        assert b"Entry point." in first.content

        app_js = frontend / "js" / "app.js"
        _replace_same_identity(app_js, b"Entry point.", b"Entry point!")

        second_version = _index_js_version(client, "app.js")
        assert second_version != first_version, (
            "the canonical ?v= did not change after the replacement")
        second = client.get(f"{st.c.static_url_prefix}/js/app.js?v={second_version}")
        assert second.status_code == 200
        assert second.headers["cache-control"] == IMMUTABLE
        assert b"Entry point!" in second.content, (
            "the new immutable URL served the old rewritten body")
        assert second.content != first.content
        old = client.get(f"{st.c.static_url_prefix}/js/app.js?v={first_version}")
        assert old.status_code == 200
        assert old.headers["cache-control"] == "no-cache", (
            "the superseded URL stayed immutable after the replacement")
        assert b"Entry point!" in old.content

        child_old = routes._file_version("js/filter.js")
        parent_old = second_version
        _replace_same_identity(
            frontend / "js" / "filter.js", b"Filter bar:", b"Filter bar!")
        child_new = routes._file_version("js/filter.js")
        assert child_new != child_old
        parent_new = _index_js_version(client, "app.js")
        assert parent_new != parent_old, (
            "a changed child left the parent rewrite URL unchanged")
        parent = client.get(
            f"{st.c.static_url_prefix}/js/app.js?v={parent_new}")
        assert f"filter.js?v={child_new}".encode() in parent.content, (
            "the parent rewrite still names the superseded child version")
        assert f"filter.js?v={child_old}".encode() not in parent.content
        direct_child = client.get(
            f"{st.c.static_url_prefix}/js/filter.js?v={child_new}")
        assert direct_child.status_code == 200
        assert b"Filter bar!" in direct_child.content
    finally:
        _reset_asset_caches()
