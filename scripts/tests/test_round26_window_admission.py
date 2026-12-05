"""Round-26 A8-P1 + round-27 A2: whole-window read admission.

``state.MAX_WINDOW_ROWS`` bounds the rows one chart/history window may
aggregate, not the memory that window holds. One 250k-row Max chart measured
~71 MB (mostly the 64 MB decoded-chunk cache plus the per-request temp-table
build); ten concurrent unauthenticated ``/api/metrics`` reads reached ~505 MB
RSS against the 512 MB compose limit. The global connection limiter (10000) and
the default executor's thread count are not memory bounds.

The fix is a route-level admission gate owned by ``routes._run_window_read``:
at most ``state.WINDOW_READ_CONCURRENCY`` page-less reads run at once, a waiter
answers the shared 503 after ``state.WINDOW_READ_WAIT_SECONDS``, and the slot is
held across the builder call and the response serialization. Round 32 sets the
gate to one and derives the container reserve from it: two concurrent legal
charts measured ~173 MiB and a same-database accepted-max process peaked at
597.5 MiB against the 512 MiB container.

Admission follows the **read shape**, not the request label. A chart is wide
when ``stats.plan_chart_read`` resolves a window ``recent_history`` does not
cover (the page-less ``db.chart_read``) or when it is the SQL-only health view;
a ``type=history`` page is wide when its sort is outside the timeline cursor
order (``db.history_sort_is_wide``). Detail only shapes the response, so a
``type=card`` chart with an old ``since`` is admitted exactly like a modal,
while a modal range covered by ``recent_history`` is a RAM read and takes no
slot.

These cases pin the contract without seeding 250k rows: the chart/history
builders are replaced with parked stubs, so the test observes admission only.
``test_chart_read_plan.py`` owns the builder-level proof that the plan's
``wide`` matches the scope each shape actually opens.
"""
from __future__ import annotations

import asyncio
import threading
import time

import pytest
from fastapi.testclient import TestClient

import backend.routes as routes
import backend.state as st
from backend.main import app
from backend.metrics import make_cache_entry

MODEL = "P::m"
WIDE_PARAMS = {"model": MODEL, "type": "modal"}
NOW = time.time()
WINDOW = 2 * 86_400.0
# The oldest record is inside the configured window, exactly what the live
# trim and the startup loader can produce; the default card range is that
# record (RAM-covered), while the modal default (first_ts_epoch, a day older)
# is not.
RECENT_HISTORY = [
    {"ts_epoch": NOW - WINDOW + 60.0, "test_type": "benchmark",
     "available": True, "success": True},
    {"ts_epoch": NOW - 3600.0, "test_type": "benchmark",
     "available": True, "success": True},
    {"ts_epoch": NOW - 1800.0, "test_type": "benchmark",
     "available": True, "success": True},
]
OLD_SINCE = NOW - 3 * 86_400.0      # before the oldest recent record
COVERED_SINCE = NOW - 3500.0      # inside the recent window


class _ParkedBuilders:
    """Chart/history stubs that park the first wide chart build.

    The stub reads the route's plan argument, so parking keyed on ``plan.wide``
    proves the route admitted by the read shape, not by ``detail``. Only the
    first ``WINDOW_READ_CONCURRENCY`` wide call parks; a call that should have
    been refused but leaked through answers immediately, so a broken gate fails
    the assertion instead of hanging the test.
    """

    def __init__(self):
        self.release = threading.Event()
        self._lock = threading.Lock()
        self.wide_entered = 0
        self.two_entered = threading.Event()
        self.chart_calls: list[tuple[str, str, bool]] = []
        self.history_calls: list[str | None] = []

    def chart(self, model_key, since, buckets, detail, test_type, view, until,
              plan=None):
        assert plan is not None, "the route must pass its chart plan"
        self.chart_calls.append((detail, test_type, bool(plan.wide)))
        if not plan.wide:
            return {"model_key": model_key, "buckets": []}
        with self._lock:
            self.wide_entered += 1
            park = self.wide_entered <= st.WINDOW_READ_CONCURRENCY
            if self.wide_entered >= st.WINDOW_READ_CONCURRENCY:
                self.two_entered.set()
        if not park:
            return {"model_key": model_key, "buckets": [], "leaked": True}
        if not self.release.wait(10):
            raise AssertionError("parked chart builder was never released")
        return {"model_key": model_key, "buckets": [], "wide": True}

    def history(self, model_key, before, limit, test_type, since, until, sort,
                before_id):
        self.history_calls.append(sort)
        return {"model_key": model_key, "has_more": False, "history": []}


@pytest.fixture(autouse=True)
def fresh_gate(monkeypatch):
    """A per-test semaphore instance.

    The production gate binds to the single serving loop. ``asyncio.Semaphore``
    permanently binds to the first loop that makes it wait (Python 3.13's
    loop-bound mixin), and each context-managed ``TestClient`` runs its own
    loop, so a test that queues a waiter would bind the process-wide instance
    to a loop that no longer exists. Replacing the module global keeps every
    test on its own loop while exercising the same route code.
    """
    monkeypatch.setattr(
        routes, "_window_reads", asyncio.Semaphore(st.WINDOW_READ_CONCURRENCY))


@pytest.fixture
def client():
    # A shared context-managed client runs every request on ONE portal/event
    # loop, so concurrent TestClient calls share the process-wide semaphore
    # exactly as concurrent requests share it in production.
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def seeded_model():
    # A covered recent window plus an older first_ts_epoch: the default card
    # range is RAM, while an explicit old `since` (and the modal default) is
    # not covered.
    st.model_cache[MODEL] = make_cache_entry(
        first_ts_epoch=NOW - 3 * 86_400.0,
        recent_history=[dict(row) for row in RECENT_HISTORY],
    )


@pytest.fixture
def builders():
    parked = _ParkedBuilders()
    try:
        yield parked
    finally:
        # Never leave an executor thread parked if an assertion fails early.
        parked.release.set()


def _install(monkeypatch, parked: _ParkedBuilders) -> None:
    monkeypatch.setattr(routes, "build_chart_response", parked.chart)
    monkeypatch.setattr(routes, "build_history_response", parked.history)


def _start(client, params, results, name):
    def run():
        results[name] = client.get("/api/metrics", params=params)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _joined(thread, results, name):
    thread.join(10)
    assert not thread.is_alive(), f"{name} request never finished"
    response = results[name]
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response


def _assert_busy(response):
    assert response.status_code == 503, (response.status_code, response.text)
    assert response.json() == {"error": st.WINDOW_READ_BUSY_ERROR}


def test_second_wide_read_answers_the_shared_503_then_capacity_returns(
        monkeypatch, client, seeded_model, builders):
    """One modal builder holds the slot; a second waits and is refused."""
    _install(monkeypatch, builders)
    monkeypatch.setattr(st, "WINDOW_READ_WAIT_SECONDS", 0.2)
    results: dict[str, object] = {}
    first = _start(client, WIDE_PARAMS, results, "first")
    try:
        assert builders.two_entered.wait(5), (
            "the wide request did not enter the builder, so no slot was held")
        busy = client.get("/api/metrics", params=WIDE_PARAMS)
        _assert_busy(busy)
        assert builders.wide_entered == 1, (
            "the refused request must not reach the builder: "
            f"{builders.wide_entered} entries")
    finally:
        builders.release.set()
        _joined(first, results, "first")

    # Capacity is restored: a fresh wide read is admitted (a leaked permit
    # would leave the slot permanently held and answer the same 503).
    later = client.get("/api/metrics", params=WIDE_PARAMS)
    assert later.status_code == 200, later.text
    assert builders.wide_entered == 2


def test_admission_follows_the_read_shape_not_the_request_label(
        monkeypatch, client, seeded_model, builders):
    """RAM-covered and timeline reads bypass the gate; wide shapes are refused.

    Every single-model read now shares one physical worker, so a non-wide read
    cannot *complete* beside a parked wide read. Shape routing is therefore
    observed after the parked read is released: covered modal/card charts and
    timeline history answer 200 and reach the builder with ``wide=False``. A
    second parked wide read then proves the wide shapes (an old-since card, the
    SQL-only health view, and a non-timeline history sort) are refused before
    they reach the builder.
    """
    _install(monkeypatch, builders)
    monkeypatch.setattr(st, "WINDOW_READ_WAIT_SECONDS", 0.2)
    results: dict[str, object] = {}
    first = _start(client, WIDE_PARAMS, results, "first")
    try:
        assert builders.two_entered.wait(5), (
            "the wide request did not enter the builder, so no slot was held")
    finally:
        builders.release.set()
        _joined(first, results, "first")

    covered_modal = client.get("/api/metrics", params={
        "model": MODEL, "type": "modal", "since": COVERED_SINCE})
    assert covered_modal.status_code == 200, covered_modal.text
    assert ("modal", "benchmark", False) in builders.chart_calls

    card = client.get("/api/metrics", params={"model": MODEL, "type": "card"})
    assert card.status_code == 200, card.text
    assert ("card", "benchmark", False) in builders.chart_calls

    timeline = client.get("/api/metrics", params={
        "model": MODEL, "type": "history", "sort": "time"})
    assert timeline.status_code == 200, timeline.text
    assert "time" in builders.history_calls

    # Park a fresh wide read; the wide shapes must be refused by the gate and
    # never dispatched to the shared worker.
    builders.release.clear()
    with builders._lock:
        builders.wide_entered = 0
    builders.two_entered.clear()
    second = _start(client, WIDE_PARAMS, results, "second")
    try:
        assert builders.two_entered.wait(5), (
            "the second wide request did not enter the builder")
        old_card = client.get("/api/metrics", params={
            "model": MODEL, "type": "card", "since": OLD_SINCE})
        _assert_busy(old_card)
        assert ("card", "benchmark", True) not in builders.chart_calls, (
            "a refused old-since card chart must not reach the builder")

        health = client.get("/api/metrics", params={
            "model": MODEL, "type": "modal", "test_type": "health",
            "view": "health", "since": COVERED_SINCE})
        _assert_busy(health)

        wide = client.get("/api/metrics", params={
            "model": MODEL, "type": "history", "sort": "-tps"})
        _assert_busy(wide)
        assert "-tps" not in builders.history_calls, (
            "a refused wide history read must not reach the builder")
    finally:
        builders.release.set()
        _joined(second, results, "second")


def test_a_builder_exception_releases_the_slot(monkeypatch, seeded_model):
    """The ``finally`` release also covers a raising builder."""
    calls = {"count": 0}

    def boom(*args):
        calls["count"] += 1
        raise RuntimeError("builder exploded")

    monkeypatch.setattr(routes, "build_chart_response", boom)
    monkeypatch.setattr(st, "WINDOW_READ_WAIT_SECONDS", 0.2)
    with TestClient(app, raise_server_exceptions=False) as failing_client:
        failed = failing_client.get("/api/metrics", params=WIDE_PARAMS)
        assert failed.status_code == 500, (failed.status_code, failed.text)
        assert calls["count"] == 1

        monkeypatch.setattr(
            routes, "build_chart_response",
            lambda model_key, *args: {"model_key": model_key, "buckets": []})
        admitted = failing_client.get("/api/metrics", params=WIDE_PARAMS)
        assert admitted.status_code == 200, (
            "the raised builder leaked its slot; a later wide read was refused: "
            f"{admitted.status_code} {admitted.text}")


def test_cancelled_waiter_and_cancelled_holder_never_leak_a_permit(
        monkeypatch, seeded_model):
    """Direct helper contract: waiting cancellation and holder cancellation.

    A waiter cancelled before it is granted must take no permit, and a holder
    cancelled while its builder runs must release in ``finally``. Both are
    proven by admitting a fresh read afterwards; a leaked permit would leave
    the gate at zero and answer 503 instead.
    """
    monkeypatch.setattr(st, "WINDOW_READ_WAIT_SECONDS", 0.2)
    sem = routes._window_reads

    async def scenario():
        # (a) Cancelled while waiting for a slot.
        for _ in range(st.WINDOW_READ_CONCURRENCY):
            assert await sem.acquire()
        waiter = asyncio.create_task(routes._run_window_read(lambda: {"ok": True}))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        for _ in range(st.WINDOW_READ_CONCURRENCY):
            sem.release()
        admitted = await routes._run_window_read(lambda: {"ok": True})
        assert admitted.status_code == 200, admitted.body

        # (b) Cancelled after acquisition while the worker thread is in the
        # builder. The single permit is held by the holder itself; a leaked
        # permit would leave the gate at zero and refuse the next read.
        worker_entered = threading.Event()
        worker_release = threading.Event()

        def parked():
            worker_entered.set()
            assert worker_release.wait(10)
            return {"ok": True}

        holder = asyncio.create_task(routes._run_window_read(parked))
        for _ in range(200):
            if worker_entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert worker_entered.is_set(), "the holder never reached its builder"
        holder.cancel()
        with pytest.raises(asyncio.CancelledError):
            await holder
        # The shared model-read worker is physically one thread: let the
        # abandoned builder finish before admitting the next read, then prove
        # the cancelled holder did not leak the semaphore permit.
        worker_release.set()
        await asyncio.sleep(0.05)
        admitted = await routes._run_window_read(lambda: {"ok": True})
        assert admitted.status_code == 200, (
            "a cancelled holder leaked its permit: " f"{admitted.status_code}")

    asyncio.run(scenario())


def test_the_busy_status_is_declared_on_the_metrics_operation():
    """The 503 is a published contract, not an incidental response.

    The status/schema gate inspects codes a handler constructs directly; this
    one is built by the shared helper inside `_run_window_read`, so a deleted
    declaration would otherwise pass every gate.
    """
    responses = app.openapi()["paths"]["/api/metrics"]["get"]["responses"]
    assert "503" in responses, sorted(responses)
    assert responses["503"]["description"] == (
        "Too many whole-window reads in progress")
