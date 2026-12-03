"""Serialise, compress, and serve the cached /api/metrics representations.

This is a transport module: it turns an already-built response document into the
identity bytes, ETag, and pre-compressed codings the HTTP layer serves, and it
depends on no domain module (the route adapter builds the document). Route
modules import it; domain modules must not (the import gate enforces this).

One build produces two representations:

- the full identity body (``raw``/``etag``), served to ``card_buckets=1``;
- the stripped projection (``stripped_raw``/``stripped_etag``) plus its gzip
  coding, served to the default poll.

Only the stripped coding is compressed eagerly. The full body's coding is
*deliberately lazy* (``gzip_raw`` stays ``None`` after a rebuild): the default
poll - the request that runs after every result write - never serves it, so
compressing ~1.3 MB there bought nothing for the clients that actually poll.
The first client that asks for the full body **and** accepts gzip fills it once,
off the event loop; later requests reuse it.

Two rules keep a stale or mixed representation from being served:

- a rebuild publishes every field of the new generation in one locked update
  (``state.RESPONSE_CACHE_LOCK``, the same lock ``invalidate_cache()`` takes), so
  a reader can never pair a body from one build with an ETag or coding from
  another (the rebuild runs in a worker thread while readers stay on the event
  loop), and the dirty flag is derived inside that same publication against the
  version the build started from: an invalidation lands either before it (and is
  observed) or after it (and re-marks the cache dirty), never inside it;
- every rebuild clears ``gzip_raw`` in that same update, and the lazy fill only
  stores a coding for the exact body it compressed.
"""

from __future__ import annotations

import asyncio
import gzip

import orjson
from fastapi import Request
from starlette.responses import Response

from backend import http_utils
from backend.state import METRICS_ENVELOPE_KEYS, RESPONSE_CACHE_LOCK

_FULL_FIELDS = ("raw", "etag", "gzip_raw")
_STRIPPED_FIELDS = ("stripped_raw", "stripped_etag", "gzip_stripped")

def _publish(cache: dict, fields: dict, *, expected_version: int | None = None) -> None:
    """Publish one complete generation of cache fields in one locked step.

    The lock is ``state.RESPONSE_CACHE_LOCK``, the same lock ``invalidate_cache()``
    takes, so the dirty flag is derived here, after the body fields are in place
    and inside the critical section: an invalidation either completed before it
    (and its version is seen) or runs after the lock is released (and re-marks the
    cache dirty). It cannot be overwritten with ``dirty=False``.
    """
    with RESPONSE_CACHE_LOCK:
        cache.update(fields)
        if expected_version is not None:
            cache["dirty"] = cache.get("version", 0) != expected_version


def read_generation(cache: dict) -> tuple[int, bool]:
    """Read ``(version, dirty)`` as one consistent pair.

    These two fields are the cache's generation label. A reader that takes them
    in separate statements lets a writer invalidate in between: the pre-write
    body then gets labelled with the post-write version, the following rebuild
    publishes that same version, and nothing can tell the body is superseded.
    Both fields are read under ``RESPONSE_CACHE_LOCK`` - the lock
    ``invalidate_cache()`` and ``_publish()`` take - so the pair describes one
    instant. The dirty flag is read after the version: an invalidation is only
    ever observed here as a newer version, never as a clean older one.
    """
    with RESPONSE_CACHE_LOCK:
        return cache.get("version", 0), cache.get("dirty", True)


def generation_is(cache: dict, version: int) -> bool:
    """True while ``version`` is still the published, clean generation."""
    current, dirty = read_generation(cache)
    return current == version and not dirty


def _snapshot(cache: dict, fields: tuple[str, ...]) -> tuple:
    """Read a set of cache fields from one generation."""
    with RESPONSE_CACHE_LOCK:
        row = tuple(cache.get(name) for name in fields)
    if row[0] is None or row[1] is None:
        # The route rebuilds a dirty/missing cache before choosing a
        # representation; reaching this means that invariant was broken.
        raise RuntimeError(f"response cache has no {fields[0]} to serve")
    return row


def _strip_card_buckets(data: dict) -> dict:
    """Drop per-model ``card_buckets``; the envelope sections pass through."""
    return {
        key: (value if key in METRICS_ENVELOPE_KEYS
              else {mk: mv for mk, mv in value.items() if mk != "card_buckets"})
        for key, value in data.items()
    }


def rebuild_metrics_body(cache: dict, data: dict, *, version: int) -> None:
    """Publish one built summary into ``cache`` (runs in a worker thread).

    Serialises the full and stripped representations, hashes both identity
    bodies for their ETags, compresses the stripped coding, and clears
    ``gzip_raw``. ``version`` is the cache version captured before the build
    started: if a writer advanced it meanwhile, the dirty flag published with
    this generation keeps the cache dirty for the next request.

    Every rebuild is a new generation even when it serialises byte-identical
    bytes: the cleared coding is refilled once on demand, because the lazy fill
    identifies a generation by the body object, never by equality.
    """
    body = orjson.dumps(data)
    stripped_body = orjson.dumps(_strip_card_buckets(data))
    _publish(
        cache,
        {
            "data": data,
            "etag": http_utils.compute_etag(body),
            "raw": body,
            "stripped_raw": stripped_body,
            "stripped_etag": http_utils.compute_etag(stripped_body),
            "gzip_stripped": gzip.compress(stripped_body, http_utils.GZIP_COMPRESS_LEVEL),
            # A coding of the previous body must not survive the rebuild, and a
            # fill for this generation starts from nothing.
            "gzip_raw": None,
        },
        expected_version=version,
    )


def _cached_full_coding(cache: dict, body: bytes) -> bytes | None:
    """The cached full-body coding, only while it belongs to ``body``.

    Read under the publication lock so a rebuild/fill cannot pair ``body`` with
    another generation's coding between the two field reads.
    """
    with RESPONSE_CACHE_LOCK:
        if cache.get("raw") is not body:
            return None
        return cache.get("gzip_raw")


async def ensure_full_gzip(cache: dict, lock: asyncio.Lock, body: bytes) -> bytes:
    """Return a gzip coding of ``body``, using/storing the cache when possible.

    ``lock`` is the owner's rebuild lock, so a fill cannot interleave with a
    rebuild. A cached coding is reused only while the cache still holds ``body``
    (an ETag/body/coding pair from one generation); otherwise ``body`` is
    compressed for this response alone and the cache is left untouched. The
    compression itself is CPU-bound and runs in a worker thread, so the first
    (rare) full-body gzip request does not block the event loop.
    """
    cached = _cached_full_coding(cache, body)
    if cached is not None:
        return cached
    async with lock:
        cached = _cached_full_coding(cache, body)
        if cached is not None:
            return cached
        # A rebuild published while this request was queued: the cached body is
        # no longer ``body``, so its coding must not be reused or replaced;
        # compress this response's body alone.
        store = cache.get("raw") is body
        compressed = await asyncio.to_thread(gzip.compress, body, http_utils.GZIP_COMPRESS_LEVEL)
        if store:
            # Holding ``lock`` keeps a rebuild out, so ``body`` is still current.
            _publish(cache, {"gzip_raw": compressed})
        return compressed


def stripped_response(request: Request, cache: dict) -> Response:
    """Serve the cached stripped body with its ETag and eager gzip coding."""
    body, etag, gzip_body = _snapshot(cache, _STRIPPED_FIELDS)
    return http_utils.etag_response(request, body=body, etag=etag, gzip_body=gzip_body)


async def full_body_response(request: Request, cache: dict, lock: asyncio.Lock) -> Response:
    """Serve the cached full body, filling its gzip coding on first use.

    The coding is built only for a client that accepts gzip; an identity client
    gets the cached bytes and the compression middleware's own path. The ETag is
    always the identity entity's, so a conditional request works for both.
    """
    body, etag, gzip_body = _snapshot(cache, _FULL_FIELDS)
    if gzip_body is None and http_utils.accepts_gzip(
            request.headers.get("accept-encoding", "")):
        gzip_body = await ensure_full_gzip(cache, lock, body)
    return http_utils.etag_response(request, body=body, etag=etag, gzip_body=gzip_body)
