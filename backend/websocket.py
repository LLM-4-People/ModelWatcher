"""WebSocket connection manager, origin validation, and endpoint handler.

The WSManager tracks live connections and per-connection notification
prefs, enabling server-side filtering of broadcasts. The endpoint
handler is binary-safe, message-size-limited, and rate-limits prefs sync.
"""

import asyncio
import time
from enum import StrEnum

import orjson
from fastapi import WebSocket, WebSocketDisconnect

import backend.state as st
from backend.security import scrub_urls
from backend.state import c, log, sanitize_prefs


class AdmissionReject(StrEnum):
    """Why a WS handshake was refused; the value is the close reason and log word."""

    MAX_CONNECTIONS = "max connections"
    MAX_CONNECTIONS_PER_IP = "per-ip connections"


class WSManager:
    def __init__(self):
        self.connections: list[WebSocket] = []
        self._prefs: dict[WebSocket, dict] = {}  # per-connection notification prefs (ephemeral)
        self._ips: dict[WebSocket, str | None] = {}  # client IP of a registered connection
        # Sockets dropped by a timed-out/failed send whose endpoint task has
        # not exited yet. They still own a transport buffer and an ASGI task,
        # so they stay charged to both admission caps until ``disconnect``.
        self._closing: dict[WebSocket, str | None] = {}
        # Live (registered + closing) sockets per client IP. ``_ips`` and
        # ``_closing`` remain the owners; these are the O(1) admission view.
        self._live_by_ip: dict[str | None, int] = {}
        # Slots claimed by connects that are still inside accept(). No lock is
        # needed: the cap check plus reservation, and the append plus release,
        # are synchronous sections on the one event loop that owns WebSocket
        # upgrades. Counting reservations is what keeps the cap honest while an
        # accept is in flight; holding a lock across accept() would stall every
        # other new connection behind one slow handshake.
        self._reservations = 0
        self._reserved_by_ip: dict[str | None, int] = {}

    def _charged(self) -> int:
        """The global WS population: registered, closing, and handshaking."""
        return len(self.connections) + len(self._closing) + self._reservations

    def _charged_for(self, client_ip: str | None) -> int:
        return self._live_by_ip.get(client_ip, 0) + self._reserved_by_ip.get(client_ip, 0)

    def _release_reservation(self, client_ip: str | None):
        self._reservations -= 1
        left = self._reserved_by_ip.get(client_ip, 0) - 1
        if left > 0:
            self._reserved_by_ip[client_ip] = left
        elif left == 0:
            self._reserved_by_ip.pop(client_ip, None)

    def _release_live(self, client_ip: str | None):
        left = self._live_by_ip.get(client_ip, 0) - 1
        if left > 0:
            self._live_by_ip[client_ip] = left
        elif left == 0:
            self._live_by_ip.pop(client_ip, None)

    async def connect(self, ws: WebSocket, client_ip: str | None = None):
        # Two populations, two caps: ``server.max_connections`` bounds in-flight
        # HTTP requests, these bound connected sockets (their ~31 KB each is a
        # cost the HTTP count cannot see). ``_closing`` is counted because a
        # dropped socket keeps its buffer until its endpoint task exits.
        if self._charged() >= c.ws_max_connections:
            return AdmissionReject.MAX_CONNECTIONS
        if self._charged_for(client_ip) >= c.ws_max_connections_per_ip:
            return AdmissionReject.MAX_CONNECTIONS_PER_IP
        self._reservations += 1
        self._reserved_by_ip[client_ip] = self._reserved_by_ip.get(client_ip, 0) + 1
        try:
            await ws.accept()
        except BaseException:
            self._release_reservation(client_ip)
            # accept() can raise after the 101 left the server (a transport
            # error, or a cancellation inside its send). Such a socket is open
            # but unregistered: close it instead of orphaning the capability.
            if getattr(getattr(ws, "client_state", None), "name", "") == "CONNECTED":
                try:
                    await ws.close(code=1011, reason="connection not registered")
                except Exception as e:
                    log.warning("WS close after a failed accept failed: %s", e)
            raise
        # accept() returned and nothing yields between here and the append, so
        # this connection cannot be left accepted-but-unregistered by a
        # cancellation. A cancelled accept above has released its slot.
        self.connections.append(ws)
        self._ips[ws] = client_ip
        self._live_by_ip[client_ip] = self._live_by_ip.get(client_ip, 0) + 1
        self._release_reservation(client_ip)
        return ws

    def disconnect(self, ws: WebSocket):
        """The endpoint task exited: release the socket's charge from both sets.

        This is the only place ``_closing`` is drained. A close task that times
        out does not prove the endpoint exited - the task may still hold the
        socket and its buffer - so ``_close_quietly`` never uncharges it.
        """
        if ws in self.connections:
            self.connections.remove(ws)
            self._release_live(self._ips.pop(ws, None))
        elif ws in self._closing:
            self._release_live(self._closing.pop(ws))
        else:
            log.debug("WS disconnect: connection not in list (already removed)")
        self._prefs.pop(ws, None)

    def _retire(self, ws: WebSocket, code: int, reason: str):
        """Drop a failed connection without releasing its admission charge.

        The socket and the transport's queued frame outlive the failed send:
        the endpoint task is parked in ``receive()`` and a close frame queues
        behind the same unread buffer. Moving the connection to ``_closing``
        keeps it counted so a burst of unresponsive peers cannot admit new
        sockets over the memory budget while those buffers are still resident.
        """
        if ws not in self.connections:
            return
        self.connections.remove(ws)
        self._prefs.pop(ws, None)
        self._closing[ws] = self._ips.pop(ws, None)
        st.create_task(self._close_quietly(ws, code, reason))

    def set_prefs(self, ws: WebSocket, prefs: dict):
        """Store sanitized notification preferences for a WS connection."""
        self._prefs[ws] = sanitize_prefs(prefs)

    async def broadcast(self, msg: dict, filter_fn=None):
        """Broadcast a message to all connections, optionally filtered by prefs.

        When filter_fn is provided, connections with non-None prefs that fail
        the filter are skipped. Connections with None prefs (no sync yet) are
        always sent to. Dead connections discovered during send are removed.

        Every send is bounded by ``websocket.send_timeout_seconds``. A peer
        that stops reading (a full receive window) never returns from
        ``send_text`` - the keepalive ping parks on the same drain - so an
        unbounded await parked the caller, and ``run_test`` awaits this inside
        both scheduler gates. A timed-out connection is dropped and closed
        (1013) without being awaited; healthy clients still receive the message
        in order. ``_retire`` keeps the dropped socket charged until its
        endpoint task exits (see ``disconnect``).
        """
        data = orjson.dumps(msg).decode()
        if not self.connections:
            return
        # Evaluate every filter BEFORE creating any send task. A filter raising
        # mid-loop used to leave an already-scheduled task delivering after the
        # caller saw the exception (a latent double-send), and the other
        # connections silently missed the message. A bad filter now skips only
        # that connection.
        targets = []
        for ws in self.connections:
            prefs = self._prefs.get(ws)
            if filter_fn is not None and prefs is not None:
                try:
                    if not filter_fn(prefs):
                        continue
                except Exception as e:
                    log.warning("WS broadcast filter failed - skipping connection: %s", e)
                    continue
            targets.append(ws)
        if not targets:
            return
        timeout = c.ws_send_timeout
        timed_out = []
        failed = []
        tasks = []
        for ws in targets:
            async def _send(w=ws):
                try:
                    await asyncio.wait_for(w.send_text(data), timeout=timeout)
                except TimeoutError:
                    timed_out.append(w)
                    log.warning("WS broadcast send timed out after %gs - dropping connection", timeout)
                except RuntimeError:
                    failed.append(w)
                except Exception as e:
                    log.warning("WS broadcast send failed: %s", e)
                    failed.append(w)
            tasks.append(st.create_task(_send()))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # Closing parks on the same paused drain as the send that just timed
        # out, so it is scheduled instead of awaited: the caller's stall is
        # exactly one send timeout. The connection stays charged through
        # ``_closing`` until its endpoint's ``finally`` calls ``disconnect``.
        for ws in timed_out:
            self._retire(ws, 1013, "send timeout")
        for ws in failed:
            self._retire(ws, 1011, "send failed")

    async def _close_quietly(self, ws: WebSocket, code: int, reason: str):
        """Best-effort close for a dropped connection; never awaited by a caller.

        It spends the same configured per-send budget (``c.ws_send_timeout``):
        closing a paused socket parks on the same write drain as the send that
        timed out, and because this is scheduled the caller never waits on it.
        A timeout here does not release the admission charge: the endpoint task
        still owns the socket, so only ``disconnect`` uncharges it.
        """
        try:
            await asyncio.wait_for(ws.close(code=code, reason=reason), timeout=c.ws_send_timeout)
        except TimeoutError:
            log.warning("WS close for a dropped connection did not complete; leaving the socket to the peer")
        except Exception as e:
            log.warning("WS close for a dropped connection failed: %s", e)

    async def shutdown_notify(self, reason: str = "restart"):
        """Best-effort broadcast of a server_shutdown message before closing."""
        try:
            await self.broadcast({"type": "server_shutdown", "reason": reason})
        except Exception as e:
            log.warning("Shutdown notify failed: %s", e)

    async def close_all(self, code: int = 1001, reason: str = "server restarting"):
        """Close every WebSocket under ONE aggregate deadline, not N budgets.

        Each close is still bounded by ``websocket.send_timeout_seconds`` (a
        paused transport parks the close frame on the same write drain as a
        send), but the closes run concurrently inside a single
        ``asyncio.timeout``. A sequential loop spent one budget per connection,
        so 1,000 parked peers at the production 5 s budget could exceed the
        60 s shutdown grace on their own. Every socket moved out of
        ``connections`` stays in ``_closing`` until its endpoint task exits, so
        the population cap cannot be bypassed while a close is pending.
        """
        conns = list(self.connections) + list(self._closing)
        self.connections.clear()
        self._prefs.clear()
        for ws in conns:
            if ws not in self._closing:
                self._closing[ws] = self._ips.pop(ws, None)
        timeout = c.ws_send_timeout
        failed: list[str] = []

        async def _close_one(ws):
            try:
                await asyncio.wait_for(ws.close(code=code, reason=reason), timeout=timeout)
            except Exception as e:
                failed.append(type(e).__name__)

        try:
            async with asyncio.timeout(timeout):
                await asyncio.gather(*(_close_one(ws) for ws in conns), return_exceptions=True)
        except TimeoutError:
            failed.append("TimeoutError")
        if failed:
            log.warning("WS close_all: %d/%d connections failed to close (first: %s)",
                        len(failed), len(conns), failed[0])


ws_mgr = WSManager()


def is_allowed_origin(origin: str) -> bool:
    """Return True if origin is allowed, or if no origin allowlist is configured."""
    if not c.allowed_ws_origins:
        return True
    return origin in c.allowed_ws_origins


# Oversized text or binary messages close the connection (code 1009) -
# deliberate security measure. One bound for both frame kinds: a cap that only
# measured text frames left a binary client unbounded and never warned.
_MAX_WS_MESSAGE_SIZE = 10 * 1024
_SYNC_PREFS_WINDOW = 60
_SYNC_PREFS_MAX = 30


async def websocket_endpoint(ws: WebSocket):
    # The ASGI scope's client can be absent (in-process test transports, some
    # proxies). Keep the log word and the admission bucket separate: the log
    # needs a printable label, while a missing peer is one shared per-IP bucket
    # rather than a crash.
    _client = getattr(ws, "client", None)
    _client_ip = getattr(_client, "host", None)
    _client_host = _client_ip or "unknown"
    origin = ws.headers.get("origin", "")
    if not is_allowed_origin(origin):
        st.log.warning("WS connection rejected - forbidden origin: %s",
                       scrub_urls(origin) or "none")
        await ws.accept()
        await ws.close(code=4403, reason="forbidden origin")
        return
    conn = await ws_mgr.connect(ws, _client_ip)
    if isinstance(conn, AdmissionReject):
        st.log.warning("WS connection rejected - %s (%s)", conn.value, _client_host)
        await ws.accept()
        await ws.close(code=4403, reason=conn.value)
        return
    st.log.info("WS client connected (%s)", _client_host)
    _sync_prefs_times: list[float] = []
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg["type"] == "websocket.receive":
                # One bound for both frame kinds. Uvicorn already materialises
                # the frame, so the cap cannot prevent that allocation; what it
                # owns is the parse and the retained reference. Applying it only
                # to text let a binary client hold a frame per connection
                # without ever being warned or closed.
                payload = (msg["bytes"] if msg.get("bytes") is not None
                           else msg.get("text", ""))
                if len(payload) > _MAX_WS_MESSAGE_SIZE:
                    st.log.warning("WS oversized message (%d bytes, %s)", len(payload), _client_host)
                    await ws.close(code=1009, reason="message too big")
                    break
                if msg.get("bytes") is not None:
                    continue  # undersized binary frame: tolerated, no JSON command
                data = payload
            else:
                continue
            if data.startswith("{"):
                try:
                    parsed = orjson.loads(data)
                    if not isinstance(parsed, dict):
                        continue
                    if parsed.get("type") == "sync_prefs":
                        now = time.monotonic()
                        _sync_prefs_times[:] = [t for t in _sync_prefs_times if now - t < _SYNC_PREFS_WINDOW]
                        if len(_sync_prefs_times) >= _SYNC_PREFS_MAX:
                            st.log.warning("WS sync_prefs rate limited (%s)", _client_host)
                            continue
                        _sync_prefs_times.append(now)
                        raw_prefs = parsed.get("prefs", {})
                        if not isinstance(raw_prefs, dict):
                            continue
                        prefs = sanitize_prefs(raw_prefs)
                        ws_mgr.set_prefs(ws, prefs)
                except (orjson.JSONDecodeError, ValueError):
                    st.log.warning("Invalid WS message from %s (len=%d)", _client_host, len(data))
    except WebSocketDisconnect as e:
        if e.code in (1000, 1001):
            st.log.info("WS client disconnected (%s, code %d)", _client_host, e.code)
        elif e.code == 1012:
            st.log.info("WS client disconnected - server shutting down (%s)", _client_host)
        else:
            st.log.warning("WS client disconnected (%s, code %d)", _client_host, e.code)
    except Exception as e:
        st.log_error("WS handler error", e)
        try:
            await ws.close(code=1011, reason="internal error")
        except Exception as e2:
            st.log_error("WS close after handler error failed", e2)
    finally:
        ws_mgr.disconnect(ws)
