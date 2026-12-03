"""A stored out-of-bound price is dropped at load, not only at ingestion.

``extract_model_info`` has applied the canonical price bound since the
per-million fix, but the bound was an ingestion-only rule. Two Umans rows were
written before that fix and their models have since left the provider's
listing, so no refetch will ever overwrite them; the live deployment served
``input_price 1,400,000 / output_price 4,400,000`` for
``Umans::umans-glm-5.2`` from ``/api/model-info``.

``db.load_all_model_info()`` is the single loader behind ``model_info_cache``
(and therefore ``stats.build_model_info_detail``), so it is the read choke
point: a value the ingestion contract rejects is dropped from the loaded dict
and named in one WARNING per model. A hot code deploy never re-runs the
lifespan, so ``build_model_info_detail()`` applies the same owner at the
serving projection (once per model and field, never per request). Migration v41
repairs the durable row, and every layer reads the same bound from
``backend.model_info``.
"""
import logging
import sqlite3

import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture
from _registry_fixtures import register_models

from backend import migrations, model_info, stats
from backend import state as st

LOG = logging.getLogger("modelwatcher")

# The two rows the production database still holds.
UMANS_GLM = "Umans::umans-glm-5.2"
UMANS_KIMI = "Umans::umans-kimi-k2.7"


def _seed(db, key: str, **fields) -> None:
    """Write a row exactly as a pre-fix ingestion would have stored it."""
    provider, model_id = key.split("::", 1)
    db.update_model_info(
        key,
        {"provider": provider, "model_id": model_id, **fields},
        overwrite=True,
    )


def _publish(db, key: str):
    """Populate the cache from the loader, exactly as startup does."""
    register_models(key)
    st.model_info_cache.clear()
    st.model_info_cache.update(db.load_all_model_info())
    return stats.build_model_info_detail(key)


def _warnings(caplog):
    return [
        record for record in caplog.records
        if record.name == LOG.name and record.levelno == logging.WARNING
    ]


# ── Read path: the loader drops a stored price the contract rejects ────────


@pytest.mark.parametrize(
    "key, prices",
    [
        (UMANS_GLM, {"input_price": 1_400_000, "output_price": 4_400_000}),
        (UMANS_KIMI, {"input_price": 950_000, "output_price": 4_000_000}),
    ],
    ids=["umans-glm-5.2", "umans-kimi-k2.7"],
)
def test_a_stored_out_of_bound_price_is_not_loaded_or_published(
    fresh_db, key, prices
):
    """The two live rows: the API must publish neither price."""
    _seed(fresh_db, key, context_window=200_000, **prices)

    loaded = fresh_db.load_all_model_info()[key]
    for field in prices:
        assert field not in loaded, loaded
    assert loaded["context_window"] == 200_000, loaded

    detail = _publish(fresh_db, key)
    for field in prices:
        assert field not in detail, detail


@pytest.mark.parametrize("value", [10_000, 9_999.5, 0.0],
                         ids=["at-ceiling", "just-below", "legitimate-zero"])
def test_a_price_inside_the_bound_is_kept(fresh_db, value):
    _seed(fresh_db, "Bounds::kept", input_price=value)

    loaded = fresh_db.load_all_model_info()["Bounds::kept"]
    assert loaded["input_price"] == value, loaded
    assert _publish(fresh_db, "Bounds::kept")["input_price"] == value


def test_the_loader_logs_one_warning_per_model_without_a_traceback(
    fresh_db, caplog
):
    """One line, naming the row and the dropped fields - no traceback."""
    _seed(fresh_db, UMANS_KIMI,
          input_price=950_000, output_price=4_000_000, context_window=200_000)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        fresh_db.load_all_model_info()

    records = _warnings(caplog)
    assert len(records) == 1, [r.getMessage() for r in records]
    message = records[0].getMessage()
    assert UMANS_KIMI in message, message
    assert "input_price" in message and "950000" in message, message
    assert "output_price" in message and "4000000" in message, message
    assert records[0].exc_info is None
    assert records[0].exc_text is None


def test_a_non_price_field_outside_its_own_bound_is_untouched(fresh_db):
    """The repair is a price rule: a context window is not a price."""
    _seed(fresh_db, "Bounds::context", input_price=1_400_000,
          context_window=200_000_000)

    loaded = fresh_db.load_all_model_info()["Bounds::context"]
    assert "input_price" not in loaded, loaded
    assert loaded["context_window"] == 200_000_000, loaded

    _drop_v41_and_run(fresh_db)
    row = _row(fresh_db, "Bounds::context")
    assert row["input_price"] is None, row
    assert row["context_window"] == 200_000_000, row


# ── Serving projection: a warm cache cannot publish a rejected price ───────
#
# `model_info_cache` is filled once by the loader at process start. A hot code
# deploy (WatchFiles) does not re-run the lifespan, and v41 runs only on the
# next process start, so a cache populated before the bound existed keeps the
# value with only the loader guard. `build_model_info_detail()` applies the same
# owner after the declaration overlay, once per model and field.


WARM = "Umans::warm-cache"


@pytest.fixture(autouse=True)
def _fresh_served_price_warnings():
    """Clear the projection's per-process report memo before each test."""
    reported = getattr(model_info, "_served_price_warnings", None)
    if reported is not None:
        reported.clear()
    yield
    if reported is not None:
        reported.clear()


def _seed_cache(**fields):
    register_models(WARM)
    st.model_info_cache[WARM] = {"display_name": "warm-cache", **fields}


def test_a_warm_cache_entry_cannot_publish_an_out_of_bound_price():
    _seed_cache(input_price=1_400_000, output_price=0.5, context_window=1000)

    detail = stats.build_model_info_detail(WARM)

    assert "input_price" not in detail, detail
    assert detail["output_price"] == 0.5, detail
    assert detail["context_window"] == 1000, detail


def test_an_in_bound_price_in_a_warm_cache_is_served():
    _seed_cache(input_price=10_000, output_price=9_999.5, cache_price=0.0)

    detail = stats.build_model_info_detail(WARM)

    assert detail["input_price"] == 10_000, detail
    assert detail["output_price"] == 9_999.5, detail
    assert detail["cache_price"] == 0.0, detail


def test_the_projection_warns_once_per_model_and_field(caplog):
    _seed_cache(input_price=1_400_000)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        for _ in range(3):
            assert "input_price" not in stats.build_model_info_detail(WARM)

        st.model_info_cache[WARM]["output_price"] = 4_400_000
        for _ in range(2):
            detail = stats.build_model_info_detail(WARM)
            assert "output_price" not in detail, detail
            assert "input_price" not in detail, detail

    records = _warnings(caplog)
    messages = [record.getMessage() for record in records]
    assert len(records) == 2, messages
    assert WARM in messages[0] and "input_price" in messages[0], messages[0]
    assert "output_price" not in messages[0], messages[0]
    assert WARM in messages[1] and "output_price" in messages[1], messages[1]
    assert "input_price" not in messages[1], messages[1]
    assert all(r.exc_info is None and r.exc_text is None for r in records)


# ── v41: the durable repair ────────────────────────────────────────────────


def _drop_v41_and_run(db) -> None:
    conn = sqlite3.connect(db._db_path)
    try:
        conn.execute("DELETE FROM schema_migrations WHERE version = 41")
        conn.commit()
        migrations.run_migrations(conn)
    finally:
        conn.close()


def _row(db, key: str) -> dict:
    conn = sqlite3.connect(db._db_path)
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute(
            "SELECT * FROM model_info WHERE model_key = ?", (key,)
        ).fetchone())
    finally:
        conn.close()


def test_v41_nulls_only_the_out_of_bound_price_columns(fresh_db):
    """Seeded rows: the bad prices go NULL, everything else is byte-identical."""
    _seed(fresh_db, "Bounds::bad",
          input_price=1_400_000, output_price=4_400_000, cache_price=0.2,
          reasoning_price=-1.0, image_price=10_000,
          context_window=200_000_000)
    _seed(fresh_db, "Bounds::good",
          input_price=10_000, output_price=9_999.5, cache_price=0.0,
          reasoning_price=1.5, image_price=0.25, context_window=200_000)
    good_before = _row(fresh_db, "Bounds::good")

    _drop_v41_and_run(fresh_db)

    bad = _row(fresh_db, "Bounds::bad")
    assert bad["input_price"] is None, bad
    assert bad["output_price"] is None, bad
    assert bad["reasoning_price"] is None, bad
    assert bad["cache_price"] == 0.2, bad
    assert bad["image_price"] == 10_000, bad
    assert bad["context_window"] == 200_000_000, bad
    assert _row(fresh_db, "Bounds::good") == good_before


def test_v41_is_a_no_op_when_run_twice(fresh_db):
    _seed(fresh_db, "Bounds::bad", input_price=1_400_000,
          output_price=4_400_000, context_window=200_000)
    _seed(fresh_db, "Bounds::good", input_price=10_000, cache_price=0.0)

    _drop_v41_and_run(fresh_db)
    after_first = [_row(fresh_db, key) for key in ("Bounds::bad", "Bounds::good")]

    conn = sqlite3.connect(fresh_db._db_path)
    try:
        migrations.run_migrations(conn)          # ledger already records v41
        conn.execute("DELETE FROM schema_migrations WHERE version = 41")
        conn.commit()
        migrations.run_migrations(conn)          # forced re-run of the DML
    finally:
        conn.close()
    after_second = [_row(fresh_db, key) for key in ("Bounds::bad", "Bounds::good")]

    assert after_second == after_first


def test_a_fresh_empty_database_applies_v41_and_boots(tmp_path):
    from backend import db

    path = tmp_path / "fresh-empty.db"
    db.init(path)
    try:
        versions = {
            row[0] for row in db._write_conn.execute(
                "SELECT version FROM schema_migrations").fetchall()
        }
        assert 41 in versions, sorted(versions)
        assert db._write_conn.execute(
            "SELECT COUNT(*) FROM model_info").fetchone()[0] == 0
    finally:
        db.close()

    db.init(path)                                # a second boot is a no-op
    try:
        assert 41 in {
            row[0] for row in db._write_conn.execute(
                "SELECT version FROM schema_migrations").fetchall()
        }
    finally:
        db.close()


def test_the_price_contract_is_derived_from_the_one_numeric_table():
    """Both layers read ``_CANONICAL_NUMERIC_BOUNDS``; no literal is restated."""
    expected = {
        key for key in model_info._CANONICAL_NUMERIC_BOUNDS
        if key.endswith("_price")
    }
    published = {key for key, _, _ in model_info.PRICE_BOUNDS}
    assert published == expected
    for key, low, high in model_info.PRICE_BOUNDS:
        assert (low, high) == model_info._CANONICAL_NUMERIC_BOUNDS[key]


def test_every_price_like_model_info_field_joins_the_bound_table():
    """A future ``*_price`` column must not bypass ingestion and load bounds.

    ``PRICE_FIELDS`` is derived from ``_CANONICAL_NUMERIC_BOUNDS``, so adding a
    price column only to ``state.MODEL_INFO_FIELDS`` (and the schema) would
    leave it unbounded on every path while this suite stayed green. The
    declared vocabulary is the owner of "this is a price column", so it and the
    bound table must name exactly the same fields.
    """
    declared = {field for field in st.MODEL_INFO_FIELDS if field.endswith("_price")}
    bounded = {
        key for key in model_info._CANONICAL_NUMERIC_BOUNDS
        if key.endswith("_price")
    }
    assert declared == bounded, (
        "price columns without a bound: "
        f"{sorted(declared - bounded)}; bounds without a column: "
        f"{sorted(bounded - declared)}"
    )
