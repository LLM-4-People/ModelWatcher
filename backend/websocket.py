"""WebSocket connection manager, origin validation, and endpoint handler.

The WSManager tracks live connections and per-connection notification
prefs, enabling server-side filtering of broadcasts. The endpoint
handler is binary-safe, message-size-limited, and rate-limits prefs sync.

A refused handshake is itself an admission decision: it is accepted (so the
peer can see the 4403 close code) only while both WS caps can hold one more
charged socket. When either cap is already full the close is sent before
``accept()``, which the server answers with ``HTTP 403`` and an immediate EOF -
no socket is accepted and no slot is charged.

Every accepted socket the server closes stays charged until its transport
drains, not until the endpoint coroutine exits. Uvicorn 0.55's sans-io protocol
queues the ASGI ``websocket.disconnect`` at close time and closes the transport
``WS_TRANSPORT_CLOSE_TIMEOUT`` later, so the endpoint returns while the socket
still owns a buffer. The manager transfers each server-closed socket to a
timer-owned drain and releases it only when that timer fires.

Both drain deadlines are conservative approximations of transport death, not
signals from it: the ASGI layer exposes no transport-close event. A close that
has not reached the wire when the normal window expires (a paused peer parks
``ws.close()`` on the same write drain as the failed send) keeps its admission
charge until ``WS_STALLED_CLOSE_TIMEOUT``. That longer deadline is a bound, not
proof that the transport is gone.
"""

import asyncio
import time
from enum import StrEnum

import orjson
from fastapi import WebSocket, WebSocketDisconnect

import backend.state as st
from backend.ipbucket import ip_bucket
from backend.security import scrub_urls
from backend.state import c, log, sanitize_prefs

# The pinned uvicorn sans-io transport keeps a server-closed socket for its own
# close-drain window before it closes the TCP transport. The ASGI layer exposes
# no transport-close signal (the queued ``websocket.disconnect`` is emitted when
# the close is queued, not when the socket dies), so an accepted socket stays
# charged for at least this long. ``test_ws_close_drain.py`` fails when the
# installed protocol's ``close_timeout`` exceeds this pin.
WS_TRANSPORT_CLOSE_TIMEOUT = 10.0
# A close still parked on a paused write drain when the normal window expires
# has not reached the wire: the socket still owns its buffer, so its admission
# charge is held to this conservative deadline instead of being released under
# a live socket. Longer than the shipped 30 s ping interval plus its 90 s pong
# timeout (``UVICORN_WS_PING_INTERVAL`` / ``UVICORN_WS_PING_TIMEOUT``), so the
# transport's own keepalive normally wins. This is a bound, not transport death.
WS_STALLED_CLOSE_TIMEOUT = 180.0


class AdmissionReject(StrEnum):
    """Why a WS handshake was refused; the value is the close reason and log word."""

    MAX_CONNECTIONS = "max connections"
    MAX_CONNECTIONS_PER_IP = "per-ip connections"


class WSManager:
    def __init__(self):
        self.connections: list[WebSocket] = []
        self._prefs: dict[WebSocket, dict] = {}  # per-connection notification prefs (ephemeral)
        self._ips: dict[WebSocket, str] = {}  # source bucket of a registered connection
        # Sockets the server has closed whose transport may still be draining.
        # They still own a transport buffer, so they stay charged to both
        # admission caps. The value is the canonical source bucket, never the
        # raw peer address (that is only a log word). ``None`` is an
        # unregistered socket a caller placed in ``connections`` directly (only
        # tests do that); it was never charged to a per-source map.
        self._closing: dict[WebSocket, str | None] = {}
        # Drain-owned sockets: the server's close was sent, and the release is
        # this timer's job because the ASGI disconnect arrives before the
        # transport dies. Presence here is the ownership marker; ``disconnect``
        # must never release one of these.
        self._drains: dict[WebSocket, asyncio.TimerHandle] = {}
        # Drain-owned sockets whose ``close_bounded`` coroutine has not
        # completed. A paused peer parks ``close()`` before the close frame is
        # queued, so the normal drain must re-arm to the stalled deadline
        # rather than release a buffer the transport still owns.
        self._close_pending: set[WebSocket] = set()
        # Live (registered + closing) sockets per source bucket. ``_ips`` and
        # ``_closing`` remain the owners; these are the O(1) admission view.
        self._live_by_ip: dict[str, int] = {}
        # Slots claimed by connects that are still inside accept(). No lock is
        # needed: the cap check plus reservation, and the append plus release,
        # are synchronous sections on the one event loop that owns WebSocket
        # upgrades. Counting reservations is what keeps the cap honest while an
        # accept is in flight; holding a lock across accept() would stall every
        # other new connection behind one slow handshake.
        self._reservations = 0
        self._reserved_by_ip: dict[str, int] = {}

    def _charged(self) -> int:
        """The global WS population: registered, closing, and handshaking."""
        return len(self.connections) + len(self._closing) + self._reservations

    def _charged_for(self, client_ip: str | None) -> int:
        bucket = ip_bucket(client_ip)
        return self._live_by_ip.get(bucket, 0) + self._reserved_by_ip.get(bucket, 0)

    def _over_cap(self, client_ip: str | None) -> AdmissionReject | None:
        """The cap this admission would exceed, or ``None`` when a slot is free.

        One predicate for both admissions and refusals: a refusal is a socket
        the server would otherwise accept and charge, so it must be measured
        against the same population as a live connection.
        """
        if self._charged() >= c.ws_max_connections:
            return AdmissionReject.MAX_CONNECTIONS
        if self._charged_for(client_ip) >= c.ws_max_connections_per_ip:
            return AdmissionReject.MAX_CONNECTIONS_PER_IP
        return None

    def _release_reservation(self, bucket: str):
        self._reservations -= 1
        left = self._reserved_by_ip.get(bucket, 0) - 1
        if left > 0:
            self._reserved_by_ip[bucket] = left
        elif left == 0:
            self._reserved_by_ip.pop(bucket, None)

    def _release_live(self, bucket: str | None):
        if bucket is None:
            return
        left = self._live_by_ip.get(bucket, 0) - 1
        if left > 0:
            self._live_by_ip[bucket] = left
        elif left == 0:
            self._live_by_ip.pop(bucket, None)

    def charge_rejected(self, ws: WebSocket, client_ip: str | None = None):
        """Charge a just-accepted socket whose handshake is being refused.

        Only an in-budget refusal is accepted, so it can send a close code.
        Without this charge those sockets existed outside both caps, so a peer
        that never completed a close could hold accepted sockets over the
        memory budget. They are not broadcast targets. The caller decides the
        release owner: ``disconnect`` for a socket still owned by its endpoint,
        or ``_begin_drain`` for a server close whose transport outlives it.
        """
        if ws in self.connections or ws in self._closing:
            return
        bucket = ip_bucket(client_ip)
        self._closing[ws] = bucket
        self._live_by_ip[bucket] = self._live_by_ip.get(bucket, 0) + 1

    def _begin_drain(self, ws: WebSocket) -> None:
        """Hand a server-closed socket's charge to its transport drain timer.

        Uvicorn queues ``websocket.disconnect`` when the app queues the close
        and closes the transport only after ``close_timeout``. The endpoint
        coroutine therefore exits long before the socket does, so its
        ``disconnect`` would release a buffer that is still resident. Presence
        in ``_drains`` transfers the release to one ``call_later`` per socket;
        a second call (or an endpoint exit) cannot release it early. A socket
        that was never accepted has nothing to drain and is left untouched.

        The socket is also marked close-pending until ``close_bounded``
        reports the close reached the wire. The normal timer is armed first so
        a close that is already queued when ``_begin_drain`` runs is released
        by it; a close still pending when it fires re-arms to
        ``WS_STALLED_CLOSE_TIMEOUT`` instead. A close that only queues later
        re-arms the normal window from that completion in ``close_bounded``.
        """
        if ws in self._drains:
            return
        if ws in self.connections:
            self.connections.remove(ws)
            self._prefs.pop(ws, None)
            self._closing[ws] = self._ips.pop(ws, None)
        elif ws not in self._closing:
            return
        self._close_pending.add(ws)
        self._drains[ws] = asyncio.get_running_loop().call_later(
            WS_TRANSPORT_CLOSE_TIMEOUT, self._release_drain, ws)

    def _release_drain(self, ws: WebSocket) -> None:
        """Release one drain-owned socket after its transport close window.

        If ``close()`` has not completed, neither the close frame nor the ASGI
        disconnect is guaranteed to have reached the transport: the socket can
        still own a full send buffer. Hold the admission charge to the stalled
        deadline instead. The pending marker is consumed here so the stalled
        deadline always releases; a later successful close is too late to make
        the normal window observable again.
        """
        self._drains.pop(ws, None)
        if ws in self._close_pending:
            self._close_pending.discard(ws)
            self._drains[ws] = asyncio.get_running_loop().call_later(
                WS_STALLED_CLOSE_TIMEOUT, self._release_drain, ws)
            return
        if ws in self._closing:
            self._release_live(self._closing.pop(ws))
        self._prefs.pop(ws, None)

    def _release_drains(self) -> None:
        """Shutdown: cancel every drain timer and release its charge.

        A drain-owned socket already had its close frame sent; sending another
        close raises ``WebSocketDisconnected``, so shutdown only stops the
        timers and releases the admission slots the process is about to stop
        needing.
        """
        for ws in list(self._drains):
            handle = self._drains.pop(ws)
            handle.cancel()
            self._close_pending.discard(ws)
            if ws in self._closing:
                self._release_live(self._closing.pop(ws))

    async def _close_accepted_unregistered(self, ws: WebSocket, client_ip: str | None):
        """Close a socket whose ``accept()`` raised after the 101 left the server.

        Such a socket is open but unregistered; without this it would keep a
        capability outside both caps. It is charged and drain-owned because the
        server just closed it and its transport can outlive this helper.
        """
        if getattr(getattr(ws, "client_state", None), "name", "") != "CONNECTED":
            return
        self.charge_rejected(ws, client_ip)
        self._begin_drain(ws)
        await self.close_bounded(ws, 1011, "connection not registered")

    async def connect(self, ws: WebSocket, client_ip: str | None = None):
        # Two populations, two caps: ``server.max_connections`` bounds in-flight
        # HTTP requests, these bound connected sockets (their ~31 KB each is a
        # cost the HTTP count cannot see). ``_closing`` is counted because a
        # server-closed socket keeps its buffer through the transport drain.
        # Both maps are keyed by the canonical source bucket, so one IPv6 /64
        # gets one per-source allowance rather than one per interface address.
        bucket = ip_bucket(client_ip)
        rejection = self._over_cap(client_ip)
        if rejection is not None:
            return rejection
        self._reservations += 1
        self._reserved_by_ip[bucket] = self._reserved_by_ip.get(bucket, 0) + 1
        try:
            await ws.accept()
        except BaseException:
            self._release_reservation(bucket)
            await self._close_accepted_unregistered(ws, client_ip)
            raise
        # accept() returned and nothing yields between here and the append, so
        # this connection cannot be left accepted-but-unregistered by a
        # cancellation. A cancelled accept above has released its slot.
        self.connections.append(ws)
        self._ips[ws] = bucket
        self._live_by_ip[bucket] = self._live_by_ip.get(bucket, 0) + 1
        self._release_reservation(bucket)
        return ws

    async def refuse(self, ws: WebSocket, client_ip: str | None, reason: str):
        """Refuse a handshake, accepting it only while both caps hold a slot.

        A refusal used to be accepted unconditionally so the peer could receive
        the 4403 close code, and nothing charged it against admission. An
        unauthenticated flood of forbidden origins could therefore accept
        sockets without bound: under the pinned uvicorn the app-level charge is
        gone as soon as the endpoint returns but the accepted transport stays
        resident for its own close-drain window (about 10 s), so an attacker
        paid nothing; under the legacy websockets backend the charge was held
        for the whole close budget, so a flood from one IP could fill
        ``_closing`` and lock a real client out.

        A refusal is now measured against both caps like any other socket. It
        is accepted (preserving the 4403 close code the forbidden-origin and
        admission paths have always sent) only while a slot is free; otherwise
        it is closed before ``accept()``, which the server answers with
        ``HTTP 403`` and an immediate EOF - no accepted socket, no charge.

        An accepted refusal is charged exactly once and drain-owned when this
        helper returns: the accepted transport can outlive the endpoint for the
        server's close-drain window, so its slot is released by the drain timer
        rather than by this coroutine. An over-cap refusal never accepts, so it
        has no transport to drain.
        """
        over = self._over_cap(client_ip)
        if over is not None:
            await self.close_bounded(ws, 4403, reason)
            return
        # Reserve before the await for the same reason ``connect`` does: two
        # concurrent refusals must not both pass the same free slot.
        bucket = ip_bucket(client_ip)
        self._reservations += 1
        self._reserved_by_ip[bucket] = self._reserved_by_ip.get(bucket, 0) + 1
        try:
            await ws.accept()
        except BaseException:
            self._release_reservation(bucket)
            await self._close_accepted_unregistered(ws, client_ip)
            raise
        # Release the reservation before charging: both statements are
        # synchronous, so the population is exact at every await boundary and
        # never counts the same slot twice.
        self._release_reservation(bucket)
        self.charge_rejected(ws, client_ip)
        self._begin_drain(ws)
        await self.close_bounded(ws, 4403, reason)

    def disconnect(self, ws: WebSocket):
        """The endpoint task exited: release an endpoint-owned socket's charge.

        A drain-owned socket was closed by the server; its ASGI disconnect is
        queued at close time while the transport lives on, so only the drain
        timer may release it. An ordinary client disconnect was never
        drain-owned and is released here immediately. A close task that times
        out does not prove the endpoint exited - the task may still hold the
        socket and its buffer - so ``close_bounded`` never uncharges it.
        """
        if ws in self._drains:
            self._prefs.pop(ws, None)
            return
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
        behind the same unread buffer. The drain timer owns the slot from here,
        so a burst of unresponsive peers cannot admit new sockets over the
        memory budget while those buffers are still resident. If the scheduled
        close is still parked when the normal window expires, the drain re-arms
        to ``WS_STALLED_CLOSE_TIMEOUT`` rather than releasing the slot.
        """
        if ws not in self.connections:
            return
        self.connections.remove(ws)
        self._prefs.pop(ws, None)
        self._closing[ws] = self._ips.pop(ws, None)
        self._begin_drain(ws)
        st.create_task(self.close_bounded(ws, code, reason))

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

    async def close_bounded(self, ws: WebSocket, code: int, reason: str) -> bool:
        """Close one managed socket under the shared per-send budget.

        Every app-initiated close goes through this owner: a dropped
        connection's scheduled close, the endpoint's origin/admission
        rejections, the oversized-frame 1009, and the handler-error 1011. A
        paused peer parks ``close()`` on the same write drain as a failed send,
        so an unbounded close would hold the endpoint task (and its admission
        slot) for the transport's ping timeout instead of
        ``websocket.send_timeout_seconds``.

        Returns whether the close completed. The normal drain is armed by
        ``_begin_drain`` before this coroutine runs, so its deadline is the
        begin time, not the time the close frame actually queues. On success
        the close frame is only now on the wire and the transport's own
        close-drain window starts here: re-arm the one drain timer from this
        completion so a close that parked on a full send buffer still holds
        its admission charge through the transport window. A close that
        already lost the pending marker (the normal timer fired and re-armed
        to the stalled deadline) keeps that longer deadline. On timeout or
        failure the marker stays set, so the drain re-arms to the stalled
        deadline instead of freeing a buffer the socket still owns.
        """
        try:
            await asyncio.wait_for(ws.close(code=code, reason=reason), timeout=c.ws_send_timeout)
        except TimeoutError:
            log.warning("WS close (code %d) did not complete within %gs; leaving the socket to the peer",
                        code, c.ws_send_timeout)
            return False
        except Exception as e:
            log.warning("WS close (code %d) failed: %s", code, e)
            return False
        if ws in self._drains and ws in self._close_pending:
            handle = self._drains.pop(ws)
            handle.cancel()
            self._close_pending.discard(ws)
            self._drains[ws] = asyncio.get_running_loop().call_later(
                WS_TRANSPORT_CLOSE_TIMEOUT, self._release_drain, ws)
        else:
            self._close_pending.discard(ws)
        return True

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
        Drain-owned sockets already had their close frame sent; a second close
        raises ``WebSocketDisconnected``, so their timers are cancelled and
        their slots released instead of being closed again.
        """
        conns = list(self.connections) + [
            ws for ws in self._closing if ws not in self._drains]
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
        finally:
            self._release_drains()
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
# The transport ceiling must materialise one legal text frame at its worst-case
# UTF-8 width (4 bytes per character); a lower uvicorn ceiling closes a frame
# the app's own receive contract accepts, before the handler sees it. This is
# the one owner of that floor: the runner's UVICORN_WS_MAX_SIZE minimum and the
# deployment docs cite it instead of restating the literal.
WS_MIN_TRANSPORT_FRAME_BYTES = 4 * _MAX_WS_MESSAGE_SIZE
_SYNC_PREFS_WINDOW = 60
_SYNC_PREFS_MAX = 30

# Per-connection inbound frame budget. The only frame the shipped frontend
# sends is an occasional ``sync_prefs``, so 60 frames/s sustained with a
# 120-frame burst cannot hit a legitimate client while it bounds the parse CPU
# one socket can charge. Exceeding the budget closes with 1013 (try again
# later), which also tells a mismatched client why.
_WS_FRAME_RATE = 60.0
_WS_FRAME_BURST = 120

# Invalid-JSON budget: a client may send this many unparseable frames at once
# and then one per second. Above that rate it is abusive (the shipped client
# only ever sends valid JSON), so the connection closes with 1008 (policy
# violation) instead of parsing and logging forever. The burst is deliberately
# larger than one reconnect cycle so a mismatched client gets a diagnostic
# window, not an instant close on its first bad frame.
_INVALID_JSON_RATE = 1.0
_INVALID_JSON_BURST = 32


class _TokenBucket:
    """One monotonic token bucket owned by a single connection.

    ``rate`` is the sustained tokens per second and ``burst`` the most a fresh
    bucket may spend at once; the caller decides what spending a token means.
    A clock that moves backwards never mints tokens.
    """

    def __init__(self, rate: float, burst: int, clock=time.monotonic):
        if rate <= 0 or burst < 1:
            raise ValueError("token bucket needs a positive rate and burst")
        self.rate = float(rate)
        self.burst = float(burst)
        self._clock = clock
        self._tokens = float(burst)
        self._updated = clock()

    def take(self) -> bool:
        now = self._clock()
        elapsed = max(0.0, now - self._updated)
        self._updated = now
        self._tokens = min(self.burst, self._tokens + elapsed * self.rate)
        if self._tokens < 1.0:
            return False
        self._tokens -= 1.0
        return True


class _InboundGuard:
    """Per-connection inbound budgets and once-per-category log state.

    Reconnect is free, so these budgets bound one socket's parse and log work
    only; the template-keyed guard in state.py is what bounds a reconnect
    storm. Every category logs at most one WARNING per connection and then
    debug, so a rejected frame can never amplify into one line per frame.
    """

    def __init__(self, host: str, clock=time.monotonic):
        self.host = host
        self._clock = clock
        self._frames = _TokenBucket(_WS_FRAME_RATE, _WS_FRAME_BURST, clock)
        self._invalid = _TokenBucket(_INVALID_JSON_RATE, _INVALID_JSON_BURST, clock)
        self._invalid_logged = False
        self._sync_logged = False
        self._sync_times: list[float] = []

    def frame_close_code(self) -> int | None:
        """Spend one inbound-frame token, or report the 1013 close."""
        if self._frames.take():
            return None
        st.log.warning("WS frame rate exceeded (%s); closing", self.host)
        return 1013

    def invalid_close_code(self, length: int) -> int | None:
        """Spend one invalid-JSON token, or report the sustained-abuse 1008."""
        if not self._invalid.take():
            st.log.warning("WS closing after sustained invalid messages (%s)", self.host)
            return 1008
        if self._invalid_logged:
            log.debug("Invalid WS message from %s (len=%d)", self.host, length)
        else:
            self._invalid_logged = True
            st.log.warning(
                "Invalid WS message from %s (len=%d); further invalid "
                "frames for this connection are debug", self.host, length)
        return None

    def take_sync_prefs(self) -> bool:
        """Admit one sync_prefs, logging a rejection once per connection."""
        now = self._clock()
        self._sync_times[:] = [
            t for t in self._sync_times if now - t < _SYNC_PREFS_WINDOW]
        if len(self._sync_times) >= _SYNC_PREFS_MAX:
            if self._sync_logged:
                log.debug("WS sync_prefs rate limited (%s)", self.host)
            else:
                self._sync_logged = True
                st.log.warning("WS sync_prefs rate limited (%s)", self.host)
            return False
        self._sync_times.append(now)
        return True


def _handle_text_frame(ws: WebSocket, data: str, guard: _InboundGuard) -> int | None:
    """Apply one inbound text frame; return a close code when abuse ends it."""
    if not data.startswith("{"):
        return None
    try:
        parsed = orjson.loads(data)
        if not isinstance(parsed, dict):
            return None
        if parsed.get("type") == "sync_prefs":
            if not guard.take_sync_prefs():
                return None
            raw_prefs = parsed.get("prefs", {})
            if isinstance(raw_prefs, dict):
                ws_mgr.set_prefs(ws, sanitize_prefs(raw_prefs))
    except (orjson.JSONDecodeError, ValueError):
        return guard.invalid_close_code(len(data))
    return None


async def websocket_endpoint(ws: WebSocket):
    # The ASGI scope's client can be absent (in-process test transports, some
    # proxies). Keep the log word and the admission bucket separate: the log
    # needs a printable label, while a missing peer is the one shared ``raw:``
    # bucket rather than a crash.
    _client = getattr(ws, "client", None)
    _client_ip = getattr(_client, "host", None)
    _client_host = _client_ip or "unknown"
    origin = ws.headers.get("origin", "")
    if not is_allowed_origin(origin):
        st.log.warning("WS connection rejected - forbidden origin: %s",
                       scrub_urls(origin) or "none")
        await ws_mgr.refuse(ws, _client_ip, "forbidden origin")
        return
    conn = await ws_mgr.connect(ws, _client_ip)
    if isinstance(conn, AdmissionReject):
        st.log.warning("WS connection rejected - %s (%s)", conn.value, _client_host)
        await ws_mgr.refuse(ws, _client_ip, conn.value)
        return
    st.log.info("WS client connected (%s)", _client_host)
    guard = _InboundGuard(_client_host)
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg["type"] != "websocket.receive":
                continue
            code = guard.frame_close_code()
            if code is not None:
                ws_mgr._begin_drain(ws)
                await ws_mgr.close_bounded(ws, code, "frame rate exceeded")
                break
            # One bound for both frame kinds. Uvicorn already materialises the
            # frame, so the cap cannot prevent that allocation; what it owns is
            # the parse and the retained reference. Applying it only to text let
            # a binary client hold a frame per connection without ever being
            # warned or closed.
            payload = (msg["bytes"] if msg.get("bytes") is not None
                       else msg.get("text", ""))
            if len(payload) > _MAX_WS_MESSAGE_SIZE:
                # Text is capped in characters and binary in bytes; naming the
                # measured unit keeps the warning honest for a multi-byte text
                # frame whose UTF-8 length is larger.
                kind, unit = (("binary", "bytes") if msg.get("bytes") is not None
                              else ("text", "characters"))
                st.log.warning("WS oversized %s message (%d %s, %s)",
                               kind, len(payload), unit, _client_host)
                ws_mgr._begin_drain(ws)
                await ws_mgr.close_bounded(ws, 1009, "message too big")
                break
            if msg.get("bytes") is not None:
                continue  # undersized binary frame: tolerated, no JSON command
            code = _handle_text_frame(ws, payload, guard)
            if code is not None:
                ws_mgr._begin_drain(ws)
                await ws_mgr.close_bounded(ws, code, "invalid message rate")
                break
    except WebSocketDisconnect as e:
        if e.code in (1000, 1001):
            st.log.info("WS client disconnected (%s, code %d)", _client_host, e.code)
        elif e.code == 1012:
            st.log.info("WS client disconnected - server shutting down (%s)", _client_host)
        else:
            st.log.warning("WS client disconnected (%s, code %d)", _client_host, e.code)
    except Exception as e:
        st.log_error("WS handler error", e)
        ws_mgr._begin_drain(ws)
        await ws_mgr.close_bounded(ws, 1011, "internal error")
    finally:
        ws_mgr.disconnect(ws)
