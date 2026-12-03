"""Custom ASGI middleware: HEAD support, compression negotiation, connection
limiting, request size limiting, and security headers.

SecurityHeadersMiddleware also sets per-path cache policies and injects
CSP with a per-request nonce for HTML/SW responses.
"""

import re
import secrets
import time

from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware

import backend.state as st
from backend.http_utils import accepts_gzip
from backend.security import url_origin
from backend.state import MAX_REQUEST_BODY_BYTES, c

_BODY_TOO_LARGE = JSONResponse(status_code=413, content={"error": "Request body too large"})

# The liveness probe must stay answerable while the app is saturated: it is the
# orchestrator's only signal that the process is alive, and a 503 from the
# connection cap would be indistinguishable from a shutdown. Readiness
# (/health) stays gated because "reachable but at capacity" is not ready.
LIVENESS_PATH = "/livez"


class QValueGZipMiddleware(GZipMiddleware):
    """GZipMiddleware that honours the shared q-value parser in both directions.

    Starlette selects on the case-sensitive substring ``gzip`` in
    ``Accept-Encoding``, so a client that sent ``gzip;q=0`` (an explicit
    refusal) still received a gzip body it had told the server it could not
    decode. This subclass replaces the header before delegating, using the
    shared parser (``http_utils.accepts_gzip``, the same one the pre-compressed
    cache path uses), so both paths always agree:

    - accepted: normalise to the one token the base class understands. Without
      this, ``Accept-Encoding: GZIP`` got gzip from the pre-compressed
      ``/api/metrics`` path (the parser is case-insensitive) and identity from
      this middleware's path (the base class looks for lowercase ``gzip``).
    - refused: remove the header so the base class selects its identity
      responder.

    Non-HTTP scopes pass through unchanged.
    """

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        if accepts_gzip(headers.get("accept-encoding", "")):
            scope = dict(scope)
            replaced = False
            normalized = []
            for name, value in scope["headers"]:
                if name.lower() != b"accept-encoding":
                    normalized.append((name, value))
                elif not replaced:
                    normalized.append((name, b"gzip"))
                    replaced = True
            scope["headers"] = normalized
        else:
            # No supported coding is acceptable; remove the header so the base
            # class selects its identity responder. Copy the scope: it is
            # shared with the inner app and must not be mutated for them.
            scope = dict(scope)
            scope["headers"] = [
                (name, value) for name, value in scope["headers"]
                if name.lower() != b"accept-encoding"
            ]
        await super().__call__(scope, receive, send)


class RequestSizeLimitMiddleware:
    """Pure ASGI middleware that rejects oversized request bodies (1MB cap).

    A declared ``Content-Length`` over the cap is rejected before the body is
    read. Requests without a trustworthy length (chunked encoding, malformed
    header) are buffered up to the cap and replayed to the application, so an
    oversized chunked body gets the same 413 from this middleware instead of
    being handed to the body parser (which answered 400 for it).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = None
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except (ValueError, TypeError):
                    # Malformed header: treat it like chunked and cap by bytes.
                    # Never echo the raw value.
                    st.log.debug("Ignoring malformed Content-Length header")
                break

        if declared is not None:
            if declared > MAX_REQUEST_BODY_BYTES:
                await _BODY_TOO_LARGE(scope, receive, send)
                return
            await self.app(scope, receive, send)
            return

        chunks = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            total += len(body)
            if total > MAX_REQUEST_BODY_BYTES:
                await _BODY_TOO_LARGE(scope, receive, send)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break

        buffered = b"".join(chunks)
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": buffered, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)


class ConnectionLimiterMiddleware:
    """ASGI middleware returning 503 when active HTTP connections exceed the cap.

    Non-HTTP (WebSocket) requests bypass the limit. Passes exceptions
    through after logging so the global handler still catches them.
    """

    def __init__(self, app):
        self.app = app
        self._active = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Liveness is the one route that must answer even at the cap: it reports
        # whether the process can serve at all, and its 503 means "shutting
        # down". Readiness (/health) stays gated.
        if scope.get("path") == LIVENESS_PATH:
            await self.app(scope, receive, send)
            return
        if self._active >= c.max_connections:
            response = JSONResponse(
                status_code=503,
                content={"error": "Server overloaded - too many concurrent connections"},
            )
            await response(scope, receive, send)
            return
        self._active += 1
        try:
            await self.app(scope, receive, send)
        except Exception as e:
            st.log_error("Unhandled exception in ConnectionLimiterMiddleware", e)
            raise
        finally:
            self._active -= 1


# RFC 9110 §9.1 requires HEAD for every GET resource and §9.3.2 requires the GET
# header fields. A route-level HEAD declaration does not make the response
# HEAD-aware, and the static mount would shadow the templated /frontend GETs, so
# this owner rewrites the method to GET and empties every content frame. It
# wraps the whole app: user middleware sits inside ServerErrorMiddleware, whose
# unhandled-500 body would otherwise still be sent (measured 33 bytes).
class HeadMethodMiddleware:
    """Serve HEAD by running the GET handler and dropping its content."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "HEAD":
            await self.app(scope, receive, send)
            return
        # Copy the scope: the outer one still names HEAD for the access log.
        inner_scope = {**scope, "method": "GET"}

        async def send_without_content(message):
            if message["type"] in ("http.response.body", "http.response.pathsend"):
                message = {"type": "http.response.body", "body": b"",
                           "more_body": message.get("more_body", False)}
            await send(message)

        await self.app(inner_scope, receive, send_without_content)


# ── Response headers: the single owner ──────────────────────────────────────
#
# Every response the app emits gets its cache policy and security headers here.
# SecurityHeadersMiddleware applies this to the ASGI response it wraps; main.py's
# global exception handler applies the same function to the 500 that Starlette's
# ServerErrorMiddleware emits OUTSIDE that middleware, so an unhandled error
# cannot ship without nosniff / frame-options / referrer-policy / no-cache.

_CACHE_IMMUTABLE = b"public, max-age=31536000, immutable"
_CACHE_STATIC_ASSET = b"public, max-age=2592000"
_CACHE_REVALIDATE = b"no-cache"
_CACHE_PRIVATE = b"no-cache, private"


def _cache_policy(path: str, query_string: bytes = b"") -> bytes:
    """Per-path cache policy: hashed assets immutable, API private, rest revalidate."""
    has_version = query_string.startswith(b"v=")
    if path.startswith(st.c.static_url_prefix + "/"):
        if path == f"{st.c.static_url_prefix}/manifest.json":
            return _CACHE_REVALIDATE
        if has_version:
            return _CACHE_IMMUTABLE
        if path.endswith((".js", ".mjs", ".css")):
            return _CACHE_REVALIDATE
        return _CACHE_STATIC_ASSET
    if path in ("/", "/sw.js"):
        return _CACHE_REVALIDATE
    if path.startswith("/api/"):
        return _CACHE_PRIVATE
    return _CACHE_REVALIDATE


# An origin is the only value a CSP source expression may carry. This is not a
# second URL grammar: ``app.site_url`` is validated at load, and this predicate
# exists so a runtime value that somehow bypassed that validation still cannot
# append a directive (``;``), split the header (whitespace/controls ``single_line``
# leaves as spaces), or carry a path. Anything outside it falls back to 'self',
# which is the page's own origin for ``base-uri``.
_CSP_ORIGIN_RE = re.compile(r"https?://[A-Za-z0-9.\-:\[\]]+\Z")


def _csp_base_uri() -> str:
    """The origin ``base-uri`` trusts - never the raw configured value.

    ``app.site_url`` is validator-owned (absolute http(s), no userinfo, no
    query/fragment/trailing slash), and only its origin belongs in the header:
    the raw value used to be interpolated, so a value that bypassed validation
    could append a directive. ``url_origin`` collapses any non-origin path and
    substitutes ``'self'`` for an unusable value; the charset predicate drops
    an origin that still carries a directive separator.
    """
    base_uri = url_origin(c.site_url, "'self'")
    if not _CSP_ORIGIN_RE.match(base_uri):
        return "'self'"
    return base_uri


def _csp(nonce: str) -> str:
    return (
        f"default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        f"style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data:; "
        f"connect-src 'self'; "
        f"font-src 'self'; "
        f"manifest-src 'self'; "
        f"worker-src 'self'; "
        f"object-src 'none'; "
        f"frame-ancestors 'self'; "
        f"base-uri {_csp_base_uri()};"
    )


def _merge_vary(headers: list) -> list:
    """Collapse every ``Vary`` header into one deduplicated value.

    Both the response helper (``Vary: Accept-Encoding`` on an ETagged entity)
    and Starlette's GZipMiddleware (which appends the same token with
    ``add_vary_header``) can contribute, and that method concatenates rather
    than deduplicating. The outgoing header list is normalised here, at the one
    place every response already passes through, so the wire carries
    ``Vary: Accept-Encoding`` exactly once.
    """
    tokens: list[str] = []
    rest = []
    for name, value in headers:
        if name.lower() != b"vary":
            rest.append([name, value])
            continue
        for token in value.decode("latin-1").split(","):
            token = token.strip()
            if token and token.lower() not in {t.lower() for t in tokens}:
                tokens.append(token)
    if tokens:
        rest.append([b"vary", ", ".join(tokens).encode("latin-1")])
    return rest


def apply_security_headers(headers, *, path: str, query_string: bytes = b"",
                           status_code: int = 200, nonce: str = ""):
    """Return ASGI header pairs with the cache policy and security headers applied.

    ``headers`` is an iterable of ``[name, value]`` byte pairs (the ASGI shape).
    Existing cache-control/pragma/expires values are replaced so exactly one
    policy can apply. Error responses (status >= 400) always revalidate, so a
    404 or 500 is never cached. A non-empty ``nonce`` adds the CSP for HTML/SW.
    """
    effective_cache = _CACHE_REVALIDATE if status_code >= 400 else _cache_policy(path, query_string)
    out = [list(h) for h in headers
           if h[0].lower() not in (b"cache-control", b"pragma", b"expires")]
    out = _merge_vary(out)
    out.append([b"cache-control", effective_cache])
    if effective_cache not in (_CACHE_IMMUTABLE, _CACHE_STATIC_ASSET):
        out.append([b"pragma", b"no-cache"])
        out.append([b"expires", b"0"])
    out.append([b"x-content-type-options", b"nosniff"])
    out.append([b"x-frame-options", b"SAMEORIGIN"])
    out.append([b"referrer-policy", b"strict-origin-when-cross-origin"])
    if nonce:
        out.append([b"content-security-policy", _csp(nonce).encode()])
    return out


class SecurityHeadersMiddleware:
    """ASGI middleware applying the shared header policy to every response.

    Differentiates cache policy by path: hashed assets (?v=) are immutable,
    JS/CSS revalidate, images long-cached, API routes private/no-cache.
    Forces no-cache on all error responses (status >= 400) so 404s and
    5xxs are never cached. Injects a per-request CSP nonce for HTML and
    SW responses. Only intercepts http.response.start - WebSocket
    upgrades pass through untouched.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        query_string = scope.get("query_string", b"")
        needs_csp = path in ("/", "/sw.js")
        nonce = secrets.token_urlsafe(16) if needs_csp else ""
        scope.setdefault("state", {})["csp_nonce"] = nonce

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = apply_security_headers(
                    message.get("headers", []),
                    path=path,
                    query_string=query_string,
                    status_code=message.get("status", 200),
                    nonce=nonce,
                )
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception as e:
            st.log_error("Unhandled exception in SecurityHeadersMiddleware", e)
            raise


class ServerTimingMiddleware:
    """Publish ``Server-Timing: app;dur=<ms>`` for API responses.

    The one timing owner. It measures from the moment the request enters the
    middleware stack to the moment the handler emits ``http.response.start``:
    that covers the handler and its database work, never the socket write or
    the client's read, and it stops before the body streams. Both a 200 and a
    304 carry it because both emit a start message; an unhandled 500 is built
    outside the user stack by Starlette's ``ServerErrorMiddleware`` and is
    deliberately not timed here.

    Only ``/api/`` responses carry the header. Static assets, the templated
    index/service worker, and the static mount are cacheable content whose
    headers must describe the entity, not this process's response time.
    """

    _API_PREFIX = "/api/"

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith(self._API_PREFIX):
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()

        async def send_with_timing(message):
            if message["type"] == "http.response.start":
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                headers = [
                    (name, value) for name, value in message.get("headers", [])
                    if name.lower() != b"server-timing"
                ]
                headers.append(
                    (b"server-timing", f"app;dur={elapsed_ms:.1f}".encode("latin-1"))
                )
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_timing)
