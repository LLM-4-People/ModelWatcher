"""Round-27 A2: ``stats.plan_chart_read`` is the one chart admission/read owner.

The route used to admit a chart by its request label (``type == "modal"``),
while ``build_chart_response`` chose the read from the data
(``is_health_view or not history_covers``). A ``type=card&since=<old>`` chart
therefore performed the same page-less whole-window read (``db.chart_read``,
cold metadata plus chunk decode under ``MAX_WINDOW_ROWS``) as a modal without
taking a slot (A2-1), and a modal whose range ``recent_history`` covers was
refused a slot its RAM read did not need (A2-2).

``stats.ChartReadPlan`` is a frozen dataclass: it carries the effective
``since``, the coverage decision, and the frozen ``recent_history`` records,
while ``wide`` is a property derived from the two facts the builder keys its
read on. The route gates on ``plan.wide`` and hands the same plan to the
builder, so the decision and the read cannot disagree. These cases instrument
``db.chart_read`` / ``db.raw_read`` and ``coldstore.decode_chunk`` rather than
route labels, so a future label-based cost model fails here.
"""
from __future__ import annotations

import contextlib
import dataclasses
import threading
import time

import _cold_helpers as h
import orjson
import pytest
from fastapi.testclient import TestClient

import backend.routes as routes
import backend.state as st
from backend import coldstore, db, stats
from backend.main import app
from backend.metrics import make_cache_entry

BASE = 1_700_000_000.0
NOW = BASE + 40 * h.DAY
WINDOW = 3 * h.DAY
PERIOD = 86_400
MODEL = "Plan::m"
OLD_SINCE = BASE + 60.0
COVERED_SINCE = NOW - 25 * 3600.0


def _rows() -> tuple[list[dict], list[dict]]:
    """Ten folded days plus thirty raw hours of benchmarks and health checks."""
    old: list[dict] = []
    ts = BASE + 60.0
    while ts < BASE + 10 * h.DAY:
        old.append(h.record(
            ts,
            tps=40.0 + (ts % 11) * 0.1,
            ttft_ms=90.0 + (ts % 17) * 0.1,
            raw_p99_itl_ms=25.0 + (ts % 13) * 0.1,
            chunk_token_ratio=1.2,
            effective_itl_tail_ratio=1.5,
            stall_count=1,
            consistency_score=80.0,
            speed_score=70.0,
        ))
        ts += 4 * 3600.0
    ts = BASE + 90.0
    while ts < BASE + 10 * h.DAY:
        old.append(h.record(
            ts, test_type="health", ttft_ms=140.0 + (ts % 23) * 0.1))
        ts += 2 * 3600.0
    recent: list[dict] = []
    ts = NOW - 30 * 3600.0
    while ts < NOW - 1800.0:
        recent.append(h.record(
            ts,
            tps=50.0 + (ts % 7) * 0.1,
            ttft_ms=80.0 + (ts % 19) * 0.1,
            raw_p99_itl_ms=20.0 + (ts % 9) * 0.1,
            chunk_token_ratio=1.0,
            effective_itl_tail_ratio=1.2,
            stall_count=0,
            consistency_score=85.0,
            speed_score=75.0,
        ))
        ts += 3600.0
    ts = NOW - 30 * 3600.0 + 900.0
    while ts < NOW - 1800.0:
        recent.append(h.record(
            ts, test_type="health", ttft_ms=130.0 + (ts % 29) * 0.1))
        ts += 1800.0
    return old, recent


def _entry(rows: list[dict], recent: list[dict]) -> dict:
    benchmarks = [r for r in rows if r.get("test_type") == "benchmark"]
    health = [r for r in rows if r.get("test_type") == "health"]
    return make_cache_entry(
        status="online",
        uptime_pct=99.0,
        first_ts_epoch=min(r["ts_epoch"] for r in rows),
        last_benchmark_epoch=max(r["ts_epoch"] for r in benchmarks),
        last_health_epoch=max(r["ts_epoch"] for r in health),
        recent_history=sorted(recent, key=lambda r: r["ts_epoch"]),
        trends={},
        reliability_score=None,
    )


@pytest.fixture
def client(fresh_db, tmp_path, monkeypatch):
    """A TestClient whose startup stays inside ``fresh_db``'s per-test file.

    ``main._startup`` calls ``db.init()`` with ``db.SQLITE_PATH``. Without
    pointing that at the file ``fresh_db`` opened, every route test re-opened
    the session ``MW_DATA_DIR`` database and left ~1,000 ``Plan::m`` rows and
    their folded chunks there; a later bare ``db.init()`` (the startup case in
    ``test_coldstore_fold.py``) then folded them too and counted 6 chunks where
    it asserts 2. One shared portal/event loop still serves every request,
    exactly like the process-wide semaphore it exercises.
    """
    monkeypatch.setattr(db, "SQLITE_PATH", tmp_path / "test.db")
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def fresh_gate(monkeypatch):
    """A per-test semaphore instance (the production one binds to one loop)."""
    import asyncio

    monkeypatch.setattr(
        routes, "_window_reads", asyncio.Semaphore(st.WINDOW_READ_CONCURRENCY))


@pytest.fixture
def served(client, monkeypatch):
    """A served model with folded old history and raw recent rows.

    ``client`` is requested first so the app's startup load runs before the
    entry is installed: seeding a 2023 epoch would otherwise be discarded by
    the wall-clock recent-history loader.
    """
    old, recent = _rows()
    h.configure(monkeypatch, window=WINDOW, period=PERIOD, batch=8, cache_mb=8)
    h.seed({MODEL: old + recent})
    for _ in range(200):
        if not h.fold(NOW)["chunks"]:
            break
    else:  # pragma: no cover - the fold either drains or the fixture fails
        raise AssertionError("the fold never drained")
    st.model_cache[MODEL] = _entry(old + recent, recent)
    coldstore.clear_cache()
    yield MODEL
    coldstore.clear_cache()


class _Probe:
    """Records the read scopes and chunk decodes; optionally parks scopes."""

    def __init__(self, park_first: int = 0):
        self.chart: list[tuple] = []
        self.raw: list[tuple] = []
        self.decodes: list[tuple] = []
        # ``entered`` is set only after every parked scope has finished its
        # cold decode and is waiting to be released, so a test that inspects
        # ``decodes`` while the slots are held sees a stable count.
        self.entered = threading.Event()
        self.release = threading.Event()
        self._park_first = park_first
        self._parked = 0
        self._lock = threading.Lock()

    @property
    def parked(self) -> int:
        return self._parked


def _install_probe(monkeypatch, *, park_first: int = 0) -> _Probe:
    probe = _Probe(park_first)
    real_chart = db.chart_read
    real_raw = db.raw_read
    real_decode = coldstore.decode_chunk_iter

    @contextlib.contextmanager
    def chart_scope(*args, **kwargs):
        with probe._lock:
            probe.chart.append(args)
            park = len(probe.chart) <= probe._park_first
        with real_chart(*args, **kwargs) as read:
            if park:
                with probe._lock:
                    probe._parked += 1
                    if probe._parked >= probe._park_first:
                        probe.entered.set()
                if not probe.release.wait(10):
                    raise AssertionError("parked chart read was never released")
            yield read

    @contextlib.contextmanager
    def raw_scope(*args, **kwargs):
        with probe._lock:
            probe.raw.append(args)
        with real_raw(*args, **kwargs) as read:
            yield read

    def decode(meta, columns):
        with probe._lock:
            probe.decodes.append(
                (meta["model_key"], meta["test_type"], meta["period_start"]))
        return real_decode(meta, columns)

    monkeypatch.setattr(db, "chart_read", chart_scope)
    monkeypatch.setattr(db, "raw_read", raw_scope)
    monkeypatch.setattr(coldstore, "decode_chunk_iter", decode)
    return probe


def _start(client, params, results, name):
    def run():
        results[name] = client.get("/api/metrics", params=params)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _joined(thread, results, name):
    thread.join(15)
    assert not thread.is_alive(), f"{name} request never finished"
    response = results[name]
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response


def _assert_busy(response):
    assert response.status_code == 503, (response.status_code, response.text)
    assert response.json() == {"error": st.WINDOW_READ_BUSY_ERROR}


@pytest.mark.parametrize(
    "detail,since,test_type,view,expected_scope",
    [
        # Card default resolves to the recent_history window: RAM, ungated.
        ("card", None, "benchmark", "speed", "raw"),
        # A modal range inside recent_history is the same RAM read (A2-2).
        ("modal", COVERED_SINCE, "benchmark", "speed", "raw"),
        # Detail is response shape only: an old `since` is the wide read for
        # both details (A2-1).
        ("card", OLD_SINCE, "benchmark", "speed", "chart"),
        ("modal", OLD_SINCE, "benchmark", "speed", "chart"),
        # Health bucketing is SQL-only, so the view is wide even when the
        # window's records are in recent_history (see the next test).
        ("modal", COVERED_SINCE, "health", "health", "chart"),
    ],
)
def test_plan_wide_matches_the_scope_the_builder_opens(
        served, monkeypatch, detail, since, test_type, view, expected_scope):
    plan = stats.plan_chart_read(MODEL, since, None, detail, test_type)
    assert plan is not None
    assert plan.wide is (expected_scope == "chart")
    probe = _install_probe(monkeypatch)
    coldstore.clear_cache()
    body = stats.build_chart_response(
        MODEL, since, 12, detail, test_type, view, plan=plan)
    assert "error" not in body, body
    assert body["buckets"], body
    assert bool(probe.chart) is (expected_scope == "chart"), probe.chart
    assert bool(probe.raw) is (expected_scope == "raw"), probe.raw


def test_the_plan_is_frozen_and_derives_wide_from_the_read_facts():
    """``wide`` cannot be set independently of the facts the builder reads."""
    plan = stats.ChartReadPlan(
        model_key=MODEL,
        since=1.0,
        until=None,
        detail="card",
        test_type="benchmark",
        history_covers=True,
        is_health_view=False,
        records=(),
    )
    assert plan.wide is False
    assert dataclasses.replace(plan, history_covers=False).wide is True
    assert dataclasses.replace(plan, is_health_view=True).wide is True
    with pytest.raises(dataclasses.FrozenInstanceError):
        plan.history_covers = False


def test_the_builder_refuses_a_plan_for_a_different_request(served):
    """The plan is a request contract, not an advisory hint."""
    other = "Plan::other"
    st.model_cache[other] = make_cache_entry()
    plan = stats.plan_chart_read(
        MODEL, COVERED_SINCE, None, "modal", "benchmark")
    assert plan is not None

    with pytest.raises(ValueError, match="different model"):
        stats.build_chart_response(
            other, COVERED_SINCE, 4, "modal", "benchmark", "speed", plan=plan)
    with pytest.raises(ValueError, match="different detail"):
        stats.build_chart_response(
            MODEL, COVERED_SINCE, 4, "card", "benchmark", "speed", plan=plan)
    with pytest.raises(ValueError, match="different test type"):
        stats.build_chart_response(
            MODEL, COVERED_SINCE, 4, "modal", "health", "health", plan=plan)
    with pytest.raises(ValueError, match="different until"):
        stats.build_chart_response(
            MODEL, COVERED_SINCE, 4, "modal", "benchmark", "speed", 123.0,
            plan=plan)

    # The resolved since legitimately differs from the raw argument: the plan
    # owns the window, so a caller passing None still builds the covered range.
    body = stats.build_chart_response(
        MODEL, None, 4, "modal", "benchmark", "speed", plan=plan)
    assert "error" not in body and body["buckets"], body


def test_the_health_view_is_wide_even_when_recent_history_covers_it(
        served, monkeypatch):
    """Health rows are in recent_history, but their bucketing is SQL-only.

    ``query_bucketed_health`` owns the exact availability/degraded rates and
    the marker merge, so no RAM health aggregator exists today. The plan must
    keep the health view wide (and the route must keep admitting it) until such
    a path is designed; pretending it is covered would let a page-less read
    bypass the gate.
    """
    plan = stats.plan_chart_read(
        MODEL, COVERED_SINCE, None, "modal", "health")
    assert plan is not None
    assert plan.history_covers is True, (
        "the recent window is covered; only the SQL-only view keeps it wide")
    assert plan.is_health_view is True
    assert plan.wide is True
    assert plan.records == (), "a health plan aggregates no RAM records"

    probe = _install_probe(monkeypatch)
    coldstore.clear_cache()
    body = stats.build_chart_response(
        MODEL, COVERED_SINCE, 12, "modal", "health", "health")
    assert "error" not in body, body
    assert probe.chart and not probe.raw


def test_a_since_at_the_oldest_recent_record_is_still_covered(served):
    """Coverage is inclusive (`oldest <= since`), not exclusive.

    A `since` exactly equal to the oldest recent_history record is inside the
    RAM window; changing the predicate to `<` would force a wide cold read.
    """
    oldest = st.model_cache[MODEL]["recent_history"][0]["ts_epoch"]
    plan = stats.plan_chart_read(MODEL, oldest, None, "modal", "benchmark")
    assert plan is not None
    assert plan.since == oldest
    assert plan.history_covers is True
    assert plan.wide is False
    assert plan.records, "a covered plan must freeze the recent records"


def test_a_card_old_since_decodes_the_same_chunks_as_a_modal(served, monkeypatch):
    """The card label cannot hide the whole-window cold work."""
    probe = _install_probe(monkeypatch)
    coldstore.clear_cache()
    card = stats.build_chart_response(
        MODEL, OLD_SINCE, 12, "card", "benchmark", "speed")
    assert "error" not in card, card
    card_decodes = list(probe.decodes)
    assert card_decodes, "an old-since card chart must decode folded chunks"

    coldstore.clear_cache()
    probe.decodes.clear()
    modal = stats.build_chart_response(
        MODEL, OLD_SINCE, 12, "modal", "benchmark", "speed")
    assert "error" not in modal, modal
    assert set(probe.decodes) == set(card_decodes)
    assert card["buckets"] and modal["buckets"]


def test_a_card_old_since_is_admitted_like_a_modal(served, client, monkeypatch):
    """One parked wide read refuses a modal AND an old-since card."""
    monkeypatch.setattr(st, "WINDOW_READ_WAIT_SECONDS", 0.3)
    probe = _install_probe(monkeypatch, park_first=1)
    params = {"model": MODEL, "type": "modal", "since": OLD_SINCE}
    results: dict[str, object] = {}
    holders = [_start(client, params, results, "h1")]
    try:
        assert probe.entered.wait(10), "the wide slot was not held"
        assert len(probe.chart) == 1

        second = client.get("/api/metrics", params=params)
        _assert_busy(second)

        card = client.get("/api/metrics", params={
            "model": MODEL, "type": "card", "since": OLD_SINCE})
        _assert_busy(card)
        assert len(probe.chart) == 1, (
            "a refused card chart reached the whole-window builder")
    finally:
        probe.release.set()
        for name, thread in zip(("h1",), holders, strict=True):
            _joined(thread, results, name)


def test_four_concurrent_card_old_since_reads_do_not_oversubscribe(
        served, client, monkeypatch):
    """The one-slot bound holds for the shape that used to bypass it."""
    monkeypatch.setattr(st, "WINDOW_READ_WAIT_SECONDS", 0.3)
    probe = _install_probe(monkeypatch, park_first=1)
    params = {"model": MODEL, "type": "card", "since": OLD_SINCE}
    results: dict[str, object] = {}
    threads = [_start(client, params, results, f"r{index}") for index in range(4)]
    try:
        assert probe.entered.wait(10), "the wide slot was not held"
        # Exactly one request may be admitted; the other three answer the
        # shared 503. Which thread finishes first is not deterministic, so wait
        # for three answers instead of assuming an index order. The holder is
        # still parked, so only the refused answers exist at this point. The
        # wait is a fixed iteration budget, not a wall-clock deadline.
        for _ in range(500):
            if len(results) >= 3:
                break
            time.sleep(0.01)
        else:
            pytest.fail(
                f"{len(results)} requests finished while the slot was held")
        refused = list(results.values())
        assert all(response.status_code == 503 for response in refused), [
            (response.status_code, response.text) for response in refused]
        assert len(probe.chart) == 1, (
            f"{len(probe.chart)} concurrent whole-window reads entered")
    finally:
        probe.release.set()
        for index, thread in enumerate(threads):
            thread.join(15)
            assert not thread.is_alive(), f"r{index} never finished"
    codes = sorted(response.status_code for response in results.values())
    assert codes == [200, 503, 503, 503], [
        (response.status_code, response.text) for response in results.values()]
    # Capacity is restored after the parked reader releases.
    later = client.get("/api/metrics", params={"model": MODEL, "type": "modal",
                                               "since": OLD_SINCE})
    assert later.status_code == 200, later.text


def test_ram_covered_charts_bypass_the_wide_slot(
        served, client, monkeypatch):
    """A covered modal/card is a raw read and never enters the gate (A2-2).

    Every single-model read shares one physical worker, so a not-wide chart
    cannot *complete* beside a parked wide read. Admission is still observable:
    while the wide read holds its slot the SQL-only health view is refused, and
    after release the covered shapes run with the gate spy untouched.
    """
    monkeypatch.setattr(st, "WINDOW_READ_WAIT_SECONDS", 0.3)
    probe = _install_probe(monkeypatch, park_first=1)
    params = {"model": MODEL, "type": "modal", "since": OLD_SINCE}
    results: dict[str, object] = {}
    holders = [_start(client, params, results, "h1")]
    try:
        assert probe.entered.wait(10), "the wide slot was not held"

        # The health view is SQL-only today, so it stays wide and is refused.
        health = client.get("/api/metrics", params={
            "model": MODEL, "type": "modal", "test_type": "health",
            "view": "health", "since": COVERED_SINCE})
        _assert_busy(health)
    finally:
        probe.release.set()
        _joined(holders[0], results, "h1")

    real_window = routes._run_window_read
    window_calls = []

    async def spy(*args, **kwargs):
        window_calls.append(1)
        return await real_window(*args, **kwargs)

    monkeypatch.setattr(routes, "_run_window_read", spy)
    decodes_at_entry = len(probe.decodes)

    # A modal default resolves to first_ts_epoch. When that instant is the
    # oldest recent record the plan is covered even with no `since`, so it is
    # the same RAM read and must not enter the wide-read gate.
    recent = [dict(row) for row in st.model_cache[MODEL]["recent_history"][:2]]
    st.model_cache["Plan::recent"] = make_cache_entry(
        first_ts_epoch=recent[0]["ts_epoch"], recent_history=recent)
    default_modal = client.get("/api/metrics", params={
        "model": "Plan::recent", "type": "modal"})
    assert default_modal.status_code == 200, default_modal.text
    assert len(probe.raw) == 1
    assert len(probe.chart) == 1, (
        "a covered modal default was gated as a wide read")

    covered_modal = client.get("/api/metrics", params={
        "model": MODEL, "type": "modal", "since": COVERED_SINCE})
    assert covered_modal.status_code == 200, covered_modal.text
    assert len(probe.chart) == 1, (
        "the covered modal was gated as a wide read")
    assert len(probe.raw) == 2
    assert len(probe.decodes) == decodes_at_entry, (
        "the covered modal decoded a cold chunk")

    covered_card = client.get("/api/metrics", params={
        "model": MODEL, "type": "card"})
    assert covered_card.status_code == 200, covered_card.text
    assert len(probe.raw) == 3
    assert len(probe.chart) == 1
    assert not window_calls, (
        "a RAM-covered chart entered the wide-read gate")


def test_a_route_until_bound_is_inclusive_and_reaches_the_read(
        served, client, monkeypatch):
    """The route's `until` lands on the read unchanged and includes its instant."""
    probe = _install_probe(monkeypatch)
    recent = st.model_cache[MODEL]["recent_history"]
    last_record = max(r["ts_epoch"] for r in recent)
    last_benchmark = max(
        r["ts_epoch"] for r in recent if r.get("test_type") == "benchmark")
    params = {"model": MODEL, "type": "modal", "since": COVERED_SINCE,
              "view": "consistency"}

    full = client.get("/api/metrics", params=params)
    assert full.status_code == 200, full.text
    at_end = client.get("/api/metrics", params={**params, "until": last_record})
    assert at_end.status_code == 200, at_end.text
    at_benchmark = client.get(
        "/api/metrics", params={**params, "until": last_benchmark})
    assert at_benchmark.status_code == 200, at_benchmark.text
    before_benchmark = client.get(
        "/api/metrics", params={**params, "until": last_benchmark - 0.5})
    assert before_benchmark.status_code == 200, before_benchmark.text

    # The exact bound reached the builder's one read, in request order.
    assert [args[2] for args in probe.raw] == [
        None, last_record, last_benchmark, last_benchmark - 0.5]

    # `until` equal to the newest record includes every record; one half-second
    # earlier drops the boundary benchmark, so the bound is inclusive (`<=`).
    assert at_end.json() == full.json()
    assert at_benchmark.json() != before_benchmark.json()


def test_a_missing_model_answers_404_without_a_slot(client, monkeypatch):
    class _RecordingGate:
        def __init__(self):
            self.acquires = 0
            self.releases = 0

        async def acquire(self):
            self.acquires += 1
            return True

        def release(self):
            self.releases += 1

    gate = _RecordingGate()
    monkeypatch.setattr(routes, "_window_reads", gate)
    response = client.get("/api/metrics", params={
        "model": "Plan::missing", "type": "modal", "since": OLD_SINCE})
    assert response.status_code == 404, response.text
    assert response.json() == {"error": "Model not found"}
    assert gate.acquires == 0, "a missing model took a whole-window slot"


def test_the_builder_uses_the_plan_records_when_recent_history_changes(
        served, monkeypatch):
    """The frozen records tuple, not the live list, owns the RAM build."""
    entry = st.model_cache[MODEL]
    plan = stats.plan_chart_read(MODEL, None, None, "card", "benchmark")
    assert plan is not None
    assert plan.wide is False
    planned_records = plan.records
    assert 0 < len(planned_records) == len(entry["recent_history"])

    probe = _install_probe(monkeypatch)
    coldstore.clear_cache()
    baseline = stats.build_chart_response(
        MODEL, None, 12, "card", "benchmark", "speed", plan=plan)
    assert "error" not in baseline, baseline
    assert baseline["buckets"], baseline
    assert not probe.chart and len(probe.raw) == 1

    # A result write both trims the oldest records from the front and appends a
    # new benchmark at the end while the admitted build is queued. The plan's
    # tuple is the same object; neither change may reach the build.
    appended = dict(entry["recent_history"][-1])
    appended.update({
        "test_type": "benchmark", "ts_epoch": plan.since + 300.0,
        "tps": 999.0, "ttft_ms": 1.0, "available": True, "success": True,
    })
    entry["recent_history"] = [*entry["recent_history"][2:], appended]
    assert plan.records == planned_records, (
        "the plan snapshot must not follow the live list")

    probe.chart.clear()
    probe.raw.clear()
    after = stats.build_chart_response(
        MODEL, None, 12, "card", "benchmark", "speed", plan=plan)
    assert "error" not in after, after
    assert orjson.dumps(after) == orjson.dumps(baseline), (
        "the builder re-read the mutated recent_history instead of the plan")
    assert not probe.chart and len(probe.raw) == 1, (
        "the frozen plan must stay a RAM read after the live list changed")

    # The mutation is observable to a request that plans afresh: the trimmed
    # list no longer covers the original since, so it takes the wide read.
    recomputed = stats.build_chart_response(
        MODEL, plan.since, 12, "card", "benchmark", "speed")
    assert "error" not in recomputed, recomputed
    assert probe.chart, "a fresh plan after the trim must not reuse the snapshot"


def test_the_chart_sql_numeric_guards_derive_from_the_coltypes_owner():
    """S2-3: one column/type owner feeds every chart aggregate guard."""
    from backend import coltypes

    owner = coltypes.numeric_result_columns()
    for field in db._MODAL_METRIC_FIELDS:
        assert field in owner, (
            f"{field} is aggregated without a numeric type owner")
        assert db.numeric_sql_value(field) == (
            f"CASE WHEN typeof({field}) IN ('integer', 'real') THEN {field} END")
    for view in ("speed", "consistency", "scores"):
        for field in db._card_view_fields(view):
            assert field in owner
    assert "ts_epoch" in owner
    assert coltypes.numeric_sql_guard("ts_epoch") == db._TS_EPOCH_GUARD
    assert coltypes.numeric_sql_value("ts_epoch") in db._BUCKET_RATE_COLS
    with pytest.raises(ValueError):
        coltypes.numeric_sql_guard("timestamp")
