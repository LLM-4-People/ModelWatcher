"""Archived records publish one shape on both transports.

Pre-fix behaviour, measured on the live REST payload for
``RunInfra::glm-5-3-flash``: ``build_summary_response()`` dropped only
``degraded`` from an archived model's ``last_test``, so ``degraded_reason`` and
``critical_metrics`` still shipped, and ``scheduler._broadcast_result()`` had no
equivalent scrub at all. A card renders that group as a "Degraded" badge, a
badge tooltip and the accessible card description, so an archived model
advertised a retained degradation next to its Archived badge.

An archived model is a retained *historical record*: the measurements stay (the
modal metric grid reads ``last_test``) and history rows stay raw measurements,
but the degradation presentation group is gone and both transports agree.
"""
import asyncio
import time

from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

import backend.scheduler as sch
import backend.state as st
import backend.stats as stats
from backend import db
from backend.metrics import make_cache_entry
from backend.stats import build_history_response, build_summary_response

KEY_ARCHIVED = "Archive::retained"
KEY_LIVE = "Archive::live"

PRESENTATION_KEYS = ("degraded", "degraded_reason", "critical_metrics")

DEGRADED_LAST_TEST = {
    "test_type": "benchmark",
    "available": True,
    "success": True,
    "degraded": True,
    "degraded_reason": "critical_tier",
    "critical_metrics": ["stall_count", "tps"],
    "tps": 24.5,
    "ttft_ms": 1234.0,
    "raw_p99_itl_ms": 1637.0,
}


def _archived_entry() -> dict:
    return make_cache_entry(
        status="degraded",
        degraded_source="benchmark",
        degraded_since=1234.0,
        last_test=dict(DEGRADED_LAST_TEST),
        last_benchmark_epoch=1799990000.0,
        first_ts_epoch=1799980000.0,
        total_tests=1,
        total_success=1,
    )


def _install(monkeypatch, key: str, archived_by: str | None) -> dict:
    entry = _archived_entry()
    monkeypatch.setattr(st, "model_cache", {key: entry})
    monkeypatch.setattr(st, "_archived_model_keys", {} if archived_by is None else {key: archived_by})
    return entry


def _capture_broadcast(monkeypatch) -> list[dict]:
    sent: list[dict] = []

    async def fake_broadcast(msg, *args, **kwargs):
        sent.append(msg)

    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_broadcast)
    return sent


def test_the_drop_owner_matches_the_contract():
    """One declaration of the presentation group, and this file pins it."""
    assert frozenset(PRESENTATION_KEYS) == stats.ARCHIVED_LAST_TEST_DROP


def test_the_client_projection_matches_the_server_drop_set():
    """``frontend/js/state.js`` must drop exactly the server's presentation set.

    The JS copy is load-bearing: ``applyArchivedProjection`` runs for a late
    ``result``/``result_batch`` and the archive event. Without this pin a new
    server presentation key leaves a client-projected archived card carrying
    what the REST shape drops.
    """
    import re

    from _frontend_harness import _read

    source = _read("state.js")
    match = re.search(r"const ARCHIVED_CARD_DROP = \[(.*?)\];", source, re.DOTALL)
    assert match, "frontend/js/state.js no longer declares ARCHIVED_CARD_DROP"
    client = frozenset(re.findall(r"'([^']+)'", match.group(1)))
    assert client == stats.ARCHIVED_LAST_TEST_DROP, (
        "the client archived drop set differs from stats.ARCHIVED_LAST_TEST_DROP: "
        f"client={sorted(client)} server={sorted(stats.ARCHIVED_LAST_TEST_DROP)}"
    )


# ── REST collection: measurements yes, presentation no ──────────────────────


def test_archived_summary_ships_measurements_without_presentation(monkeypatch):
    """The measured live leak: degraded_reason/critical_metrics on an archived last_test."""
    _install(monkeypatch, KEY_ARCHIVED, "auto")

    body = build_summary_response()[KEY_ARCHIVED]

    assert body["status"] == "unknown"
    assert body["archived"] is True
    assert body["archived_by"] == "auto"
    last_test = body["last_test"]
    for key in PRESENTATION_KEYS:
        assert key not in last_test, (key, last_test)
    # The modal metric grid reads last_test: every measurement survives.
    assert last_test["tps"] == 24.5
    assert last_test["ttft_ms"] == 1234.0
    assert last_test["raw_p99_itl_ms"] == 1637.0


def test_live_summary_keeps_the_degradation_presentation(monkeypatch):
    """The scrub is scoped to archived entries, not applied globally."""
    _install(monkeypatch, KEY_LIVE, None)

    body = build_summary_response()[KEY_LIVE]

    assert body["status"] == "degraded"
    assert "archived" not in body
    last_test = body["last_test"]
    assert last_test["degraded"] is True
    assert last_test["degraded_reason"] == "critical_tier"
    assert last_test["critical_metrics"] == ["stall_count", "tps"]
    assert body["degraded_source"] == "benchmark"


def test_archived_summary_ships_no_card_buckets(monkeypatch):
    """The archived card has no live series by rule, not by absence of data."""
    calls: list[str] = []

    def fake_card_buckets(entry):
        calls.append("called")
        return {"speed": []}

    monkeypatch.setattr(stats, "cached_card_buckets", fake_card_buckets)
    entry = _install(monkeypatch, KEY_ARCHIVED, "auto")
    st.model_cache[KEY_LIVE] = entry

    body = build_summary_response(include_card_buckets=True)

    assert "card_buckets" not in body[KEY_ARCHIVED]
    assert body[KEY_LIVE]["card_buckets"] == {"speed": []}
    assert len(calls) == 1, "card buckets were computed for the archived entry"


# ── WS result envelopes ship the same record ────────────────────────────────


def test_archived_ws_result_envelope_ships_the_rest_record(monkeypatch):
    """REST and WS must publish one last_test shape for one model."""
    _install(monkeypatch, KEY_ARCHIVED, "auto")
    monkeypatch.setattr(sch, "broadcast_batcher", None)
    sent = _capture_broadcast(monkeypatch)

    asyncio.run(sch._broadcast_result(KEY_ARCHIVED, dict(DEGRADED_LAST_TEST), None))

    msg = sent[0]
    assert msg["status"] == "unknown"
    assert msg["archived"] is True
    assert msg["archived_by"] == "auto"
    assert "degraded_source" not in msg
    assert "degraded_since" not in msg
    record = msg["record"]
    for key in PRESENTATION_KEYS:
        assert key not in record, (key, record)
    assert record["tps"] == 24.5
    assert record["ttft_ms"] == 1234.0
    assert record == build_summary_response()[KEY_ARCHIVED]["last_test"]


def test_archived_retry_envelope_uses_the_same_record_shape(monkeypatch):
    """The retry path is the same choke point, so it cannot drift."""
    _install(monkeypatch, KEY_ARCHIVED, "manual")
    monkeypatch.setattr(sch, "broadcast_batcher", None)
    sent = _capture_broadcast(monkeypatch)
    retry = dict(DEGRADED_LAST_TEST, retry_attempt=1, retry_total=3)

    asyncio.run(sch._broadcast_result(KEY_ARCHIVED, retry, None))

    record = sent[0]["record"]
    for key in PRESENTATION_KEYS:
        assert key not in record, (key, record)
    assert record["tps"] == 24.5


def test_archived_result_batch_entry_reuses_the_projected_record(monkeypatch):
    """result_batch ships the same message objects, so one scrub covers both."""
    _install(monkeypatch, KEY_ARCHIVED, "auto")
    sent = _capture_broadcast(monkeypatch)
    batcher = sch.BroadcastBatcher(flush_interval=3600)
    monkeypatch.setattr(sch, "broadcast_batcher", batcher)

    async def scenario():
        await sch._broadcast_result(KEY_ARCHIVED, dict(DEGRADED_LAST_TEST), None)
        await batcher.flush()

    asyncio.run(scenario())

    batch = sent[0]
    assert batch["type"] == "result_batch"
    msg = batch["results"][KEY_ARCHIVED]
    assert msg["status"] == "unknown"
    assert msg["archived"] is True
    for key in PRESENTATION_KEYS:
        assert key not in msg["record"], (key, msg["record"])


def test_live_ws_result_envelope_keeps_the_degradation(monkeypatch):
    """A reachable model's live update still carries its degradation reason."""
    _install(monkeypatch, KEY_LIVE, None)
    monkeypatch.setattr(sch, "broadcast_batcher", None)
    sent = _capture_broadcast(monkeypatch)

    asyncio.run(sch._broadcast_result(KEY_LIVE, dict(DEGRADED_LAST_TEST), None))

    msg = sent[0]
    assert msg["status"] == "degraded"
    assert "archived" not in msg
    assert msg["record"]["degraded"] is True
    assert msg["record"]["degraded_reason"] == "critical_tier"


# ── History rows are measurements, not presentation ─────────────────────────


def test_history_rows_keep_the_raw_degraded_measurement(fresh_db, monkeypatch):
    """Retained history is the record of what happened; it is never projected."""
    now = time.time()
    insert = dict(
        DEGRADED_LAST_TEST,
        ts_epoch=now,
        timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        provider="Archive",
    )
    db.insert_result(KEY_ARCHIVED, insert)
    db.commit()
    _install(monkeypatch, KEY_ARCHIVED, "auto")

    body = build_history_response(KEY_ARCHIVED, None, 5, "benchmark")

    assert body["status"] == "unknown"
    assert body["archived"] is True
    assert body["history"], "the retained measurement is missing"
    row = body["history"][0]
    assert row["degraded"] is True
    assert row["degraded_reason"] == "critical_tier"
    assert row["critical_metrics"] == ["stall_count", "tps"]
    assert row["tps"] == 24.5


def test_history_envelope_names_the_provider_for_a_model_with_no_rows(fresh_db, monkeypatch):
    """The envelope's provider is the model key's, not the page's.

    Pre-fix, ``provider`` was captured from the first row, so a registered model
    whose requested test type had no rows yet answered ``provider: null`` — the
    key (``Archive::live``) already said which provider it belongs to.
    """
    _install(monkeypatch, KEY_LIVE, None)

    body = build_history_response(KEY_LIVE, None, 5, "benchmark")

    assert body["history"] == []
    assert body["provider"] == "Archive"

