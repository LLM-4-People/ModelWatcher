"""Push subscription persistence operations.

Split from backend.db - push subscriptions are a self-contained concern.
Imports the shared write connection and lock from backend.db.
"""

import time
from datetime import UTC, datetime

import orjson

import backend.db as db
from backend.state import log, log_error
from backend.validation import canonical_b64url, canonical_key_matches

# Result codes for upsert_push_sub_bounded. Callers map these to HTTP statuses.
# The subscribe ownership decision is inside that function's transaction, so
# these six codes are the whole outcome contract:
#   OK           row written; no prior row, or the same client_id resubscribed
#   RECLAIMED    row written; another client owned it and its keys matched
#   CONFLICT     another client owns it and the keys do not match; nothing written
#   SOURCE_FULL  this source already holds its per-source cap; nothing written
#   FULL         the global cap cannot admit a new row
#   UNAVAILABLE  the write connection is closed
PUSH_SUBSCRIBE_OK = "ok"
PUSH_SUBSCRIBE_RECLAIMED = "reclaimed"
PUSH_SUBSCRIBE_CONFLICT = "conflict"
PUSH_SUBSCRIBE_SOURCE_FULL = "source_full"
PUSH_SUBSCRIBE_FULL = "full"
PUSH_SUBSCRIBE_UNAVAILABLE = "unavailable"


class _PushTableFull(Exception):
    """Internal: the global cap cannot admit a new row without evicting a recent one."""


class _PushSourceFull(Exception):
    """Internal: this source already holds its per-source cap."""


class _PushOwnershipConflict(Exception):
    """Internal: another client owns this endpoint and the keys do not match."""


# Per-source accounting for ``notifications.push.max_per_source``.
#
# The table has no source column and this fix deliberately adds no migration,
# so attribution is in-process: endpoint -> source bucket for the rows this
# process admitted, plus a count per bucket. It cannot survive a restart or a
# database generation swap (both start from zero), which is the documented
# residual; it can still stop one source from filling the durable global cap
# during the process lifetime that admitted its rows. Counters move only under
# ``db._write_lock``, the same lock every push write holds, so two concurrent
# subscribes cannot both pass the cap check.
_source_counts: dict[str, int] = {}
_source_endpoints: dict[str, str] = {}
_source_generation: int | None = None


def _sync_source_tracking() -> None:
    """Reset attribution when the writer generation is replaced.

    ``init``/``close`` replace the connection (a test fixture does this too);
    rows attributed to the old database must not consume budget in the new one.
    The caller holds ``db._write_lock``.
    """
    global _source_generation
    generation = db.database_generation()
    if generation != _source_generation:
        _source_counts.clear()
        _source_endpoints.clear()
        _source_generation = generation


def _source_count(source_key: str) -> int:
    return _source_counts.get(source_key, 0)


def _track_source(endpoint: str, source_key: str) -> None:
    """Attribute a newly committed row to its source (caller holds the lock)."""
    if endpoint in _source_endpoints:
        return
    _source_endpoints[endpoint] = source_key
    _source_counts[source_key] = _source_count(source_key) + 1


def _forget_source(endpoint: str) -> None:
    """Drop a deleted row's attribution (caller holds the lock)."""
    source_key = _source_endpoints.pop(endpoint, None)
    if source_key is None:
        return
    remaining = _source_count(source_key) - 1
    if remaining > 0:
        _source_counts[source_key] = remaining
    else:
        _source_counts.pop(source_key, None)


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


def _insert_push_row(conn, endpoint: str, p256dh: str, auth: str, client_id: str,
                     prefs: dict, created: float, created_at: float,
                     last_active: float) -> None:
    """Upsert one row inside the caller's transaction (created_at is durable)."""
    conn.execute(
        "INSERT INTO push_subscriptions (endpoint, p256dh, auth, client_id, prefs, created_at, last_active) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (endpoint) DO UPDATE SET "
        "p256dh = excluded.p256dh, auth = excluded.auth, client_id = excluded.client_id, "
        "prefs = excluded.prefs, last_active = excluded.last_active",
        (endpoint, p256dh, auth, client_id,
         _serialize_prefs(prefs_with_grounding(prefs, created)),
         created_at, last_active),
    )


def _trim_client_rows(conn, client_id: str, auth: str, max_per_client: int) -> list[str]:
    """Trim one ``(client_id, auth)`` key material's own excess rows.

    The scope is the proven key material: an unauthenticated subscribe must
    never trim another subscriber's rows for a guessed client_id. Reads the
    same proof owner as every other push read/write, so the secret is never a
    SQL predicate. Returns the removed endpoints so their in-process source
    attribution can follow.
    """
    proven = _proven_client_rows(conn, client_id, auth)
    removed = [row["endpoint"] for row in proven[max_per_client:]]
    if removed:
        conn.executemany(
            "DELETE FROM push_subscriptions WHERE endpoint = ?",
            [(endpoint,) for endpoint in removed],
        )
    return removed


def _evict_stale_rows(conn, cutoff: float, limit: int) -> list[str]:
    """Delete up to ``limit`` rows older than ``cutoff``; return their endpoints."""
    removed = [row[0] for row in conn.execute(
        "SELECT endpoint FROM push_subscriptions WHERE last_active < ? "
        "ORDER BY last_active ASC, rowid ASC LIMIT ?",
        (cutoff, limit),
    ).fetchall()]
    conn.execute(
        "DELETE FROM push_subscriptions WHERE endpoint IN ("
        "SELECT endpoint FROM push_subscriptions WHERE last_active < ? "
        "ORDER BY last_active ASC, rowid ASC LIMIT ?)",
        (cutoff, limit),
    )
    return removed


def _count_push_rows(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]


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
    """Get the client's newest subscription row, without an ownership proof.

    Inspection only. A client may hold several rows (one per tab/endpoint, and
    a resubscribe creates a new one), so this answers the most recently active
    row with insertion order as the tiebreak. It must never supply push
    authority - an unauthenticated subscribe can insert a newer row under a
    guessed ``client_id``. Reads that filter history or answer validate use
    ``get_push_authority``, which requires the subscription's auth secret.
    """
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT * FROM push_subscriptions WHERE client_id = ? "
            "ORDER BY last_active DESC, rowid DESC LIMIT 1",
            (client_id,),
        ).fetchone()
        return _row_to_push_sub(row) if row else None


def _proven_client_rows(conn, client_id: str, auth: str) -> list:
    """Rows for ``client_id`` whose stored auth matches ``auth``.

    The one proof owner for every push read and write. SQL selects by
    ``client_id`` only; the secret comparison happens in Python with the
    shared constant-time comparator, so no secret ever reaches a SQL predicate
    (SQLite string equality is not a constant-time comparison).

    Ordered newest-active first with insertion order as the tiebreak, the
    order the newest authority and the per-client trim both rely on. An
    invalid or absent proof proves nothing.
    """
    canonical, err = canonical_b64url(auth, 16, "auth")
    if err:
        return []
    rows = conn.execute(
        "SELECT * FROM push_subscriptions WHERE client_id = ? "
        "ORDER BY last_active DESC, rowid DESC",
        (client_id,),
    ).fetchall()
    return [
        row for row in rows
        if canonical_key_matches(row["auth"] or "", canonical, 16, "auth")
    ]


def get_push_authority(client_id: str, auth: str) -> tuple[dict | None, float | None]:
    """Return the push authority a caller can prove, or ``(None, None)``.

    ``auth`` is the subscription's secret, the same proof the PUT and DELETE
    routes require. A guessed ``client_id`` alone governs nothing: only rows
    whose stored auth matches the presented value may supply preferences,
    history scope, or a true ``/api/push/validate`` answer.

    The proof is ``_proven_client_rows`` - the same owner every write uses:
    rows are selected by ``client_id`` and compared in Python with the shared
    constant-time key comparison, so SQL equality never decides a secret. The
    newest proven row supplies prefs, while the earliest ``created_at`` among
    the proven rows supplies the history scope, so a resubscribe with the same
    auth cannot hide history the subscriber already received. A second device
    with its own auth proves and reads its own row instead of electing over the
    first. No auth or no matching row returns no authority.
    """
    if not client_id or not auth:
        return None, None
    with db._ReadConn() as conn:
        proven = _proven_client_rows(conn, client_id, auth)
    if not proven:
        return None, None
    scope = min((row["created_at"] for row in proven if row["created_at"]),
                default=None)
    return _row_to_push_sub(proven[0]), scope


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
    with db._write_lock:
        _sync_source_tracking()
        with db._write_transaction():
            cursor = db._write_conn.execute(
                "DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            )
        _forget_source(endpoint)
        return cursor.rowcount


def delete_push_subs_by_client(client_id: str, auth: str) -> int:
    """Delete the subscriptions a client can prove it owns.

    ``auth`` is the subscription's auth secret. Without it a guessed client_id
    would let anyone silently mute another subscriber. The proof and the delete
    run against ``_proven_client_rows`` inside one transaction, so the secret
    never becomes a SQL predicate.
    """
    if db._write_conn is None:
        return 0
    with db._write_lock:
        _sync_source_tracking()
        with db._write_transaction():
            removed = [row["endpoint"] for row in _proven_client_rows(
                db._write_conn, client_id, auth)]
            if removed:
                db._write_conn.executemany(
                    "DELETE FROM push_subscriptions WHERE endpoint = ?",
                    [(endpoint,) for endpoint in removed],
                )
        for endpoint in removed:
            _forget_source(endpoint)
        return len(removed)


def delete_stale_push_subs(retention_days: int) -> int:
    """Delete subscriptions inactive for longer than ``retention_days``."""
    if db._write_conn is None:
        return 0
    cutoff = time.time() - retention_days * 86400
    with db._write_lock:
        _sync_source_tracking()
        with db._write_transaction():
            removed = [row[0] for row in db._write_conn.execute(
                "SELECT endpoint FROM push_subscriptions WHERE last_active < ?", (cutoff,)
            ).fetchall()]
            cursor = db._write_conn.execute(
                "DELETE FROM push_subscriptions WHERE last_active < ?",
                (cutoff,),
            )
        for endpoint in removed:
            _forget_source(endpoint)
        return cursor.rowcount


def upsert_push_sub_bounded(endpoint: str, p256dh: str, auth: str, client_id: str,
                            prefs: dict, created_at: float, last_active: float,
                            max_per_client: int, max_total: int,
                            retention_days: int, *, source_key: str = "",
                            max_per_source: int | None = None) -> str:
    """Upsert one endpoint, enforcing ownership and the storage caps.

    One transaction decides ownership, the per-source admission, the upsert,
    the per-client trim, and the global prune. Returns one of the six
    ``PUSH_SUBSCRIBE_*`` codes; a refusal rolls the whole subscribe back.

    Ownership: an endpoint owned by another ``client_id`` is only taken over
    when the stored keys canonically match (``RECLAIMED``); otherwise nothing
    is written (``CONFLICT``).

    Per-source cap: the route passes the canonical address bucket
    (``backend.ipbucket.ip_bucket``) and ``notifications.push.max_per_source``.
    A NEW endpoint from a source at its
    cap is refused (``SOURCE_FULL``) before the INSERT, so it consumes no global
    slot; an existing endpoint is always updated in place. Attribution is
    in-process (the table has no source column): a restart starts at zero.

    Global eviction only considers rows inactive for ``retention_days``.
    """
    if db._write_conn is None:
        return PUSH_SUBSCRIBE_UNAVAILABLE
    reclaimed = False
    exists = False
    trimmed: list[str] = []
    evicted: list[str] = []
    try:
        with db._write_lock:
            _sync_source_tracking()
            with db._write_transaction():
                exists, reclaimed, stored_created = _claim_endpoint(
                    db._write_conn, endpoint, client_id, p256dh, auth)
                if (source_key and not exists and max_per_source is not None
                        and _source_count(source_key) >= max_per_source):
                    raise _PushSourceFull
                created = stored_created if stored_created is not None else created_at
                _insert_push_row(db._write_conn, endpoint, p256dh, auth, client_id,
                                 prefs, created, created_at, last_active)
                trimmed = _trim_client_rows(
                    db._write_conn, client_id, auth, max_per_client)
                total = _count_push_rows(db._write_conn)
                if total > max_total:
                    cutoff = last_active - retention_days * 86400
                    evicted = _evict_stale_rows(db._write_conn, cutoff, total - max_total)
                    total = _count_push_rows(db._write_conn)
                    if total > max_total and not exists:
                        raise _PushTableFull
            # Committed: move attribution with the rows this transaction
            # actually deleted/admitted. A rollback above skips both loops.
            for removed in (*trimmed, *evicted):
                _forget_source(removed)
            if source_key and not exists and endpoint not in trimmed and endpoint not in evicted:
                _track_source(endpoint, source_key)
    except _PushOwnershipConflict:
        # No log line: the endpoint URL is a bearer capability and this branch
        # is reachable by any unauthenticated caller (the route answers 409).
        return PUSH_SUBSCRIBE_CONFLICT
    except _PushSourceFull:
        log.warning("Push subscription source limit reached (%d) - rejecting new endpoint",
                    max_per_source)
        return PUSH_SUBSCRIBE_SOURCE_FULL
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
    The proof is the shared ``_proven_client_rows`` owner, so the write compares
    the secret exactly like the read path does.
    """
    if db._write_conn is None:
        return 0
    with db._write_lock, db._write_transaction() as conn:
        rows = _proven_client_rows(conn, client_id, auth)
        for row in rows:
            merged = _merge_prefs(_load_prefs(row["prefs"]), prefs_delta)
            conn.execute(
                "UPDATE push_subscriptions SET prefs = ?, last_active = ? WHERE endpoint = ?",
                (_serialize_prefs(merged), last_active, row["endpoint"]),
            )
        return len(rows)


def all_push_subs() -> list[dict]:
    """Get all push subscriptions (for push sending)."""
    with db._ReadConn() as conn:
        rows = conn.execute("SELECT * FROM push_subscriptions").fetchall()
        return [_row_to_push_sub(r) for r in rows]
