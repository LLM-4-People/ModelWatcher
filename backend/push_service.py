"""Web-push service: VAPID lifecycle, delivery, and subscriber preference policy.

Owns every push concern that is not HTTP: VAPID key material, delivery with a
bounded fan-out, dead-subscription removal, startup subscription maintenance,
and the subscriber preference filter shared by every delivery channel (push,
WebSocket broadcast, in-app history).

The preference filter lives here because push delivery is where subscriber
prefs are stored (``push_subscriptions``) and applied. The HTTP adapter
(``push_routes``) parses and validates requests and maps outcomes to status
codes; it owns no delivery state and this module never imports it.
"""

import asyncio
import concurrent.futures
import functools
import hashlib
import os
import threading
import time
from urllib.parse import urlparse

import orjson

import backend.db as db
import backend.db_push as db_push
from backend.security import has_unsafe_text, scrub_urls, url_origin
from backend.state import (
    MAX_CLIENT_ID_LEN,
    VALID_PUSH_HOSTS,
    VALID_PUSH_SUFFIXES,
    VAPID_KEY_FILE,
    VAPID_PUB_FILE,
    c,
    log,
    log_error,
    parse_instant,
    parse_model_key,
    push_available,
)
from backend.validation import canonical_b64url

# ── VAPID state ──────────────────────────────────────────────────────────────

# Live VAPID key material; populated by init_vapid() at startup.
vapid_private: str | None = None
vapid_public: str | None = None

# HTTP statuses that indicate a subscription is permanently dead and should be removed.
_DEAD_HTTP_STATUSES = {410, 404, 403, 401}


def is_dead_push_sub(exc: Exception) -> bool:
    """Check if a push exception indicates a dead/expired subscription.

    When the push service answered, its HTTP status is the only evidence: the
    dead statuses mean the subscription can never deliver again, and anything
    else (500, 429, a timeout) is transient. Scanning the message as well let a
    500/429 whose text happened to contain "missing keys" or "invalid p256dh"
    delete a healthy subscription. Those key-material phrases are only
    meaningful without a response - local validation of stored key material.
    """
    resp = getattr(exc, 'response', None)
    if resp is not None:
        status = getattr(resp, 'status_code', None) or getattr(resp, 'status', None)
        return status in _DEAD_HTTP_STATUSES
    msg = str(exc).lower()
    return bool(any(k in msg for k in ("invalid p256dh", "missing keys", "missing endpoint")))


# Stable stand-ins for a value that cannot be rendered. A log helper runs on
# the error path, where the value it describes is exactly the malformed one;
# it must never raise a second exception or invent a second failing branch.
_INVALID_HASH = "invalid"
_INVALID_ORIGIN = "invalid-endpoint"


def sub_hash(identifier) -> str:
    """Short anonymized hash for logging - first 8 hex chars of SHA-256.

    Never raises. A legacy row or a client-supplied value can be a non-string
    or carry a lone surrogate, which ``str.encode`` rejects; those return the
    ``_INVALID_HASH`` sentinel and the caller decides whether to log it. Keep
    this helper pure: an identifier that cannot be hashed must not make the
    caller's error handling fail too.
    """
    if not isinstance(identifier, str):
        return _INVALID_HASH
    try:
        return hashlib.sha256(identifier.encode()).hexdigest()[:8]
    except UnicodeEncodeError:
        return _INVALID_HASH


def ep_origin(endpoint) -> str:
    """Render scheme://host[:port] for one log line; never raises.

    Delegates to ``security.url_origin``, the one origin renderer: only the
    origin identity is kept, because userinfo (``user:pass@``) is a credential
    and the path/query of a push endpoint is a bearer capability. A value that
    is not a URL - including a malformed IPv6 authority such as
    ``https://[::1`` - returns this module's stable placeholder instead of
    raising on the error path.
    """
    return url_origin(endpoint, _INVALID_ORIGIN)


def remove_dead_sub(endpoint: str):
    """Remove a dead push subscription from SQLite."""
    db_push.delete_push_sub(endpoint)


def log_push_error(endpoint: str, e: Exception, prefix: str = "Push failed"):
    """Log a push delivery error with a safe origin, status, and response body.

    Both the origin and the upstream body are external text: newlines and
    control characters are collapsed before the record is formatted, so a push
    service cannot forge log lines. URLs in the body are replaced by their
    origin through ``security.scrub_urls``: a push endpoint's path/query is a
    bearer capability, and an upstream error page or proxy diagnostic can echo
    the request URL. Non-URL text stays readable for diagnosis.
    """
    resp = getattr(e, 'response', None)
    status = getattr(resp, 'status_code', '?') if resp else '?'
    body = ''
    if resp:
        text = (getattr(resp, 'text', '') or '')[:200]
        body = scrub_urls(text, 200)
    log.warning("%s for %s status=%s body=%s", prefix, ep_origin(endpoint), status, body)


ERR_ENDPOINT_MISSING = "Missing endpoint"
ERR_ENDPOINT_CHARS = "Invalid endpoint characters"
ERR_ENDPOINT_URL = "Invalid endpoint URL"
ERR_ENDPOINT_ORIGIN = "Invalid push endpoint origin"
ERR_ENDPOINT_PORT = "Invalid endpoint port"
ERR_ENDPOINT_USERINFO = "Invalid endpoint credentials"

# The client-identifier grammar, one rule for every caller. The history route
# reads `client_id` from the query string; the push routes read it from a JSON
# body or the query string. The rule was written twice and the two copies
# drifted (a newline was a 400 on one route and a 200 on the other), so the
# causes and the order below are the published contract for both.
ERR_CLIENT_ID_TYPE = "Invalid client_id type"
ERR_CLIENT_ID_MISSING = "Missing client_id"
ERR_CLIENT_ID_TOO_LONG = "client_id too long"
ERR_CLIENT_ID_CHARS = "Invalid client_id characters"
ERR_NULL_BYTES = "Null bytes not allowed"

PUSH_CLIENT_ID_ERRORS = frozenset({
    ERR_CLIENT_ID_TYPE,
    ERR_CLIENT_ID_MISSING,
    ERR_CLIENT_ID_TOO_LONG,
    ERR_CLIENT_ID_CHARS,
    ERR_NULL_BYTES,
})


def client_id_error(client_id, *, required: bool = False) -> str | None:
    """Return the published cause for an unusable client identifier, or None.

    One grammar for the query and JSON-body callers. The order is the published
    one: type, required-presence, NUL, length, then Cc/Cf/Cs/Zl/Zp. The cheap
    checks run before the character scan, so a hostile megabyte is rejected
    without walking it, and ``Cs`` is included because a lone surrogate survives
    ``json.loads`` but not ``str.encode`` - an unvalidated one reached sqlite3
    and turned an unauthenticated request into a 500.
    """
    if not isinstance(client_id, str):
        return ERR_CLIENT_ID_TYPE
    if required and not client_id:
        return ERR_CLIENT_ID_MISSING
    if "\x00" in client_id:
        return ERR_NULL_BYTES
    if len(client_id) > MAX_CLIENT_ID_LEN:
        return ERR_CLIENT_ID_TOO_LONG
    if client_id and has_unsafe_text(client_id):
        return ERR_CLIENT_ID_CHARS
    return None


# One table for the endpoint grammar this module owns. push_routes adds the
# adapter's own causes to the same published set, and docs/API.md documents
# every member; a reachability test asserts no return invents a new string.
PUSH_ENDPOINT_ERRORS = frozenset({
    ERR_ENDPOINT_MISSING,
    ERR_ENDPOINT_CHARS,
    ERR_ENDPOINT_URL,
    ERR_ENDPOINT_ORIGIN,
    ERR_ENDPOINT_PORT,
    ERR_ENDPOINT_USERINFO,
})


def validate_push_endpoint(endpoint: str) -> str | None:
    """Validate push endpoint origin using proper URL parsing.
    Returns a member of ``PUSH_ENDPOINT_ERRORS`` if invalid, None if valid."""
    if not endpoint:
        return ERR_ENDPOINT_MISSING
    # A URL that needs sanitising before it can be logged is not a valid push
    # endpoint: reject it at the boundary instead of storing it and rewriting
    # every log line it touches.
    if has_unsafe_text(endpoint):
        return ERR_ENDPOINT_CHARS
    try:
        parsed = urlparse(endpoint)
    except Exception:
        log.debug("Push endpoint URL parse failed: %s", sub_hash(endpoint))
        return ERR_ENDPOINT_URL
    if parsed.scheme != "https":
        return ERR_ENDPOINT_ORIGIN
    if parsed.username is not None or parsed.password is not None:
        # ``https://user:pass@host/...`` parses and would deliver, but the
        # credentials are a client capability: storing them puts them into
        # every log line, exception message, and stored diagnostic that renders
        # the endpoint. A browser-generated push endpoint never carries them.
        return ERR_ENDPOINT_USERINFO
    host = parsed.hostname
    if not host:
        return ERR_ENDPOINT_ORIGIN
    try:
        port = parsed.port
    except ValueError:
        # A malformed authority (``host:``, ``host:-1``) is undeliverable; the
        # old check never read the port, so it was stored and failed forever.
        log.debug("Push endpoint port invalid: %s", sub_hash(endpoint))
        return ERR_ENDPOINT_PORT
    if port is not None and not 1 <= port <= 65535:
        return ERR_ENDPOINT_PORT
    # urlparse reports an empty port (``host:``) as None, indistinguishable
    # from no port at all, so the empty authority suffix is rejected here.
    if parsed.netloc.rpartition("@")[2].endswith(":"):
        return ERR_ENDPOINT_PORT
    host = host.lower()
    if host in VALID_PUSH_HOSTS:
        return None
    if any(host.endswith(s) for s in VALID_PUSH_SUFFIXES):
        return None
    return ERR_ENDPOINT_ORIGIN


# ── VAPID init ───────────────────────────────────────────────────────────────

def _restrict_vapid_key() -> None:
    """Force the VAPID private key file to owner-only mode (0600).

    Repairs a key that was written before the explicit mode existed, so a
    pre-existing world-readable signing key converges on the next startup.
    Failure is logged rather than raised: an inaccessible file must not stop
    the process, but the operator has to see that the policy is not enforced.
    """
    try:
        VAPID_KEY_FILE.chmod(0o600)
    except OSError as e:
        log_error("VAPID: cannot restrict private key permissions", e)


def _write_private_key(pem: bytes) -> None:
    """Write the signing key atomically with an explicit 0600 mode.

    ``Path.write_bytes`` used the process umask (0644 here), so any local
    account could read the key and forge pushes under this identity. The
    post-write chmod also covers a pre-existing file, whose mode O_CREAT|
    O_TRUNC preserves. The PEM is written to a sibling temp file and renamed,
    so a crash between the write and the rename cannot leave a truncated
    signing key: an unreadable key cannot be repaired by derivation, only by
    rotating the identity and losing every subscription.
    """
    tmp = VAPID_KEY_FILE.with_name(VAPID_KEY_FILE.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, VAPID_KEY_FILE)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _restrict_vapid_key()


def _write_public_key(value: str) -> None:
    """Persist the public key text (derivable from the signing key)."""
    VAPID_PUB_FILE.write_text(value)


def _derive_public_key() -> str:
    """Derive the VAPID public key from the signing key on disk.

    The private key is the identity; the public key is one encoding of its
    point. Generation and load both go through the same
    ``b64urlencode(X962/UncompressedPoint)`` rule. An unusable PEM raises here,
    and ``init_vapid`` turns that into one actionable error.
    """
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        PublicFormat,
        load_pem_private_key,
    )
    from py_vapid import b64urlencode

    private_key = load_pem_private_key(VAPID_KEY_FILE.read_bytes(), password=None)
    raw = private_key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return b64urlencode(raw)


def init_vapid():
    """Load or generate the VAPID key pair for web push.

    The signing key is the identity, so a present key is authoritative: the
    public key is derived from it and the public file is rewritten when it is
    missing or disagrees. Trusting the file instead booted a server that served
    a key it could not sign for (every delivery then 403s, and a 403 is a dead
    subscription), and a missing file failed the whole boot. Deriving keeps the
    identity, and therefore every existing subscription. A corrupt key cannot
    be repaired without rotating that identity, so it raises one actionable
    error instead.
    """
    global vapid_private, vapid_public
    if not push_available:
        return
    if VAPID_KEY_FILE.exists():
        _restrict_vapid_key()
        try:
            derived = _derive_public_key()
        except Exception as e:
            raise RuntimeError(
                f"VAPID: cannot read the signing key at {VAPID_KEY_FILE} ({e}). "
                "Restore the private key from a backup: generating a new one "
                "rotates the push identity and invalidates every subscription."
            ) from e
        stored = VAPID_PUB_FILE.read_text().strip() if VAPID_PUB_FILE.exists() else None
        if stored is None:
            _write_public_key(derived)
            log.warning("VAPID: public key file %s was missing - rewrote it from the signing key",
                        VAPID_PUB_FILE)
        elif stored != derived:
            _write_public_key(derived)
            log.warning("VAPID: public key file %s disagreed with the signing key - rewrote it",
                        VAPID_PUB_FILE)
        vapid_private = str(VAPID_KEY_FILE)
        vapid_public = derived
        log.info("Loaded VAPID key from %s", VAPID_KEY_FILE)
        return
    from py_vapid import Vapid
    v = Vapid()
    v.generate_keys()
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
    from py_vapid import b64urlencode
    pub_bytes = v.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    vapid_public = b64urlencode(pub_bytes)
    pem = v.private_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    _write_private_key(pem)
    _write_public_key(vapid_public)
    vapid_private = str(VAPID_KEY_FILE)
    log.info("Generated new VAPID key pair at %s", VAPID_KEY_FILE)


def _stored_endpoint_target(endpoint) -> str | None:
    """The endpoint a legacy row should be stored as, or None when unusable.

    Only an embedded userinfo is rewritten: everything else (path, query, port)
    is the delivery capability and is preserved verbatim. A value that is not a
    parseable URL returns ``None`` so startup maintenance drops it instead of
    keeping credentials that cannot be removed.
    """
    if not isinstance(endpoint, str) or not endpoint:
        return None
    try:
        parsed = urlparse(endpoint)
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if not parsed.scheme or not parsed.hostname:
        return None
    if parsed.username is None and parsed.password is None:
        return endpoint
    authority = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    if port is not None:
        authority = f"{authority}:{port}"
    return parsed._replace(netloc=authority).geturl()


def cleanup_invalid_push_subs():
    """Remove invalid push subscriptions and canonicalize stored keys.

    Called at startup to purge subscriptions that predate endpoint-origin
    validation and P-256 key checks (SSRF bypass, missing key validation).
    Stored key material is also rewritten to its canonical base64url spelling:
    every comparison uses the canonical form, so a row persisted with optional
    padding would otherwise never match its own client again.

    A legacy endpoint that still carries userinfo is rewritten without it (the
    path is the delivery capability, so the row keeps working) instead of
    leaving a credential in every log line that renders it; an endpoint whose
    credentials cannot be removed is deleted.
    """
    subs = db_push.all_push_subs()
    removed = 0
    normalized = 0
    stripped = 0
    for sub in subs:
        stored = sub.get("endpoint", "")
        endpoint = _stored_endpoint_target(stored)
        if endpoint is None:
            db_push.delete_push_sub(stored)
            removed += 1
            continue
        err_msg = validate_push_endpoint(endpoint)
        if err_msg:
            db_push.delete_push_sub(stored)
            removed += 1
            continue
        p256dh = sub.get("keys", {}).get("p256dh", "")
        auth = sub.get("keys", {}).get("auth", "")
        canon_p256dh, p256dh_err = canonical_b64url(p256dh, 65, "p256dh")
        canon_auth, auth_err = canonical_b64url(auth, 16, "auth")
        if p256dh_err or auth_err:
            db_push.delete_push_sub(stored)
            removed += 1
            continue
        credentials_stripped = endpoint != stored
        if canon_p256dh != p256dh or canon_auth != auth or credentials_stripped:
            written = db_push.upsert_push_sub(
                endpoint, canon_p256dh, canon_auth,
                sub.get("client_id", ""), sub.get("prefs") or {},
                sub.get("created_at") or 0.0, sub.get("last_active") or 0.0)
            if credentials_stripped:
                if not written:
                    log_error("Push endpoint credential strip failed for a stored subscription")
                    continue
                # The old row is keyed by the credentialed URL; delete it only
                # after the credential-free row exists, so a failed write never
                # loses the subscription.
                db_push.delete_push_sub(stored)
                stripped += 1
                log.warning("Stripped credentials from a stored push endpoint: %s",
                            ep_origin(endpoint))
            else:
                normalized += 1
    if removed:
        log.info("Cleaned up %d invalid push subscription(s)", removed)
    if normalized:
        log.info("Canonicalized keys for %d push subscription(s)", normalized)
    if stripped:
        log.info("Removed embedded credentials from %d push endpoint(s)", stripped)


# ── Subscriber preference policy ─────────────────────────────────────────────

def provider_matches(allowed_providers: list, model_key: str) -> bool:
    """Check if the model's provider is in the allowed list. Returns True if list is empty."""
    if not allowed_providers:
        return True
    provider, _ = parse_model_key(model_key)
    return not provider or provider in allowed_providers


def _tier_allows_notification(prefs: dict, event_type: str, degradation: dict | None) -> bool:
    if not degradation or event_type not in ("degraded_tps", "degraded_ttft", "recovered_tps", "recovered_ttft"):
        return True
    current_tier = degradation.get("current_tier")
    pref_tier = prefs.get(f"degraded_{event_type.split('_')[1]}_tier")
    if pref_tier is None:
        return True
    try:
        pref_tier = int(pref_tier)
    except (ValueError, TypeError):
        log.debug("Invalid pref_tier: %r", prefs.get(f"degraded_{event_type.split('_')[1]}_tier"))
        return True
    if event_type.startswith("degraded") and current_tier is not None and current_tier < pref_tier:
        log.debug("Tier filter: current=%d < pref=%d event=%s", current_tier, pref_tier, event_type)
        return False
    if event_type.startswith("recovered") and current_tier is not None:
        if current_tier >= pref_tier:
            log.debug("Recovery tier: current=%d >= pref=%d event=%s", current_tier, pref_tier, event_type)
            return False
        prev_tier = degradation.get("prev_tier")
        if prev_tier is not None and prev_tier < pref_tier:
            log.debug("Recovery prev: %d < pref=%d event=%s", prev_tier, pref_tier, event_type)
            return False
    return True


_DEGRADED_METRIC_EVENTS = frozenset({"degraded_tps", "degraded_ttft", "recovered_tps", "recovered_ttft"})

# One parent relation for split recovery events. Subscriber prefs and webhook
# event filters both resolve through it: a `recovered: false` preference must
# suppress every recovery variant that does not name its own toggle, and a
# split key that is configured wins over the parent.
RECOVERY_EVENT_PARENTS = {
    "recovered_offline": "recovered",
    "recovered_degraded": "recovered",
    "partially_recovered": "recovered_degraded",
}
_RECOVERY_EVENTS = frozenset(RECOVERY_EVENT_PARENTS) | {
    "recovered", "recovered_tps", "recovered_ttft",
}


def event_toggle(settings: dict | None, event_type: str, default: bool = True) -> bool:
    """Resolve one event toggle through the split -> parent chain.

    The most specific configured key wins. An unconfigured split key inherits
    its parent instead of defaulting to True, which is what let a webhook with
    ``recovered: false`` still receive ``recovered_offline``,
    ``recovered_degraded``, and ``partially_recovered``.
    """
    if not isinstance(settings, dict):
        return default
    key = event_type
    seen = set()
    while key and key not in seen:
        if key in settings:
            return bool(settings[key])
        seen.add(key)
        key = RECOVERY_EVENT_PARENTS.get(key)
    return default


def should_notify(prefs: dict | None, event_type: str, model_key: str, degradation: dict | None = None) -> bool:
    """Single filter for ALL delivery channels (push, WS, in-app history).

    Returns True if this subscriber should receive this notification. None
    prefs (not yet synced from client) means accept all - the client filters
    as defense-in-depth. Applies master toggle, per-event-type toggles,
    provider filters, tier-based degradation filtering, and recovery grounding.
    """
    if prefs is None:
        return True
    if not prefs.get("enabled", True):
        log.debug("should_notify=False: enabled=false event=%s model=%s", event_type, model_key)
        return False
    if event_type in _DEGRADED_METRIC_EVENTS and not prefs.get("degraded", True):
        log.debug("should_notify=False: degraded parent gate event=%s model=%s", event_type, model_key)
        return False
    if not event_toggle(prefs, event_type):
        log.debug("should_notify=False: event_type=%s disabled model=%s", event_type, model_key)
        return False
    providers = prefs.get("providers", [])
    if not isinstance(providers, list):
        providers = []
    if providers and not provider_matches(providers, model_key):
        log.debug("should_notify=False: provider filter event=%s model=%s", event_type, model_key)
        return False
    if not _tier_allows_notification(prefs, event_type, degradation):
        log.debug("should_notify=False: tier filter event=%s model=%s", event_type, model_key)
        return False
    if event_type in _RECOVERY_EVENTS:
        degraded_since = (degradation or {}).get("degraded_since")
        if degraded_since:
            enabled_at = prefs.get("enabled_at")
            if enabled_at:
                try:
                    enabled_epoch = parse_instant(enabled_at).timestamp()
                except (ValueError, TypeError):
                    log.debug("Recovery grounding: invalid enabled_at=%s for model=%s", enabled_at, model_key)
                    enabled_epoch = None
            else:
                # No persisted anchor on this channel (a WebSocket connection
                # has no subscriber row, so there is no created_at to fall back
                # to). Ground at the observation instant only for a recovery
                # the event confirms with a known previous tier; an
                # unconfirmed recovery is already exempt from the subscriber
                # tier gate, and two unknowns must not stack into a
                # suppression the subscriber cannot account for.
                enabled_epoch = (
                    time.time()
                    if (degradation or {}).get("prev_tier") is not None
                    else None
                )
            if enabled_epoch is not None and enabled_epoch > degraded_since:
                log.debug("should_notify=False: recovery grounding enabled_at=%s > degraded_since=%s event=%s model=%s", enabled_at, degraded_since, event_type, model_key)
                return False
    return True


# ── Subscriber snapshot cache ────────────────────────────────────────────────

_push_subs_cache: list[dict] | None = None
_push_subs_cache_time: float = 0.0


def push_subscribers() -> list[dict]:
    """Get all push subscriptions, cached for the current dispatch cycle.

    1s TTL avoids redundant DB queries when push and webhooks both need the
    subscriber list within the same dispatch.
    """
    global _push_subs_cache, _push_subs_cache_time
    now = time.monotonic()
    if _push_subs_cache is None or (now - _push_subs_cache_time) > 1.0:
        _push_subs_cache = db_push.all_push_subs()
        _push_subs_cache_time = now
    return _push_subs_cache


def invalidate_push_subs_cache():
    """Invalidate the push subscriptions cache (call after dead sub removal)."""
    global _push_subs_cache
    _push_subs_cache = None


# ── Push sending ─────────────────────────────────────────────────────────────

# One bounded executor for every push fan-out. A per-event executor leaked a
# thread pool per notification and its non-daemon workers were joined at
# interpreter exit, so a hung 30 s webpush call outlived db.close(). The pool is
# rebuilt only when notifications.push.dispatch_concurrency changes.
#
# The outer call (one notification) is blocking: `_send_push_sync` waits for its
# fan-out under the dispatch budget. Running it on the default executor occupied
# a worker reserved for DB writes and metrics builds for the whole budget, and
# `run_test` held the provider gate until it returned. A dedicated pool keeps
# that wait off the shared pool; it is a SECOND pool because the inner delivery
# pool does the sends - hosting the outer wait there would deadlock as soon as
# dispatch_concurrency is 1.
class _PushPools:
    """Owns both push pools and every submission to them.

    A rebuild (configured concurrency changed) creates the new pool first,
    swaps the pointer under one lock, and retires the previous pool with
    ``cancel_futures=False`` so its queued work drains. Callers never hold a
    ``ThreadPoolExecutor``: every submission goes through this holder under the
    same lock, so a live fan-out can neither be handed a shut-down executor nor
    have its queued deliveries cancelled by an unrelated notification.
    ``shutdown()`` is terminal: the holder is never revived.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._closed = False
        self._pools: dict[str, tuple[concurrent.futures.ThreadPoolExecutor | None, int]] = {
            "delivery": (None, 0),
            "dispatch": (None, 0),
        }

    @staticmethod
    def _workers() -> int:
        return max(1, int(c.notif_push_dispatch_concurrency))

    def _pool_locked(self, kind: str, workers: int) -> concurrent.futures.ThreadPoolExecutor:
        if self._closed:
            # Terminal by contract (see shutdown): a submission after process
            # shutdown is a lifecycle bug, and silently building a new pool
            # would hide it and create non-daemon workers at interpreter exit.
            raise RuntimeError("push pools are shut down")
        pool, current = self._pools[kind]
        if pool is not None and current == workers:
            return pool
        prefix = "push" if kind == "delivery" else "push-dispatch"
        new_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix=prefix)
        self._pools[kind] = (new_pool, workers)
        if pool is not None:
            # Retire, do not cancel: the previous pool's queued deliveries
            # belong to fan-outs already in flight and must still run.
            pool.shutdown(wait=False, cancel_futures=False)
        return new_pool

    def submit(self, fn, *args, **kwargs) -> concurrent.futures.Future:
        """Submit one delivery to the (possibly rebuilt) delivery pool."""
        workers = self._workers()
        with self._lock:
            return self._pool_locked("delivery", workers).submit(fn, *args, **kwargs)

    def run_in_executor(self, loop, fn, *args) -> asyncio.Future:
        """Submit one notification dispatch to the dedicated dispatch pool.

        ``loop.run_in_executor`` submits synchronously, so doing it under the
        lock orders the submission with a concurrent rebuild: the work lands on
        a pool that is either the new one or an old one that keeps draining.
        """
        workers = self._workers()
        with self._lock:
            return loop.run_in_executor(self._pool_locked("dispatch", workers), fn, *args)

    def shutdown(self) -> None:
        """Cancel queued work, drop both pools, and stay shut down.

        Idempotent and terminal. ``_pool_locked`` raises once this flag is set,
        so a late submission cannot revive the holder (and start a fresh
        non-daemon pool) after the process has begun shutting down.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pools = [pool for pool, _ in self._pools.values() if pool is not None]
            for kind in self._pools:
                self._pools[kind] = (None, 0)
        for pool in pools:
            pool.shutdown(wait=False, cancel_futures=True)


_push_pools = _PushPools()


def shutdown_push_executor() -> None:
    """Cancel queued work and drop both push pools.

    Called from app shutdown before db.close(). This is the only intentional
    cancel path; ``wait=False`` keeps shutdown bounded, and in-flight sends are
    already bounded by the webpush timeout.
    """
    _push_pools.shutdown()


def _send_push_sync(title: str, body: str, tag: str = "mw-event", event_type: str | None = None, model_key: str | None = None, degradation: dict | None = None):
    """Send a push notification to matching subscribers with bounded fan-out.

    The subscriber list is snapshotted once. Sends run on the shared
    ``notifications.push.dispatch_concurrency`` pool under one
    ``dispatch_timeout`` budget, so a status change can never wait on thousands
    of sequential 30s-bounded HTTP calls.
    """
    if not push_available or not vapid_private:
        return
    from backend.state import webpush
    subs = push_subscribers()
    if not subs:
        return
    payload = orjson.dumps({"title": title, "body": body, "tag": tag, "url": c.site_url}).decode()
    skipped = 0
    targets = []
    for sub in subs:
        prefs = db_push.prefs_with_grounding(sub.get("prefs"), sub.get("created_at"))
        if not should_notify(prefs, event_type, model_key, degradation):
            skipped += 1
            log.debug("Push skipped for %s: event=%s model=%s",
                      sub_hash(sub["endpoint"]), event_type, model_key)
            continue
        targets.append(sub)
    if not targets:
        log.debug("Push: 0 sent, %d skipped, 0 failed of %d subs event=%s model=%s",
                  skipped, len(subs), event_type, model_key)
        return

    def deliver(sub):
        try:
            webpush(
                subscription_info=sub,
                data=payload,
                vapid_private_key=vapid_private,
                vapid_claims={"sub": c.vapid_email},
                ttl=c.notif_push_ttl,
                timeout=30,
            )
            return True
        except Exception as e:
            log_push_error(sub["endpoint"], e)
            try:
                return None if is_dead_push_sub(e) else False
            except Exception as check_err:
                log_error("Push dead-subscription check failed", check_err)
                return False

    sent = 0
    failed = 0
    dead = []
    budget = max(0.0, float(c.notif_push_dispatch_timeout))
    futures = {_push_pools.submit(deliver, sub): sub for sub in targets}
    pending = set(futures)
    try:
        for fut in concurrent.futures.as_completed(futures, timeout=budget):
            pending.discard(fut)
            outcome = fut.result()
            if outcome is None:
                failed += 1
                dead.append(futures[fut]["endpoint"])
            elif outcome:
                sent += 1
            else:
                failed += 1
    except concurrent.futures.TimeoutError:
        log.warning("Push dispatch budget %.1fs exhausted: %d sent, %d skipped, %d failed, "
                    "%d unfinished of %d targets (event=%s model=%s)",
                    budget, sent, skipped, failed, len(pending), len(targets), event_type, model_key)
    finally:
        # Cancel work this event queued but that never started; the shared
        # executor stays alive for the next notification. Running sends are
        # bounded by the webpush timeout.
        for fut in pending:
            fut.cancel()
    log.debug("Push: %d sent, %d skipped, %d failed of %d subs event=%s model=%s",
              sent, skipped, failed, len(subs), event_type, model_key)
    # The delivery's one durable effect (dead-subscription removal) is returned
    # to the coroutine that owns a loop: a pool worker cannot reach the db-owned
    # write executor, and deleting here would put a durable write on the
    # dispatch pool.
    return dead


async def send_push(title: str, body: str, tag: str = "mw-event", event_type: str | None = None, model_key: str | None = None, degradation: dict | None = None):
    """Send a push notification to subscribers whose prefs match (non-blocking wrapper).

    The blocking fan-out runs on the dedicated dispatch pool, never the default
    executor: the default pool is shared with DB writes and metrics builds, and
    an outer call can occupy a worker for the whole dispatch budget. The one
    durable effect it discovers - subscriptions the push service reported dead -
    is deleted here, on the db-owned write executor through ``run_write``.
    """
    loop = asyncio.get_running_loop()
    dead = await _push_pools.run_in_executor(
        loop,
        functools.partial(_send_push_sync, title, body, tag, event_type, model_key, degradation),
    )
    if dead:
        removed = 0
        for endpoint in dead:
            deleted, cancelled = await db.run_write(db_push.delete_push_sub, endpoint)
            if cancelled:
                raise asyncio.CancelledError
            if deleted:
                removed += 1
        if removed:
            invalidate_push_subs_cache()
            log.info("Removed %d expired push subscription(s)", removed)
