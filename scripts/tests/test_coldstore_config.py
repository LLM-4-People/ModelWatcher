"""Config: the cold tier is configured, never defaulted in code.

``raw_detail_window_seconds: null`` is the sole "cold storage disabled"
opt-out; every other key is required so a deployment states its storage policy.
The cross-document checks are the ones that keep "keep every field forever"
true: the fold must reach every row before retention deletes it, and the
raw-only readers (uptime, in-memory history) must stay inside the raw window.
"""
import copy
import sqlite3
import time
from pathlib import Path

import _cold_helpers as h
import pytest
import yaml

from backend import db
from backend import state as st
from backend.config import _load_yaml, _validate_config, reload_config
from backend.state import c

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "app.yaml.example"
KEYS = (
    "raw_detail_window_seconds", "cold_chunk_period_seconds",
    "cold_fold_max_rows", "cold_fold_batch_chunks", "cold_codec",
    "cold_codec_level", "cold_cache_mb",
)


def _cfg() -> dict:
    return copy.deepcopy(_load_yaml("app.yaml"))


def _with(**overrides) -> dict:
    cfg = _cfg()
    cfg["metrics"].update(overrides)
    return cfg


def test_template_ships_every_key_with_a_value():
    metrics = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))["metrics"]
    for key in KEYS:
        assert key in metrics, f"app.yaml.example is missing metrics.{key}"
    assert metrics["raw_detail_window_seconds"] == 2_592_000
    assert metrics["cold_chunk_period_seconds"] == 86_400
    assert metrics["cold_codec"] in ("zlib", "lzma")
    assert metrics["cold_cache_mb"] >= 0


def test_template_validates_and_lands_on_c():
    cfg = _cfg()
    _validate_config(cfg)
    reload_config()
    assert st.c.raw_detail_window_seconds == cfg["metrics"]["raw_detail_window_seconds"]
    assert st.c.cold_chunk_period_seconds == cfg["metrics"]["cold_chunk_period_seconds"]
    assert st.c.cold_fold_batch_chunks == cfg["metrics"]["cold_fold_batch_chunks"]
    assert st.c.cold_codec == cfg["metrics"]["cold_codec"]
    assert st.c.cold_codec_level == cfg["metrics"]["cold_codec_level"]
    assert st.c.cold_cache_mb == cfg["metrics"]["cold_cache_mb"]


@pytest.mark.parametrize("key", KEYS)
def test_every_key_is_required(key):
    cfg = _cfg()
    cfg["metrics"].pop(key)
    with pytest.raises(ValueError, match=key):
        _validate_config(cfg)


def test_null_window_disables_folding():
    _validate_config(_with(raw_detail_window_seconds=None))


@pytest.mark.parametrize("value", [0, -1, 3599, "3600", 1.5, True])
def test_window_type_and_bounds(value):
    if value == "3600":
        with pytest.raises(ValueError, match="raw_detail_window_seconds"):
            _validate_config(_with(raw_detail_window_seconds=value))
        return
    with pytest.raises(ValueError, match="raw_detail_window_seconds"):
        _validate_config(_with(raw_detail_window_seconds=value))


def test_window_must_cover_the_uptime_window():
    cfg = _cfg()
    cfg["metrics"]["uptime_window"] = 90 * 86_400
    with pytest.raises(ValueError, match="uptime_window"):
        _validate_config(cfg)


def test_window_must_cover_recent_history():
    cfg = _cfg()
    cfg["metrics"]["recent_history"] = "60d"
    with pytest.raises(ValueError, match="recent_history"):
        _validate_config(cfg)


def test_window_must_not_exceed_retention():
    cfg = _cfg()
    cfg["metrics"]["retention_days"] = 10
    with pytest.raises(ValueError, match="retention_days"):
        _validate_config(cfg)


def test_period_must_not_exceed_the_window():
    with pytest.raises(ValueError, match="cold_chunk_period_seconds"):
        _validate_config(_with(cold_chunk_period_seconds=90 * 86_400))


@pytest.mark.parametrize("value", [0, -1, 3599, 1.5, "86400", False])
def test_period_bounds(value):
    with pytest.raises(ValueError, match="cold_chunk_period_seconds"):
        _validate_config(_with(cold_chunk_period_seconds=value))


def test_period_must_fit_the_row_bound():
    cfg = _cfg()
    cfg["metrics"]["cold_fold_max_rows"] = 100
    cfg["metrics"]["cold_chunk_period_seconds"] = 86_400  # 1440 health rows
    with pytest.raises(ValueError, match="cold_fold_max_rows"):
        _validate_config(cfg)


@pytest.mark.parametrize("value", [0, 99, -1, 1.5, "5000"])
def test_row_bound_minimum(value):
    with pytest.raises(ValueError, match="cold_fold_max_rows"):
        _validate_config(_with(cold_fold_max_rows=value))


@pytest.mark.parametrize("value", [0, -1, 1.5, "8"])
def test_batch_bound(value):
    with pytest.raises(ValueError, match="cold_fold_batch_chunks"):
        _validate_config(_with(cold_fold_batch_chunks=value))


def test_codec_vocabulary():
    with pytest.raises(ValueError, match="cold_codec"):
        _validate_config(_with(cold_codec="brotli"))
    _validate_config(_with(cold_codec="lzma", cold_codec_level=6))


@pytest.mark.parametrize("value", [-1, 10, 1.5, "9", True])
def test_level_bounds(value):
    with pytest.raises(ValueError, match="cold_codec_level"):
        _validate_config(_with(cold_codec_level=value))


def test_cache_budget_accepts_zero_and_rejects_negative():
    _validate_config(_with(cold_cache_mb=0))
    with pytest.raises(ValueError, match="cold_cache_mb"):
        _validate_config(_with(cold_cache_mb=-1))


def test_cache_budget_lands_on_c():
    reload_config()
    assert c.cold_cache_mb >= 0


def test_exact_period_multiple_fits_the_larger_contribution_not_the_sum():
    """One chunk is per ``(model, test_type, period)``, so the bound is the max.

    The shipped 86400 s period at a 7200 s benchmark interval is 12 benchmark
    rows, and at a 300 s health interval 288 health rows. They live in two
    different chunks, so 288 must be accepted; the old check summed them and
    rejected as "needs 300". An exact multiple (86400 / 300 = 288) fits at 288.
    """
    cfg = _with_testing(
        {"cold_chunk_period_seconds": 86_400, "cold_fold_max_rows": 288},
        benchmark_interval=7_200,
        health_interval=300,
    )
    _validate_config(cfg)

    cfg["metrics"]["cold_fold_max_rows"] = 287
    with pytest.raises(ValueError) as excinfo:
        _validate_config(cfg)
    message = str(excinfo.value)
    assert "needs 288 rows in one health chunk" in message, message
    assert "288 health row(s) at testing.health_check.interval (300s)" in message, message
    assert "above metrics.cold_fold_max_rows (287)" in message, message
    assert "12 benchmark row(s)" in message, message
    assert "needs 300" not in message, message
    assert "300 rows" not in message, message


def test_benchmark_contribution_can_be_the_decisive_one():
    """288 benchmark rows are one benchmark chunk; health's 96 are another.

    The old sum rejected a 300-row bound as needing 384 even though neither
    real chunk exceeds 288.
    """
    cfg = _with_testing(
        {"cold_chunk_period_seconds": 86_400, "cold_fold_max_rows": 288},
        benchmark_interval=300,
        health_interval=900,
    )
    _validate_config(cfg)

    cfg["metrics"]["cold_fold_max_rows"] = 287
    with pytest.raises(ValueError) as excinfo:
        _validate_config(cfg)
    message = str(excinfo.value)
    assert "needs 288 rows in one benchmark chunk" in message, message
    assert "288 benchmark row(s) at testing.benchmark.interval (300s)" in message, message
    assert "96 health row(s) at testing.health_check.interval (900s)" in message, message
    assert "above metrics.cold_fold_max_rows (287)" in message, message
    assert "needs 384" not in message, message


def _with_testing(metrics: dict, *, benchmark_interval: int, health_interval: int,
                  health_enabled: bool = True) -> dict:
    """Apply one row-count scenario without touching any other contract."""
    cfg = _cfg()
    cfg["metrics"].update(metrics)
    cfg["testing"]["benchmark"]["interval"] = benchmark_interval
    cfg["testing"]["benchmark"]["stagger"] = False
    cfg["testing"]["health_check"]["interval"] = health_interval
    cfg["testing"]["health_check"]["enabled"] = health_enabled
    return cfg


@pytest.mark.parametrize(
    ("health_enabled", "benchmark_interval", "health_interval", "rows", "kind"),
    [
        # 86400/856 = 100.93 -> 101 health rows (ceil), 4 benchmark rows.
        (True, 21_600, 856, 101, "health"),
        # 86400/856 = 100.93 -> 101 benchmark rows (ceil), health disabled.
        (False, 856, 900, 101, "benchmark"),
    ],
)
def test_row_bound_rounds_up_each_contribution(health_enabled, benchmark_interval,
                                               health_interval, rows, kind):
    cfg = _with_testing(
        {"cold_chunk_period_seconds": 86_400, "cold_fold_max_rows": rows},
        benchmark_interval=benchmark_interval,
        health_interval=health_interval,
        health_enabled=health_enabled,
    )
    _validate_config(cfg)  # the exact per-chunk count fits

    cfg["metrics"]["cold_fold_max_rows"] = rows - 1
    with pytest.raises(ValueError) as excinfo:
        _validate_config(cfg)
    message = str(excinfo.value)
    assert f"needs {rows} rows in one {kind} chunk" in message, message
    assert f"{rows} {kind} row(s)" in message, message
    if health_enabled:
        assert "the other test type needs 4 benchmark row(s)" in message, message
    else:
        assert "health" not in message, message


def test_sum_of_both_types_is_not_the_row_bound():
    """3600 s benchmark + 300 s health at 86400 s: chunks are 24 and 288.

    The old sum rejected a 300-row bound as needing 312; both real chunks fit.
    """
    _validate_config(_with_testing(
        {"cold_chunk_period_seconds": 86_400, "cold_fold_max_rows": 300},
        benchmark_interval=3_600,
        health_interval=300,
    ))


def test_row_bound_is_skipped_when_folding_is_disabled():
    """With no fold, no chunk is written, so the row check cannot reject.

    The interim checks (integers, codec) stay unconditional: the seven keys
    are required even when ``raw_detail_window_seconds`` is null.
    """
    cfg = _with_testing(
        {"raw_detail_window_seconds": None, "cold_chunk_period_seconds": 86_400,
         "cold_fold_max_rows": 100, "recent_history_max_records": 10_000},
        benchmark_interval=60,
        health_interval=300,
    )
    _validate_config(cfg)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("cold_chunk_period_seconds", 3_599),
        ("cold_fold_max_rows", 99),
        ("cold_fold_batch_chunks", 0),
        ("cold_codec", "brotli"),
        ("cold_codec_level", 10),
        ("cold_cache_mb", -1),
    ],
)
def test_interim_cold_checks_stay_unconditional_when_folding_is_disabled(key, value):
    cfg = _with(raw_detail_window_seconds=None)
    cfg["metrics"][key] = value
    with pytest.raises(ValueError, match=key):
        _validate_config(cfg)


def test_the_live_fold_cap_may_reach_the_absolute_ceiling():
    """``cold_fold_max_rows x (1 + max_retries)`` at the ceiling is legal."""
    from backend.state import MAX_DECODE_ROWS

    cfg = _cfg()
    cfg["testing"]["max_retries"] = 1
    cfg["metrics"]["cold_fold_max_rows"] = MAX_DECODE_ROWS // 2
    _validate_config(cfg)


def test_the_live_fold_cap_above_the_absolute_ceiling_is_rejected():
    """A document that can encode an unreadable chunk is refused at load."""
    from backend.state import MAX_DECODE_ROWS

    cfg = _cfg()
    cfg["testing"]["max_retries"] = 1
    cfg["metrics"]["cold_fold_max_rows"] = MAX_DECODE_ROWS // 2 + 1
    with pytest.raises(ValueError) as excinfo:
        _validate_config(cfg)
    message = str(excinfo.value)
    assert "metrics.cold_fold_max_rows" in message, message
    assert "testing.max_retries" in message, message
    assert f"{MAX_DECODE_ROWS + 2}" in message, message
    assert f"state.MAX_DECODE_ROWS ({MAX_DECODE_ROWS})" in message, message
    assert "Lower metrics.cold_fold_max_rows or testing.max_retries" in message, message


# ── The stored chunk period is durable identity ───────────────────────────
# ``cold_chunks`` identity is (kind, model_key, test_type, period_start);
# ``period_seconds`` is not in the key. Changing the configured period after
# data exists can make a new sub-period share an old chunk's start, and the
# merge then contains rows outside the new period and never verifies - forever
# with ``retention_days: null``. Both the boot and a hot reload refuse it.

STORE_KEY = "Period::model"


def _fold_one_chunk(monkeypatch, *, period: int = 86_400,
                    key: str = STORE_KEY) -> float:
    """Fold one real chunk at ``period`` through the production path."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY, period=period)
    start = float(int((time.time() - 40 * h.DAY) // period) * period)
    h.seed({key: [h.record(start + 60 * i) for i in range(3)]})
    assert h.fold()["chunks"] == 1
    return start


def _chunk_census(path) -> tuple[int, int, int]:
    conn = sqlite3.connect(str(path))
    try:
        return (
            conn.execute("SELECT COUNT(*) FROM cold_chunks").fetchone()[0],
            conn.execute(
                "SELECT COUNT(*) FROM cold_chunks WHERE kind = 'test_result'"
            ).fetchone()[0],
            conn.execute(
                "SELECT MAX(version) FROM schema_migrations").fetchone()[0],
        )
    finally:
        conn.close()


def test_startup_refuses_a_period_change_with_stored_chunks(fresh_db, monkeypatch):
    """A 86400 chunk plus a 3600 candidate refuses before the writer opens."""
    _fold_one_chunk(monkeypatch)
    path = db._db_path
    chunks, kind_chunks, version = _chunk_census(path)
    assert chunks == kind_chunks == 1
    db.close()
    monkeypatch.setattr(st.c, "cold_chunk_period_seconds", 3_600)
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", 30 * h.DAY)

    with pytest.raises(RuntimeError) as excinfo:
        db.init(path)

    message = str(excinfo.value)
    assert "cold_chunks stores 1 chunk(s)" in message, message
    assert "3600s" in message, message
    assert "86400s" in message, message
    assert "Restore the previous period" in message, message
    assert "empty or rebuilt cold tier" in message, message
    assert "remove the database" not in message.lower(), message
    assert db._write_conn is None and db._closed is True

    # The refusal is a pre-writer boot failure: schema, ledger, and data stay
    # exactly as they were and the file is not rewritten.
    assert _chunk_census(path) == (chunks, kind_chunks, version)


def test_a_period_refusal_precedes_migrations(fresh_db, monkeypatch):
    """A config typo must not advance the schema ledger before refusing.

    The period guard reads only durable chunk metadata, so it runs right after
    ``SCHEMA_SQL`` and before ``run_migrations``. A refusal at deploy time then
    leaves the previous image's schema untouched instead of requiring the
    database pair to roll back across a recorded migration.
    """
    from backend import migrations

    _fold_one_chunk(monkeypatch)
    path = db._db_path
    db.close()
    monkeypatch.setattr(st.c, "cold_chunk_period_seconds", 3_600)

    calls = []
    real = migrations.run_migrations

    def spy(conn):
        calls.append(True)
        return real(conn)

    monkeypatch.setattr(migrations, "run_migrations", spy)

    with pytest.raises(RuntimeError, match="stored chunk identity"):
        db.init(path)

    assert calls == [], "migrations ran before the period guard refused"


def test_a_chunk_with_bounds_outside_its_period_boots_as_advisory(
    fresh_db, monkeypatch,
):
    """A metadata bound outside its period is advisory, never a boot refusal.

    The pre-guard merge that wrote rows outside a chunk's period left a
    readable payload behind; refusing the whole store on that metadata turned
    an intact database into a service that could not start. The one bound
    contract classifies the bound UNKNOWN, boot decodes and reports it, and
    the readers serve the payload (round-33 S2-33-02 / S8-N1).
    """
    start = _fold_one_chunk(monkeypatch)
    path = db._db_path
    db.close()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "UPDATE cold_chunks SET max_ts = period_start + period_seconds + 1")
        conn.commit()
    finally:
        conn.close()

    db.init(path)

    assert db._write_conn is not None
    assert db._closed is False
    rows = db.get_model_history(STORE_KEY, 10)
    assert len(rows) == 3, rows
    assert db.query_time_range(STORE_KEY, "benchmark", start - 3600) == (
        start, start + 120)


def test_a_mixed_period_store_offers_the_rebuild_remedy(fresh_db, monkeypatch):
    """One configured value cannot equal two stored periods.

    Telling the operator to "restore the previous period (3600s, 86400s)" is
    not actionable; the only executable path for a mixed store is restoring the
    pre-upgrade database or rebuilding the cold tier.
    """
    _fold_one_chunk(monkeypatch)  # 86400
    start = float(int((time.time() - 38 * h.DAY) // 3_600) * 3_600)
    h.configure(monkeypatch, window=30 * h.DAY, period=3_600)
    h.seed({STORE_KEY: [h.record(start + 60, test_type="health", ttft_ms=1.0)]})
    assert h.fold()["chunks"] == 1

    path = db._db_path
    db.close()
    monkeypatch.setattr(st.c, "cold_chunk_period_seconds", 86_400)

    with pytest.raises(RuntimeError) as excinfo:
        db.init(path)

    message = str(excinfo.value)
    assert "3600s" in message and "86400s" in message, message
    assert "mixes periods" in message, message
    assert "Restore the previous period (" not in message, message


def test_startup_accepts_a_matching_period(fresh_db, monkeypatch):
    _fold_one_chunk(monkeypatch)
    path = db._db_path
    db.close()
    monkeypatch.setattr(st.c, "cold_chunk_period_seconds", 86_400)

    db.init(path)

    assert db._write_conn is not None
    assert db._closed is False
    assert db.max_cold_chunk_row_count() > 0


def test_startup_accepts_an_empty_store_under_any_period(fresh_db, monkeypatch):
    path = db._db_path
    db.close()
    monkeypatch.setattr(st.c, "cold_chunk_period_seconds", 3_600)
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", 30 * h.DAY)

    db.init(path)

    assert db._write_conn is not None
    assert db.max_cold_chunk_row_count() == 0


def test_a_period_change_is_refused_even_while_folding_is_disabled(
    fresh_db, monkeypatch,
):
    """The stored period is durable identity, not a folding-mode preference.

    Skipping the check when folding is disabled let a boot accept a store
    folded under a different period, and a later hot reload that enables
    folding would then fold new periods beside the stored ones - a mixed store
    the merge writer can never resolve. The boot check compares the document
    with the store unconditionally.
    """
    _fold_one_chunk(monkeypatch)
    path = db._db_path
    db.close()
    monkeypatch.setattr(st.c, "cold_chunk_period_seconds", 3_600)
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)

    with pytest.raises(RuntimeError) as excinfo:
        db.init(path)

    message = str(excinfo.value)
    assert "86400s" in message and "3600s" in message, message
    assert "fixed for the process lifetime" in message, message
    assert db._write_conn is None
