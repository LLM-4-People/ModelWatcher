"""Scheduler-loop liveness and hot-reload lifecycle invariants.

Each test locks a defect observed in review:

* a model due for a test type that dispatch can never admit (audit enabled but
  its runner missing, or a disabled test type) reported a 0 wait, so the
  scheduler loop iterated without ever awaiting and wedged the event loop;
* ``run_test`` resolved its provider before the concurrency gates, so a model
  removed from the registry while its test was queued was resurrected in
  ``model_cache`` and in durable rows;
* ``reload_config`` applied a changed ``static_url_prefix`` while the asset
  routes stayed at the import-time value, 404ing every asset;
* ``concurrent_models`` was not validated: ``0`` made a provider permanently
  due and permanently undispatchable, and ``-1`` raised a raw gate error after
  ``c``/``app_cfg``/``model_registry`` had already been mutated;
* startup re-derived an outage start from the last (successful, hours-old)
  benchmark, so auto-archive archived a model that had failed minutes ago, and
  the scheduler kept dispatching new work while the write batcher was at its
  hard capacity.

All config comes from temporary copies; the live ``config/`` and ``data/`` are
never touched, and every touched global is restored.
"""
import asyncio
import contextlib
import copy
import logging
import math
import os
import re
import time
from pathlib import Path

import pytest
import yaml
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture
from starlette.testclient import TestClient

import backend.audit as audit
import backend.db_probe as db_probe
import backend.models as models_mod
import backend.scheduler as sch
import backend.state as st
import backend.stats as stats
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.models import get_provider_concurrency
from backend.state import TEST_AUDIT, TEST_BENCHMARK, TEST_HEALTH, TEST_PROBE

# The TestClient emits a Starlette deprecation warning about httpx; it is
# environmental noise, not an application warning.
pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

OLD = time.time() - 7200  # older than every interval used here


# ── Helpers ─────────────────────────────────────────────────────────────────


def _app_text_with_prefix(app_text: str, prefix: str) -> str:
    changed, count = re.subn(
        r'(?m)^(\s*static_url_prefix:).*$',
        rf'\g<1> "{prefix}"',
        app_text,
        count=1,
    )
    assert count == 1, "app.yaml template has no static_url_prefix line"
    return changed


def _wire_one_model(monkeypatch, key: str, entry: dict) -> None:
    """Point the scheduler at exactly one model and no running tests."""
    provider, model_id = key.split("::", 1)
    monkeypatch.setattr(st, "model_registry", [
        {"id": key, "provider": provider, "model_id": model_id, "name": model_id},
    ])
    monkeypatch.setattr(st, "model_cache", {key: entry})
    monkeypatch.setattr(st, "_archived_model_keys", {})
    for name in ("running_tests", "running_health", "running_audit", "running_probe"):
        monkeypatch.setattr(st, name, set())


@pytest.fixture
def temp_configs(tmp_path, monkeypatch):
    """Mutate temporary copies of app.yaml/models.yaml and reload them.

    Yields ``(apply, app_text, models_cfg)``: ``apply`` writes the mutated
    copies, points ``MW_APP_YAML``/``MW_MODELS_YAML`` at them, and (by default)
    calls ``reload_config()`` exactly like the config watcher would. Teardown
    restores the original environment and reloads, so ``c``, ``app_cfg``,
    ``models_cfg``, and the registry match the suite baseline again.
    """
    original_env = {name: os.environ[name] for name in ("MW_APP_YAML", "MW_MODELS_YAML")}
    app_template = Path(original_env["MW_APP_YAML"]).read_text(encoding="utf-8")
    models_template = yaml.safe_load(Path(original_env["MW_MODELS_YAML"]).read_text(encoding="utf-8"))
    counter = {"n": 0}

    def apply(app_text=None, models_cfg=None, *, reload=True):
        counter["n"] += 1
        app_path = tmp_path / f"app-{counter['n']}.yaml"
        models_path = tmp_path / f"models-{counter['n']}.yaml"
        app_path.write_text(app_text if app_text is not None else app_template, encoding="utf-8")
        models_path.write_text(
            yaml.safe_dump(copy.deepcopy(models_cfg if models_cfg is not None else models_template)),
            encoding="utf-8",
        )
        monkeypatch.setenv("MW_APP_YAML", str(app_path))
        monkeypatch.setenv("MW_MODELS_YAML", str(models_path))
        return reload_config() if reload else None

    yield apply, app_template, copy.deepcopy(models_template)

    for name, value in original_env.items():
        os.environ[name] = value
    reload_config()


# ── FIX 1: a due-but-undispatchable test type is never due and never a 0 wait ─


@pytest.mark.parametrize(
    "test_type, disabled_attr, epoch_key",
    [
        (TEST_AUDIT, "audit_enabled", "last_audit_epoch"),
        (TEST_PROBE, "probe_enabled", "last_probe_epoch"),
        (TEST_HEALTH, "health_enabled", "last_health_epoch"),
    ],
)
def test_unavailable_test_type_is_never_due(monkeypatch, test_type, disabled_attr, epoch_key):
    """``_due_tests`` and ``_next_due_in`` must agree that it cannot run.

    Pre-fix, an enabled-but-unavailable audit was reported due with a 0 wait
    while ``_dispatch_due`` skipped it, which removed the loop's only await.
    """
    key = "P::m"
    entry = make_cache_entry(status="online", last_benchmark_epoch=time.time())
    entry[epoch_key] = OLD
    _wire_one_model(monkeypatch, key, entry)
    monkeypatch.setattr(st.c, "benchmark_interval", 3600)
    monkeypatch.setattr(st.c, "benchmark_stagger", False)
    monkeypatch.setattr(st.c, "health_enabled", True)
    monkeypatch.setattr(st.c, "probe_enabled", True)
    monkeypatch.setattr(st.c, "audit_enabled", True)
    monkeypatch.setattr(st.c, "audit_interval", 600)
    monkeypatch.setattr(st.c, "probe_interval", 600)
    monkeypatch.setattr(st.c, "health_interval", 60)
    # SynBad binary missing / suite disabled: the documented way an enabled
    # audit cannot run.
    monkeypatch.setattr(audit, "audit_available", lambda: False)
    monkeypatch.setattr(st.c, disabled_attr, False)

    assert sch._test_type_available(test_type) is False
    assert sch._due_tests(test_type) == []
    assert math.isinf(sch._next_due_in(test_type))


def test_enabled_audit_without_a_runner_is_never_due(monkeypatch):
    """The exact pre-fix trigger: audit.enabled true, no runnable suite."""
    key = "P::m"
    entry = make_cache_entry(status="online", last_benchmark_epoch=time.time(), last_audit_epoch=OLD)
    _wire_one_model(monkeypatch, key, entry)
    monkeypatch.setattr(st.c, "benchmark_interval", 3600)
    monkeypatch.setattr(st.c, "benchmark_stagger", False)
    monkeypatch.setattr(st.c, "health_enabled", False)
    monkeypatch.setattr(st.c, "probe_enabled", False)
    monkeypatch.setattr(st.c, "audit_enabled", True)
    monkeypatch.setattr(st.c, "audit_interval", 600)
    monkeypatch.setattr(audit, "audit_available", lambda: False)

    assert sch._due_tests(TEST_AUDIT) == []
    assert math.isinf(sch._next_due_in(TEST_AUDIT))

    # Positive control: once the runner is available the same model IS due,
    # so the predicate is not over-filtering.
    monkeypatch.setattr(audit, "audit_available", lambda: True)
    assert sch._due_tests(TEST_AUDIT) == [key]
    assert sch._next_due_in(TEST_AUDIT) == 0


def test_scheduler_loop_yields_when_a_due_test_type_is_undispatchable(monkeypatch):
    """The real loop must yield even with a due audit it can never dispatch.

    Instrumented by counting ``_dispatch_due`` calls, not by timing. The
    runaway guard raises once the pre-fix loop exceeds the bound: a spinning
    coroutine cannot be stopped by a same-loop timer, so dying keeps the
    failure an assertion instead of a hung suite.
    """
    key = "P::m"
    now = time.time()
    entry = make_cache_entry(
        status="online",
        last_benchmark_epoch=now,
        last_health_epoch=now,
        last_probe_epoch=now,
        last_audit_epoch=OLD,
    )
    _wire_one_model(monkeypatch, key, entry)
    monkeypatch.setattr(st.c, "initial_delay", 0)
    monkeypatch.setattr(st.c, "benchmark_interval", 3600)
    monkeypatch.setattr(st.c, "benchmark_stagger", False)
    monkeypatch.setattr(st.c, "health_enabled", False)
    monkeypatch.setattr(st.c, "probe_enabled", False)
    monkeypatch.setattr(st.c, "audit_enabled", True)
    monkeypatch.setattr(st.c, "audit_interval", 600)
    monkeypatch.setattr(st.c, "cleanup_interval", 3600)
    monkeypatch.setattr(st.c, "auto_archive_enabled", False)
    monkeypatch.setattr(audit, "audit_available", lambda: False)
    monkeypatch.setattr(st, "scheduler_running", False)
    monkeypatch.setattr(st, "_wake_event", None)
    monkeypatch.setattr(st, "config_changed", None)
    monkeypatch.setattr(st, "last_run_time", None)
    monkeypatch.setattr(st, "next_run_time", None)

    max_iterations = 50
    calls = {"n": 0}
    original_dispatch = sch._dispatch_due

    def counting_dispatch(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > max_iterations:
            raise asyncio.CancelledError
        return original_dispatch(*args, **kwargs)

    monkeypatch.setattr(sch, "_dispatch_due", counting_dispatch)

    async def scenario():
        beats = 0

        async def heartbeat():
            nonlocal beats
            while True:
                beats += 1
                await asyncio.sleep(0.005)

        beat_task = asyncio.create_task(heartbeat())
        task = asyncio.create_task(sch.scheduler())
        try:
            # Let the loop reach its first dispatch (bounded, so a slow machine
            # cannot cancel before it ran), then give it ~60 ms and cancel. On
            # pre-fix code the spin never yields here, so the runaway guard in
            # counting_dispatch() is what stops it.
            for _ in range(2000):
                if calls["n"] >= 1:
                    break
                await asyncio.sleep(0.001)
            assert calls["n"] >= 1, "scheduler never reached a dispatch"
            asyncio.get_running_loop().call_later(0.06, task.cancel)
            await asyncio.wait_for(task, timeout=5)
        finally:
            task.cancel()
            beat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            with contextlib.suppress(asyncio.CancelledError):
                await beat_task
        return beats

    beats = asyncio.run(scenario())

    assert calls["n"] >= 1, "scheduler never dispatched"
    assert calls["n"] <= max_iterations, (
        f"scheduler iterated {calls['n']} times without a bounded wait "
        f"(a due-but-undispatchable test type removed the loop's await)"
    )
    assert beats >= 2, "the scheduler loop never yielded to other coroutines"
    assert sch._next_due_in(TEST_AUDIT) == float("inf")


# ── FIX 4: provider concurrency is a validated int >= 1 ──────────────────────


@pytest.mark.parametrize("bad", [0, -1, "3", 1.5, True, None])
def test_concurrent_models_must_be_an_int_at_least_one(temp_configs, bad):
    apply, app_text, models_cfg = temp_configs
    provider = models_cfg["providers"][0]
    provider_name = provider["name"]
    provider["concurrent_models"] = bad
    apply(app_text, models_cfg, reload=False)

    with pytest.raises(ValueError) as excinfo:
        reload_config()

    message = str(excinfo.value)
    assert "concurrent_models" in message
    assert provider_name in message
    assert "models.yaml" in message


def test_concurrent_models_accepts_three(temp_configs):
    apply, app_text, models_cfg = temp_configs
    provider = models_cfg["providers"][0]
    provider["concurrent_models"] = 3

    apply(app_text, models_cfg)

    assert get_provider_concurrency(provider["name"]) == 3


def test_max_concurrent_tests_is_already_validated():
    """Regression guard for the sibling limit: it must stay >= 1 too.

    ``testing.max_concurrent_tests`` already had the check; this pins it so a
    future edit cannot drop it while touching the new provider-limit check.
    """
    from backend.config import _load_yaml, _validate_config

    cfg = _load_yaml("app.yaml")
    cfg["testing"]["max_concurrent_tests"] = 0
    with pytest.raises(ValueError, match="max_concurrent_tests"):
        _validate_config(cfg)


# ── FIX 3: a model removed while its test is queued is abandoned ────────────


def test_queued_test_for_a_removed_model_is_abandoned(fresh_db, temp_configs, monkeypatch):
    """The registry is checked after the gates, not before them.

    Pre-fix the provider snapshot and ``ensure_model`` straddled the provider
    gate: a model removed while its test waited on that gate was resurrected in
    ``model_cache`` and durable rows were written for it. The test queues on the
    provider gate (the long wait under ``concurrent_models: 1``).
    """
    apply, app_text, _models = temp_configs
    provider_name = "Gone Provider"
    models_cfg = {
        "providers": [{
            "name": provider_name,
            "api_url": "https://gone.example/v1",
            "api_key": "",
            "concurrent_models": 1,
            "models": [{"id": "gone-model"}, {"id": "keep-model"}],
        }],
    }
    apply(app_text, models_cfg)
    key = f"{provider_name}::gone-model"
    assert sch.get_provider_for(key) is not None

    # ensure_model() holds a direct reference to the model_cache dict (imported
    # from state at module load), so mutate it in place instead of rebinding.
    saved_cache = dict(st.model_cache)
    st.model_cache.clear()
    st.model_cache[key] = make_cache_entry(status="online")
    monkeypatch.setattr(st, "_archived_model_keys", {})
    for name in ("running_tests", "running_health", "running_audit", "running_probe"):
        monkeypatch.setattr(st, name, set())
    monkeypatch.setattr(sch, "_global_gate", None)
    monkeypatch.setattr(sch, "_provider_gates", {})
    monkeypatch.setattr(st, "_wake_event", None)

    streamed = []

    async def fake_stream(provider, prompt, test_type=TEST_BENCHMARK):
        streamed.append((provider, prompt, test_type))
        # A clean, non-degraded result: a low-output result would be retried
        # across attempts and turn the pre-fix failure into a timeout.
        return {
            "success": True,
            "test_type": test_type,
            "ttft_ms": 100.0,
            "tps": 100.0,
            "token_count": 1000,
            "completion_tokens": 1000,
            "stall_count": 0,
        }

    monkeypatch.setattr(sch, "stream_test", fake_stream)

    async def scenario():
        provider_gate = sch._get_provider_gate(provider_name)
        await provider_gate.acquire()  # hold the provider's only slot
        task = asyncio.create_task(sch.run_test(key))
        for _ in range(500):
            if provider_gate.waiters == 1:
                break
            await asyncio.sleep(0.005)
        assert provider_gate.waiters == 1, "run_test never queued on the provider gate"
        assert sch._global_gate is not None and sch._global_gate.active == 1, (
            "the queued test must be past the global gate"
        )

        # A config reload removes the model: registry, cache, then DB rows.
        gone = next(e for e in st.model_registry if e["id"] == key)
        st.model_registry.remove(gone)
        models_mod._rebuild_registry_index()
        st.model_cache.pop(key, None)
        await asyncio.to_thread(
            fresh_db.delete_removed_entries,
            {e["id"] for e in st.model_registry},
            {e["provider"] for e in st.model_registry},
        )
        assert sch.get_provider_for(key) is None

        provider_gate.release()
        return await asyncio.wait_for(task, timeout=5)

    try:
        result = asyncio.run(scenario())
        resurrected = key in st.model_cache
        summary = stats.build_summary_response()
        history = fresh_db.get_model_history(key, 10)
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved_cache)

    assert result == {"error": f"Model {key} not found"}
    assert streamed == [], "the removed model was streamed"
    assert not resurrected, "ensure_model resurrected the removed model"
    assert history == []
    assert key not in summary, "the removed model was published by /api/metrics"


def test_reserved_archive_key_is_skipped_from_a_stale_due_list(monkeypatch):
    """A due list computed before the reservation must not dispatch the key.

    ``db.archive_models`` reserves its candidates synchronously before the
    barrier flush; ``_iter_undispatched_models`` excludes them, and
    ``_dispatch_due`` must also skip them per key because the due list it was
    handed may predate the reservation.
    """
    from backend import db

    key = "Sched::reserved"
    _wire_one_model(monkeypatch, key, make_cache_entry(status="online"))
    monkeypatch.setattr(st.c, "max_concurrent_tests", 4)
    monkeypatch.setattr(db, "_archiving_keys", {key})
    created: list[str] = []

    def fake_create_task(coro, name=None):
        created.append(name)
        coro.close()

    monkeypatch.setattr(st, "create_task", fake_create_task)

    assert sch._due_tests(TEST_HEALTH, [key]) == [key], "stale due list precondition"
    assert sch._is_dispatchable(key) is False
    assert sch._dispatch_due([key]) == 0
    assert created == []
    assert st.running_health == set() and st.running_tests == set()

    db._release_archiving({key})
    assert sch._is_dispatchable(key) is True


# ── FIX 2: static_url_prefix is startup-only ────────────────────────────────


def test_reload_keeps_the_prefix_and_served_assets_still_resolve(
    tmp_path, temp_configs, monkeypatch, caplog
):
    """Two reloads with new prefixes keep the mounted one and 200 the assets.

    Pre-fix the HTML advertised the reloaded prefix while the routes stayed at
    the import-time mount, so every asset 404'd until a restart.
    """
    from backend import main as backend_main

    apply, app_text, _models = temp_configs
    original = st.c.static_url_prefix

    # The compiled bundle normally lives outside the repo; point it at a real
    # temp file so this test is about routing, not the CSS build.
    built_css = tmp_path / "tailwind.min.css"
    built_css.write_text("/* built */\n", encoding="utf-8")
    monkeypatch.setattr(st, "BUILT_CSS_PATH", built_css)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        for prefix in ("/assets-one", "/assets-two"):
            apply(_app_text_with_prefix(app_text, prefix), None)
            assert st.c.static_url_prefix == original, (
                f"reload applied {prefix!r} while the routes stay at {original!r}"
            )

    warnings = [
        r.getMessage() for r in caplog.records
        if r.levelno == logging.WARNING and "static_url_prefix" in r.getMessage()
    ]
    assert len(warnings) == 2, warnings
    assert "/assets-two" in warnings[-1] and original in warnings[-1]
    assert "restart" in warnings[-1].lower()

    client = TestClient(backend_main.app)
    response = client.get("/")
    assert response.status_code == 200
    html = response.text
    urls = sorted({
        u for u in re.findall(r'(?:href|src)="(/[^"]+)"', html)
        if u.startswith(original + "/")
    })
    paths = {u.split("?", 1)[0] for u in urls}
    assert f"{original}/js/app.js" in paths
    assert f"{original}/tokens.css" in paths
    for url in urls:
        served = client.get(url)
        assert served.status_code == 200, f"{url} -> {served.status_code} (prefix {original!r})"


def test_prefix_is_set_on_first_load_and_ignored_afterwards(temp_configs, monkeypatch, caplog):
    """First load (attribute absent) sets it; a later change is refused."""
    apply, app_text, _models = temp_configs
    original = st.c.static_url_prefix
    first = "/first-prefix"
    second = "/second-prefix"

    # Simulate the import-time load: no attribute yet.
    monkeypatch.delattr(st.c, "static_url_prefix")
    try:
        apply(_app_text_with_prefix(app_text, first), None)
        assert st.c.static_url_prefix == first

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="modelwatcher"):
            apply(_app_text_with_prefix(app_text, second), None)

        assert st.c.static_url_prefix == first
        messages = [r.getMessage() for r in caplog.records if "static_url_prefix" in r.getMessage()]
        assert messages, "the refused change was not logged"
        assert second in messages[-1] and first in messages[-1]
    finally:
        st.c.static_url_prefix = original


# ── FIX 5: a restart must not invent an old outage start ────────────────────


def _result(ts, *, test_type, available, success):
    return {
        "ts_epoch": ts,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": available,
        "success": success,
        "ttft_ms": 100.0,
        "tps": 50.0,
        "degraded": False,
    }


def test_startup_does_not_archive_a_fresh_outage(tmp_path, temp_configs, monkeypatch):
    """A restart used the last (successful) benchmark as the outage start.

    Seeded: a successful benchmark 2 h ago and a failed health check 2 min ago,
    with ``auto_archive.offline_duration`` 1 h. Pre-fix startup derived
    ``degraded_since`` from the 2 h-old benchmark, archived the model on boot,
    and pruned the failing row that documented the outage.

    ``_shutdown`` leaves ``_shutting_down`` True (a real process exits); this
    test shares the module with later tests, so monkeypatch restores the flag.
    """
    import sqlite3

    import backend.db as db
    import backend.main as main

    monkeypatch.setattr(st, "_shutting_down", False)
    apply, app_text, _models = temp_configs
    assert "offline_duration: 1d" in app_text
    app_text = app_text.replace("offline_duration: 1d", "offline_duration: 1h")
    provider = "Example Provider"
    key = f"{provider}::fresh-outage"
    models_cfg = {
        "providers": [{
            "name": provider,
            "api_url": "https://example.invalid/v1",
            "api_key": "",
            "models": [{"id": "fresh-outage"}],
        }],
    }
    apply(app_text, models_cfg)

    now = time.time()
    bench_ts = now - 7200
    health_ts = now - 120

    db.close()
    db.init()
    db_path = db._db_path
    db.insert_result(key, _result(bench_ts, test_type=TEST_BENCHMARK, available=True, success=True))
    db.insert_result(key, _result(health_ts, test_type=TEST_HEALTH, available=False, success=False))
    db.upsert_model_state(key, {
        "status": "error",
        "degraded_source": None,
        "degraded_since": None,   # legacy row: the column did not exist before v35
        "uptime_pct": None,
        "total_tests": 2,
        "total_success": 1,
        "first_ts_epoch": bench_ts,
        "reliability_score": None,
        "trends_json": None,
    })
    db.commit()

    async def scenario():
        await main._startup()
        try:
            return dict(st._archived_model_keys), dict(st.model_cache.get(key, {}))
        finally:
            await main._shutdown()

    archived, entry = asyncio.run(scenario())

    assert key not in archived, "a 2-minute-old outage was archived on boot"
    assert entry.get("status") == "error"
    assert entry.get("degraded_since") == pytest.approx(health_ts, abs=2)

    check = sqlite3.connect(str(db_path))
    try:
        rows = check.execute(
            "SELECT test_type FROM test_results WHERE model_key = ? ORDER BY ts_epoch",
            (key,),
        ).fetchall()
    finally:
        check.close()
    assert [r[0] for r in rows] == ["benchmark", "health"], \
        "the failure that documents the outage was pruned"


def test_a_zero_result_model_is_never_auto_archived(fresh_db, monkeypatch):
    """An unknown outage start is not evidence of a long outage.

    Startup forces a model with no retained rows to ``status="unknown"`` and
    leaves ``degraded_since=None``; a zero-row model has never produced a
    measurement that could document an outage. ``_model_offline_for`` requires
    BOTH ``status == "error"`` and a known start, so neither half alone can
    archive a model (deriving the start from the last successful timestamp, as
    startup once did, archived minutes-old failures). The negative control
    proves the same call path still archives a real, dated outage.
    """
    import backend.db as db

    monkeypatch.setattr(db, "write_batcher", None)
    monkeypatch.setattr(st.c, "auto_archive_enabled", True)
    monkeypatch.setattr(st.c, "auto_archive_offline_duration", 0)
    now = time.time()

    never = "Never::tested"
    _wire_one_model(monkeypatch, never,
                    make_cache_entry(status="unknown", degraded_since=None))
    asyncio.run(sch.apply_auto_archive())
    assert st._archived_model_keys == {}, (
        "a model with no results and no known outage start was auto-archived"
    )

    # The worst shape a bad startup derivation can produce: an error status
    # with no outage start. Status alone is not evidence of an old outage.
    _wire_one_model(monkeypatch, never,
                    make_cache_entry(status="error", degraded_since=None))
    assert sch._model_offline_for(never, 0, now) is False, (
        "an unknown outage start must not read as an arbitrarily old outage"
    )
    asyncio.run(sch.apply_auto_archive())
    assert st._archived_model_keys == {}, (
        "an error model with no outage start was auto-archived"
    )

    # Negative control: a real, dated outage is archived by the same path.
    offline = "Offline::old"
    _wire_one_model(monkeypatch, offline,
                    make_cache_entry(status="error", degraded_since=now - 10_000))
    assert sch._model_offline_for(offline, 1, now) is True
    asyncio.run(sch.apply_auto_archive())

    assert st._archived_model_keys == {offline: "auto"}
    assert db.load_all_archived() == {offline: "auto"}


def test_scheduler_stops_dispatching_while_the_write_batcher_is_saturated(monkeypatch):
    """Backpressure at the producer: no new work while the store is at capacity.

    Pre-fix the loop kept dispatching, so every new result was one the cache had
    to roll back (or that grew an unbounded buffer). The wait floor is asserted
    through the iteration count: a 0 due-wait would otherwise iterate every
    ``_MIN_LOOP_WAIT``.
    """
    key = "P::m"
    now = time.time()
    entry = make_cache_entry(
        status="online",
        last_benchmark_epoch=now,
        last_health_epoch=now,
        last_probe_epoch=now,
        last_audit_epoch=now,
    )
    _wire_one_model(monkeypatch, key, entry)

    class _SaturatedBatcher:
        def is_saturated(self):
            return True

    monkeypatch.setattr(sch.db, "write_batcher", _SaturatedBatcher())
    monkeypatch.setattr(st.c, "initial_delay", 0)
    monkeypatch.setattr(st.c, "benchmark_interval", 3600)
    monkeypatch.setattr(st.c, "benchmark_stagger", False)
    monkeypatch.setattr(st.c, "health_enabled", False)
    monkeypatch.setattr(st.c, "probe_enabled", False)
    monkeypatch.setattr(st.c, "audit_enabled", False)
    monkeypatch.setattr(st.c, "cleanup_interval", 3600)
    monkeypatch.setattr(st.c, "auto_archive_enabled", False)
    monkeypatch.setattr(st.c, "write_batch_interval", 5.0)
    monkeypatch.setattr(st, "scheduler_running", False)
    monkeypatch.setattr(st, "_wake_event", None)
    monkeypatch.setattr(st, "config_changed", None)
    monkeypatch.setattr(st, "last_run_time", None)
    monkeypatch.setattr(st, "next_run_time", None)

    dispatched = []
    waits = {"n": 0}

    def counting_due(test_type, undispatched=None):
        waits["n"] += 1
        # Always "due now": the batcher, not the schedule, must hold dispatch.
        return 0.0

    def counting_dispatch(*args, **kwargs):
        dispatched.append(args)
        # Runaway guard: pre-fix a 0 wait removed the loop's only await and a
        # same-loop timer cannot stop a spinning coroutine, so dying keeps the
        # failure an assertion instead of a hung suite.
        if len(dispatched) > 200:
            raise asyncio.CancelledError
        return 0

    monkeypatch.setattr(sch, "_next_due_in", counting_due)
    monkeypatch.setattr(sch, "_dispatch_due", counting_dispatch)

    async def scenario():
        task = asyncio.create_task(sch.scheduler())
        try:
            for _ in range(200):
                if waits["n"] >= 4:
                    break
                await asyncio.sleep(0.005)
            assert waits["n"] >= 4, "scheduler never reached its wait computation"
            await asyncio.sleep(0.3)  # several _MIN_LOOP_WAIT cycles if not floored
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())

    assert dispatched == [], "a saturated write batcher still dispatched new tests"
    assert waits["n"] == 4, (
        f"scheduler iterated {waits['n'] // 4} times in 0.3s: the write_batch_interval "
        f"floor did not hold"
    )


class _HealthyBatcher:
    def is_saturated(self):
        return False


def _idle_scheduler_window(monkeypatch, *, wake_each_cycle: bool) -> int:
    """Run the real loop with a zero due-wait; return the dispatch count.

    The count is absolute over the 0.3 s window: synchronising on the first
    dispatch and subtracting it let a floorless loop reach the runaway guard
    before the test sampled the baseline, hiding the storm. A 500-call guard
    turns a synchronous spin into a failed assertion instead of a hung suite.
    """
    key = "P::floor"
    _wire_one_model(monkeypatch, key, make_cache_entry(status="online"))
    monkeypatch.setattr(sch.db, "write_batcher", _HealthyBatcher())
    monkeypatch.setattr(st.c, "initial_delay", 0)
    monkeypatch.setattr(st.c, "benchmark_interval", 3600)
    monkeypatch.setattr(st.c, "benchmark_stagger", False)
    monkeypatch.setattr(st.c, "health_enabled", False)
    monkeypatch.setattr(st.c, "probe_enabled", False)
    monkeypatch.setattr(st.c, "audit_enabled", False)
    monkeypatch.setattr(st.c, "cleanup_interval", 3600)
    monkeypatch.setattr(st.c, "auto_archive_enabled", False)
    monkeypatch.setattr(st.c, "write_batch_interval", 5.0)
    monkeypatch.setattr(st, "scheduler_running", False)
    monkeypatch.setattr(st, "_wake_event", None)
    monkeypatch.setattr(st, "config_changed", None)
    monkeypatch.setattr(st, "last_run_time", None)
    monkeypatch.setattr(st, "next_run_time", None)

    calls = {"n": 0}

    def counting_due(*args, **kwargs):
        return 0.0

    def counting_dispatch(*args, **kwargs):
        calls["n"] += 1
        if wake_each_cycle and st._wake_event is not None:
            st._wake_event.set()
        if calls["n"] > 500:
            raise asyncio.CancelledError
        return 0

    monkeypatch.setattr(sch, "_next_due_in", counting_due)
    monkeypatch.setattr(sch, "_dispatch_due", counting_dispatch)

    async def scenario():
        task = asyncio.create_task(sch.scheduler())
        try:
            await asyncio.sleep(0.3)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return calls["n"]

    later = asyncio.run(scenario())
    assert later > 0, "scheduler never dispatched"
    return later


def test_generic_loop_floor_bounds_an_immediately_due_schedule(monkeypatch):
    """A 0 due-wait with a healthy store must still await a real interval.

    The saturated-batcher test is floored by ``write_batch_interval``; here the
    batcher is healthy and every test type reports 0, leaving the generic
    ``max(sleep_time, _MIN_LOOP_WAIT)`` as the only thing between the loop and
    a synchronous spin. Without it the loop dispatched 54,574 times in 0.3 s.
    """
    later = _idle_scheduler_window(monkeypatch, wake_each_cycle=False)
    assert later <= 8, (
        f"scheduler iterated {later} times in 0.3s after an immediately due "
        f"schedule: the generic loop floor did not hold")


def test_wake_driven_cycles_are_floored_too(monkeypatch):
    """An already-set wake event returns from wait_for immediately.

    A runner sets ``_wake_event`` from its ``finally``, so this is the normal
    completion path, not an edge. Without the explicit sleep after the wake
    arm, every completion re-entered the next cycle without any floor.
    """
    later = _idle_scheduler_window(monkeypatch, wake_each_cycle=True)
    assert later <= 8, (
        f"scheduler iterated {later} wake-driven times in 0.3s: the wake-path "
        f"floor did not hold")


# ── WS result envelopes use the REST archived projection ────────────────────


def _archive_for_ws(monkeypatch, key: str, source: str | None) -> None:
    monkeypatch.setattr(st, "model_cache", {
        key: make_cache_entry(
            status="online",
            degraded_source="benchmark",
            degraded_since=1234.0,
            total_tests=1,
            total_success=1,
            last_test={"test_type": "benchmark", "available": True, "success": True},
        ),
    })
    monkeypatch.setattr(st, "_archived_model_keys", {} if source is None else {key: source})


def test_ws_result_envelope_uses_the_archived_projection(monkeypatch):
    """REST and WS must answer one current status for one model.

    Regression: the envelope copied model_cache directly, so a result for an
    archived model broadcast ``online`` plus degraded_source while REST
    reported ``unknown``/archived.
    """
    key = "P::archived-ws"
    _archive_for_ws(monkeypatch, key, "manual")
    sent = []

    async def fake_broadcast(msg, *args, **kwargs):
        sent.append(msg)

    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr(sch, "broadcast_batcher", None)

    asyncio.run(sch._broadcast_result(key, {"test_type": "benchmark"}, None))

    msg = sent[0]
    assert msg["status"] == "unknown"
    assert msg["archived"] is True
    assert msg["archived_by"] == "manual"
    assert "degraded_source" not in msg
    assert "degraded_since" not in msg


def test_ws_result_batch_reuses_the_archived_envelope(monkeypatch):
    """result_batch ships the same objects, so the projection covers both."""
    key = "P::archived-batch"
    _archive_for_ws(monkeypatch, key, "auto")
    sent = []

    async def fake_broadcast(msg, *args, **kwargs):
        sent.append(msg)

    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_broadcast)
    batcher = sch.BroadcastBatcher(flush_interval=3600)
    monkeypatch.setattr(sch, "broadcast_batcher", batcher)

    async def scenario():
        await sch._broadcast_result(key, {"test_type": "benchmark"}, None)
        await batcher.flush()

    asyncio.run(scenario())

    batch = sent[0]
    assert batch["type"] == "result_batch"
    msg = batch["results"][key]
    assert msg["status"] == "unknown"
    assert msg["archived"] is True
    assert msg["archived_by"] == "auto"
    assert "degraded_source" not in msg
    assert "degraded_since" not in msg


def test_ws_result_envelope_keeps_degradation_for_a_live_model(monkeypatch):
    """The suppression is scoped to archived models, not applied globally."""
    key = "P::live-ws"
    _archive_for_ws(monkeypatch, key, None)
    sent = []

    async def fake_broadcast(msg, *args, **kwargs):
        sent.append(msg)

    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr(sch, "broadcast_batcher", None)

    asyncio.run(sch._broadcast_result(key, {"test_type": "benchmark"}, None))

    msg = sent[0]
    assert msg["status"] == "online"
    assert "archived" not in msg
    assert msg["degraded_source"] == "benchmark"
    assert msg["degraded_since"] == 1234.0


# ── FIX 5: retry logging, dispatch backoff, refused-write broadcast, archive gate ──


async def _noop_async(*_args, **_kwargs):
    return None


@contextlib.contextmanager
def _only_cached_model(key: str, entry: dict):
    """Replace ``model_cache`` contents in place (ensure_model holds the dict)."""
    saved = dict(st.model_cache)
    st.model_cache.clear()
    st.model_cache[key] = entry
    try:
        yield
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved)


def _wire_run_test_provider(temp_configs, monkeypatch, key: str) -> None:
    """Load a real provider for ``key`` and isolate every global run_test touches."""
    apply, app_text, _models = temp_configs
    provider_name, model_id = key.split("::", 1)
    apply(app_text, {
        "providers": [{
            "name": provider_name,
            "api_url": "https://sched-test.example/v1",
            "api_key": "",
            "concurrent_models": 4,
            "models": [{"id": model_id}],
        }],
    })
    monkeypatch.setattr(st, "_archived_model_keys", {})
    for name in ("running_tests", "running_health", "running_audit", "running_probe"):
        monkeypatch.setattr(st, name, set())
    monkeypatch.setattr(sch, "_global_gate", None)
    monkeypatch.setattr(sch, "_provider_gates", {})
    monkeypatch.setattr(sch, "broadcast_batcher", None)
    monkeypatch.setattr(st, "_wake_event", None)
    monkeypatch.setattr(st, "_shutting_down", False)
    monkeypatch.setattr(sch, "_DISPATCH_BACKOFF", {})
    monkeypatch.setattr(st.c, "retry_delay", 0)
    monkeypatch.setattr(sch, "notify_status_change", _noop_async)
    monkeypatch.setattr(sch, "check_tps_degradation", lambda *_a, **_k: None)
    monkeypatch.setattr(sch, "check_ttft_degradation", lambda *_a, **_k: None)


def _capture_broadcasts(monkeypatch) -> list:
    sent = []

    async def fake_broadcast(msg, *args, **kwargs):
        sent.append(msg)

    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_broadcast)
    return sent


def _clean_result(test_type: str) -> dict:
    """A successful result shaped like make_result(): ``error`` is present and None."""
    return {
        "success": True,
        "available": True,
        "error": None,
        "error_trace": None,
        "degraded": False,
        "test_type": test_type,
        "ttft_ms": 50.0,
        "tps": 100.0,
        "completion_tokens": st.c.benchmark_min_tokens + 1,
        "token_count": st.c.benchmark_min_chunks + 1,
        "stall_count": 0,
        "raw_p99_itl_ms": 1.0,
        "raw_median_itl_ms": 1.0,
        "chunk_token_ratio": 1.0,
        "chunk_token_cv": 0.01,
        "burst_arrival_pct": 0.0,
        "effective_itl_tail_ratio": 1.0,
    }


def test_clean_success_with_max_retries_zero_is_recorded(fresh_db, temp_configs, monkeypatch):
    """The last-allowed-attempt log line must not read a present ``None``.

    ``make_result()`` always carries ``error=None`` on success. Pre-fix
    ``_should_retry`` evaluated ``result.get("error", "?")[:60]`` for that
    record, raised TypeError, and ``run_test`` answered ``Internal error``
    without writing the result - so a model configured with ``max_retries: 0``
    never recorded another success.
    """
    key = "Zero::m"
    _wire_run_test_provider(temp_configs, monkeypatch, key)
    monkeypatch.setattr(st.c, "max_retries", 0)
    sent = _capture_broadcasts(monkeypatch)
    calls = []

    async def fake_stream(provider, prompt, test_type=TEST_BENCHMARK):
        calls.append(test_type)
        return _clean_result(test_type)

    monkeypatch.setattr(sch, "stream_test", fake_stream)
    started_at = time.time()
    entry = make_cache_entry(status="online", last_benchmark_epoch=started_at - 3600)

    with _only_cached_model(key, entry):
        result = asyncio.run(sch.run_test(key))
        history = fresh_db.get_model_history(key, 10)
        epoch = st.model_cache[key].get("last_benchmark_epoch")
        status = st.model_cache[key]["status"]
        backoff = (key, TEST_BENCHMARK) in sch._DISPATCH_BACKOFF

    assert result.get("success") is True, result
    assert len(calls) == 1
    assert len(history) == 1 and history[0].get("success") is True, history
    assert status == "online"
    assert epoch is not None and epoch >= started_at
    assert not backoff, "a durable result must clear the dispatch backoff"
    result_msgs = [m for m in sent if m.get("type") == "result"]
    assert len(result_msgs) == 1, [m.get("type") for m in sent]


def test_success_on_the_fourth_attempt_is_recorded(fresh_db, temp_configs, monkeypatch):
    """Live config runs ``max_retries: 3``: success on attempt 4 must persist.

    Pre-fix the fourth attempt entered the ``attempt >= total_attempts - 1``
    branch first, evaluated the present ``None`` error, and raised before the
    result was recorded: three retry rows, no final row, status stuck degraded
    and ``last_test`` left as retry 3.
    """
    key = "Retry::m"
    _wire_run_test_provider(temp_configs, monkeypatch, key)
    monkeypatch.setattr(st.c, "max_retries", 3)
    sent = _capture_broadcasts(monkeypatch)
    calls = []

    async def fake_stream(provider, prompt, test_type=TEST_BENCHMARK):
        calls.append(test_type)
        if len(calls) < 4:
            result = _clean_result(test_type)
            result.update(success=False, error=f"boom {len(calls)}", tps=None, ttft_ms=None)
            return result
        return _clean_result(test_type)

    monkeypatch.setattr(sch, "stream_test", fake_stream)
    started_at = time.time()
    entry = make_cache_entry(status="online", last_benchmark_epoch=started_at - 3600)

    with _only_cached_model(key, entry):
        result = asyncio.run(sch.run_test(key))
        history = fresh_db.get_model_history(key, 10)
        epoch = st.model_cache[key].get("last_benchmark_epoch")
        status = st.model_cache[key]["status"]

    assert len(calls) == 4
    assert result.get("success") is True, result
    assert result.get("retry_count") == 3
    assert len(history) == 4, history
    retries = [r for r in history if r.get("retry_attempt") is not None]
    finals = [r for r in history if r.get("retry_attempt") is None]
    assert len(retries) == 3 and len(finals) == 1
    assert finals[0].get("success") is True
    assert finals[0].get("retry_count") == 3
    assert status == "online"
    assert epoch is not None and epoch >= started_at
    assert (key, TEST_BENCHMARK) not in sch._DISPATCH_BACKOFF
    result_msgs = [m for m in sent if m.get("type") == "result"]
    assert len(result_msgs) == 4  # three retries + the final result


def test_refused_retry_write_is_not_broadcast(fresh_db, temp_configs, monkeypatch):
    """A retry that never became durable must not be published as a result.

    Pre-fix the retry loop broadcast unconditionally after
    ``record_retry_async`` returned all-None, so clients received a retry
    record the store had refused (the cache had already been rolled back).
    """
    key = "Refused::m"
    _wire_run_test_provider(temp_configs, monkeypatch, key)
    monkeypatch.setattr(st.c, "max_retries", 1)
    sent = _capture_broadcasts(monkeypatch)
    calls = []

    async def fake_stream(provider, prompt, test_type=TEST_BENCHMARK):
        calls.append(test_type)
        if len(calls) == 1:
            result = _clean_result(test_type)
            result.update(success=False, error="boom", tps=None, ttft_ms=None)
            return result
        return _clean_result(test_type)

    async def refuse_write(*_args, **_kwargs):
        return False

    monkeypatch.setattr(sch, "stream_test", fake_stream)
    monkeypatch.setattr(sch.db, "_persist_record", refuse_write)
    entry = make_cache_entry(status="online", last_benchmark_epoch=time.time() - 3600)

    with _only_cached_model(key, entry):
        result = asyncio.run(sch.run_test(key))
        history = fresh_db.get_model_history(key, 10)
        backoff = sch._DISPATCH_BACKOFF.get((key, TEST_BENCHMARK))

    assert len(calls) == 2
    assert result.get("success") is True
    assert history == [], "a refused write must not leave a durable row"
    assert [m for m in sent if m.get("type") == "result"] == []
    assert backoff is not None, "a no-progress run must be backed off"
    assert backoff[1] == pytest.approx(sch._MIN_LOOP_WAIT)


def test_retry_reason_handles_a_present_none_error():
    """Both ``_should_retry`` log sites share one printable reason."""
    assert sch._retry_reason({"error": None}) == "?"
    assert sch._retry_reason({"error": "boom"}) == "boom"

    # Failure branch (attempt 0 of 2): pre-fix raised TypeError here.
    assert sch._should_retry({"success": False, "error": None}, 0, 2) is True
    # No-more-attempts branch: the same defect covered the live 4th attempt.
    assert sch._should_retry({"success": True, "error": None}, 0, 1) is False


def test_dispatch_backoff_doubles_from_the_loop_floor_and_caps_at_the_interval():
    """Formula: floor, x2 per no-progress dispatch, cap at the type interval."""
    assert sch._dispatch_backoff_delay(0.0, 3600) == sch._MIN_LOOP_WAIT
    assert sch._dispatch_backoff_delay(sch._MIN_LOOP_WAIT, 3600) == pytest.approx(
        2 * sch._MIN_LOOP_WAIT
    )
    assert sch._dispatch_backoff_delay(40.0, 60) == 60
    assert sch._dispatch_backoff_delay(40.0, None) == sch._MIN_LOOP_WAIT

    delay, elapsed, attempts = 0.0, 0.0, 0
    while attempts < 100:
        delay = sch._dispatch_backoff_delay(delay, 60)
        elapsed += delay
        if elapsed > 10.0:
            break
        attempts += 1
    # 0.05 + 0.1 + 0.2 + 0.4 + 0.8 + 1.6 + 3.2 = 6.35 s; the next 6.4 s > 10 s.
    assert attempts == 7


def test_no_progress_dispatch_backs_off_and_a_recorded_result_clears_it(monkeypatch):
    """``_due_tests``/``_next_due_in`` agree, and progress clears the delay."""
    key = "P::backoff"
    entry = make_cache_entry(status="online", last_health_epoch=OLD)
    _wire_one_model(monkeypatch, key, entry)
    monkeypatch.setattr(st.c, "health_enabled", True)
    monkeypatch.setattr(st.c, "health_interval", 3600)
    monkeypatch.setattr(sch, "_DISPATCH_BACKOFF", {})

    assert sch._due_tests(TEST_HEALTH, [key]) == [key]

    sch._note_dispatch_outcome(key, TEST_HEALTH, recorded=False)
    assert sch._due_tests(TEST_HEALTH, [key]) == []
    wait = sch._next_due_in(TEST_HEALTH, [key])
    assert 0 < wait <= sch._MIN_LOOP_WAIT
    first = sch._DISPATCH_BACKOFF[(key, TEST_HEALTH)][1]
    assert first == pytest.approx(sch._MIN_LOOP_WAIT)

    sch._note_dispatch_outcome(key, TEST_HEALTH, recorded=False)
    second = sch._DISPATCH_BACKOFF[(key, TEST_HEALTH)][1]
    assert second == pytest.approx(2 * sch._MIN_LOOP_WAIT)
    assert sch._next_due_in(TEST_HEALTH, [key]) > wait

    sch._note_dispatch_outcome(key, TEST_HEALTH, recorded=True)
    assert (key, TEST_HEALTH) not in sch._DISPATCH_BACKOFF
    assert sch._due_tests(TEST_HEALTH, [key]) == [key]


def test_reset_dispatch_backoff_makes_a_no_progress_key_due(monkeypatch):
    """The explicit reset owner restores immediate due-ness and waits."""
    key = "P::reset"
    entry = make_cache_entry(status="online", last_health_epoch=OLD)
    _wire_one_model(monkeypatch, key, entry)
    monkeypatch.setattr(st.c, "health_enabled", True)
    monkeypatch.setattr(st.c, "health_interval", 300)
    monkeypatch.setattr(sch, "_DISPATCH_BACKOFF", {})

    sch._note_dispatch_outcome(key, TEST_HEALTH, recorded=False)
    assert sch._due_tests(TEST_HEALTH, [key]) == []
    assert 0 < sch._next_due_in(TEST_HEALTH, [key]) <= sch._MIN_LOOP_WAIT

    sch.reset_dispatch_backoff()

    assert sch._DISPATCH_BACKOFF == {}
    assert sch._due_tests(TEST_HEALTH, [key]) == [key]
    assert sch._next_due_in(TEST_HEALTH, [key]) == 0


def test_reset_dispatch_backoff_logs_once_with_the_cleared_count(monkeypatch, caplog):
    """One INFO for a non-empty clear; an empty map is silent."""
    monkeypatch.setattr(sch, "_DISPATCH_BACKOFF", {
        ("P::a", TEST_HEALTH): (time.monotonic(), sch._MIN_LOOP_WAIT),
        ("P::b", TEST_BENCHMARK): (time.monotonic(), 2 * sch._MIN_LOOP_WAIT),
    })

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        sch.reset_dispatch_backoff()
    lines = [
        record.getMessage() for record in caplog.records
        if record.name == "modelwatcher" and "dispatch backoff" in record.getMessage()
    ]
    assert len(lines) == 1, lines
    assert "2" in lines[0], lines[0]
    assert sch._DISPATCH_BACKOFF == {}

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        sch.reset_dispatch_backoff()
    assert [
        record for record in caplog.records
        if record.name == "modelwatcher" and "dispatch backoff" in record.getMessage()
    ] == []


def test_scheduler_bounds_wake_driven_redispatch_over_ten_seconds(monkeypatch):
    """Ten seconds of a no-progress runner must not become a dispatch storm.

    Every runner's ``finally`` sets ``_wake_event``. Pre-fix that returned the
    loop's wait immediately, so an instantly-finishing test type (internal
    error, cancellation, refused write) re-dispatched without the floor: the
    audit probe measured 47,370 health dispatches in 0.5 s, and benchmarks
    never ran because health owned every provider slot. The exponential
    backoff plus the wake floor bound a 10 s window to a handful of attempts
    per type, and every type still gets dispatched.
    """
    key = "P::storm"
    entry = make_cache_entry(
        status="online",
        last_benchmark_epoch=OLD,
        last_health_epoch=OLD,
        last_probe_epoch=OLD,
        last_audit_epoch=OLD,
    )
    _wire_one_model(monkeypatch, key, entry)
    monkeypatch.setattr(st.c, "initial_delay", 0)
    monkeypatch.setattr(st.c, "benchmark_interval", 3600)
    monkeypatch.setattr(st.c, "benchmark_stagger", False)
    monkeypatch.setattr(st.c, "max_concurrent_tests", 4)
    monkeypatch.setattr(st.c, "health_enabled", True)
    monkeypatch.setattr(st.c, "health_interval", 3600)
    monkeypatch.setattr(st.c, "probe_enabled", True)
    monkeypatch.setattr(st.c, "probe_interval", 3600)
    monkeypatch.setattr(st.c, "audit_enabled", True)
    monkeypatch.setattr(st.c, "audit_interval", 3600)
    monkeypatch.setattr(st.c, "cleanup_interval", 3600)
    monkeypatch.setattr(st.c, "auto_archive_enabled", False)
    monkeypatch.setattr(audit, "audit_available", lambda: True)
    monkeypatch.setattr(sch, "_DISPATCH_BACKOFF", {})
    monkeypatch.setattr(sch.db, "write_batcher", None)
    monkeypatch.setattr(st, "scheduler_running", False)
    monkeypatch.setattr(st, "_wake_event", None)
    monkeypatch.setattr(st, "config_changed", None)
    monkeypatch.setattr(st, "last_run_time", None)
    monkeypatch.setattr(st, "next_run_time", None)

    calls = {TEST_HEALTH: 0, TEST_BENCHMARK: 0, TEST_AUDIT: 0, TEST_PROBE: 0}
    overflow = asyncio.Event()
    total_cap = 120

    def _finished(test_type, model_key):
        calls[test_type] += 1
        if sum(calls.values()) > total_cap:
            overflow.set()
        sch._note_dispatch_outcome(model_key, test_type, recorded=False)
        st.running_tests.discard(model_key)
        st.running_health.discard(model_key)
        st.running_audit.discard(model_key)
        st.running_probe.discard(model_key)
        if st._wake_event:
            st._wake_event.set()

    async def fake_test_managed(model_key, test_type=TEST_BENCHMARK):
        _finished(test_type, model_key)

    async def fake_audit_managed(model_key):
        _finished(TEST_AUDIT, model_key)

    async def fake_probe_managed(model_key):
        _finished(TEST_PROBE, model_key)

    monkeypatch.setattr(sch, "_run_test_managed", fake_test_managed)
    monkeypatch.setattr(sch, "_run_audit_managed", fake_audit_managed)
    monkeypatch.setattr(sch, "_run_probe_managed", fake_probe_managed)

    async def scenario():
        task = asyncio.create_task(sch.scheduler())
        try:
            for _ in range(2000):
                if sum(calls.values()):
                    break
                await asyncio.sleep(0.001)
            assert sum(calls.values()) > 0, "scheduler never dispatched"
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(overflow.wait(), timeout=10.0)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())

    assert not overflow.is_set(), f"dispatch storm: {calls}"
    assert all(count > 0 for count in calls.values()), calls
    assert all(count <= 12 for count in calls.values()), calls
    assert sum(calls.values()) <= 40, calls


def test_run_test_refuses_a_key_reserved_for_archiving(fresh_db, temp_configs, monkeypatch):
    """A reserved key cannot write a result between the archive flush and prune.

    ``db.archive_models`` reserves its candidates before the barrier flush so
    dispatch skips them; a direct ``run_test`` used to slip through that window
    and record a success, which then survived the prune while the model became
    archived (online in cache, archived in DB). The guard belongs at run_test's
    entry, before the running flag, so only the archive sequence can finish.
    """
    from backend.streaming import make_result

    key = "Arch::m"
    _wire_run_test_provider(temp_configs, monkeypatch, key)
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    sent = _capture_broadcasts(monkeypatch)
    streamed = []

    async def fake_stream(provider, prompt, test_type=TEST_BENCHMARK):
        streamed.append(test_type)
        return _clean_result(test_type)

    monkeypatch.setattr(sch, "stream_test", fake_stream)

    now = time.time()
    for ts, success, available, error in (
        (now - 300, True, True, None),
        (now - 200, False, True, "down"),
    ):
        record = make_result(
            available=available,
            success=success,
            test_type=TEST_BENCHMARK,
            error=error,
            ttft_ms=100.0,
            tps=50.0,
            token_count=5000,
            completion_tokens=5000,
            stall_count=0,
        )
        record["_ts_epoch"] = ts
        record["ts_epoch"] = ts
        record["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(ts))
        fresh_db.insert_result(key, record)
    fresh_db.commit()
    fresh_db._write_conn.execute(
        "INSERT INTO model_state (model_key, status, archived) VALUES (?, 'error', 0) "
        "ON CONFLICT (model_key) DO UPDATE SET archived = 0, archived_by = NULL",
        (key,),
    )
    fresh_db._write_conn.commit()

    class _BlockingBatcher:
        def __init__(self):
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.buffered = []

        def add(self, model_key, record, state_kwargs):
            # A real batcher accepts the row while its barrier flush waits;
            # the archive is paused inside flush(), not holding the writer.
            self.buffered.append((model_key, record))
            return "buffered"

        async def flush(self):
            self.started.set()
            await self.release.wait()
            return True

    blocking = _BlockingBatcher()
    monkeypatch.setattr(sch.db, "write_batcher", blocking)
    entry = make_cache_entry(
        status="error",
        degraded_source="benchmark",
        degraded_since=now - 300,
        last_benchmark_epoch=now - 300,
    )

    with _only_cached_model(key, entry):
        async def scenario():
            archive_task = asyncio.create_task(fresh_db.archive_models({key}, "auto"))
            await asyncio.wait_for(blocking.started.wait(), timeout=5)
            assert fresh_db.is_archiving(key), "precondition: the key is reserved"
            during_flush_result = await asyncio.wait_for(sch.run_test(key), timeout=5)
            assert fresh_db.is_archiving(key), "run_test must not release the reservation"
            blocking.release.set()
            return during_flush_result, await asyncio.wait_for(archive_task, timeout=5)

        result, archived = asyncio.run(scenario())
        history = fresh_db.get_model_history(key, 10)
        state = fresh_db._write_conn.execute(
            "SELECT archived, archived_by FROM model_state WHERE model_key = ?", (key,)
        ).fetchone()

    assert result == {"error": "Model is being archived"}
    assert streamed == [], "the reserved model was streamed"
    assert [m for m in sent if m.get("type") == "result"] == []
    assert archived == {key}
    assert len(history) == 1 and history[0].get("success") is True, (
        "the archive prune did not commit its end state"
    )
    assert (state["archived"], state["archived_by"]) == (1, "auto")
    assert st._archived_model_keys.get(key) == "auto"


def test_cleanup_with_unlimited_live_retention_logs_and_keeps_rows(fresh_db, monkeypatch, caplog):
    """``retention_days: null`` runs the cleanup block without a cutoff.

    The archived bound still prunes (which is what emits the log line and
    proves the block ran), while the live/time-based test, audit and probe
    purges are skipped and the log prints ``retention=unlimited`` instead of
    ``None`` (or raising on ``now - None``).
    """
    key = "P::unlimited"
    now = time.time()

    def _record(ts, test_type="benchmark"):
        return {
            "ts_epoch": ts,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
            "test_type": test_type,
            "available": True,
            "success": True,
            "degraded": False,
        }

    for off in (700, 10):
        fresh_db.insert_result(key, _record(now - off * 86400))
    fresh_db.upsert_model_state(key, {
        "status": "online", "total_tests": 2, "total_success": 2,
        "first_ts_epoch": now - 700 * 86400,
    })
    db_probe.insert_audit_result(key, {"ts_epoch": now - 700 * 86400, "suites": []})
    db_probe.insert_probe_result(key, {"ts_epoch": now - 700 * 86400})
    fresh_db.set_archived({key}, True, "manual")
    fresh_db.commit()

    _wire_one_model(monkeypatch, key, make_cache_entry(
        status="online",
        first_ts_epoch=now - 700 * 86400,
        last_benchmark_epoch=now,
        last_health_epoch=now,
        last_audit_epoch=now,
        last_probe_epoch=now,
    ))
    monkeypatch.setattr(st.c, "initial_delay", 0)
    monkeypatch.setattr(st.c, "benchmark_interval", 3600)
    monkeypatch.setattr(st.c, "benchmark_stagger", False)
    monkeypatch.setattr(st.c, "health_enabled", False)
    monkeypatch.setattr(st.c, "probe_enabled", False)
    monkeypatch.setattr(st.c, "audit_enabled", False)
    monkeypatch.setattr(st.c, "cleanup_interval", 0)
    monkeypatch.setattr(st.c, "auto_archive_enabled", False)
    # Raw age deletion is the documented folding-disabled opt-out; this test
    # pins the archived bound's raw purge and its cleanup log line.
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "retention_days", None)
    monkeypatch.setattr(st.c, "archived_retention_days", 30)
    monkeypatch.setattr(sch.db, "write_batcher", None)
    monkeypatch.setattr(st, "scheduler_running", False)
    monkeypatch.setattr(st, "_wake_event", None)
    monkeypatch.setattr(st, "config_changed", None)
    monkeypatch.setattr(st, "last_run_time", None)
    monkeypatch.setattr(st, "next_run_time", None)

    def cleanup_lines():
        return [
            record.getMessage() for record in caplog.records
            if record.name == "modelwatcher" and "DB cleanup" in record.getMessage()
        ]

    async def scenario():
        task = asyncio.create_task(sch.scheduler())
        try:
            for _ in range(400):
                if any("retention=unlimited" in line for line in cleanup_lines()):
                    break
                assert not task.done(), "the scheduler loop raised during cleanup"
                await asyncio.sleep(0.005)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        asyncio.run(scenario())

    lines = cleanup_lines()
    assert any("deleted 1 old results (retention=unlimited)" in line for line in lines), lines

    with fresh_db._ReadConn() as conn:
        ages = [
            round((now - row["ts_epoch"]) / 86400)
            for row in conn.execute(
                "SELECT ts_epoch FROM test_results WHERE model_key = ? ORDER BY ts_epoch",
                (key,),
            ).fetchall()
        ]
        audit = conn.execute(
            "SELECT COUNT(*) FROM audit_results WHERE model_key = ?", (key,)
        ).fetchone()[0]
        probe = conn.execute(
            "SELECT COUNT(*) FROM probe_results WHERE model_key = ?", (key,)
        ).fetchone()[0]

    assert ages == [10.0], "the archived bound no longer pruned the archived row"
    assert (audit, probe) == (1, 1), "a null live cutoff must skip the audit/probe purges"
