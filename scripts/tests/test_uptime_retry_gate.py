"""S8-4: the cached uptime fast path must share SQL's retry gate.

``calc_uptime_pct`` serves every cached model from ``recent_history`` and only
falls back to SQL at startup/reconcile. Both populations are "final checks
inside the window": a retry attempt is not a check, so counting one moves the
published uptime away from the value the SQL path and the startup reconcile
report. A cached model with three successful finals and one failed final plus
two attempts of a later failed check reads 75.0% from the finals but 50.0% if
the attempts leak in.

Every expectation here is hand-computed from the seeded rows, never derived
from the function under test. The cache assertions prove the retry rows really
are present, so a fast path that silently dropped them cannot pass by
coincidence.
"""
from __future__ import annotations

import time

import _cold_helpers as h

from backend import db
from backend import state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry

WINDOW = 3600.0


def _seed_cache(key: str, rows: list[dict]) -> dict:
    """Publish exactly the rows SQL stores as the model's cached history."""
    entry = make_cache_entry(
        status="online",
        recent_history=[db._history_record(dict(row)) for row in rows],
    )
    st.model_cache[key] = entry
    return entry


def _uptime_from_sql(key: str) -> float | None:
    """The reconcile/startup value: force the cache miss and read SQL."""
    st.model_cache.pop(key, None)
    with db._ReadConn() as conn:
        return db.calc_uptime_pct(key, window=WINDOW, conn=conn)


def _uptime_from_cache(key: str) -> float | None:
    """The card's value: the model is cached, so this is the fast path."""
    assert key in st.model_cache, "the fast-path assertion needs a cache entry"
    return db.calc_uptime_pct(key, window=WINDOW)


def test_cached_fast_path_counts_finals_only_like_sql(fresh_db):
    """Three good finals, one bad final, two failed attempts: 75.0%, not 50.0."""
    reload_config()
    key = "Uptime::retry-gate"
    now = time.time()
    rows = [
        h.record(now - 600, request_id="final-ok-1"),
        h.record(now - 500, request_id="final-ok-2"),
        h.record(now - 400, request_id="final-ok-3"),
        h.record(now - 300, request_id="final-failed", available=False),
        h.record(now - 200, request_id="retry-1", available=False,
                 retry_attempt=1, retry_total=2),
        h.record(now - 100, request_id="retry-2", available=False,
                 retry_attempt=2, retry_total=2),
    ]
    h.seed({key: rows})

    sql = _uptime_from_sql(key)
    entry = _seed_cache(key, rows)
    assert len(entry["recent_history"]) == len(rows), (
        "the cache entry must carry the retry attempts for this test to mean "
        "anything")
    cached = _uptime_from_cache(key)

    assert sql == 75.0, f"SQL must ignore retries: got {sql}"
    assert cached == 75.0, f"the cached fast path must ignore retries: got {cached}"
    assert cached == sql, (
        f"the card and the reconcile value disagree: cached={cached} sql={sql}")
    # The seeded shape really is discriminating: including the attempts gives
    # 3 of 6 available, so a leaked retry row cannot look like a pass.
    assert round(3 * 100.0 / 6, 1) == 50.0


def test_retries_of_one_type_do_not_change_the_other_type(fresh_db):
    """Retry attempts exist only for health; the mixed uptime still ignores them."""
    reload_config()
    key = "Uptime::one-type-retries"
    now = time.time()
    rows = [
        h.record(now - 600, request_id="bench-ok-1"),
        h.record(now - 500, request_id="bench-ok-2"),
        h.record(now - 400, request_id="bench-failed", available=False),
        h.record(now - 200, test_type="health", request_id="health-retry-1",
                 available=False, retry_attempt=1, retry_total=2),
        h.record(now - 100, test_type="health", request_id="health-retry-2",
                 available=False, retry_attempt=2, retry_total=2),
    ]
    h.seed({key: rows})

    sql = _uptime_from_sql(key)
    entry = _seed_cache(key, rows)
    assert len(entry["recent_history"]) == len(rows)
    cached = _uptime_from_cache(key)

    # Finals: 2 of 3 available. Including the two health attempts: 2 of 5.
    assert sql == 66.7, f"SQL must ignore one type's retries: got {sql}"
    assert cached == 66.7, f"the fast path must ignore one type's retries: got {cached}"
    assert cached == sql


def test_a_model_without_final_rows_has_no_uptime_on_either_path(fresh_db):
    """A zero-row model and a retries-only model both report ``None``.

    The retries-only cache is the sharpest boundary: without the retry gate the
    fast path would answer 50.0% from the attempts while SQL, which filters
    them out, answers ``None``.
    """
    reload_config()
    empty_key = "Uptime::zero-rows"
    retries_key = "Uptime::retries-only"
    now = time.time()
    retries = [
        h.record(now - 200, request_id="only-retry-1", available=True,
                 retry_attempt=1, retry_total=2),
        h.record(now - 100, request_id="only-retry-2", available=False,
                 retry_attempt=2, retry_total=2),
    ]
    h.seed({retries_key: retries})

    assert db.calc_uptime_pct(empty_key, window=WINDOW) is None, (
        "a model absent from the cache with no SQL rows has no uptime")
    assert _uptime_from_sql(empty_key) is None
    _seed_cache(empty_key, [])
    assert _uptime_from_cache(empty_key) is None, (
        "an empty cached history has no uptime")

    sql = _uptime_from_sql(retries_key)
    entry = _seed_cache(retries_key, retries)
    assert len(entry["recent_history"]) == len(retries)
    assert sql is None, "SQL has no final check to measure"
    assert _uptime_from_cache(retries_key) is None, (
        "a retries-only cache entry has no final check to measure")
