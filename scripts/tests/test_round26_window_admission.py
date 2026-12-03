"""Round-26 A8-P1: whole-window read admission (memory is not row-bounded).

``state.MAX_WINDOW_ROWS`` bounds the rows one chart/history window may
aggregate, not the memory that window holds. One 250k-row Max modal chart
measured ~71 MB (mostly the 64 MB decoded-chunk cache plus the per-request
temp-table build); ten concurrent unauthenticated ``/api/metrics`` reads
reached ~505 MB RSS against the 512 MB compose limit. The global connection
limiter (10000) and the default executor's thread count are not memory bounds.

The fix is a route-level admission gate owned by ``routes._run_window_read``:
at most ``state.WINDOW_READ_CONCURRENCY`` page-less reads run at once, a waiter
answers the shared 503 after ``state.WINDOW_READ_WAIT_SECONDS``, and the slot
is held across the builder call and the response serialization. A **wide**
read is a ``type=modal`` chart (every modal build is page-less) or a
``type=history`` page whose sort is outside the timeline cursor order
(``db.history_sort_is_wide``); timeline history pages carry a direction-aware
page budget and card charts are small bucketed aggregates, so neither is
gated.

These cases pin the contract without seeding 250k rows: the builders are
replaced with parked stubs, so the test observes admission only.
"""
from __future__ import annotations

import asyncio
import threading

import pytest
from fastapi.testclient import TestClient

import backend.routes as routes
import backend.state as st
from backend.main import app
from backend.metrics import make_cache_entry

MODEL = "P::m"
WIDE_PARAMS = {"model": MODEL, "type": "modal"}


class _ParkedBuilders:
    """Chart/history stubs that park wide chart builds on an event.

    Modal chart builds increment ``wide_entered`` and block until ``release``
    is set; a card chart (``detail != "modal"``) and every history build answer
    immediately, so a test can prove those shapes are not queued behind the
    gate. Two entries are observable through ``two_entered``.
    """

    def __init__(self):
        self.release = threading.Event()
        self._lock = threading.Lock()
        self.wide_entered = 0
        self.two_entered = threading.Event()
        self.chart_calls: list[str] = []
        self.history_calls: list[str | None] = []

    def chart(self, model_key, since, buckets, detail, test_type, view, until):
        self.chart_calls.append(detail)
        if detail != "modal":
            return {"model_key": model_key, "buckets": []}
        with self._lock:
            self.wide_entered += 1
            if self.wide_entered >= 2:
                self.two_entered.set()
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
    st.model_cache[MODEL] = make_cache_entry()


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


def test_third_wide_read_answers_the_shared_503_then_capacity_returns(
        monkeypatch, client, seeded_model, builders):
    """Two modal builders hold both slots; a third waits and is refused."""
    _install(monkeypatch, builders)
    monkeypatch.setattr(st, "WINDOW_READ_WAIT_SECONDS", 0.2)
    results: dict[str, object] = {}
    first = _start(client, WIDE_PARAMS, results, "first")
    second = _start(client, WIDE_PARAMS, results, "second")
    try:
        assert builders.two_entered.wait(5), (
            "both wide requests did not enter the builder, so no slot was held")
        busy = client.get("/api/metrics", params=WIDE_PARAMS)
        _assert_busy(busy)
        assert builders.wide_entered == 2, (
            "the refused request must not reach the builder: "
            f"{builders.wide_entered} entries")
    finally:
        builders.release.set()
        _joined(first, results, "first")
        _joined(second, results, "second")

    # Capacity is restored: a fresh wide read is admitted (a leaked permit
    # would leave both slots permanently held and answer the same 503).
    later = client.get("/api/metrics", params=WIDE_PARAMS)
    assert later.status_code == 200, later.text
    assert builders.wide_entered == 3


def test_card_and_timeline_history_take_no_slot_wide_history_does(
        monkeypatch, client, seeded_model, builders):
    """Only page-less reads queue; the page-budgeted shapes run beside them."""
    _install(monkeypatch, builders)
    monkeypatch.setattr(st, "WINDOW_READ_WAIT_SECONDS", 0.2)
    results: dict[str, object] = {}
    first = _start(client, WIDE_PARAMS, results, "first")
    second = _start(client, WIDE_PARAMS, results, "second")
    try:
        assert builders.two_entered.wait(5), (
            "both wide requests did not enter the builder, so no slot was held")

        card = client.get("/api/metrics", params={"model": MODEL, "type": "card"})
        assert card.status_code == 200, card.text
        assert "card" in builders.chart_calls

        timeline = client.get("/api/metrics", params={
            "model": MODEL, "type": "history", "sort": "time"})
        assert timeline.status_code == 200, timeline.text
        assert "time" in builders.history_calls

        # A non-timeline history sort has no cursor/page budget: it is wide.
        wide = client.get("/api/metrics", params={
            "model": MODEL, "type": "history", "sort": "-tps"})
        _assert_busy(wide)
        assert "-tps" not in builders.history_calls, (
            "a refused wide history read must not reach the builder")
    finally:
        builders.release.set()
        _joined(first, results, "first")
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
        # builder. The manual acquire below is the other live permit.
        assert await sem.acquire()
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
        admitted = await routes._run_window_read(lambda: {"ok": True})
        assert admitted.status_code == 200, (
            "a cancelled holder leaked its permit: " f"{admitted.status_code}")
        sem.release()
        # Let the abandoned worker finish before the loop shuts down.
        worker_release.set()
        await asyncio.sleep(0.05)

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
