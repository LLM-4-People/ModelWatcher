"""The in-app history must be safe across the loop / worker-thread boundary.

``/api/notifications`` is a sync endpoint, so FastAPI runs
``build_notifications_payload`` in a worker thread while notifications are
recorded on the event loop. Iterating the deque directly raised
``RuntimeError: deque mutated during iteration`` (HTTP 500). The payload must
read one snapshot, and every entry must be fully formed before the append
makes it visible (the split recovery's ``display_type`` used to be written
after ``_record_in_app_history`` returned).

These tests pin the interleaving deterministically: the reader is gated inside
the history loop and the real writer appends + cap-pops while it is parked, so
no sleep decides the race. Each thread join is bounded.
"""
import asyncio
import itertools
import threading

import pytest

from backend import notifications
from backend import state as st
from backend.config import reload_config


@pytest.fixture
def thread_env(monkeypatch):
    """One isolated notification world; delivery and webhooks are inert."""
    reload_config()
    monkeypatch.setattr(st.c, "notif_enabled", True)
    monkeypatch.setattr(
        st.c, "notif_events", {**st.c.notif_events, "offline": True, "recovered": True})
    monkeypatch.setattr(st.c, "notif_in_app_enabled", False)
    monkeypatch.setattr(st.c, "notif_webhooks", [])
    monkeypatch.setattr(st.c, "notif_status_cooldown_seconds", 0)
    monkeypatch.setattr(notifications, "_notif_history",
                        type(notifications._notif_history)())
    monkeypatch.setattr(notifications, "_STATUS_NOTIF_COOLDOWN", {})
    monkeypatch.setattr(notifications, "_dispatch_push", lambda *a, **k: None)
    return notifications


_PAYLOAD_ENTRY_FIELDS = ("id", "timestamp", "model_key", "event_type", "message", "body")
_SPLIT_RECOVERY_EVENTS = ("recovered_offline", "recovered_degraded")


def _assert_payload_entry_complete(entry):
    missing = [key for key in _PAYLOAD_ENTRY_FIELDS if key not in entry]
    assert not missing, f"history entry is missing {missing}: {entry}"
    if entry["event_type"] in _SPLIT_RECOVERY_EVENTS:
        assert entry.get("display_type") == "partially_recovered", (
            f"a split recovery became visible before its display_type: {entry}")


def _seed_partial_recovery_entry(model_key: str) -> dict:
    """A fully formed entry, as the writer must publish it."""
    return {
        "id": "n-seed",
        "timestamp": st.utc_now_iso(),
        "model_key": model_key,
        "event_type": "recovered_offline",
        "message": "Seed - Partially Recovered",
        "body": "Before: Offline -> Current: Degraded",
        "display_type": "partially_recovered",
    }


def test_payload_snapshot_survives_concurrent_append_and_cap_pop(thread_env, monkeypatch):
    """A write landing inside the payload loop must not raise.

    The reader is parked in the history loop (before parsing the first entry),
    the real `notify_status_change` writer appends a new entry and cap-pops the
    oldest on another thread, and only then is the reader released. The live
    deque iterator raised `deque mutated during iteration`; the snapshot must
    return fully formed entries regardless of which side of the append the
    snapshot lands on.
    """
    model_key = "Concurrent::m"
    monkeypatch.setattr(st.c, "notif_in_app_history_size", 1)
    notifications._notif_history.clear()
    notifications._notif_history.append(_seed_partial_recovery_entry(model_key))

    reader_started, release_reader = threading.Event(), threading.Event()
    real_parse = notifications.parse_instant

    def gated_parse(value):
        if not reader_started.is_set():
            reader_started.set()
            assert release_reader.wait(10), "the test never released the reader"
        return real_parse(value)

    monkeypatch.setattr(notifications, "parse_instant", gated_parse)

    payloads, read_errors = [], []

    def read_payload():
        try:
            payloads.append(notifications.build_notifications_payload())
        except BaseException as exc:  # re-asserted on this thread
            read_errors.append(exc)

    writer_errors = []

    def write_notification():
        try:
            asyncio.run(notifications.notify_status_change(
                model_key, "recovered", 99.0,
                degradation={"prev_status": "error", "new_status": "degraded"}))
        except BaseException as exc:  # re-asserted on this thread
            writer_errors.append(exc)

    reader = threading.Thread(target=read_payload, name="payload-reader", daemon=True)
    reader.start()
    assert reader_started.wait(10), "the payload never entered the history loop"
    try:
        writer = threading.Thread(
            target=write_notification, name="notif-writer", daemon=True)
        writer.start()
        writer.join(10)
        assert not writer.is_alive(), "the writer deadlocked on the history lock"
    finally:
        release_reader.set()
        reader.join(10)

    assert not reader.is_alive(), "the payload reader deadlocked"
    assert not writer_errors, writer_errors
    assert not read_errors, read_errors
    assert len(notifications._notif_history) == 1, (
        "the cap was not applied atomically with the append")
    history = payloads[0]["history"]
    assert history, "the snapshot dropped the visible entry"
    for entry in history:
        _assert_payload_entry_complete(entry)
    assert history[-1]["model_key"] == model_key


def test_history_entry_has_display_type_before_it_is_visible(thread_env, monkeypatch):
    """`display_type` was set after `_record_in_app_history` returned.

    A reader that snapshotted in that window published a split recovery
    without the presentation field the client reads. The entry must be fully
    formed when the append makes it visible.
    """
    model_key = "Publish::m"
    notifications._notif_history.clear()

    published, release_writer = threading.Event(), threading.Event()
    real_record = notifications._record_in_app_history

    def gated_record(*args, **kwargs):
        entry = real_record(*args, **kwargs)
        published.set()
        assert release_writer.wait(10), "the test never released the writer"
        return entry

    monkeypatch.setattr(notifications, "_record_in_app_history", gated_record)
    writer_errors = []

    def write_notification():
        try:
            asyncio.run(notifications.notify_status_change(
                model_key, "recovered", 99.0,
                degradation={"prev_status": "error", "new_status": "degraded"}))
        except BaseException as exc:  # re-asserted on this thread
            writer_errors.append(exc)

    writer = threading.Thread(
        target=write_notification, name="notif-writer", daemon=True)
    writer.start()
    assert published.wait(10), "the writer never recorded the entry"
    try:
        history = list(notifications._notif_history)
        assert history, "the published entry is not visible to a reader"
        for entry in history:
            _assert_payload_entry_complete(entry)
        assert history[-1]["event_type"] == "recovered_offline", history[-1]
        assert history[-1]["display_type"] == "partially_recovered", history[-1]
    finally:
        release_writer.set()
        writer.join(10)

    assert not writer.is_alive()
    assert not writer_errors, writer_errors


def test_notification_ids_are_unique_across_threads(thread_env, monkeypatch):
    """The id counter must not lose an increment to a cross-thread race.

    Ids are client read-state keys that outlive the process, so a duplicate
    would make one notification permanently "already read". The counter is an
    ``itertools.count`` (atomic in CPython), not an int ``+=``; this pins it by
    starting from 1 and requiring the 8x250 suffix set to be exactly 1..2000.
    """
    workers, calls_per_worker = 8, 250
    monkeypatch.setattr(notifications, "_notif_id_counter", itertools.count(1))
    boot = notifications._NOTIF_BOOT_ID
    barrier = threading.Barrier(workers)
    results: list[list[str]] = [[] for _ in range(workers)]
    errors: list[BaseException] = []

    def mint(index: int) -> None:
        try:
            barrier.wait(10)
            bucket = results[index]
            for _ in range(calls_per_worker):
                bucket.append(notifications._next_notification_id())
        except BaseException as exc:  # re-asserted on this thread
            errors.append(exc)

    threads = [
        threading.Thread(target=mint, args=(index,), name=f"id-mint-{index}", daemon=True)
        for index in range(workers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert not any(thread.is_alive() for thread in threads), "an id minter deadlocked"
    assert not errors, errors
    ids = [value for bucket in results for value in bucket]
    assert len(ids) == workers * calls_per_worker
    assert len(set(ids)) == len(ids), "a cross-thread call minted a duplicate id"
    assert all(value.startswith(f"n{boot}-") for value in ids), (
        "the boot prefix must be constant for every id")
    suffixes = {int(value.rsplit("-", 1)[1]) for value in ids}
    assert suffixes == set(range(1, len(ids) + 1)), (
        "an increment was lost, so the suffix set has a hole or a duplicate")
