"""Custom ASGI middleware: HEAD support, compression negotiation, connection
limiting, request size limiting, and security headers.

SecurityHeadersMiddleware also sets per-path cache policies and injects
CSP with a per-request nonce for every HTML response (the app shell, the
service worker, and the API documentation pages).
"""

import asyncio
import re
import secrets
import time

from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware

import backend.state as st
from backend.http_utils import STATIC_VERSION_VALID_KEY, accepts_gzip
from backend.security import url_origin
from backend.state import MAX_REQUEST_BODY_BYTES, c

# RFC 9112 §6.3: a request carrying both framing headers is ambiguous, and it
# is the classic CL.TE request-smuggling primitive. h11 frames such a body
# chunked while leaving the (untrustworthy) Content-Length in the ASGI scope,
# so the length cannot be used to admit it. The same 400 covers duplicate or
# comma-listed Content-Length values that do not agree: RFC 9112 §6.3 requires
# rejecting differing values rather than trusting one.
AMBIGUOUS_FRAMING_400_MESSAGE = (
    "The request has ambiguous or conflicting framing headers"
)
# This middleware can only count a body whose sole transfer coding is chunked.
# identity, gzip, chunked+gzip, repeated chunked, and unknown codings cannot be
# decoded here, so they are refused instead of being buffered as if chunked.
UNSUPPORTED_TRANSFER_ENCODING_400_MESSAGE = (
    "Only a single chunked transfer coding is supported"
)
# RFC 9112 §6.1 requires the connection to be closed after answering an
# ambiguous pair, and every 4xx/413 rejection here is decided before the body is
# used. A keep-alive connection would leave the unread remainder to be parsed as
# a pipelined request, so every rejection response closes it; the bounded drain
# below only makes that close clean, it never makes the connection reusable. A
# normal forwarded response never carries this header.
_REJECT_HEADERS = {"Connection": "close"}
_AMBIGUOUS_FRAMING = JSONResponse(
    status_code=400,
    content={"error": AMBIGUOUS_FRAMING_400_MESSAGE},
    headers=_REJECT_HEADERS,
)
_UNSUPPORTED_TRANSFER_ENCODING = JSONResponse(
    status_code=400,
    content={"error": UNSUPPORTED_TRANSFER_ENCODING_400_MESSAGE},
    headers=_REJECT_HEADERS,
)
BODY_TOO_LARGE_413_MESSAGE = "Request body too large"
_BODY_TOO_LARGE = JSONResponse(
    status_code=413,
    content={"error": BODY_TOO_LARGE_413_MESSAGE},
    headers=_REJECT_HEADERS,
)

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


# The one diagnostic message for the multi-value ValueError contract. The
# caller owns the HTTP answer, so this text is never sent to the client.
_CONTENT_LENGTH_MISMATCH = "conflicting or malformed Content-Length values"


def _parse_content_length(values: list[bytes]) -> int | None:
    """The one Content-Length every field line/list value agrees on.

    Returns ``None`` for a single malformed field line so the caller can keep
    its legacy byte-cap path; that value cannot be trusted to frame a body but
    it is not a duplicate/conflict. Raises ``ValueError`` when several values
    are present and do not all resolve to the same decimal length (including a
    decimal token beyond the interpreter's int-conversion limit), which RFC
    9112 §6.3 requires the server to reject.
    """
    tokens = [token.strip() for value in values for token in value.split(b",")]
    if len(tokens) == 1:
        token = tokens[0]
        if not token.isdigit():
            st.log.debug("Ignoring malformed Content-Length header")
            return None
        try:
            return int(token)
        except ValueError:
            # A single all-digit value can still exceed Python's integer
            # conversion limit; treat it like any other malformed value.
            st.log.debug("Ignoring malformed Content-Length header")
            return None
    try:
        lengths = [int(token) for token in tokens if token.isdigit()]
    except (TypeError, ValueError) as exc:
        # An all-digit token can still exceed the interpreter's int-conversion
        # limit. Surface it through the same ValueError contract instead of
        # rebuilding an empty list, so the failure stays visible and the caller
        # still answers 400.
        raise ValueError(_CONTENT_LENGTH_MISMATCH) from exc
    if len(lengths) != len(tokens) or any(
            length != lengths[0] for length in lengths[1:]):
        raise ValueError(_CONTENT_LENGTH_MISMATCH)
    return lengths[0]


# Closing a socket that still holds unread request bytes makes the kernel send
# RST instead of FIN, and the client can lose the rejection response that was
# already written (measured 4-6/8 when the body shared the headers' write).
# Before a rejection is sent, consume a bounded prefix of the rejected body so
# the ordinary over-cap request reaches end-of-body and the close is a clean
# FIN. Both bounds are fixed: a client can never make this an unbounded read or
# hold the connection past the deadline.
_DRAIN_SLACK_BYTES = 64 * 1024
_DRAIN_DEADLINE_S = 0.25


def _expects_continue(scope) -> bool:
    """Whether the client waits for ``100 Continue`` before sending the body."""
    for name, value in scope.get("headers", []):
        if name.lower() == b"expect" and value.strip().lower() == b"100-continue":
            return True
    return False


def _framing_headers(scope):
    """Return the raw Content-Length and Transfer-Encoding field values."""
    content_lengths = []
    transfer_encodings = []
    for name, value in scope.get("headers", []):
        name = name.lower()
        if name == b"content-length":
            content_lengths.append(value)
        elif name == b"transfer-encoding":
            transfer_encodings.append(value)
    return content_lengths, transfer_encodings


async def _drain_rejected_body(scope, receive, declared: int | None) -> None:
    """Consume a bounded prefix of a body whose request is about to be rejected.

    ``declared`` is the trustworthy ``Content-Length`` when the request has one
    and ``None`` when the length is unknown (chunked, or a length made
    untrustworthy by ambiguous framing). The read budget is the request cap plus
    one fixed slack, further limited to ``declared`` when it is known, and the
    whole drain shares one fixed deadline. The only purpose is to leave the
    transport at end-of-body so ``Connection: close`` sends FIN rather than RST;
    the bytes are discarded and never parsed or forwarded.

    A ``100-continue`` request is not drained at all: calling ``receive`` would
    make the server solicit the body that the rejection exists to refuse, and a
    conforming client is still waiting to send it, so nothing is in flight. Any
    failure ends the drain and lets the caller answer: a disconnect, a timeout,
    a transport error, or a non-``http.request`` message is not raised.

    Residual: a body larger than the budget, or still arriving at the deadline,
    leaves unread bytes and may reset the connection exactly as before; only
    the ordinary over-cap request within the fixed bounds gets the clean close.
    """
    if _expects_continue(scope):
        return
    budget = MAX_REQUEST_BODY_BYTES + _DRAIN_SLACK_BYTES
    if declared is not None:
        budget = min(declared, budget)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DRAIN_DEADLINE_S
    while budget > 0:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        try:
            message = await asyncio.wait_for(receive(), remaining)
        except Exception:
            # Timeout, a disconnect surfaced as an exception, or a broken
            # transport: the rejection is still the right answer.
            return
        if not isinstance(message, dict) or message.get("type") != "http.request":
            return
        budget -= len(message.get("body", b""))
        if not message.get("more_body", False):
            return


async def _reject_bad_framing(scope, receive, send, content_lengths,
                              transfer_encodings) -> bool:
    """Answer every framing rejection that must precede the body.

    Returns ``True`` when a response was sent. None of these paths forwards the
    request, and every response closes the connection. The CL+TE pair is the
    smuggling primitive; when the parser frames its body (h11 does), a bounded
    drain keeps the documented JSON 400 from being lost to the close. Other
    bad framing has no length this middleware can trust: the shipped parsers
    reject it themselves before the app, so it is answered without reading.
    """
    if transfer_encodings and content_lengths:
        # h11 frames the chunked body; consume a bounded prefix so the 400's
        # JSON body survives the close. The bytes are never parsed here, and
        # the connection still closes, so the pair cannot be forwarded or
        # reused. httptools rejects the pair in its own parser before this
        # middleware, so this path is best-effort for the parsers that reach it.
        await _drain_rejected_body(scope, receive, None)
        await _AMBIGUOUS_FRAMING(scope, receive, send)
        return True

    if transfer_encodings:
        codings = [
            token.strip().lower()
            for value in transfer_encodings
            for token in value.split(b",")
        ]
        if codings != [b"chunked"]:
            # No body framing this middleware can trust. The shipped parsers
            # reject an unsupported coding themselves before the app, so this
            # path does not read: it answers and closes.
            await _UNSUPPORTED_TRANSFER_ENCODING(scope, receive, send)
            return True
    return False


async def _buffer_unknown_length(scope, receive, send) -> bytes | None:
    """Count an unknown-length body to the cap and return it for replay.

    Returns ``None`` when the client disconnected or the 413 (with its bounded
    drain) was answered. A body that ends in the message crossing the cap needs
    no drain; one that continues is drained only up to the fixed bound.

    The body grows one ``bytearray`` instead of a list of per-message ``bytes``
    objects: a slow chunked client can force one ASGI message per event-loop
    wake. A list of 2-byte messages cost ~22 MiB for the 1 MiB cap (63 MiB with
    ``bytes.join``'s temporary workspace at the cap), so the byte cap was not
    the memory bound; the one buffer makes it one.
    """
    buffer = bytearray()
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        body = message.get("body", b"")
        more_body = message.get("more_body", False)
        if len(buffer) + len(body) > MAX_REQUEST_BODY_BYTES:
            # The rejected body may continue past this point; drain only when
            # the body has not already ended in the message that crossed the cap.
            if more_body:
                await _drain_rejected_body(scope, receive, None)
            await _BODY_TOO_LARGE(scope, receive, send)
            return None
        buffer.extend(body)
        if not more_body:
            return bytes(buffer)


class RequestSizeLimitMiddleware:
    """Pure ASGI middleware that rejects oversized request bodies (1MB cap).

    A declared ``Content-Length`` over the cap is rejected from the headers,
    before the body is used; requests without a trustworthy length (chunked
    encoding, malformed header) are buffered up to the cap and replayed to the
    application, so an oversized chunked body gets the same 413 from this
    middleware instead of being handed to the body parser (which answered 400
    for it). Framing is checked once, at this boundary: a request carrying both
    ``Content-Length`` and ``Transfer-Encoding``, duplicate/comma-listed lengths
    that disagree, or any transfer coding other than a single ``chunked`` is
    rejected with 400 before use because it is a request-smuggling primitive,
    not merely an unbounded stream. Every rejection answers ``Connection:
    close`` because the body may still be unread; the over-cap 413s and the
    CL+TE 400 first drain a bounded prefix (``_drain_rejected_body``) so the
    close does not reset the documented error body. A forwarded request keeps
    keep-alive.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_lengths, transfer_encodings = _framing_headers(scope)
        if await _reject_bad_framing(
                scope, receive, send, content_lengths, transfer_encodings):
            return

        declared = None
        if content_lengths:
            try:
                declared = _parse_content_length(content_lengths)
            except ValueError:
                # No length here is trustworthy enough to bound a drain, and
                # the shipped parsers reject conflicting field values before
                # the app. Answer and close without guessing a body.
                await _AMBIGUOUS_FRAMING(scope, receive, send)
                return

        if declared is not None:
            await self._serve_declared(scope, receive, send, declared)
            return

        buffered = await _buffer_unknown_length(scope, receive, send)
        if buffered is not None:
            await _replay_buffered(self.app, scope, receive, send, buffered)

    async def _serve_declared(self, scope, receive, send, declared: int):
        """Serve a trustworthy Content-Length, draining an over-cap refusal."""
        if declared > MAX_REQUEST_BODY_BYTES:
            await _drain_rejected_body(scope, receive, declared)
            await _BODY_TOO_LARGE(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def _replay_buffered(app, scope, receive, send, buffered: bytes):
    """Forward a length-less body buffered up to the cap, then the real stream."""
    replayed = False

    async def replay_receive():
        nonlocal replayed
        if not replayed:
            replayed = True
            return {"type": "http.request", "body": buffered, "more_body": False}
        return await receive()

    await app(scope, replay_receive, send)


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
_CACHE_REVALIDATE = b"no-cache"
_CACHE_PRIVATE = b"no-cache, private"


def _cache_policy(path: str, query_string: bytes = b"",
                  static_version_valid: bool = False) -> bytes:
    """Per-path cache policy: validated assets immutable, API private, rest revalidate.

    ``static_version_valid`` is the static handler's verdict on the request's
    ``?v=`` value, not a property of the URL text: the handler resolves the
    file and compares the value with its content version. A version string the
    server did not validate (or no version at all) revalidates, so a shared
    cache cannot store an arbitrary ``?v=`` as immutable for a year.
    """
    if path.startswith(st.c.static_url_prefix + "/"):
        if path == f"{st.c.static_url_prefix}/manifest.json":
            return _CACHE_REVALIDATE
        if static_version_valid and query_string.startswith(b"v="):
            return _CACHE_IMMUTABLE
        return _CACHE_REVALIDATE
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


# ── API documentation pages ─────────────────────────────────────────────────
#
# `/api/docs` and `/api/redoc` are the only pages this app serves that execute
# third-party code. Their assets are therefore pinned to an exact version here,
# where the policy that allows them is also owned: the stock FastAPI URLs float
# a major (`swagger-ui-dist@5`, `redoc@2`), so a CDN refresh would silently
# replace the code the page runs. `main.py`'s docs routes import these same
# constants, so the page and its CSP cannot disagree about the one origin that
# may be contacted.
#
# `/docs/oauth2-redirect` is the third page of the same Swagger surface. It is
# one inline script, and it is registered by `main.py` because disabling
# FastAPI's `docs_url` also disables FastAPI's copy of it, so it shares this
# policy rather than reverting to a page with no CSP.
SWAGGER_UI_DIST_VERSION = "5.36.0"
REDOC_VERSION = "2.5.4"
_DOCS_CDN_ORIGIN = "https://cdn.jsdelivr.net"
SWAGGER_UI_JS_URL = (
    f"{_DOCS_CDN_ORIGIN}/npm/swagger-ui-dist@{SWAGGER_UI_DIST_VERSION}/swagger-ui-bundle.js"
)
SWAGGER_UI_CSS_URL = (
    f"{_DOCS_CDN_ORIGIN}/npm/swagger-ui-dist@{SWAGGER_UI_DIST_VERSION}/swagger-ui.css"
)
REDOC_JS_URL = f"{_DOCS_CDN_ORIGIN}/npm/redoc@{REDOC_VERSION}/bundles/redoc.standalone.js"

DOCS_SWAGGER_PATH = "/api/docs"
DOCS_REDOC_PATH = "/api/redoc"
DOCS_OAUTH2_REDIRECT_PATH = "/docs/oauth2-redirect"
DOCS_PATHS = frozenset({DOCS_SWAGGER_PATH, DOCS_REDOC_PATH, DOCS_OAUTH2_REDIRECT_PATH})

# The one policy for the docs surface. Everything else stays as strict as the
# app policy: scripts come from this origin (pinned assets), the inline
# bootstrap runs on the per-request nonce, and nothing else may be contacted.
# The bundle's stylesheet is a cross-origin document, so the CDN origin is a
# `style-src` source too; `'unsafe-inline'` is required by the inline <style>
# ReDoc's template emits (and by ReDoc's runtime style attributes). Swagger UI
# draws its diagrams and icons as `data:` images, and both pages load the
# self-hosted favicon, hence `img-src 'self' data:`.
#
# ReDoc additionally builds its search index in a worker from a Blob of its own
# bundled code. Without `worker-src ... blob:` the browser blocks that worker
# and search silently stops filtering (measured against redoc@2.5.4: the menu
# returns the unfiltered tree for every query). The allowance is ReDoc-only and
# does not admit third-party code: `script-src` still forbids blob: scripts, so
# a worker can only be created by a script the policy already authorised.
def _docs_csp(nonce: str, *, search_worker: bool = False) -> str:
    worker_src = "worker-src 'self' blob:; " if search_worker else ""
    return (
        f"default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}' {_DOCS_CDN_ORIGIN}; "
        f"style-src 'self' 'unsafe-inline' {_DOCS_CDN_ORIGIN}; "
        f"img-src 'self' data:; "
        f"connect-src 'self'; "
        f"font-src 'self'; "
        f"object-src 'none'; "
        f"frame-ancestors 'self'; "
        f"{worker_src}"
        f"base-uri {_csp_base_uri()};"
    )


def _csp_for(path: str, nonce: str) -> str:
    """The one CSP selector: docs pages get the docs policy, all else the app one."""
    if path == DOCS_REDOC_PATH:
        return _docs_csp(nonce, search_worker=True)
    if path in DOCS_PATHS:
        return _docs_csp(nonce)
    return _csp(nonce)


def _needs_csp(path: str) -> bool:
    """Every HTML surface with a script tag: the app shell, the SW, and the docs."""
    return path in ("/", "/sw.js") or path in DOCS_PATHS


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
                           status_code: int = 200, nonce: str = "",
                           static_version_valid: bool = False):
    """Return ASGI header pairs with the cache policy and security headers applied.

    ``headers`` is an iterable of ``[name, value]`` byte pairs (the ASGI shape).
    Existing cache-control/pragma/expires values are replaced so exactly one
    policy can apply. ``static_version_valid`` is the static mount's validated
    ``?v=`` verdict (see ``_cache_policy``). Error responses (status >= 400)
    always revalidate, so a 404 or 500 is never cached. A non-empty ``nonce``
    adds the CSP for that HTML surface; ``_csp_for()`` picks the app or docs
    policy by path.
    """
    effective_cache = (
        _CACHE_REVALIDATE if status_code >= 400
        else _cache_policy(path, query_string, static_version_valid))
    out = [list(h) for h in headers
           if h[0].lower() not in (b"cache-control", b"pragma", b"expires")]
    out = _merge_vary(out)
    out.append([b"cache-control", effective_cache])
    if effective_cache != _CACHE_IMMUTABLE:
        out.append([b"pragma", b"no-cache"])
        out.append([b"expires", b"0"])
    out.append([b"x-content-type-options", b"nosniff"])
    out.append([b"x-frame-options", b"SAMEORIGIN"])
    out.append([b"referrer-policy", b"strict-origin-when-cross-origin"])
    if nonce:
        out.append([b"content-security-policy", _csp_for(path, nonce).encode()])
    return out


class SecurityHeadersMiddleware:
    """ASGI middleware applying the shared header policy to every response.

    Differentiates cache policy by path: a static asset whose ``?v=`` the
    mount validated is immutable, every other static request revalidates,
    API routes are private/no-cache.
    Forces no-cache on all error responses (status >= 400) so 404s and
    5xxs are never cached. Injects a per-request CSP nonce for every HTML
    surface (``_needs_csp``) and the policy that fits it. Only intercepts
    http.response.start - WebSocket upgrades pass through untouched.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        query_string = scope.get("query_string", b"")
        nonce = secrets.token_urlsafe(16) if _needs_csp(path) else ""
        scope.setdefault("state", {})["csp_nonce"] = nonce

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = apply_security_headers(
                    message.get("headers", []),
                    path=path,
                    query_string=query_string,
                    status_code=message.get("status", 200),
                    nonce=nonce,
                    static_version_valid=scope.get("state", {}).get(
                        STATIC_VERSION_VALID_KEY, False),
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
