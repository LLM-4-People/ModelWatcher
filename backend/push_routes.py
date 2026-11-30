"""Push subscription API routes and push delivery helpers.

Split from notifications.py: push routes and push internals are a
self-contained concern that does not belong in the notification dispatch module.
Holds VAPID key lifecycle, subscription CRUD, prefs sync, and rate-limited
test-push delivery.
"""

import asyncio
import hashlib
import time
from urllib.parse import urlparse

import orjson
from fastapi import Request
from fastapi.responses import JSONResponse

import backend.db_push as db_push
from backend.http_utils import check_rate_limit, client_ip, error_response, orjson_response
from backend.schemas import PushSubscribeBody, PushTestBody, PushUnsubscribeBody, PushUpdatePrefsBody
from backend.state import (
    MAX_CLIENT_ID_LEN,
    MAX_ENDPOINT_LEN,
    VALID_PUSH_HOSTS,
    VALID_PUSH_SUFFIXES,
    VAPID_KEY_FILE,
    VAPID_PUB_FILE,
    c,
    log,
    log_error,
    push_available,
    sanitize_prefs,
)
from backend.validation import canonical_b64url

# ── Push state ───────────────────────────────────────────────────────────────

# Live VAPID key material; populated by init_vapid() at startup.
vapid_private: str | None = None
vapid_public: str | None = None

# HTTP statuses that indicate a subscription is permanently dead and should be removed.
_DEAD_HTTP_STATUSES = {410, 404, 403, 401}

_prefs_update_times: dict[str, list[float]] = {}
_push_test_times: dict[str, list[float]] = {}
_subscribe_times: dict[str, list[float]] = {}
_validate_times: dict[str, list[float]] = {}
_unsubscribe_times: dict[str, list[float]] = {}


def _is_dead_push_sub(exc: Exception) -> bool:
    """Check if a push exception indicates a dead/expired subscription."""
    resp = getattr(exc, 'response', None)
    if resp is not None:
        status = getattr(resp, 'status_code', None) or getattr(resp, 'status', None)
        if status in _DEAD_HTTP_STATUSES:
            return True
    msg = str(exc).lower()
    return bool(any(k in msg for k in ("invalid p256dh", "missing keys", "missing endpoint")))


def _sub_hash(identifier: str) -> str:
    """Short anonymized hash for logging - first 8 hex chars of SHA-256."""
    return hashlib.sha256(identifier.encode()).hexdigest()[:8]


def _ep_origin(endpoint: str) -> str:
    """Extract scheme://netloc from a push endpoint URL to avoid logging subscription tokens."""
    p = urlparse(endpoint)
    return f"{p.scheme}://{p.netloc}"


def _remove_dead_sub(endpoint: str):
    """Remove a dead push subscription from SQLite."""
    db_push.delete_push_sub(endpoint)


def _log_push_error(endpoint: str, e: Exception, prefix: str = "Push failed"):
    """Log a push delivery error with endpoint origin, HTTP status, and response body."""
    resp = getattr(e, 'response', None)
    status = getattr(resp, 'status_code', '?') if resp else '?'
    body = getattr(resp, 'text', '')[:200] if resp else ''
    log.warning("%s for %s status=%s body=%s", prefix, _ep_origin(endpoint), status, body[:100])


def _has_null(s: str) -> bool:
    return "\x00" in s


def _validate_push_endpoint(endpoint: str) -> str | None:
    """Validate push endpoint origin using proper URL parsing.
    Returns error message string if invalid, None if valid."""
    if not endpoint:
        return "Missing endpoint"
    try:
        parsed = urlparse(endpoint)
    except Exception:
        log.debug("Push endpoint URL parse failed: %s", _sub_hash(endpoint))
        return "Invalid endpoint URL"
    if parsed.scheme != "https":
        return "Invalid push endpoint origin"
    host = parsed.hostname
    if not host:
        return "Invalid push endpoint origin"
    host = host.lower()
    if host in VALID_PUSH_HOSTS:
        return None
    if any(host.endswith(s) for s in VALID_PUSH_SUFFIXES):
        return None
    return "Invalid push endpoint origin"


def _validate_endpoint_str(endpoint) -> JSONResponse | None:
    if not isinstance(endpoint, str):
        return error_response("Invalid endpoint type", 400)
    if _has_null(endpoint):
        return error_response("Null bytes not allowed", 400)
    if len(endpoint) > MAX_ENDPOINT_LEN:
        return error_response("Endpoint too long", 400)
    ep_err = _validate_push_endpoint(endpoint)
    if ep_err:
        return error_response(ep_err, 400)
    return None


def _validate_client_id_str(client_id, required=False, check_len=True) -> JSONResponse | None:
    if not isinstance(client_id, str):
        return error_response("Invalid client_id type", 400)
    if required and not client_id:
        return error_response("Missing client_id", 400)
    if _has_null(client_id):
        return error_response("Null bytes not allowed", 400)
    if check_len and client_id and len(client_id) > MAX_CLIENT_ID_LEN:
        return error_response("client_id too long", 400)
    return None


def _canonical_key_matches(stored: str, canonical: str, expected_bytes: int, label: str) -> bool:
    """Compare stored key material in canonical form (padding is not identity)."""
    if not stored:
        return False
    stored_canonical, err = canonical_b64url(stored, expected_bytes, label)
    return err is None and stored_canonical == canonical


# ── VAPID init ───────────────────────────────────────────────────────────────

def init_vapid():
    """Load or generate VAPID key pair for web push."""
    global vapid_private, vapid_public
    if not push_available:
        return
    if VAPID_KEY_FILE.exists():
        vapid_private = str(VAPID_KEY_FILE)
        vapid_public = VAPID_PUB_FILE.read_text().strip()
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
    VAPID_KEY_FILE.write_bytes(pem)
    VAPID_PUB_FILE.write_text(vapid_public)
    vapid_private = str(VAPID_KEY_FILE)
    log.info("Generated new VAPID key pair at %s", VAPID_KEY_FILE)


def cleanup_invalid_push_subs():
    """Remove invalid push subscriptions and canonicalize stored keys.

    Called at startup to purge subscriptions that predate endpoint-origin
    validation and P-256 key checks (SSRF bypass, missing key validation).
    Stored key material is also rewritten to its canonical base64url spelling:
    every comparison uses the canonical form, so a row persisted with optional
    padding would otherwise never match its own client again.
    """
    subs = db_push.all_push_subs()
    removed = 0
    normalized = 0
    for sub in subs:
        endpoint = sub.get("endpoint", "")
        err_msg = _validate_push_endpoint(endpoint)
        if err_msg:
            db_push.delete_push_sub(endpoint)
            removed += 1
            continue
        p256dh = sub.get("keys", {}).get("p256dh", "")
        auth = sub.get("keys", {}).get("auth", "")
        canon_p256dh, p256dh_err = canonical_b64url(p256dh, 65, "p256dh")
        canon_auth, auth_err = canonical_b64url(auth, 16, "auth")
        if p256dh_err or auth_err:
            db_push.delete_push_sub(endpoint)
            removed += 1
            continue
        if canon_p256dh != p256dh or canon_auth != auth:
            db_push.upsert_push_sub(endpoint, canon_p256dh, canon_auth,
                                    sub.get("client_id", ""), sub.get("prefs") or {},
                                    sub.get("created_at") or 0.0, sub.get("last_active") or 0.0)
            normalized += 1
    if removed:
        log.info("Cleaned up %d invalid push subscription(s)", removed)
    if normalized:
        log.info("Canonicalized keys for %d push subscription(s)", normalized)


# ── Push API route handlers ──────────────────────────────────────────────────

async def handle_push_subscribe(request: Request, body: PushSubscribeBody):
    """POST /api/push/subscribe - Subscribe to web push notifications.

    Upserts exactly one endpoint. Returns 409 if the endpoint is already
    registered to a different client (prevents endpoint hijacking) unless the
    key material matches (reclaim). It never deletes another row: a refreshed
    subscription arrives with new keys that cannot prove ownership of the old
    one, so stale rows are removed by delivery failure (410/404/403/401) or the
    retention purge instead of by an unauthenticated caller.
    """
    if not push_available:
        return error_response("Push not available", 503)
    rl = check_rate_limit(_subscribe_times, client_ip(request), 60, c.notif_rate_limit_subscribe)
    if rl:
        return rl
    endpoint = body.endpoint
    err = _validate_endpoint_str(endpoint)
    if err:
        return err
    keys = body.keys
    p256dh, p256dh_err = canonical_b64url(keys.p256dh, 65, "p256dh")
    if p256dh_err:
        return error_response(p256dh_err, 400)
    auth, auth_err = canonical_b64url(keys.auth, 16, "auth")
    if auth_err:
        return error_response(auth_err, 400)
    client_id = body.client_id
    err = _validate_client_id_str(client_id, required=True)
    if err:
        return err
    prefs = sanitize_prefs(body.prefs or {})
    now = time.time()
    existing = await asyncio.to_thread(db_push.get_push_sub_on_write, endpoint)
    if existing and existing.get("client_id") != client_id:
        existing_keys = existing.get("keys", {})
        if (_canonical_key_matches(existing_keys.get("p256dh", ""), p256dh, 65, "p256dh")
                and _canonical_key_matches(existing_keys.get("auth", ""), auth, 16, "auth")):
            log.info("Push subscription client_id reclaimed: %s -> %s for %s",
                     _sub_hash(existing.get("client_id", "")), _sub_hash(client_id), _ep_origin(endpoint))
        else:
            return error_response("Endpoint already registered to another client", 409)
    created_at = existing.get("created_at", now) if existing else now
    status = await asyncio.to_thread(
        db_push.upsert_push_sub_bounded, endpoint, p256dh, auth,
        client_id, prefs, created_at, now,
        c.notif_push_max_per_client, c.notif_push_max_total, c.notif_push_retention_days,
    )
    if status == db_push.PUSH_SUBSCRIBE_UNAVAILABLE:
        log_error("Push subscription write failed")
        return error_response("Failed to save subscription", 500)
    if status == db_push.PUSH_SUBSCRIBE_FULL:
        return error_response("Push subscription limit reached", 503)
    log.info("Push subscription added: %s (client %s)", _ep_origin(endpoint), _sub_hash(client_id))
    return orjson_response({"ok": True})


async def handle_push_unsubscribe(request: Request, body: PushUnsubscribeBody):
    """DELETE /api/push/subscribe - Unsubscribe from web push notifications.

    With ``client_id`` the caller must also send the subscription's ``auth``
    secret; only rows it can prove it owns are deleted. Without ``client_id``
    the endpoint URL itself is the bearer secret. Every success, wrong-auth, and
    unknown case returns the same ``{"ok": true}`` so this is not an oracle.
    """
    # client_id is a 32-bit device identifier, so every endpoint that accepts it
    # must be throttled; otherwise it can be guessed and used to remove another
    # visitor's subscription.
    rl = check_rate_limit(_unsubscribe_times, client_ip(request), 60, c.notif_rate_limit_subscribe)
    if rl:
        return rl
    client_id = body.client_id or ""
    endpoint = body.endpoint or ""
    if client_id:
        err = _validate_client_id_str(client_id, check_len=False)
        if err:
            return err
    if endpoint:
        err = _validate_endpoint_str(endpoint)
        if err:
            return err
    if client_id and len(client_id) <= MAX_CLIENT_ID_LEN:
        auth, auth_err = canonical_b64url(body.auth or "", 16, "auth")
        if auth_err:
            return error_response(auth_err, 400)
        deleted = await asyncio.to_thread(db_push.delete_push_subs_by_client, client_id, auth)
        if deleted > 0:
            log.info("Push subscription(s) removed: %d for client %s", deleted, _sub_hash(client_id))
    elif endpoint:
        deleted = await asyncio.to_thread(db_push.delete_push_sub, endpoint)
        if deleted > 0:
            log.info("Push subscription removed: %s", _ep_origin(endpoint))
    elif client_id and len(client_id) > MAX_CLIENT_ID_LEN:
        return error_response("client_id too long", 400)
    else:
        return error_response("Missing endpoint and client_id", 400)
    # Constant response: reporting whether anything was deleted turned this into
    # an unauthenticated existence oracle.
    return orjson_response({"ok": True})


async def handle_push_update_prefs(request: Request, body: PushUpdatePrefsBody):
    """PUT /api/push/preferences - Update notification prefs for a push subscriber.

    Rate limited per-IP. With ``client_id`` the caller must also send the
    subscription's ``auth`` secret: a guessed client_id cannot mute another
    subscriber. Without ``client_id`` the endpoint URL itself is the bearer
    secret. Every success, mismatch, and unknown subscription gets the same
    ``{"ok": true}`` body so this route is not an existence oracle.
    """
    rl = check_rate_limit(_prefs_update_times, client_ip(request), 60, c.notif_rate_limit_prefs)
    if rl:
        return rl
    # Only recognised, correctly typed keys survive sanitization. They are
    # merged over each row's stored dict inside db_push, so an omitted or
    # mistyped key means "unchanged" - never "reset to the default".
    prefs_delta = sanitize_prefs(body.prefs)
    client_id = body.client_id or ""
    now = time.time()
    if client_id:
        err = _validate_client_id_str(client_id, check_len=False)
        if err:
            return err
    if client_id and len(client_id) <= MAX_CLIENT_ID_LEN:
        auth, auth_err = canonical_b64url(body.auth or "", 16, "auth")
        if auth_err:
            return error_response(auth_err, 400)
        await asyncio.to_thread(
            db_push.update_all_push_sub_prefs_by_client, client_id, auth, prefs_delta, now
        )
    else:
        endpoint = body.endpoint or ""
        if endpoint:
            err = _validate_endpoint_str(endpoint)
            if err:
                return err
        if not endpoint:
            if client_id and len(client_id) > MAX_CLIENT_ID_LEN:
                return error_response("client_id too long", 400)
            return error_response("Missing endpoint and client_id", 400)
        await asyncio.to_thread(db_push.update_push_sub_prefs, endpoint, prefs_delta, now)
    # Constant response: an "updated" count or a 404 made this an
    # unauthenticated existence oracle and leaked subscription ownership.
    return orjson_response({"ok": True})


async def handle_push_test(request: Request, body: PushTestBody):
    """POST /api/push/test - Send a test push notification. Rate limited globally."""
    if not push_available or not vapid_private:
        return error_response("Push not available", 503)
    rl = check_rate_limit(_push_test_times, "_g", 60, c.notif_rate_limit_push_test, "Rate limited - max test pushes per minute exceeded")
    if rl:
        return rl
    endpoint = body.endpoint
    if endpoint:
        verr = _validate_endpoint_str(endpoint)
        if verr:
            return verr
    sub = await asyncio.to_thread(db_push.get_push_sub_on_write, endpoint) if endpoint else None
    if not endpoint or not sub:
        return error_response("No matching push subscription - please re-enable notifications", 400)
    payload = orjson.dumps({"title": f"{c.app_name} test", "body": "Push notifications are working!", "tag": "mw-test", "url": c.site_url}).decode()
    from backend.state import webpush
    claims = {"sub": c.vapid_email}
    log.debug("Push test: %s", _sub_hash(endpoint))
    try:
        resp = await asyncio.to_thread(
            webpush, subscription_info=sub, data=payload,
            vapid_private_key=vapid_private,
            vapid_claims=claims, ttl=c.notif_push_ttl,
            timeout=30,
        )
        status = getattr(resp, 'status_code', None)
        body_text = getattr(resp, 'text', '')[:200] if resp else ''
        log.debug("Push test response: status=%s body=%s", status, body_text)
        return orjson_response({"ok": True})
    except Exception as e:
        _log_push_error(endpoint, e, "Push test failed")
        if _is_dead_push_sub(e):
            await asyncio.to_thread(_remove_dead_sub, endpoint)
            from backend.notifications import invalidate_push_subs_cache
            invalidate_push_subs_cache()
            log.info("Removed expired push subscription during test: %s", _sub_hash(endpoint))
        return error_response("Push delivery failed", 502)


async def handle_push_validate(request: Request, client_id: str = ""):
    """GET /api/push/validate - Check whether this client still has a subscription.

    A push endpoint URL is a bearer capability: anyone holding it can have
    messages delivered to that browser. It must never travel in a query string
    (proxies, CDNs, access logs, and browser history record those), so this
    route answers from ``client_id`` alone. Every non-match returns the same
    ``{"valid": false}`` so the route cannot enumerate registrations.
    """
    if not push_available:
        return {"valid": False}
    rl = check_rate_limit(_validate_times, client_ip(request), 60, c.notif_rate_limit_validate)
    if rl:
        return rl
    if not client_id:
        return {"valid": False}
    sub = await asyncio.to_thread(db_push.get_push_sub_by_client, client_id)
    return {"valid": True} if sub else {"valid": False}


def handle_vapid_key():
    """GET /api/vapid-key - Return VAPID public key for web push."""
    if not push_available or not vapid_public:
        return error_response("Push not available", 503)
    return {"public_key": vapid_public}
