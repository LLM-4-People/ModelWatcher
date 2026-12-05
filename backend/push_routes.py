"""Push subscription HTTP adapter.

Parses and validates request bodies, applies per-client-source/global rate limits, maps
outcomes to status codes, and returns JSON. Every delivery or subscription
domain concern (VAPID keys, fan-out, dead-subscription removal, startup
maintenance, subscriber preference policy) lives in ``backend.push_service``.
"""

import asyncio
import time

import orjson
from fastapi import Request

import backend.db as db
import backend.db_push as db_push
import backend.push_service as push_service
from backend.http_utils import (
    GLOBAL_RATE_LIMIT_KEY,
    check_client_id_lookup,
    check_rate_limit,
    client_bucket,
    error_response,
    orjson_response,
    push_auth_proof,
)
from backend.schemas import PushSubscribeBody, PushTestBody, PushUnsubscribeBody, PushUpdatePrefsBody
from backend.security import has_unsafe_text, scrub_urls
from backend.state import (
    MAX_ENDPOINT_LEN,
    c,
    log,
    log_error,
    push_available,
    sanitize_prefs,
)
from backend.validation import canonical_b64url

_prefs_update_times: dict[str, list[float]] = {}
_push_test_times: dict[str, list[float]] = {}
_subscribe_times: dict[str, list[float]] = {}
_unsubscribe_times: dict[str, list[float]] = {}

# Every 400 cause the push adapter can emit, in one table. The endpoint and
# client-id grammars are owned by push_service; this half is the adapter's own
# field checks. main.py's OpenAPI 400 descriptions and docs/API.md quote the
# published union, and the reachability test asserts no branch invents a
# message outside it.
ERR_ENDPOINT_TYPE = "Invalid endpoint type"
ERR_ENDPOINT_TOO_LONG = "Endpoint too long"
# The client-id causes are aliases so this adapter's published surface
# (PUSH_REQUEST_ERRORS / PUSH_VALIDATE_ERRORS) cannot drift from the grammar
# /api/notifications uses.
ERR_NULL_BYTES = push_service.ERR_NULL_BYTES
ERR_CLIENT_ID_TYPE = push_service.ERR_CLIENT_ID_TYPE
ERR_MISSING_CLIENT_ID = push_service.ERR_CLIENT_ID_MISSING
ERR_CLIENT_ID_TOO_LONG = push_service.ERR_CLIENT_ID_TOO_LONG
ERR_CLIENT_ID_CHARS = push_service.ERR_CLIENT_ID_CHARS
ERR_MISSING_TARGET = "Missing endpoint and client_id"
ERR_NO_MATCHING_SUB = "No matching push subscription - please re-enable notifications"

# The key wording is owned by validation.validate_push_key; this mirror is
# checked against its real returns by the reachability test, so a reworded
# validator cannot leave the published cause list stale.
_PUSH_KEY_LABELS = ("p256dh", "auth")
_KEY_ERRORS = frozenset(
    message
    for label in _PUSH_KEY_LABELS
    for message in (f"Missing {label} key", f"{label} key too long",
                    f"Invalid {label} key encoding", f"Invalid {label} key length")
) | frozenset({
    "Invalid p256dh key - not an uncompressed P-256 point",
    "Invalid p256dh key - point not on P-256 curve",
})

PUSH_REQUEST_ERRORS = frozenset({
    ERR_ENDPOINT_TYPE,
    ERR_ENDPOINT_TOO_LONG,
    ERR_NULL_BYTES,
    ERR_CLIENT_ID_TYPE,
    ERR_MISSING_CLIENT_ID,
    ERR_CLIENT_ID_TOO_LONG,
    ERR_CLIENT_ID_CHARS,
    ERR_MISSING_TARGET,
    ERR_NO_MATCHING_SUB,
}) | push_service.PUSH_ENDPOINT_ERRORS | _KEY_ERRORS

# The causes /api/push/validate can actually answer with a 400. It reads
# client_id from the query string, where the route's declared max_length owns
# the length bound and FastAPI answers an over-long value with 422 before this
# adapter runs, so ERR_CLIENT_ID_TOO_LONG is not reachable here (it stays in
# PUSH_REQUEST_ERRORS for the JSON-body routes, whose fields are not bounded).
PUSH_VALIDATE_ERRORS = frozenset({ERR_NULL_BYTES, ERR_CLIENT_ID_CHARS})

# Every non-400 body the adapter returns, named once. main.py's OpenAPI
# response descriptions interpolate these constants, so a published cause and
# the body the handler actually returns cannot drift apart.
ERR_PUSH_UNAVAILABLE = "Push not available"
ERR_SAVE_SUB_FAILED = "Failed to save subscription"
ERR_SUB_LIMIT = "Push subscription limit reached"
ERR_SOURCE_SUB_LIMIT = "Push subscription limit reached for this network"
ERR_ENDPOINT_CONFLICT = "Endpoint already registered to another client"
ERR_REMOVE_SUB_FAILED = "Failed to remove subscription"
ERR_UPDATE_PREFS_FAILED = "Failed to update preferences"
ERR_DELIVERY_FAILED = "Push delivery failed"


def _has_null(s: str) -> bool:
    return "\x00" in s


def _validate_endpoint_str(endpoint):
    if not isinstance(endpoint, str):
        return error_response(ERR_ENDPOINT_TYPE, 400)
    # The cheap length bound runs before any character scan: a ~1 MB endpoint
    # used to be scanned for nulls/unsafe categories (~40 ms of event-loop CPU)
    # before this line rejected it.
    if len(endpoint) > MAX_ENDPOINT_LEN:
        return error_response(ERR_ENDPOINT_TOO_LONG, 400)
    if _has_null(endpoint):
        return error_response(ERR_NULL_BYTES, 400)
    if has_unsafe_text(endpoint):
        # Cc/Cf/Zl/Zp cannot be part of a legitimate endpoint and would forge a
        # log record if stored and later rendered.
        return error_response(push_service.ERR_ENDPOINT_CHARS, 400)
    ep_err = push_service.validate_push_endpoint(endpoint)
    if ep_err:
        return error_response(ep_err, 400)
    return None


def _validate_client_id_str(client_id, required=False):
    """Validate a supplied client_id; the grammar lives in push_service.

    Thin adapter: the one client-identifier rule (type, presence, NUL, length,
    Cc/Cf/Cs/Zl/Zp - in that order) is ``push_service.client_id_error``, which
    ``/api/notifications`` also spends, so the two routes cannot answer different
    statuses or bodies for the same value. This wrapper only maps the cause to
    the adapter's 400 response.
    """
    cause = push_service.client_id_error(client_id, required=required)
    return error_response(cause, 400) if cause else None


# ── Push API route handlers ──────────────────────────────────────────────────

async def handle_push_subscribe(request: Request, body: PushSubscribeBody):
    """POST /api/push/subscribe - Subscribe to web push notifications.

    Upserts exactly one endpoint. Returns 409 if the endpoint is already
    registered to a different client (prevents endpoint hijacking) unless the
    key material matches (reclaim). That decision belongs to the upsert's own
    transaction: a pre-read here was a second transaction, so two racing
    subscribes could both pass it and the later one silently took the row. It
    never deletes another row: a refreshed subscription arrives with new keys
    that cannot prove ownership of the old one, so stale rows are removed by
    delivery failure (410/404/403/401) or the retention purge instead of by an
    unauthenticated caller.

    A written row is not a read authority: ``/api/notifications`` and
    ``/api/push/validate`` require this subscription's ``auth`` in
    ``X-Push-Auth``, so a row inserted under a guessed ``client_id`` cannot
    elect prefs or mute another subscriber's history.
    """
    if not push_available:
        return error_response(ERR_PUSH_UNAVAILABLE, 503)
    source_key = client_bucket(request)
    rl = check_rate_limit(_subscribe_times, source_key, 60, c.notif_rate_limit_subscribe)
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
    status, cancelled = await db.run_write(
        db_push.upsert_push_sub_bounded, endpoint, p256dh, auth,
        client_id, prefs, now, now,
        c.notif_push_max_per_client, c.notif_push_max_total, c.notif_push_retention_days,
        source_key=source_key, max_per_source=c.notif_push_max_per_source,
    )
    if cancelled:
        raise asyncio.CancelledError
    if status is False or status == db_push.PUSH_SUBSCRIBE_UNAVAILABLE:
        log_error("Push subscription write failed")
        return error_response(ERR_SAVE_SUB_FAILED, 500)
    if status == db_push.PUSH_SUBSCRIBE_SOURCE_FULL:
        return error_response(ERR_SOURCE_SUB_LIMIT, 429)
    if status == db_push.PUSH_SUBSCRIBE_FULL:
        return error_response(ERR_SUB_LIMIT, 503)
    if status == db_push.PUSH_SUBSCRIBE_CONFLICT:
        return error_response(ERR_ENDPOINT_CONFLICT, 409)
    if status == db_push.PUSH_SUBSCRIBE_RECLAIMED:
        log.info("Push subscription client_id reclaimed: %s for %s",
                 push_service.sub_hash(client_id), push_service.ep_origin(endpoint))
    log.info("Push subscription added: %s (client %s)",
             push_service.ep_origin(endpoint), push_service.sub_hash(client_id))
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
    rl = check_rate_limit(_unsubscribe_times, client_bucket(request), 60, c.notif_rate_limit_subscribe)
    if rl:
        return rl
    client_id = body.client_id or ""
    endpoint = body.endpoint or ""
    # Validate every supplied field before choosing a branch: an oversized
    # client_id next to a valid endpoint must be rejected, not ignored.
    if client_id:
        err = _validate_client_id_str(client_id)
        if err:
            return err
    if endpoint:
        err = _validate_endpoint_str(endpoint)
        if err:
            return err
    if client_id:
        auth, auth_err = canonical_b64url(body.auth or "", 16, "auth")
        if auth_err:
            return error_response(auth_err, 400)
        deleted, cancelled = await db.run_write(
            db_push.delete_push_subs_by_client, client_id, auth
        )
        if cancelled:
            raise asyncio.CancelledError
        if deleted is False:
            return error_response(ERR_REMOVE_SUB_FAILED, 500)
        if deleted > 0:
            log.info("Push subscription(s) removed: %d for client %s", deleted, push_service.sub_hash(client_id))
    elif endpoint:
        deleted, cancelled = await db.run_write(db_push.delete_push_sub, endpoint)
        if cancelled:
            raise asyncio.CancelledError
        if deleted is False:
            return error_response(ERR_REMOVE_SUB_FAILED, 500)
        if deleted > 0:
            log.info("Push subscription removed: %s", push_service.ep_origin(endpoint))
    else:
        return error_response(ERR_MISSING_TARGET, 400)
    # Constant response: reporting whether anything was deleted turned this into
    # an unauthenticated existence oracle.
    return orjson_response({"ok": True})


async def handle_push_update_prefs(request: Request, body: PushUpdatePrefsBody):
    """PUT /api/push/preferences - Update notification prefs for a push subscriber.

    Rate limited per client source (one IPv4 address or one IPv6 /64). With
    ``client_id`` the caller must also send the subscription's ``auth`` secret:
    a guessed client_id cannot mute another
    subscriber. Without ``client_id`` the endpoint URL itself is the bearer
    secret. Every success, mismatch, and unknown subscription gets the same
    ``{"ok": true}`` body so this route is not an existence oracle.
    """
    rl = check_rate_limit(_prefs_update_times, client_bucket(request), 60, c.notif_rate_limit_prefs)
    if rl:
        return rl
    # Only recognised, correctly typed keys survive sanitization. They are
    # merged over each row's stored dict inside db_push, so an omitted or
    # mistyped key means "unchanged" - never "reset to the default".
    prefs_delta = sanitize_prefs(body.prefs)
    client_id = body.client_id or ""
    endpoint = body.endpoint or ""
    now = time.time()
    # Every supplied field is validated first (see the unsubscribe handler): a
    # valid endpoint must not hide an oversized client_id.
    if client_id:
        err = _validate_client_id_str(client_id)
        if err:
            return err
    if endpoint:
        err = _validate_endpoint_str(endpoint)
        if err:
            return err
    if client_id:
        auth, auth_err = canonical_b64url(body.auth or "", 16, "auth")
        if auth_err:
            return error_response(auth_err, 400)
        updated, cancelled = await db.run_write(
            db_push.update_all_push_sub_prefs_by_client, client_id, auth, prefs_delta, now
        )
    elif endpoint:
        updated, cancelled = await db.run_write(
            db_push.update_push_sub_prefs, endpoint, prefs_delta, now
        )
    else:
        return error_response(ERR_MISSING_TARGET, 400)
    if cancelled:
        raise asyncio.CancelledError
    if updated is False:
        # A refused write is not "unchanged": the prefs did not persist.
        return error_response(ERR_UPDATE_PREFS_FAILED, 500)
    # Constant response: an "updated" count or a 404 made this an
    # unauthenticated existence oracle and leaked subscription ownership.
    return orjson_response({"ok": True})


async def handle_push_test(request: Request, body: PushTestBody):
    """POST /api/push/test - Send a test push notification. Rate limited globally."""
    if not push_available or not push_service.vapid_private:
        return error_response(ERR_PUSH_UNAVAILABLE, 503)
    rl = check_rate_limit(_push_test_times, GLOBAL_RATE_LIMIT_KEY, 60, c.notif_rate_limit_push_test, "Rate limited - max test pushes per minute exceeded")
    if rl:
        return rl
    endpoint = body.endpoint
    if endpoint:
        verr = _validate_endpoint_str(endpoint)
        if verr:
            return verr
    # Read for delivery; no durable write happens on this path until a failure.
    sub = await asyncio.to_thread(db_push.get_push_sub_on_write, endpoint) if endpoint else None
    if not endpoint or not sub:
        return error_response(ERR_NO_MATCHING_SUB, 400)
    payload = orjson.dumps({"title": f"{c.app_name} test", "body": "Push notifications are working!", "tag": "mw-test", "url": c.site_url}).decode()
    from backend.state import webpush
    claims = {"sub": c.vapid_email}
    log.debug("Push test: %s", push_service.sub_hash(endpoint))
    try:
        # Blocking HTTPS delivery: network work stays on the default executor.
        resp = await asyncio.to_thread(
            webpush, subscription_info=sub, data=payload,
            vapid_private_key=push_service.vapid_private,
            vapid_claims=claims, ttl=c.notif_push_ttl,
            timeout=30,
        )
        status = getattr(resp, 'status_code', None)
        # A push service or an intermediary can echo the endpoint URL in its
        # error page; that path/query is the delivery capability. Keep the
        # origin and the non-URL text, drop the capability.
        body_text = scrub_urls((getattr(resp, 'text', '') or '')[:200], 200) if resp else ''
        log.debug("Push test response: status=%s body=%s", status, body_text)
        return orjson_response({"ok": True})
    except Exception as e:
        push_service.log_push_error(endpoint, e, "Push test failed")
        if push_service.is_dead_push_sub(e):
            _, cancelled = await db.run_write(push_service.remove_dead_sub, endpoint)
            if cancelled:
                raise asyncio.CancelledError from None
            push_service.invalidate_push_subs_cache()
            log.info("Removed expired push subscription during test: %s", push_service.sub_hash(endpoint))
        return error_response(ERR_DELIVERY_FAILED, 502)


async def handle_push_validate(request: Request, client_id: str = "",
                               x_push_auth: str | None = None):
    """GET /api/push/validate - Check whether this client still has a subscription.

    A push endpoint URL is a bearer capability: anyone holding it can have
    messages delivered to that browser. It must never travel in a query string
    (proxies, CDNs, access logs, and browser history record those), so this
    route answers from ``client_id`` plus the optional ``X-Push-Auth`` header,
    which must carry the subscription's auth secret. Only a row matching both
    values answers true; without the proof a guessed client_id alone answers
    false. Every non-match returns the same ``{"valid": false}`` so the route
    cannot enumerate registrations; a malformed ``client_id`` is rejected with
    the shared 400 cause instead of reaching SQLite (a lone surrogate used to
    answer 500).
    """
    if not push_available:
        return {"valid": False}
    rl = check_client_id_lookup(request, c.notif_rate_limit_validate)
    if rl:
        return rl
    if not client_id:
        return {"valid": False}
    # A malformed client_id is a 400, not a lookup: a lone surrogate reaches
    # sqlite3 as an unencodable value and used to answer this route with a 500.
    err = _validate_client_id_str(client_id)
    if err:
        return err
    # Read-only lookup; the route writes nothing. The proof is untrusted: an
    # invalid or absent value simply matches no row and answers false.
    auth = push_auth_proof(request, x_push_auth) or ""
    sub, _scope = await asyncio.to_thread(
        db_push.get_push_authority, client_id, auth)
    return {"valid": True} if sub else {"valid": False}


def handle_vapid_key():
    """GET /api/vapid-key - Return VAPID public key for web push."""
    if not push_available or not push_service.vapid_public:
        return error_response(ERR_PUSH_UNAVAILABLE, 503)
    return {"public_key": push_service.vapid_public}
