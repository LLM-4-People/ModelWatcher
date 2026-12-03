"""Auto-archive is dormant, not terminal: recheck eligibility and resurrection.

An auto-archived model used to be a one-way trap: a transient provider outage
archived it, and nothing ever probed the endpoint again. These tests lock the
four behaviours that make the archive a wait state:

* the health path gives an archived auto model the ``auto_archive.recheck_interval``
  cadence (and a live model still uses ``health_check.interval``);
* only auto archives are candidates - manual archives and every explicit
  ``models.yaml`` intent stay excluded, and ``recheck_interval: null`` never
  dispatches or contributes a 0 wait;
* a reachable, successful recheck restores the model durable-first with
  exactly one ``archive`` message, while a failed one changes nothing and
  emits no repeated offline notification.

All config comes from the suite's temporary copies; no test touches the live
tree or a provider network.
"""
import asyncio
import copy
import inspect
import os
import time
from pathlib import Path

import pytest
import yaml
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

import backend.config as config
import backend.config_validation as config_validation
import backend.db as db
import backend.routes as routes
import backend.scheduler as sch
import backend.state as st
from backend.metrics import make_cache_entry
from backend.state import TEST_AUDIT, TEST_BENCHMARK, TEST_HEALTH, TEST_PROBE

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _wire(monkeypatch, entries, archived=None, cache=None):
    """Point the scheduler at exactly these registry entries and no running tests."""
    wire_cache = cache if cache is not None else {}
    monkeypatch.setattr(st, "model_registry", entries)
    monkeypatch.setattr(st, "model_cache", wire_cache)
    # db imported the cache object at module load; keep the one live binding.
    monkeypatch.setattr(db, "model_cache", wire_cache)
    monkeypatch.setattr(st, "_archived_model_keys", dict(archived or {}))
    for name in ("running_tests", "running_health", "running_audit", "running_probe"):
        monkeypatch.setattr(st, name, set())
    monkeypatch.setattr(sch, "_DISPATCH_BACKOFF", {})


def _registry(key, **extra):
    provider, model_id = key.split("::", 1)
    entry = {"id": key, "provider": provider, "model_id": model_id, "name": model_id}
    entry.update(extra)
    return entry


def _configure(monkeypatch, *, health_enabled=True, health_interval=60, recheck=600):
    monkeypatch.setattr(st.c, "health_enabled", health_enabled)
    monkeypatch.setattr(st.c, "health_interval", health_interval)
    monkeypatch.setattr(st.c, "auto_archive_recheck_interval", recheck)
    monkeypatch.setattr(st.c, "max_retries", 0)
    monkeypatch.setattr(st.c, "retry_delay", 0)


# ── Due math: archived auto models follow the recheck interval ─────────────


def test_archived_auto_model_uses_recheck_interval_while_live_uses_health_interval(monkeypatch):
    """One cadence owner: live -> health_interval, archived -> recheck_interval."""
    _configure(monkeypatch)
    live, dormant = "P::live", "P::dormant"
    now = time.time()
    _wire(
        monkeypatch,
        [_registry(live), _registry(dormant)],
        archived={dormant: "auto"},
        cache={
            live: make_cache_entry(status="online", last_health_epoch=now - 59),
            dormant: make_cache_entry(status="error", last_health_epoch=now - 599),
        },
    )

    # Just under both boundaries: neither is due, and each reports its own wait.
    assert sch._due_tests(TEST_HEALTH, [live, dormant]) == []
    assert sch._next_due_in(TEST_HEALTH, [live, dormant]) == pytest.approx(1, abs=0.5)

    # At the live boundary only the live model is due.
    st.model_cache[live]["last_health_epoch"] = now - 60
    assert sch._due_tests(TEST_HEALTH, [live, dormant]) == [live]
    assert sch._next_due_in(TEST_HEALTH, [live, dormant]) == pytest.approx(0, abs=0.5)

    # At the recheck boundary both are due; over it stays due.
    st.model_cache[dormant]["last_health_epoch"] = now - 600
    assert sch._due_tests(TEST_HEALTH, [live, dormant]) == [live, dormant]
    st.model_cache[dormant]["last_health_epoch"] = now - 601
    assert sch._due_tests(TEST_HEALTH, [live, dormant]) == [live, dormant]


def test_health_candidates_put_live_checks_before_archived_rechecks(monkeypatch):
    """A resurrection probe never delays a live health check."""
    _configure(monkeypatch)
    dormant, live = "P::dormant", "P::live"
    _wire(
        monkeypatch,
        [_registry(dormant), _registry(live)],
        archived={dormant: "auto"},
        cache={
            dormant: make_cache_entry(status="error", last_health_epoch=0),
            live: make_cache_entry(status="online", last_health_epoch=0),
        },
    )
    assert sch._due_tests(TEST_HEALTH) == [live, dormant]


def test_null_recheck_interval_never_dispatches_or_reports_a_zero_wait(monkeypatch):
    """``recheck_interval: null`` is the explicit "never recheck" opt-out."""
    _configure(monkeypatch, recheck=None)
    dormant = "P::dormant"
    _wire(
        monkeypatch,
        [_registry(dormant)],
        archived={dormant: "auto"},
        cache={dormant: make_cache_entry(status="error", last_health_epoch=0)},
    )
    assert sch._recheck_eligible(dormant) is False
    assert sch._due_tests(TEST_HEALTH) == []
    # The archived key contributes no wait; the answer is the live cadence, not 0.
    assert sch._next_due_in(TEST_HEALTH) == st.c.health_interval


def test_null_recheck_interval_with_health_disabled_is_never_available(monkeypatch):
    _configure(monkeypatch, health_enabled=False, recheck=None)
    dormant = "P::dormant"
    _wire(
        monkeypatch,
        [_registry(dormant)],
        archived={dormant: "auto"},
        cache={dormant: make_cache_entry(status="error", last_health_epoch=0)},
    )
    assert sch._test_type_available(TEST_HEALTH) is False
    assert sch._due_tests(TEST_HEALTH) == []
    assert sch._next_due_in(TEST_HEALTH) == float("inf")


def test_rechecks_stay_available_when_live_health_checks_are_disabled(monkeypatch):
    """Rechecks are archive maintenance, not health monitoring."""
    _configure(monkeypatch, health_enabled=False, recheck=600)
    dormant, live = "P::dormant", "P::live"
    now = time.time()
    _wire(
        monkeypatch,
        [_registry(dormant), _registry(live)],
        archived={dormant: "auto"},
        cache={
            dormant: make_cache_entry(status="error", last_health_epoch=now - 600),
            live: make_cache_entry(status="online", last_health_epoch=0),
        },
    )
    assert sch._test_type_available(TEST_HEALTH) is True
    assert sch._due_tests(TEST_HEALTH, [live, dormant]) == [dormant]
    assert sch._next_due_in(TEST_HEALTH, [live, dormant]) == 0


# ── Eligibility: only auto archives with no manual intent ──────────────────


def test_manual_archives_and_explicit_registry_intent_are_never_candidates(monkeypatch):
    _configure(monkeypatch, health_enabled=False)
    manual, opted_out, archived_true, archived_false, legacy, auto = (
        "P::manual", "P::opted_out", "P::archived_true",
        "P::archived_false", "P::legacy", "P::auto",
    )
    entries = [
        _registry(manual),
        _registry(opted_out, auto_archive=False),
        _registry(archived_true, archived=True),
        _registry(archived_false, archived=False),
        _registry(legacy),
        _registry(auto),
    ]
    _wire(
        monkeypatch,
        entries,
        archived={
            manual: "manual",
            opted_out: "auto",
            archived_true: "auto",
            archived_false: "auto",
            legacy: None,
            auto: "auto",
        },
    )
    expected = [legacy, auto]
    assert sch._recheck_candidates() == expected
    for key in (manual, opted_out, archived_true, archived_false):
        assert sch._recheck_eligible(key) is False, key
    assert sch._due_tests(TEST_HEALTH) == expected


def test_candidate_scan_reads_the_registry_once(monkeypatch):
    """A dormant fleet must not make every loop O(archived x models).

    ``_recheck_candidates`` used to call ``_recheck_eligible`` per archived
    entry, and that helper finds its entry with a linear registry scan. The
    candidate pass now decides from the entry it is already holding, so it must
    never reach ``_registry_entry``.
    """
    _configure(monkeypatch)
    auto, live = "P::auto", "P::live"
    _wire(monkeypatch, [_registry(auto), _registry(live)], archived={auto: "auto"})

    def _no_lookup(_key):
        raise AssertionError("candidate scan fell back to a per-key registry search")

    monkeypatch.setattr(sch, "_registry_entry", _no_lookup)
    assert sch._recheck_candidates() == [auto]
    assert sch._iter_candidates(TEST_HEALTH, [live]) == [live, auto]


def test_recheck_dispatchability_is_health_only_and_respects_reservations(monkeypatch):
    _configure(monkeypatch)
    key, manual = "P::dormant", "P::manual"
    _wire(
        monkeypatch,
        [_registry(key), _registry(manual)],
        archived={key: "auto", manual: "manual"},
        cache={key: make_cache_entry(status="error"), manual: make_cache_entry(status="error")},
    )
    assert sch._is_dispatchable(key, TEST_HEALTH) is True
    for test_type in (TEST_BENCHMARK, TEST_PROBE, TEST_AUDIT):
        assert sch._is_dispatchable(key, test_type) is False, test_type
    assert sch._is_dispatchable(manual, TEST_HEALTH) is False
    assert key not in sch._iter_undispatched_models()

    # An archive sequence reservation blocks even the health recheck.
    monkeypatch.setattr(db, "_archiving_keys", {key})
    assert sch._is_dispatchable(key, TEST_HEALTH) is False

    # An in-flight test blocks it too.
    monkeypatch.setattr(db, "_archiving_keys", set())
    st.running_health.add(key)
    assert sch._is_dispatchable(key, TEST_HEALTH) is False

    # With the slot free, dispatch admits it as a health task (and nothing else).
    st.running_health.clear()
    monkeypatch.setattr(st.c, "max_concurrent_tests", 4)
    created = []

    def fake_create_task(coro, name=None):
        created.append(name)
        coro.close()

    monkeypatch.setattr(st, "create_task", fake_create_task)
    assert sch._dispatch_due([key]) == 1
    assert created == [f"health:{key}"]
    assert st.running_health == {key}


def test_dispatch_reads_each_archived_entry_once(monkeypatch):
    """Health dispatch must not rescan the registry for an archived recheck.

    ``_dispatch_due`` decided each due key through ``_is_dispatchable`` without
    its entry, and the archived branch fell back to a linear ``_registry_entry``
    lookup: O(archived x models) every scheduler cycle with rechecks enabled.
    """
    _configure(monkeypatch)
    key = "P::dormant"
    _wire(
        monkeypatch,
        [_registry(key)],
        archived={key: "auto"},
        cache={key: make_cache_entry(status="error", last_health_epoch=0)},
    )
    monkeypatch.setattr(st.c, "max_concurrent_tests", 4)
    created = []

    def fake_create_task(coro, name=None):
        created.append(name)
        coro.close()

    monkeypatch.setattr(st, "create_task", fake_create_task)

    def _no_lookup(_key):
        raise AssertionError("dispatch fell back to a per-key registry search")

    monkeypatch.setattr(sch, "_registry_entry", _no_lookup)
    assert sch._dispatch_due([key]) == 1
    assert created == [f"health:{key}"]


def test_candidate_membership_uses_a_set(monkeypatch):
    """Excluding a live key from the rechecks must not scan the live list."""
    source = inspect.getsource(sch._iter_candidates)
    assert "live_set = set(live)" in source
    assert "key not in live_set" in source


# ── Resurrection: durable first, one broadcast ─────────────────────────────


def test_successful_recheck_restores_after_the_durable_write(fresh_db, monkeypatch):
    key = "P::dormant"
    _configure(monkeypatch)
    entry = make_cache_entry(status="error")
    _wire(monkeypatch, [_registry(key)], archived={key: "auto"}, cache={key: entry})
    db.set_archived({key}, True, "auto")
    assert db.load_all_archived() == {key: "auto"}

    writes = []
    real_set_archived = db.set_archived

    def spy_set_archived(keys, archived, source=None):
        writes.append((set(keys), archived, source))
        assert key in st._archived_model_keys, "the durable write must precede the memory claim"
        return real_set_archived(keys, archived, source)

    broadcasts, refreshed, invalidated, order = [], [], [], []

    async def fake_broadcast(msg, filter_fn=None):
        order.append("broadcast")
        broadcasts.append(msg)

    class FakeBatcher:
        async def flush(self):
            order.append("flush")

    monkeypatch.setattr(db, "set_archived", spy_set_archived)
    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr(sch, "broadcast_batcher", FakeBatcher())
    monkeypatch.setattr(sch, "refresh_entry_analysis", lambda e: refreshed.append(e))
    monkeypatch.setattr(st, "invalidate_metrics_cache", lambda: invalidated.append("metrics"))
    monkeypatch.setattr(st, "invalidate_providers_cache", lambda: invalidated.append("providers"))

    assert asyncio.run(sch._revive_archived_model(key)) is True

    assert writes == [({key}, False, None)]
    assert key not in st._archived_model_keys
    assert db.load_all_archived() == {}
    assert refreshed == [entry]
    assert invalidated == ["metrics", "providers"]
    assert order == ["flush", "broadcast"], "queued result must precede the restore"
    assert len(broadcasts) == 1
    message = broadcasts[0]
    assert message["type"] == "archive"
    assert message["models"] == {key: False}
    # Every live event carries the one server clock.
    assert isinstance(message["_ts_epoch"], (int, float))


def test_failed_unarchive_leaves_the_model_archived_and_announces_nothing(fresh_db, monkeypatch):
    key = "P::dormant"
    _configure(monkeypatch)
    _wire(
        monkeypatch,
        [_registry(key)],
        archived={key: "auto"},
        cache={key: make_cache_entry(status="error")},
    )
    db.set_archived({key}, True, "auto")
    broadcasts, invalidated = [], []

    async def fake_broadcast(msg, filter_fn=None):
        broadcasts.append(msg)

    def failing_set_archived(*_args, **_kwargs):
        raise RuntimeError("write refused")

    monkeypatch.setattr(db, "set_archived", failing_set_archived)
    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr(st, "invalidate_metrics_cache", lambda: invalidated.append("metrics"))

    assert asyncio.run(sch._revive_archived_model(key)) is False
    assert st._archived_model_keys == {key: "auto"}
    assert db.load_all_archived() == {key: "auto"}
    assert broadcasts == []
    assert invalidated == []


# ── run_test wiring: success restores, repeated failure stays quiet ────────


def _fake_health_stream(outcome):
    async def fake_stream(provider_cfg, prompt, test_type="benchmark"):
        return dict(outcome, test_type=test_type)

    return fake_stream


def _fake_provider(monkeypatch):
    monkeypatch.setattr(sch, "get_provider_for", lambda key: {
        "name": key.split("::", 1)[0],
        "model_id": key.split("::", 1)[1],
        "api_url": "https://example.invalid/v1",
        "api_key": "test-key",
    })


def test_run_test_health_success_restores_the_archived_model(fresh_db, monkeypatch):
    key = "P::dormant"
    _configure(monkeypatch)
    entry = make_cache_entry(status="error")
    _wire(monkeypatch, [_registry(key)], archived={key: "auto"}, cache={key: entry})
    db.set_archived({key}, True, "auto")
    broadcasts, writes = [], []
    real_set_archived = db.set_archived

    async def fake_broadcast(msg, filter_fn=None):
        broadcasts.append(msg)

    def spy_set_archived(keys, archived, source=None):
        writes.append((set(keys), archived, source))
        return real_set_archived(keys, archived, source)

    _fake_provider(monkeypatch)
    monkeypatch.setattr(sch, "stream_test", _fake_health_stream(
        {"success": True, "available": True, "token_count": 2},
    ))
    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr(db, "set_archived", spy_set_archived)
    monkeypatch.setattr(sch, "refresh_entry_analysis", lambda e: None)
    monkeypatch.setattr(sch, "_dispatch_notifications", lambda batch: _noop())
    monkeypatch.setattr(st, "invalidate_metrics_cache", lambda: None)
    monkeypatch.setattr(st, "invalidate_providers_cache", lambda: None)

    asyncio.run(sch.run_test(key, TEST_HEALTH))

    archive_msgs = [m for m in broadcasts if m.get("type") == "archive"]
    assert len(archive_msgs) == 1
    message = archive_msgs[0]
    assert message["type"] == "archive"
    assert message["models"] == {key: False}
    assert isinstance(message["_ts_epoch"], (int, float))
    assert writes == [({key}, False, None)]
    assert key not in st._archived_model_keys
    assert db.load_all_archived() == {}


async def _noop():
    return None


def test_two_failed_rechecks_keep_the_archive_and_notify_nothing(fresh_db, monkeypatch):
    key = "P::dormant"
    _configure(monkeypatch)
    entry = make_cache_entry(status="error")
    _wire(monkeypatch, [_registry(key)], archived={key: "auto"}, cache={key: entry})
    db.set_archived({key}, True, "auto")
    broadcasts, notified = [], []

    async def fake_broadcast(msg, filter_fn=None):
        broadcasts.append(msg)

    async def fake_dispatch(batch):
        notified.append(batch)

    _fake_provider(monkeypatch)
    monkeypatch.setattr(sch, "stream_test", _fake_health_stream(
        {"success": False, "available": False, "error": "HTTP 500"},
    ))
    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr(sch, "_dispatch_notifications", fake_dispatch)

    asyncio.run(sch.run_test(key, TEST_HEALTH))
    asyncio.run(sch.run_test(key, TEST_HEALTH))

    assert [m for m in broadcasts if m.get("type") == "archive"] == []
    assert notified == []
    assert st._archived_model_keys == {key: "auto"}
    assert db.load_all_archived() == {key: "auto"}


# ── Config: required key, duration/null semantics, wiring ─────────────────


def _app_doc():
    return yaml.safe_load(Path(os.environ["MW_APP_YAML"]).read_text(encoding="utf-8"))


def test_recheck_interval_is_a_required_key_with_its_document_path():
    doc = _app_doc()
    del doc["auto_archive"]["recheck_interval"]
    with pytest.raises(ValueError, match=r"auto_archive\.recheck_interval is required"):
        config_validation.validate_app_config(doc)


def test_recheck_interval_accepts_durations_and_null_and_rejects_unknown_keys():
    doc = _app_doc()
    for value in ("90m", 600, None):
        doc["auto_archive"]["recheck_interval"] = value
        config_validation.validate_app_config(copy.deepcopy(doc))

    doc["auto_archive"]["recheck_interval"] = 0
    with pytest.raises(ValueError, match=r"auto_archive\.recheck_interval must be > 0 seconds"):
        config_validation.validate_app_config(doc)

    doc["auto_archive"]["recheck_interval"] = "6h"
    doc["auto_archive"]["recheck_intervals"] = "6h"
    with pytest.raises(ValueError, match=r"unknown key 'auto_archive\.recheck_intervals'"):
        config_validation.validate_app_config(doc)


def test_config_wires_recheck_interval_and_null(tmp_path, monkeypatch):
    template = Path(os.environ["MW_APP_YAML"]).read_text(encoding="utf-8")
    app_path = tmp_path / "app.yaml"
    app_path.write_text(
        template.replace("recheck_interval: 6h", "recheck_interval: 90m"), encoding="utf-8"
    )
    monkeypatch.setenv("MW_APP_YAML", str(app_path))
    config.reload_config()
    assert st.c.auto_archive_recheck_interval == 5400

    app_path.write_text(
        template.replace("recheck_interval: 6h", "recheck_interval: null"), encoding="utf-8"
    )
    config.reload_config()
    assert st.c.auto_archive_recheck_interval is None


# ── /api/config exposes both archive facts ─────────────────────────────────


def _clear_config_cache():
    routes._config_cache.update({"body": None, "expires": 0.0})


def test_api_config_carries_archive_intervals(monkeypatch):
    from fastapi.testclient import TestClient

    from backend.main import app

    try:
        monkeypatch.setattr(st.c, "auto_archive_recheck_interval", 21600)
        monkeypatch.setattr(st.c, "auto_archive_offline_duration", 86400)
        _clear_config_cache()
        payload = TestClient(app).get("/api/config").json()
        assert payload["auto_archive_recheck_seconds"] == 21600
        assert payload["auto_archive_offline_seconds"] == 86400

        monkeypatch.setattr(st.c, "auto_archive_recheck_interval", None)
        _clear_config_cache()
        payload = TestClient(app).get("/api/config").json()
        assert payload["auto_archive_recheck_seconds"] is None
    finally:
        # Do not leave the process-global 10 s config cache holding a
        # monkeypatched value for the next test.
        _clear_config_cache()


# ── The flush barrier the revive path depends on (round 12) ───────────────

KEY = "Round12::revive"


def _result_msg(key: str) -> dict:
    return {
        "type": "result",
        "model": key,
        "record": {"test_type": "benchmark", "success": True},
        "uptime_pct": 100.0,
        "status": "online",
        "archived": True,
    }


def test_a_revive_cannot_announce_before_the_archived_batch_is_delivered(
        fresh_db, monkeypatch):
    config.reload_config()
    order: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()
    revive_reached_flush = asyncio.Event()

    async def broadcast(msg):
        if msg.get("type") == "result_batch":
            order.append("batch-start")
            started.set()
            await release.wait()
            order.append("batch-delivered")
        elif msg.get("type") == "archive":
            order.append("live")

    monkeypatch.setattr(sch.ws_mgr, "broadcast", broadcast)
    monkeypatch.setattr(sch, "_recheck_eligible", lambda _key: True)
    monkeypatch.setitem(st._archived_model_keys, KEY, "auto")
    monkeypatch.setitem(st.model_cache, KEY, make_cache_entry(status="online"))
    batcher = sch.BroadcastBatcher(flush_interval=60.0)
    monkeypatch.setattr(sch, "broadcast_batcher", batcher)

    async def scenario():
        batcher.add(KEY, _result_msg(KEY))
        # Capture the real coroutine before the wrapper is installed: only the
        # revive's barrier call is observed.
        in_flight = asyncio.ensure_future(batcher.flush())
        await started.wait()  # the periodic flush is parked inside the send
        real_flush = batcher.flush

        async def recording_flush():
            revive_reached_flush.set()
            await real_flush()

        monkeypatch.setattr(batcher, "flush", recording_flush)
        revive = asyncio.ensure_future(sch._revive_archived_model(KEY))
        await revive_reached_flush.wait()
        # The revive awaits flush; it must not have announced live while the
        # in-flight batch is still undelivered.
        early = revive.done() or "live" in order
        release.set()
        await asyncio.gather(in_flight, revive)
        return early, revive.result()

    early, restored = asyncio.run(scenario())

    assert early is False, "the revive completed before the archived batch was delivered"
    assert restored is True
    assert order == ["batch-start", "batch-delivered", "live"]


def test_architecture_names_the_split_eligibility_owner():
    """The documented predicate must be the one the code dispatches through.

    The eligibility rule split into an entry-taking owner plus a key wrapper so
    a full candidate scan is O(registry). The architecture page is the public
    contract for that owner and must not describe the old per-key predicate.
    """
    text = " ".join(
        (Path(__file__).resolve().parents[2] / "docs" / "ARCHITECTURE.md")
        .read_text(encoding="utf-8").split()
    )
    assert "`_recheck_eligible_entry(entry)` is the one eligibility rule" in text
    assert "registry_entry=entry" in text
    assert "re-filters a caller's live list" not in text
