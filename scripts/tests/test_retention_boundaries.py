"""Retention boundaries: the predicates that decide which rows a purge touches.

These three checks have no visible effect on a healthy database, so each needs
a fixture that only the correct branch can satisfy: an archived state row with
a NULL key (which turns ``NOT IN`` into NULL for every row), a row exactly at
the archived cutoff (``<`` vs ``<=``), and two distinct bounds whose swap keeps
the total delete count identical while pruning the wrong population.

The record helpers and fixtures are owned by ``test_history_retention``; this
module only pins the boundaries.
"""
import time

import _cold_helpers as h
from test_history_retention import DAY, _ages, _first_ts, _install, _record, _state

from backend import db
from backend.config import reload_config
from backend.state import c


def test_a_null_keyed_archived_row_cannot_disable_the_purge(fresh_db, monkeypatch):
    """``NOT IN (..., NULL)`` is NULL for every row, so the live delete vanishes.

    ``model_state.model_key`` is a legacy SQLite PRIMARY KEY without NOT NULL,
    so a NULL row is insertable. Without the subquery's ``model_key IS NOT
    NULL`` guard the archived set contains NULL and the whole live purge
    silently stops.
    """
    reload_config()
    monkeypatch.setattr(c, "archived_retention_days", None)
    # This predicate is the folding-disabled raw delete path.
    monkeypatch.setattr(c, "raw_detail_window_seconds", None)
    now = time.time()
    live = "Retention::null-archived"
    db.insert_result(live, _record(now - 200 * DAY))
    _state(live, now - 200 * DAY)
    with db._write_lock:
        db._write_conn.execute(
            "INSERT INTO model_state (model_key, status, archived) "
            "VALUES (NULL, 'unknown', 1)"
        )
        db._write_conn.commit()
    _install(live, first_ts=now - 200 * DAY, last_bench=now - 200 * DAY)

    deleted = db.delete_old_results(now - 90 * DAY, db.cache_stamp())

    assert deleted == 1
    assert _ages(live) == []
    assert _first_ts(live) is None


def test_the_archived_raw_cutoff_is_exclusive_at_the_boundary(fresh_db, monkeypatch):
    """A row exactly at the archived cutoff survives; one second older does not."""
    reload_config()
    # Raw age deletion is the documented folding-disabled opt-out.
    monkeypatch.setattr(c, "raw_detail_window_seconds", None)
    now = time.time()
    key = "Retention::archived-edge"
    cutoff = now - 90 * DAY
    db.insert_result(key, _record(cutoff))
    db.insert_result(key, _record(cutoff - 1))
    _state(key, cutoff - 1, total=2)
    db.set_archived({key}, True, "manual")
    db.commit()
    _install(key, first_ts=cutoff - 1, last_bench=cutoff)

    deleted = db.delete_old_results(
        None, db.cache_stamp(), archived_cutoff_epoch=cutoff,
    )

    assert deleted == 1
    with db._ReadConn() as conn:
        rows = conn.execute(
            "SELECT ts_epoch FROM test_results WHERE model_key = ?", (key,),
        ).fetchall()
    assert [row["ts_epoch"] for row in rows] == [cutoff]


def test_cold_purge_applies_each_bound_to_its_own_population(fresh_db, monkeypatch):
    """Swapping the two ``_purge_cold`` bounds keeps the total but prunes the wrong side.

    Both models hold the same two-row period. The live bound removes the live
    model's older row, the archived bound removes the archived model's whole
    chunk; swapped, the live model loses both rows and the archived model keeps
    one, while the returned count is identical.
    """
    reload_config()
    h.configure(monkeypatch, window=30 * DAY)
    now = time.time()
    base = float(int((now - 40 * DAY) // 86_400) * 86_400)
    live = "Purge::bound-live"
    archived = "Purge::bound-archived"
    h.seed({
        live: [h.record(base + 60, tps=10.0),
               h.record(base + 3660, tps=11.0)],
        archived: [h.record(base + 60, tps=20.0),
                   h.record(base + 3660, tps=21.0)],
    })
    db.set_archived({archived}, True, "manual")
    db.commit()
    assert h.fold()["chunks"] == 2

    live_cutoff = base + 1800
    archived_cutoff = base + 4000
    deleted = db.delete_old_results(
        live_cutoff, db.cache_stamp(),
        archived_cutoff_epoch=archived_cutoff,
    )

    def stamps(key):
        return [
            row["ts_epoch"]
            for row in db.get_model_history(
                key, 10, sort="time", columns=("id", "ts_epoch"),
            )
        ]

    assert stamps(live) == [base + 3660]
    assert stamps(archived) == []
    assert deleted == 3
