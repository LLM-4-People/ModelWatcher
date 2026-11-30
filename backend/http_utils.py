"""Shared HTTP response, ETag, and rate-limit helpers.

This is the lowest common point for every API route module, and it is a leaf
module: it depends only on the standard library and the web framework, never on
another backend module. Route modules import it instead of each other.
"""

import hashlib
import time
import unicodedata

import orjson
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

# Client-controlled rate-limit keys (IPs) must not accumulate forever. Ten
# floats per entry costs ~0.5 MB per dict at this bound, so the five per-IP
# dicts stay near 2.5 MB under a distinct-IP flood. Hot keys are kept by the
# LRU order, not by the size of the bound.
RATE_LIMIT_MAX_KEYS = 1_000

# Bucket-wide limits use this key. They are stored outside the per-key dict so a
# flood of distinct client keys can never evict the shared bucket.
GLOBAL_RATE_LIMIT_KEY = "_g"

# Client-supplied log text is bounded: a 1 MB field would otherwise be scanned
# per request, and a log record only needs the first few hundred characters.
MAX_SINGLE_LINE_LEN = 512

# Query bounds shared by the FastAPI parameter declarations in main.py (the
# documented contract) and the request-side validators in routes.py (the
# enforced contract), so the two can never drift apart.
MAX_BUCKETS = 500
MAX_HISTORY_LIMIT = 5000

# Number of time cells a card sparkline is aggregated into. Owned by the API
# layer because the request may ask for it explicitly and the response builder
# must use the same value the request contract describes; stats.py imports it
# rather than repeating the literal in both card-bucket call sites.
CARD_BUCKETS = 20

# Characters in these Unicode categories can split a log line (Zl/Zp), hide or
# reorder text (Cf), or drive a terminal (Cc: ESC, NUL, C1). http_utils owns
# this set because it is a leaf module: importing backend.state here would
# break the import-graph contract checked by scripts/util/_check_imports.py.
UNSAFE_TEXT_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def single_line(text: str) -> str:
    """Collapse client-supplied text into exactly one bounded log line.

    Replaces whitespace controls with spaces and drops every character in
    ``UNSAFE_TEXT_CATEGORIES`` (Cc/Cf/Zl/Zp) so U+2028, U+2029, NUL, ESC and C1
    controls cannot forge extra lines or drive a terminal.
    """
    out = []
    for ch in text[:MAX_SINGLE_LINE_LEN]:
        if ch in "\r\n\t":
            out.append(" ")
        elif unicodedata.category(ch) not in UNSAFE_TEXT_CATEGORIES:
            out.append(ch)
    return "".join(out)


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


def accepts_gzip(request: Request) -> bool:
    """True when the client accepts gzip (``gzip;q=0`` explicitly declines it)."""
    for part in request.headers.get("accept-encoding", "").split(","):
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


def etag_response(request: Request, data=None, *, body=None, etag=None,
                  gzip_body: bytes | None = None) -> Response:
    """Return a JSON response with an ETag, or 304 when If-None-Match matches.

    Simple usage: ``etag_response(request, data_dict)``
    Cached usage: ``etag_response(request, body=bytes, etag=string)``
    Pre-compressed usage: ``etag_response(request, body=..., etag=..., gzip_body=...)``
    -- ``gzip_body`` lets a cache owner serve bytes compressed once instead of
    paying GZipMiddleware's compression on every request. The ETag always
    describes the identity entity, so ``If-None-Match`` works for both codings.
    """
    if body is None:
        body = orjson.dumps(data)
    if etag is None:
        etag = compute_etag(body)
    if request.headers.get("if-none-match") == etag:
        vary = {"Vary": "Accept-Encoding"} if gzip_body is not None else {}
        return Response(status_code=304, headers={"ETag": etag, **vary})
    if gzip_body is not None and accepts_gzip(request):
        return Response(content=gzip_body, media_type="application/json",
                        headers={"ETag": etag, "Content-Encoding": "gzip",
                                 "Vary": "Accept-Encoding"})
    # Identity: GZipMiddleware adds Vary itself when it negotiates a large body,
    # so setting it here would duplicate the header.
    return Response(content=body, media_type="application/json", headers={"ETag": etag})


# Bucket-wide counters, keyed by the identity of the call site's bucket dict.
# The owner dict is stored alongside its timestamps so the id() stays unique for
# the lifetime of the entry: these entries are per call site, never per client.
_global_buckets: dict[int, tuple[dict, list[float]]] = {}


def _make_room(buckets: dict, now: float, window_s: float) -> None:
    """Bound the per-key dict: drop aged buckets, then the least-recently-used."""
    if len(buckets) < RATE_LIMIT_MAX_KEYS:
        return
    stale = [k for k, v in buckets.items() if not v or now - v[-1] >= window_s]
    for k in stale:
        buckets.pop(k, None)
    if len(buckets) >= RATE_LIMIT_MAX_KEYS and buckets:
        # Dicts preserve insertion order and every hit re-inserts its key, so
        # the first key is the least recently used - never an arbitrary victim.
        buckets.pop(next(iter(buckets)))


def check_rate_limit(buckets: dict, key: str, window_s: float, max_count: int,
                     label: str = "Rate limited") -> JSONResponse | None:
    """Sliding-window rate limiter. Per-key (e.g. per-IP) or global (key='_g')."""
    now = time.monotonic()
    if key == GLOBAL_RATE_LIMIT_KEY:
        # Bucket-wide limits have their own storage: no per-key flood can evict
        # them, and they are never subject to LRU eviction.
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
    # last use, not first insertion.
    buckets.pop(key, None)
    buckets[key] = recent
    return error_response(label, 429) if limited else None


def client_ip(request: Request) -> str:
    """Extract the client IP for rate limiting.

    Uses ``request.client.host``, which uvicorn sets from the peer address (or the
    forwarded address when ``--proxy-headers`` is enabled). Never trusts
    ``X-Forwarded-For`` directly: it is client-controlled and trivially spoofed,
    which would let a caller bypass every per-IP limit.
    """
    return request.client.host if request.client else "_unknown"


# One budget for every route that resolves a client_id to a push subscription
# (/api/notifications and /api/push/validate). Both routes perform the same
# per-IP lookup, so alternating between them must not double the ceiling. The
# dict lives here (the leaf module both adapters already import) rather than in
# either route module, so neither owns a second copy.
_CLIENT_ID_LOOKUP_TIMES: dict[str, list[float]] = {}


def check_client_id_lookup(request: Request, max_per_minute: int) -> JSONResponse | None:
    """Consume one client-id lookup from the shared per-IP budget.

    Callers pass the configured ``notifications.rate_limits.validate_per_minute``
    ceiling; the bucket is shared, so the limit is per IP across both routes.
    """
    return check_rate_limit(_CLIENT_ID_LOOKUP_TIMES, client_ip(request), 60, max_per_minute)
