"""Custom ASGI middleware: connection limiting, request size limiting, security headers.

SecurityHeadersMiddleware also sets per-path cache policies and injects
CSP with a per-request nonce for HTML/SW responses.
"""

import secrets

from fastapi.responses import JSONResponse

import backend.state as st
from backend.state import MAX_REQUEST_BODY_BYTES, c

_BODY_TOO_LARGE = JSONResponse(status_code=413, content={"error": "Request body too large"})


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
        f"base-uri {c.site_url};"
    )


def apply_security_headers(headers, *, path: str, query_string: bytes = b"",
                           status_code: int = 200, nonce: str = ""):
    """Return ASGI header pairs with the cache policy and security headers applied.

    ``headers`` is an iterable of ``[name, value]`` byte pairs (the ASGI shape).
    Existing cache-control/pragma/expires values are replaced so exactly one
    policy can apply. Error responses (status >= 400) always revalidate, so a
    404 or 500 is never cached. A non-empty ``nonce`` adds the CSP for HTML/SW.
    """
    effective_cache = _CACHE_REVALIDATE if status_code >= 400 else _cache_policy(path, query_string)
    out = [h for h in headers
           if h[0] != b"cache-control" and h[0] != b"pragma" and h[0] != b"expires"]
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
