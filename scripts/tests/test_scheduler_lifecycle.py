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
from starlette.testclient import TestClient

import backend.audit as audit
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


@pytest.fixture(autouse=True)
def _configured():
    """Populate ``c`` from the suite's temp configs.

    Unlike the app, the test process never imports ``backend.main``, so
    ``c`` starts empty; every test here reads real config keys.
    """
    reload_config()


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
