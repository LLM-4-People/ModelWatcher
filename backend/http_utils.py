"""Shared HTTP response, ETag, and rate-limit helpers.

This is the lowest common point for every API route module, and it is a leaf
module: it depends only on the standard library, the web framework, and the
stdlib-only shared leaves, never on a domain or transport module. It is itself
a transport module: route modules import it instead of each other, and domain
modules must not import it (the import gate enforces this). Domain constants
live in ``state`` and text sanitisation lives in ``security``.
"""

import hashlib
import ipaddress
import os
import re
import threading
import time

import orjson
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette._utils import get_route_path
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, Response
from starlette.staticfiles import NotModifiedResponse, StaticFiles

from backend.ipbucket import ip_bucket

# Client-controlled rate-limit keys (source buckets) must not accumulate
# forever. Ten floats per entry costs ~0.5 MB per dict at this bound, so the
# five per-source dicts stay near 2.5 MB under a distinct-source flood. Hot
# keys are kept by the LRU order, not by the size of the bound.
RATE_LIMIT_MAX_KEYS = 1_000

# Bucket-wide limits use this key. They are stored outside the per-key dict so a
# flood of distinct client keys can never evict the shared bucket.
GLOBAL_RATE_LIMIT_KEY = "_g"

# The one compression level for every response body the app serves. Every body
# the app compresses uses it: the pre-compressed cache codings read it here, and
# the GZipMiddleware wiring must pass it (one owner, not a literal per site), so
# the cached bytes and the middleware's stream cannot drift apart. The level is
# a wire-format choice, not a per-route tuning knob.
GZIP_COMPRESS_LEVEL = 6


def short_hash(data: bytes) -> str:
    """Return a 16-character hex digest used for ETags and asset versions."""
    return hashlib.sha1(data).hexdigest()[:16]


def compute_etag(body: bytes) -> str:
    """Compute a quoted ETag from a response body."""
    return f'"{short_hash(body)}"'


def orjson_response(data, *, status_code=200, headers=None) -> Response:
    return Response(content=orjson.dumps(data), media_type="application/json",
                    status_code=status_code, headers=headers or {})


def error_response(message: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


def accepts_gzip(accept_encoding: str) -> bool:
    """True when an ``Accept-Encoding`` header value accepts gzip.

    ``gzip;q=0`` explicitly declines the coding, so it must be treated exactly
    like a header that does not mention gzip at all. This is the one q-value
    parser: the compression middleware and the pre-compressed cache path both
    read the same answer.
    """
    for part in (accept_encoding or "").split(","):
        coding, _, params = part.partition(";")
        if coding.strip().lower() != "gzip":
            continue
        q = 1.0
        for param in params.split(";"):
            name, _, value = param.partition("=")
            if name.strip().lower() == "q":
                try:
                    q = float(value)
                except ValueError:
                    q = 0.0
        return q > 0
    return False


# entity-tag = [ weak ] opaque-tag. ``weak`` is case-sensitive (RFC 9110
# §8.8.1 defines it as the literal ``W/``), so lowercase ``w/`` is invalid.
_ETAG_RE = re.compile(r'^(?:W/)?"[^"]*"$')


def _etag_list_parts(value: str) -> list[str]:
    """Split an If-None-Match value on commas outside quoted opaque tags.

    ``etagc`` includes the comma, so a quoted tag may legally contain one and a
    plain ``split(",")`` would break a valid member in half.
    """
    parts, start, quoted = [], 0, False
    for index, char in enumerate(value):
        if char == '"':
            quoted = not quoted
        elif char == "," and not quoted:
            parts.append(value[start:index])
            start = index + 1
    parts.append(value[start:])
    return parts


def etag_matches(header_value: str, etag: str) -> bool:
    """True when an ``If-None-Match`` value selects ``etag`` (RFC 9110 §13.1.2).

    If-None-Match must use the **weak** comparison function (§13.1.2): ``W/``
    markers are ignored on either side, because a weak tag is equivalent when
    its opaque tag matches. The value is ``*`` or a comma-separated list;
    members that are not a valid entity-tag are ignored rather than failing the
    whole field, which is what §13.1.2 asks a recipient to do with a value it
    cannot use. The caller joins every received field line (a header may legally
    repeat) before calling.
    """
    if not header_value or not etag:
        return False
    value = header_value.strip()
    if value == "*":
        return True
    target = etag.strip()
    if target.startswith("W/"):
        target = target[2:]
    for part in _etag_list_parts(value):
        candidate = part.strip()
        if not _ETAG_RE.match(candidate):
            continue
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate == target:
            return True
    return False


def etag_response(request: Request, data=None, *, body=None, etag=None,
                  gzip_body: bytes | None = None,
                  media_type: str = "application/json") -> Response:
    """Return a JSON (or ``media_type``) response with an ETag, or 304 on a match.

    Simple usage: ``etag_response(request, data_dict)``
    Cached usage: ``etag_response(request, body=bytes, etag=string)``
    Pre-compressed usage: ``etag_response(request, body=..., etag=..., gzip_body=...)``
    -- ``gzip_body`` lets a cache owner serve bytes compressed once instead of
    paying GZipMiddleware's compression on every request. The ETag always
    describes the identity entity, so ``If-None-Match`` works for both codings.

    The 200s carry the caller's ``media_type``; the 304 does not. RFC 9110
    §15.4.5 says a 304 SHOULD NOT generate representation metadata beyond
    ``ETag``/``Vary`` (the cache headers are the middleware's), and omitting the
    media type gives every conditional GET in the app one 304 shape: the API and
    rewritten-JS routes answer exactly what the static mount does.

    Conditional GETs are decided by ``etag_matches`` (weak comparison, lists,
    ``*``, repeated field lines), and every representation (200 identity, 200
    gzip, 304) carries ``Vary: Accept-Encoding``: a cache that keyed only on the
    URL would otherwise replay a gzip body to a client that declined it, or
    store a 304 with no notion that the coding was negotiated (§15.4.5 requires
    Vary on the 304). Starlette's ``add_vary_header`` concatenates rather than
    deduplicating, so ``middleware.apply_security_headers`` normalises the
    outgoing value to a single token.
    """
    if body is None:
        body = orjson.dumps(data)
    if etag is None:
        etag = compute_etag(body)
    vary = {"Vary": "Accept-Encoding"}
    if etag_matches(", ".join(request.headers.getlist("if-none-match")), etag):
        return Response(status_code=304, headers={"ETag": etag, **vary})
    if gzip_body is not None and accepts_gzip(request.headers.get("accept-encoding", "")):
        return Response(content=gzip_body, media_type=media_type,
                        headers={"ETag": etag, "Content-Encoding": "gzip", **vary})
    return Response(content=body, media_type=media_type,
                    headers={"ETag": etag, **vary})


# Files under the frontend directory whose URL space belongs to a dedicated
# route (``/``, ``/sw.js``, ``/frontend/manifest.json``, ``/frontend/js/*``):
# those routes substitute placeholders or rewrite imports, so the raw file must
# never also be reachable through the static mount.
_TEMPLATE_OWNERS = frozenset({"index.html", "sw.js", "manifest.json"})


def is_canonical_asset_path(path: str) -> bool:
    """True when ``path`` is the one spelling of an asset URL.

    A canonical URL path starts with ``/``, has no empty/``.``/``..`` segment
    and does not end with ``/``. ``StaticFiles.get_path`` collapses those
    spellings before lookup, so without this predicate ``/a//b.js`` and
    ``/a/b.js/`` would each serve a resource under a URL the app never emits -
    and the cache policy, which reads the URL, would classify them differently.
    """
    if not path.startswith("/") or path.endswith("/"):
        return False
    return all(seg and seg not in (".", "..") for seg in path.split("/")[1:])


# Extensions whose media type the app owns instead of the host's mime database.
# The container image ships no /etc/mime.types and the stdlib has no .woff2
# entry, so the self-hosted Inter font was served application/octet-stream.
# One map beside the file response; the global mimetypes table is never mutated.
_STATIC_MEDIA_TYPES = {".woff2": "font/woff2"}


# Request-scoped result of the ``?v=`` check. Every static handler (the mount
# and the dedicated JS/CSS routes) resolves the file and compares the requested
# value with ``routes._file_version`` through ``mark_static_version``; the
# header owner reads this flag from the ASGI scope instead of hashing a second
# time in middleware.
STATIC_VERSION_VALID_KEY = "static_version_valid"


def mark_static_version(scope, path: str, resolver) -> bool:
    """Record whether the request's ``?v=`` names this file's content version.

    This is the one version validator. ``resolver`` is the canonical generator
    (``routes._file_version``), so the served policy and the generated URL
    cannot disagree. The generated shape is exactly ``?v=<hash>``; an extra
    parameter, an empty value, or no value is not a validated version and must
    revalidate. Returns the verdict for direct callers and tests.
    """
    valid = False
    query = scope.get("query_string", b"")
    if resolver is not None and query.startswith(b"v=") and b"&" not in query:
        requested = query[2:].decode("latin-1")
        valid = bool(requested) and requested == resolver(path)
    scope.setdefault("state", {})[STATIC_VERSION_VALID_KEY] = valid
    return valid


class ConditionalStaticFiles(StaticFiles):
    """``StaticFiles`` whose conditional GET uses the shared ``etag_matches``.

    Every ETag-bearing representation in the app answers one conditional-GET
    contract. Starlette's ``StaticFiles.is_not_modified`` is a second, weaker
    comparison: it reads only the first ``If-None-Match`` field line, never
    matches ``*``, and its 304 is copied from a file response that has not yet
    been told about ``Vary`` (the compression middleware appends that to the
    200 after this decision), so the same header answered 304 on ``/api/*`` and
    ``/frontend/js/*`` but 200 on a mounted file.

    ``If-None-Match`` is decided only by ``etag_matches``; when the request
    carries no ``If-None-Match`` field line at all, the date-based
    ``If-Modified-Since`` rule is the framework's. A present but non-matching
    ``If-None-Match`` - including an empty value - must not fall through to that
    date check: RFC 9110 §13.1.3 gives the field precedence once it is present.

    ``get_response`` additionally serves exactly one URL spelling per file.
    ``StaticFiles.get_path`` collapses ``//``, ``.`` and ``..`` with
    ``normpath``, so before this guard ``/frontend//manifest.json`` and
    ``/frontend/./index.html`` reached a second serving path: templates came
    back raw (unsubstituted placeholders) and the cache policy, which reads the
    URL, granted them an immutable policy. The dedicated routes own
    ``index.html``/``sw.js``/``manifest.json``/``js/**`` (they substitute
    placeholders and add ``?v=`` to imports), so the mount rejects them and any
    non-canonical spelling with the shared 404.

    The mount is also the ``?v=`` validator. Only a query that is exactly
    ``v=<the file's content version>`` (resolved by ``version_resolver``, the
    canonical generator) is recorded as valid in the ASGI scope; the header
    owner then grants the immutable policy. A missing, extra, or unknown value
    stays revalidating, so an arbitrary ``?v=`` can never pin a shared cache to
    a body for a year.
    """

    def __init__(self, *, version_resolver=None, **kwargs):
        super().__init__(**kwargs)
        self._version_resolver = version_resolver

    async def get_response(self, path, scope):
        # ``get_route_path`` is Mount's own root_path arithmetic, and ``path``
        # arrives already normalised, so equality is exact: any difference is a
        # second spelling of the same URL.
        route_path = get_route_path(scope)
        expected = "/" + str(path).replace(os.sep, "/")
        if not is_canonical_asset_path(route_path) or route_path != expected:
            raise HTTPException(status_code=404)
        if path in _TEMPLATE_OWNERS or path == "js" or path.startswith("js/"):
            raise HTTPException(status_code=404)
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            # The header owner runs after the handler, on the same scope, so
            # this is how the validated result reaches it without a second
            # hasher. Only a real file representation can claim a version; a
            # directory redirect or the shared 404 never can.
            mark_static_version(scope, path, self._version_resolver)
        return response

    def file_response(self, full_path, stat_result, scope, status_code: int = 200) -> Response:
        request_headers = Headers(scope=scope)
        media_type = _STATIC_MEDIA_TYPES.get(os.path.splitext(str(full_path))[1].lower())
        response = FileResponse(full_path, status_code=status_code,
                                stat_result=stat_result, media_type=media_type)
        # A file representation is negotiated by the compression middleware, so
        # the selector belongs on the 200 and on the 304 that replaces it: a 304
        # must carry the Vary its 200 would have (RFC 9110 §15.4.5), and
        # NotModifiedResponse only copies a fixed header set from this response.
        response.headers["vary"] = "Accept-Encoding"
        conditions = request_headers.getlist("if-none-match")
        if conditions:
            if etag_matches(", ".join(conditions), response.headers["etag"]):
                return NotModifiedResponse(response.headers)
            return response
        if self.is_not_modified(response.headers, request_headers):
            return NotModifiedResponse(response.headers)
        return response


# Bucket-wide counters, keyed by the identity of the call site's bucket dict.
# The owner dict is stored alongside its timestamps so the id() stays unique for
# the lifetime of the entry: these entries are per call site, never per client.
_global_buckets: dict[int, tuple[dict, list[float]]] = {}

# One lock owns every bucket read-modify-write. The five per-source dicts and
# _global_buckets are shared by the event loop (async routes) and worker threads
# (sync routes such as /api/notifications), so an unlocked check-then-store let
# two callers read the same window, both admit, and overwrite each other's hit.
# The old pop-then-insert pair was worse: it left the key observably absent
# between the two statements, so a racing caller took the "new key" branch and
# replaced an exhausted window with a single fresh hit. _make_room's scan/evict
# and the bucket-wide branch run under this same lock; there is no second lock.
_RATE_LIMIT_LOCK = threading.Lock()


def _make_room(buckets: dict, now: float, window_s: float) -> None:
    """Bound the per-key dict: drop aged buckets, then the least-recently-used.

    The caller must hold ``_RATE_LIMIT_LOCK``: the scan and the eviction are one
    atomic step. Without it another thread can insert while ``items()`` is being
    consumed (``RuntimeError: dictionary keys changed during iteration``) or pop
    the victim this scan selected (``KeyError``) at the 1000-key bound.
    """
    if len(buckets) < RATE_LIMIT_MAX_KEYS:
        return
    stale = [k for k, v in buckets.items() if not v or now - v[-1] >= window_s]
    for k in stale:
        buckets.pop(k, None)
    if len(buckets) >= RATE_LIMIT_MAX_KEYS and buckets:
        # Dicts preserve insertion order and every hit re-inserts its key, so
        # the first key is the least recently used - never an arbitrary victim.
        buckets.pop(next(iter(buckets)))


def _rate_limit_key(key: str) -> str:
    """Collapse an IPv6 key to its /64; leave IPv4 and non-address keys alone.

    IPv4 already is one bucket per address, so keeping its spelling unchanged
    preserves existing bucket layouts. Only an IPv6 caller can rotate interface
    identifiers within its allocation and recharge a budget, so only that case
    needs normalisation. Already-bucketed keys are returned untouched.
    """
    if key == GLOBAL_RATE_LIMIT_KEY or key.startswith(("v4:", "v6:", "raw:")):
        return key
    try:
        address = ipaddress.ip_address(key)
    except ValueError:
        return key
    return ip_bucket(key) if address.version == 6 else key


def check_rate_limit(buckets: dict, key: str, window_s: float, max_count: int,
                     label: str = "Rate limited") -> JSONResponse | None:
    """Sliding-window rate limiter. Per-key (e.g. per client source) or global (key='_g').

    The entire read - filter - decide - append - store sequence (for both the
    per-key and bucket-wide branches) runs under one module lock, so two callers
    cannot admit each other's hit or observe a key mid-update.

    Address-shaped keys pass through ``_rate_limit_key`` here, at the one
    choke point every source-keyed limiter passes through, so an IPv6 caller
    cannot rotate interface identifiers inside its /64 to recharge a budget.
    """
    key = _rate_limit_key(key)
    with _RATE_LIMIT_LOCK:
        # Stamp the hit when it is actually recorded, after any wait for the
        # lock, so time spent queued is not counted against its own window.
        now = time.monotonic()
        if key == GLOBAL_RATE_LIMIT_KEY:
            # Bucket-wide limits have their own storage: no per-key flood can
            # evict them, and they are never subject to LRU eviction.
            entry = _global_buckets.get(id(buckets))
            if entry is None:
                entry = (buckets, [])
                _global_buckets[id(buckets)] = entry
            recent = [t for t in entry[1] if now - t < window_s]
            limited = len(recent) >= max_count
            if not limited:
                recent.append(now)
            _global_buckets[id(buckets)] = (entry[0], recent)
            return error_response(label, 429) if limited else None

        times = buckets.get(key)
        if times is None:
            _make_room(buckets, now, window_s)
            times = []
        recent = [t for t in times if now - t < window_s]
        limited = len(recent) >= max_count
        if not limited:
            recent.append(now)
        # Re-insert on every hit (limited or not) so the eviction order reflects
        # last use, not first insertion. Assignment keeps an existing key at its
        # old position, so the key is popped and re-added; both statements run
        # under the lock, which is what makes the brief absence invisible to
        # every other caller (the old bug was the absence, not the pop).
        buckets.pop(key, None)
        buckets[key] = recent
        return error_response(label, 429) if limited else None


def client_ip(request: Request) -> str:
    """Extract the client IP for rate limiting.

    Uses ``request.client.host``, which uvicorn sets from the peer address (or the
    forwarded address when ``--proxy-headers`` is enabled). Never trusts
    ``X-Forwarded-For`` directly: it is client-controlled and trivially spoofed,
    which would let a caller bypass every source-keyed limit.
    """
    return request.client.host if request.client else "_unknown"


def client_bucket(request: Request) -> str:
    """The canonical per-source key for a request's client address.

    Every address-keyed limit and the push per-source cap read this one helper,
    so they cannot disagree about whether an IPv6 caller is one source or many.
    """
    return ip_bucket(client_ip(request))


# The one spelling of the push-authority proof header. The served OpenAPI
# declares it on both read routes, and the handlers resolve it through
# ``push_auth_proof`` so the declared parameter is authoritative while direct
# handler callers (which have no FastAPI dependency graph) still work.
PUSH_AUTH_HEADER = "X-Push-Auth"


def push_auth_proof(request: Request, declared: str | None) -> str | None:
    """The subscription auth proof: the declared header parameter, else the raw header.

    FastAPI extracts ``X-Push-Auth`` into the route's ``Header`` parameter, so
    that value is the single source the wrapper threads to the handler. The
    fallback exists for direct handler calls (tests and internal callers) that
    construct a request without the framework's parameter binding; it reads the
    same header name, never a second proof mechanism.
    """
    if declared is not None:
        return declared
    return request.headers.get(PUSH_AUTH_HEADER.lower())


# One budget for every route that resolves a client_id to a push subscription
# (/api/notifications and /api/push/validate). Both routes perform the same
# per-source lookup, so alternating between them must not double the ceiling.
# The dict lives here (the leaf module both adapters already import) rather
# than in either route module, so neither owns a second copy.
_CLIENT_ID_LOOKUP_TIMES: dict[str, list[float]] = {}


def check_client_id_lookup(request: Request, max_per_minute: int) -> JSONResponse | None:
    """Consume one client-id lookup from the shared per-client-source budget.

    Callers pass the configured ``notifications.rate_limits.validate_per_minute``
    ceiling; the bucket is shared, so the limit is one IPv4 address or one IPv6
    /64 across both routes.
    """
    return check_rate_limit(_CLIENT_ID_LOOKUP_TIMES, client_bucket(request), 60, max_per_minute)
