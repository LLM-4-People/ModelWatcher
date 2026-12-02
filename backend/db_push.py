"""Push subscription persistence operations.

Split from backend.db - push subscriptions are a self-contained concern.
Imports the shared write connection and lock from backend.db.
"""

import time
from datetime import UTC, datetime

import orjson

import backend.db as db
from backend.state import log, log_error
from backend.validation import canonical_key_matches

# Result codes for upsert_push_sub_bounded. Callers map these to HTTP statuses.
# The subscribe ownership decision is inside that function's transaction, so
# these five codes are the whole outcome contract:
#   OK         row written; no prior row, or the same client_id resubscribed
#   RECLAIMED  row written; another client owned it and its keys matched
#   CONFLICT   another client owns it and the keys do not match; nothing written
#   FULL       the global cap cannot admit a new row
#   UNAVAILABLE the write connection is closed
PUSH_SUBSCRIBE_OK = "ok"
PUSH_SUBSCRIBE_RECLAIMED = "reclaimed"
PUSH_SUBSCRIBE_CONFLICT = "conflict"
PUSH_SUBSCRIBE_FULL = "full"
PUSH_SUBSCRIBE_UNAVAILABLE = "unavailable"


class _PushTableFull(Exception):
    """Internal: the global cap cannot admit a new row without evicting a recent one."""


class _PushOwnershipConflict(Exception):
    """Internal: another client owns this endpoint and the keys do not match."""


def _serialize_prefs(prefs) -> str:
    return orjson.dumps(prefs).decode() if isinstance(prefs, dict) else "{}"


def prefs_with_grounding(prefs, created_at) -> dict:
    """Return subscriber prefs carrying the recovery-grounding anchor.

    ``enabled_at`` is the instant recovery notifications are grounded against:
    a recovery for an outage that began before this subscriber started
    listening must not be delivered. One owner for the fact, used by both sides
    of a subscription row:

    * every write (``upsert_push_sub`` / ``upsert_push_sub_bounded``) persists
      it from the row's durable ``created_at``, so a new row carries it; and
    * every read that has a row (push fan-out, in-app history) applies the same
      projection, so a legacy row without the key is grounded identically
      instead of only push deriving it.

    A caller-supplied anchor is preserved; an unusable ``created_at`` leaves
    the anchor absent (the channel's own observation instant applies) and logs
    once. Never raises.
    """
    if not isinstance(prefs, dict) or prefs.get("enabled_at"):
        return prefs
    try:
        if float(created_at) <= 0:
            raise ValueError("created_at must be positive")
        enabled_at = datetime.fromtimestamp(float(created_at), tz=UTC).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        log.debug("Push prefs: unusable created_at; leaving enabled_at unset")
        return prefs
    return {**prefs, "enabled_at": enabled_at}


def _stored_row(conn, endpoint: str):
    """Return ``(client_id, p256dh, auth, created_at)`` for the stored row, or None.

    One projection of the row for the two decisions made against it: the
    grounding anchor (``created_at``) and endpoint ownership (``client_id`` and
    the stored key material).
    """
    row = conn.execute(
        "SELECT client_id, p256dh, auth, created_at FROM push_subscriptions WHERE endpoint = ?",
        (endpoint,),
    ).fetchone()
    if row is None:
        return None
    return (row[0] or "", row[1] or "", row[2] or "", row[3])


def _stored_created_at(conn, endpoint: str, fallback):
    """Return ``(row_exists, created_at)`` after the pending upsert.

    The upsert never rewrites ``created_at`` on conflict, so the grounding
    anchor must come from the stored value rather than the caller's ``now``.
    """
    row = _stored_row(conn, endpoint)
    if row is None:
        return False, fallback
    return True, (row[3] if row[3] is not None else fallback)


def _claim_endpoint(conn, endpoint: str, client_id: str, p256dh: str, auth: str):
    """Decide endpoint ownership inside the caller's write transaction.

    Returns ``(exists, reclaimed, created_at)``. A row owned by another
    ``client_id`` is only taken over when the presented key material matches the
    stored material canonically - the key possession proof a resubscribe has.
    Otherwise ``_PushOwnershipConflict`` rolls the transaction back having
    written nothing. Deciding this outside the transaction let two racing
    subscribes both pass and the later commit silently take the row.
    """
    row = _stored_row(conn, endpoint)
    if row is None:
        return False, False, None
    owner, stored_p256dh, stored_auth, created_at = row
    if owner == client_id:
        return True, False, created_at
    if not (canonical_key_matches(stored_p256dh, p256dh, 65, "p256dh")
            and canonical_key_matches(stored_auth, auth, 16, "auth")):
        raise _PushOwnershipConflict
    return True, True, created_at


def _load_prefs(raw) -> dict:
    """Decode a stored prefs blob, tolerating corruption."""
    try:
        value = orjson.loads(raw or "{}")
    except Exception as e:
        log_error("Corrupt push prefs JSON in DB, treating as empty", e)
        return {}
    return value if isinstance(value, dict) else {}


def _merge_prefs(existing, delta: dict) -> dict:
    """Merge a sanitized prefs delta over the stored dict.

    An omitted or invalid key means "unchanged". Replacing the whole dict made
    ``{"enabled": "off"}`` sanitize to ``{}`` and silently restore the
    permissive defaults, re-enabling alerts the subscriber had turned off.
    """
    merged = dict(existing) if isinstance(existing, dict) else {}
    merged.update(delta)
    return merged


def _row_to_push_sub(row) -> dict:
    d = dict(row)
    d["prefs"] = _load_prefs(d.get("prefs", "{}"))
    d["keys"] = {"p256dh": d.pop("p256dh", ""), "auth": d.pop("auth", "")}
    return d


def get_push_sub_on_write(endpoint: str) -> dict | None:
    """Get a push subscription using the write connection.

    Reads from _write_conn directly (not via _read_conn) to avoid WAL snapshot
    visibility races - a fresh read connection can get a snapshot from before
    a recent commit, so an upsert immediately followed by a read would miss
    the just-written row. Acquires _write_lock internally; do not hold it
    across an await when calling (that is the one hazard the lock exists to
    prevent).
    """
    if db._write_conn is None:
        return None
    with db._write_lock:
        row = db._write_conn.execute("SELECT * FROM push_subscriptions WHERE endpoint = ?", (endpoint,)).fetchone()
        return _row_to_push_sub(row) if row else None


def get_push_sub_by_client(client_id: str) -> dict | None:
    """Get the client's current subscription row.

    A client may hold several rows (one per tab/endpoint, and a resubscribe
    creates a new one), so "the client's subscription" must be deterministic:
    the most recently active row, with insertion order as the tiebreak. A
    stale row used to win arbitrarily and then supplied prefs and validate
    answers the subscriber had already replaced.
    """
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT * FROM push_subscriptions WHERE client_id = ? "
            "ORDER BY last_active DESC, rowid DESC LIMIT 1",
            (client_id,),
        ).fetchone()
        return _row_to_push_sub(row) if row else None


def get_push_history_created_at(client_id: str) -> float | None:
    """Earliest subscription creation for a client, for history scoping.

    History must not be hidden by a later resubscribe: the client's first
    subscription is when it started listening, so the scope is ``MIN`` across
    every row the client owns. ``get_push_sub_by_client`` deliberately answers
    the newest row instead - prefs come from what the subscriber currently
    chose, while history scope comes from when they first subscribed.
    """
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT MIN(created_at) FROM push_subscriptions WHERE client_id = ?",
            (client_id,),
        ).fetchone()
    return row[0] if row and row[0] else None


def upsert_push_sub(endpoint: str, p256dh: str, auth: str, client_id: str,
                    prefs: dict, created_at: float, last_active: float) -> bool:
    """Insert or update a push subscription. Returns True on success."""
    if db._write_conn is None:
        return False
    with db._write_lock, db._write_transaction() as conn:
        _, created = _stored_created_at(conn, endpoint, created_at)
        db._execute_write(
            "INSERT INTO push_subscriptions (endpoint, p256dh, auth, client_id, prefs, created_at, last_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (endpoint) DO UPDATE SET "
            "p256dh = excluded.p256dh, auth = excluded.auth, client_id = excluded.client_id, "
            "prefs = excluded.prefs, last_active = excluded.last_active",
            (endpoint, p256dh, auth, client_id,
             _serialize_prefs(prefs_with_grounding(prefs, created)),
             created_at, last_active),
        )
    return True


def delete_push_sub(endpoint: str) -> int:
    """Delete a push subscription. Returns number of rows deleted."""
    if db._write_conn is None:
        return 0
    with db._write_lock, db._write_transaction():
        cursor = db._write_conn.execute(
            "DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
        )
        return cursor.rowcount


def delete_push_subs_by_client(client_id: str, auth: str) -> int:
    """Delete the subscriptions a client can prove it owns.

    ``auth`` is the subscription's auth secret. Without it a guessed client_id
    would let anyone silently mute another subscriber.
    """
    if db._write_conn is None:
        return 0
    with db._write_lock, db._write_transaction():
        cursor = db._write_conn.execute(
            "DELETE FROM push_subscriptions WHERE client_id = ? AND auth = ?",
            (client_id, auth),
        )
        return cursor.rowcount


def delete_stale_push_subs(retention_days: int) -> int:
    """Delete subscriptions inactive for longer than ``retention_days``."""
    if db._write_conn is None:
        return 0
    cutoff = time.time() - retention_days * 86400
    with db._write_lock, db._write_transaction():
        cursor = db._write_conn.execute(
            "DELETE FROM push_subscriptions WHERE last_active < ?",
            (cutoff,),
        )
        return cursor.rowcount


def upsert_push_sub_bounded(endpoint: str, p256dh: str, auth: str, client_id: str,
                            prefs: dict, created_at: float, last_active: float,
                            max_per_client: int, max_total: int,
                            retention_days: int) -> str:
    """Upsert one endpoint, enforcing ownership and the storage caps.

    Everything happens in one transaction: the ownership decision, the upsert,
    the per-client trim, and the global prune. Returns one of the five
    ``PUSH_SUBSCRIBE_*`` codes; a refusal raises internally so the whole
    subscribe rolls back and nothing is half-applied.

    Ownership: an endpoint owned by another ``client_id`` is only taken over
    when the stored key material canonically matches the presented keys
    (``RECLAIMED``); otherwise nothing is written (``CONFLICT``). Reading the
    row in a separate transaction let two racing subscribes both pass the check
    and the second silently take the endpoint without any key proof.

    Global eviction only considers rows inactive for ``retention_days``; a row
    that is still active is never sacrificed to admit an unknown subscriber.
    An endpoint that already exists is always accepted (a re-subscribe), even
    while the table is over a lowered cap.
    """
    if db._write_conn is None:
        return PUSH_SUBSCRIBE_UNAVAILABLE
    reclaimed = False
    try:
        with db._write_lock, db._write_transaction():
            exists, reclaimed, stored_created = _claim_endpoint(
                db._write_conn, endpoint, client_id, p256dh, auth)
            created = stored_created if stored_created is not None else created_at
            db._write_conn.execute(
                "INSERT INTO push_subscriptions (endpoint, p256dh, auth, client_id, prefs, created_at, last_active) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (endpoint) DO UPDATE SET "
                "p256dh = excluded.p256dh, auth = excluded.auth, client_id = excluded.client_id, "
                "prefs = excluded.prefs, last_active = excluded.last_active",
                (endpoint, p256dh, auth, client_id,
                 _serialize_prefs(prefs_with_grounding(prefs, created)),
                 created_at, last_active),
            )
            # Keep only the rows this key material proves it owns. An
            # unauthenticated subscribe must never trim another subscriber's
            # rows for a guessed client_id: the scope is (client_id, auth),
            # exactly like prefs/unsubscribe.
            db._write_conn.execute(
                "DELETE FROM push_subscriptions "
                "WHERE client_id = ? AND auth = ? AND endpoint NOT IN ("
                "SELECT endpoint FROM push_subscriptions WHERE client_id = ? AND auth = ? "
                "ORDER BY last_active DESC, rowid DESC LIMIT ?)",
                (client_id, auth, client_id, auth, max_per_client),
            )
            total = db._write_conn.execute(
                "SELECT COUNT(*) FROM push_subscriptions"
            ).fetchone()[0]
            if total > max_total:
                cutoff = last_active - retention_days * 86400
                db._write_conn.execute(
                    "DELETE FROM push_subscriptions WHERE endpoint IN ("
                    "SELECT endpoint FROM push_subscriptions WHERE last_active < ? "
                    "ORDER BY last_active ASC, rowid ASC LIMIT ?)",
                    (cutoff, total - max_total),
                )
                total = db._write_conn.execute(
                    "SELECT COUNT(*) FROM push_subscriptions"
                ).fetchone()[0]
                if total > max_total and not exists:
                    raise _PushTableFull
    except _PushOwnershipConflict:
        # No log line: the endpoint URL is a bearer capability and this branch
        # is reachable by any unauthenticated caller (the route answers 409).
        return PUSH_SUBSCRIBE_CONFLICT
    except _PushTableFull:
        log.warning("Push subscription table is full (%d >= %d) - rejecting new subscriber",
                    total, max_total)
        return PUSH_SUBSCRIBE_FULL
    return PUSH_SUBSCRIBE_RECLAIMED if reclaimed else PUSH_SUBSCRIBE_OK


def update_push_sub_prefs(endpoint: str, prefs_delta: dict, last_active: float) -> int:
    """Merge a sanitized prefs delta into one row's stored prefs.

    The delta is merged over the stored dict, so an omitted or invalid key
    means "unchanged" rather than "reset to the permissive default".
    """
    if db._write_conn is None:
        return 0
    with db._write_lock, db._write_transaction() as conn:
        row = conn.execute(
            "SELECT prefs FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
        ).fetchone()
        if row is None:
            return 0
        merged = _merge_prefs(_load_prefs(row[0]), prefs_delta)
        cursor = conn.execute(
            "UPDATE push_subscriptions SET prefs = ?, last_active = ? WHERE endpoint = ?",
            (_serialize_prefs(merged), last_active, endpoint),
        )
        return cursor.rowcount


def update_all_push_sub_prefs_by_client(client_id: str, auth: str, prefs_delta: dict, last_active: float) -> int:
    """Merge a sanitized prefs delta into every row this client can prove it owns.

    ``auth`` is the subscription's auth secret, so a guessed client_id alone
    cannot update (or mute) another client's subscriptions. Each row merges over
    its own stored dict so one global default cannot overwrite a per-tab choice.
    """
    if db._write_conn is None:
        return 0
    with db._write_lock, db._write_transaction() as conn:
        rows = conn.execute(
            "SELECT endpoint, prefs FROM push_subscriptions WHERE client_id = ? AND auth = ?",
            (client_id, auth),
        ).fetchall()
        for endpoint, raw in rows:
            merged = _merge_prefs(_load_prefs(raw), prefs_delta)
            conn.execute(
                "UPDATE push_subscriptions SET prefs = ?, last_active = ? WHERE endpoint = ?",
                (_serialize_prefs(merged), last_active, endpoint),
            )
        return len(rows)


def all_push_subs() -> list[dict]:
    """Get all push subscriptions (for push sending)."""
    with db._ReadConn() as conn:
        rows = conn.execute("SELECT * FROM push_subscriptions").fetchall()
        return [_row_to_push_sub(r) for r in rows]
