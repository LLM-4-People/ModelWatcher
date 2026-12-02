"""Config reload safety: invalid documents must not mutate or kill the server.

The audit-9 findings these cover: an invalid hot reload raised ``SystemExit``
through the watcher and ended the process (CFG-01); the stagger cross-check ran
after ``c``/the registry were replaced (CFG-02); a refused
``app.static_url_prefix`` left ``app_cfg`` disagreeing with ``c`` (CFG-09); a
DB sync failure was swallowed and the watcher broadcast a completed reload
(CFG-10); and an unresolved ``${VAR}`` was used with no warning (CFG-11).

The final section covers R4: a durable ``persist_trends`` failure after the
runtime config is already applied used to escape ``reload_config()`` as a
watcher crash, leaving the new config live with no ``config_updated`` and
terminating the watcher after five save attempts.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import os
import shutil
import sqlite3
import time

import pytest

from backend import config, db
from backend import scheduler as sch
from backend import state as st
from backend.metrics import make_cache_entry


@pytest.fixture
def app_yaml(monkeypatch, tmp_path):
    """A writable app.yaml copy; teardown reloads the suite's template."""
    original = os.environ["MW_APP_YAML"]
    target = tmp_path / "app.yaml"
    shutil.copy(original, target)
    monkeypatch.setenv("MW_APP_YAML", str(target))
    try:
        yield target
    finally:
        os.environ["MW_APP_YAML"] = original
        config.reload_config()


def _rewrite(path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def test_rejected_stagger_reload_leaves_every_runtime_field_identical(app_yaml):
    config.reload_config()
    before_c = copy.deepcopy(st.c.__dict__)
    before_app = copy.deepcopy(st.app_cfg)
    before_models = copy.deepcopy(st.models_cfg)
    before_registry = copy.deepcopy(st.model_registry)

    # 60s cannot stagger even one model (150s each). The field-level document is
    # otherwise valid, so only the cross-document check can reject it. A 60s
    # benchmark interval also raises the computed in-memory history cap above
    # the shipped ceiling, so raise the ceiling here to keep the stagger check
    # the only rejection this test exercises.
    _rewrite(app_yaml, "interval: 7200", "interval: 60")
    _rewrite(app_yaml, "recent_history_max_records: 2500", "recent_history_max_records: 5000")
    with pytest.raises(ValueError, match="too short for stagger"):
        config.reload_config()

    assert st.c.__dict__ == before_c
    assert st.app_cfg == before_app
    assert st.models_cfg == before_models
    assert st.model_registry == before_registry


def test_refused_static_prefix_is_kept_in_app_cfg(app_yaml):
    config.reload_config()
    applied = st.c.static_url_prefix
    _rewrite(app_yaml, 'static_url_prefix: "/frontend"', 'static_url_prefix: "/assets"')
    config.reload_config()

    assert st.c.static_url_prefix == applied
    assert st.app_cfg["app"]["static_url_prefix"] == applied


def test_uppercase_log_level_is_normalized_for_the_single_owner(app_yaml):
    _rewrite(app_yaml, 'log_level: "info"', 'log_level: "INFO"')
    config.reload_config()

    assert st.c.log_level == "info"
    assert st.log.level == logging.INFO


def test_logger_levels_are_derived_from_the_console_owner():
    assert tuple(st._LOG_LEVELS) == tuple(st.CONSOLE_LOG_LEVELS)
    for name, value in st._LOG_LEVELS.items():
        assert value == getattr(logging, name.upper())


def test_unknown_log_level_is_rejected_before_any_mutation(app_yaml):
    config.reload_config()
    before = copy.deepcopy(st.c.__dict__)

    _rewrite(app_yaml, 'log_level: "info"', 'log_level: "verbose"')
    with pytest.raises(ValueError, match=r"app\.log_level must be one of debug, info, warning, error"):
        config.reload_config()

    assert st.c.__dict__ == before


def test_db_sync_failure_returns_false_and_is_logged(fresh_db, caplog):
    config.reload_config()
    result = config.reload_config()

    def _fail(*_args, **_kwargs):
        raise RuntimeError("db down")

    caplog.clear()
    with (
        caplog.at_level(logging.ERROR, logger="modelwatcher"),
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setattr(fresh_db, "delete_removed_entries", _fail)
        ok = asyncio.run(config.apply_db_changes(result))

    assert ok is False
    assert any("DB sync failed during config reload" in record.getMessage()
               for record in caplog.records)


def test_watcher_marks_a_failed_db_sync_and_keeps_watching(monkeypatch):
    """A failed sync must not kill the watcher: the next save still reloads.

    Startup treats the same failure as fatal (``main._startup`` raises
    ``SystemExit``). Hot reload deliberately keeps the applied runtime config
    and announces ``applied: false``, then returns to ``awatch`` so fixing the
    database and saving again recovers without a restart.
    """
    payloads: list[dict] = []
    reloads: list[int] = []

    async def fake_awatch(*_args, **_kwargs):
        yield {(1, "app.yaml")}
        await asyncio.sleep(0.02)
        yield {(1, "models.yaml")}
        await asyncio.sleep(30)

    def fake_reload(**_kwargs):
        reloads.append(1)
        return {"added": [], "removed": []}

    async def fake_apply(_result):
        return False

    async def fake_broadcast(payload):
        payloads.append(payload)

    monkeypatch.setattr(config, "awatch", fake_awatch)
    monkeypatch.setattr(config, "reload_config", fake_reload)
    monkeypatch.setattr(config, "apply_db_changes", fake_apply)
    monkeypatch.setattr(config.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr("backend.favicons.start_favicon_fetch", lambda: None)
    monkeypatch.setattr("backend.model_info.start_model_info_fetch", lambda: None)

    async def run():
        task = asyncio.create_task(config.config_watcher())
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())

    failed = {
        "type": "config_updated",
        "applied": False,
        "error": "database sync failed",
    }
    assert len(reloads) == 2, "the watcher stopped after the first failed DB sync"
    assert payloads == [failed, failed]


def _state_fingerprint() -> tuple[str, str, str, str]:
    """repr of every runtime container a rejected reload must not touch."""
    return (
        repr(st.c.__dict__),
        repr(st.app_cfg),
        repr(st.models_cfg),
        repr(st.model_registry),
    )


def _run_watcher(monkeypatch, changes, payloads: list[dict] | None = None) -> list[dict]:
    """Run the real watcher over a scripted change generator; return broadcasts."""
    if payloads is None:
        payloads = []

    async def fake_broadcast(payload):
        payloads.append(payload)

    monkeypatch.setattr(config, "awatch", changes)
    monkeypatch.setattr(config.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr("backend.favicons.start_favicon_fetch", lambda: None)
    monkeypatch.setattr("backend.model_info.start_model_info_fetch", lambda: None)

    async def run():
        task = asyncio.create_task(config.config_watcher())
        await asyncio.sleep(0.6)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    return payloads


def test_watcher_rejects_an_unknown_key_and_applies_the_next_change(
    fresh_db, app_yaml, monkeypatch, caplog
):
    """An unknown key is one rejection line, not a crash; the next save applies.

    The watcher used to accept an unread key silently; the strict vocabulary
    now rejects it before any mutation. The same generator then yields a valid
    document, which must apply and broadcast exactly one bare config_updated.
    """
    config.reload_config()
    original = app_yaml.read_text(encoding="utf-8")
    before = _state_fingerprint()
    snapshots: dict[str, object] = {}
    payloads: list[dict] = []

    async def fake_awatch(*_args, **_kwargs):
        _rewrite(app_yaml, 'log_level: "info"', 'log_level: "info"\n  bogus_option: true')
        yield {(1, str(app_yaml))}
        await asyncio.sleep(0.05)
        snapshots["after_invalid"] = _state_fingerprint()
        snapshots["payloads_after_invalid"] = list(payloads)
        app_yaml.write_text(
            original.replace('name: "ModelWatcher"', 'name: "Reloaded ModelWatcher"', 1),
            encoding="utf-8",
        )
        yield {(1, str(app_yaml))}
        await asyncio.sleep(30)

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        broadcasts = _run_watcher(monkeypatch, fake_awatch, payloads)

    messages = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    fatal = [message for message in messages if "FATAL: invalid config hot-reload rejected" in message]
    assert len(fatal) == 1, messages
    assert "app.bogus_option" in fatal[0], fatal[0]
    assert not any("Config watcher crashed" in message for message in messages), messages

    assert snapshots["payloads_after_invalid"] == [], "a rejected document was announced as applied"
    assert "after_invalid" in snapshots, "the watcher did not reach the second change"
    assert snapshots["after_invalid"] == before, "a rejected document mutated runtime state"
    assert st.app_cfg["app"]["name"] == "Reloaded ModelWatcher", "the next valid change did not apply"
    assert broadcasts == [{"type": "config_updated"}], broadcasts


def test_watcher_treats_a_list_root_as_a_rejection_and_keeps_watching(
    fresh_db, app_yaml, monkeypatch, caplog
):
    """A non-mapping root is a one-line ValueError, not a watcher crash.

    ``validate_app_config``/``validate_models_config`` used to raise TypeError
    (``unhashable type: 'dict'``) for a list root, which escaped the inner
    ``except (ValueError, OSError, SystemExit)`` and counted a watcher crash.
    """
    config.reload_config()
    original = app_yaml.read_text(encoding="utf-8")
    before = _state_fingerprint()
    snapshots: dict[str, object] = {}
    payloads: list[dict] = []

    async def fake_awatch(*_args, **_kwargs):
        app_yaml.write_text("- one\n- two\n", encoding="utf-8")
        yield {(1, str(app_yaml))}
        await asyncio.sleep(0.05)
        snapshots["after_invalid"] = _state_fingerprint()
        snapshots["payloads_after_invalid"] = list(payloads)
        app_yaml.write_text(
            original.replace('name: "ModelWatcher"', 'name: "Reloaded ModelWatcher"', 1),
            encoding="utf-8",
        )
        yield {(1, str(app_yaml))}
        await asyncio.sleep(30)

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        broadcasts = _run_watcher(monkeypatch, fake_awatch, payloads)

    messages = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    fatal = [message for message in messages if "FATAL: invalid config hot-reload rejected" in message]
    assert len(fatal) == 1, messages
    assert "root must be a mapping (got list)" in fatal[0], fatal[0]
    assert not any("Config watcher crashed" in message for message in messages), messages

    assert snapshots["payloads_after_invalid"] == [], "a rejected root was announced as applied"
    assert snapshots["after_invalid"] == before
    assert st.app_cfg["app"]["name"] == "Reloaded ModelWatcher", "the next valid change did not apply"
    assert broadcasts == [{"type": "config_updated"}], broadcasts


# ── A one-shot reset_epoch is stripped whatever its YAML key spelling ──────

RESET_EPOCH_KEY_SPELLINGS = ("reset_epoch:", "reset_epoch :", '"reset_epoch":', "'reset_epoch':")


def test_reset_epoch_strips_every_yaml_key_spelling(tmp_path, monkeypatch):
    """PyYAML resolves a space before the colon and a quoted key to the same
    `reset_epoch` mapping key the loader pops, so the rewriter must remove every
    spelling; otherwise the "one-shot" retest re-fires on every later reload."""
    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    directives = "".join(f'      - id: "m{index}"\n        {spelling} true\n'
                         for index, spelling in enumerate(RESET_EPOCH_KEY_SPELLINGS))
    models.write_text(
        "providers:\n"
        '  - name: "Spelled"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n" + directives +
        '      - id: "keep_false"\n        reset_epoch: false\n'
        '      - id: "keep_comment"\n        # reset_epoch: true   (a comment)\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        first = config.reload_config()
        assert first["reset_keys"] == {f"Spelled::m{i}" for i in range(4)}
        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        stripped = [line.strip() for line in remaining.splitlines()]
        assert "reset_epoch: false" in remaining, "a false spelling is not a directive"
        assert "# reset_epoch: true" in remaining, "a comment is not a directive"
        assert all(f"{spelling} true" not in stripped for spelling in RESET_EPOCH_KEY_SPELLINGS)
        assert config.reload_config()["reset_keys"] == set(), "the stripped file still forces a retest"
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()
    # The rewriter anchors on the key, so a longer key is not the directive.
    unrelated = "x_reset_epoch: true\nreset_epoch_extra: true\n"
    assert config._RESET_EPOCH_RE.sub("", unrelated) == unrelated


def test_unresolved_env_placeholder_warns_with_variable_and_field(tmp_path, monkeypatch, caplog):
    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        "  - name: \"Placeholder\"\n"
        "    api_url: \"${MW_TEST_MISSING_HOST}\"\n"
        "    api_key: \"${MW_TEST_MISSING_KEY}\"\n"
        "    models:\n"
        "      - id: \"m\"\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    caplog.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="modelwatcher"):
            config.reload_config()
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()

    messages = [record.getMessage() for record in caplog.records]
    assert any("${MW_TEST_MISSING_HOST}" in message
               and "providers[0].api_url" in message for message in messages), messages
    assert any("${MW_TEST_MISSING_KEY}" in message
               and "providers[0].api_key" in message for message in messages), messages
    assert not any("MW_TEST_MISSING_VALUE" in message for message in messages)


# ── An applied reload clears no-progress dispatch backoff ───────────────────


def _seed_backoff(key: str) -> None:
    """Seed the real no-progress path for one model/type."""
    sch._note_dispatch_outcome(key, st.TEST_HEALTH, recorded=False)


def test_applied_reload_clears_no_progress_dispatch_backoff(app_yaml, monkeypatch):
    """A valid reload is the operator's re-evaluate action, even interval-only."""
    config.reload_config()
    key = st.model_registry[0]["id"]
    entry = make_cache_entry(status="online", last_health_epoch=time.time() - 7200)
    saved_cache = dict(st.model_cache)
    st.model_cache.clear()
    st.model_cache[key] = entry
    monkeypatch.setattr(sch, "_DISPATCH_BACKOFF", {})
    monkeypatch.setattr(st.c, "health_enabled", True)
    monkeypatch.setattr(st.c, "health_interval", 300)
    try:
        _seed_backoff(key)
        assert sch._due_tests(st.TEST_HEALTH, [key]) == []
        assert sch._next_due_in(st.TEST_HEALTH, [key]) > 0

        _rewrite(app_yaml, "interval: 300", "interval: 301")
        config.reload_config()

        assert st.c.health_interval == 301, "precondition: only the interval changed"
        assert sch._DISPATCH_BACKOFF == {}
        assert sch._due_tests(st.TEST_HEALTH, [key]) == [key]
        assert sch._next_due_in(st.TEST_HEALTH, [key]) == 0
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved_cache)


def test_rejected_reload_keeps_no_progress_dispatch_backoff(app_yaml, monkeypatch):
    """A failed edit must not silently reset the operator's retry state."""
    config.reload_config()
    key = st.model_registry[0]["id"]
    entry = make_cache_entry(status="online", last_health_epoch=time.time() - 7200)
    saved_cache = dict(st.model_cache)
    st.model_cache.clear()
    st.model_cache[key] = entry
    monkeypatch.setattr(sch, "_DISPATCH_BACKOFF", {})
    monkeypatch.setattr(st.c, "health_enabled", True)
    monkeypatch.setattr(st.c, "health_interval", 300)
    try:
        _seed_backoff(key)
        seeded = dict(sch._DISPATCH_BACKOFF)
        assert (key, st.TEST_HEALTH) in seeded

        _rewrite(app_yaml, 'log_level: "info"', 'log_level: "verbose"')
        with pytest.raises(ValueError, match=r"app\.log_level must be one of"):
            config.reload_config()

        assert seeded == sch._DISPATCH_BACKOFF
        assert sch._due_tests(st.TEST_HEALTH, [key]) == []
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved_cache)


# ── R4: durable trend persistence is a contained cache failure ──────────────


def _seed_analysis_cache():
    """Install one registered cached model so the reload reaches persist_trends.

    The key must come from the registry: ``reload_config()`` prunes cache
    entries for models the new document does not define, and that sweep runs
    before the analysis refresh.
    """
    key = st.model_registry[0]["id"]
    entry = make_cache_entry(
        status="online",
        reliability_score=50.0,
        trends={"tps": {"direction": "stable", "change": 0.0}},
    )
    saved = dict(st.model_cache)
    st.model_cache.clear()
    st.model_cache[key] = entry
    return saved


def _restore_analysis_cache(saved):
    st.model_cache.clear()
    st.model_cache.update(saved)


def _error_messages(caplog):
    return [r for r in caplog.records
            if r.name == "modelwatcher" and r.levelno >= logging.ERROR]


def test_trend_persist_failure_is_contained_and_reload_applies(
    app_yaml, fresh_db, monkeypatch, caplog,
):
    """A durable trend-cache failure must not abort an already-applied reload.

    The in-memory analysis is refreshed before the write, so the failure is a
    cache miss, not a lost config: the reload finishes applied (a bare
    ``config_updated`` follows) and the trends are retried by the next result
    write or startup.
    """
    config.reload_config()
    saved = _seed_analysis_cache()
    try:
        _rewrite(app_yaml, "weights: { ttft_ms: 0.50, tps: 0.50 }",
                 "weights: { ttft_ms: 0.40, tps: 0.60 }")
        _rewrite(app_yaml, "interval: 300", "interval: 301")

        def _fail(*_args, **_kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        caplog.clear()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(fresh_db, "persist_trends", _fail)
            with caplog.at_level(logging.ERROR, logger="modelwatcher"):
                config.reload_config()

        assert st.c.scores_speed_weights == {"ttft_ms": 0.4, "tps": 0.6}
        assert st.c.health_interval == 301
        errors = _error_messages(caplog)
        assert len(errors) == 1, [r.getMessage() for r in errors]
        message = errors[0].getMessage()
        assert "persist_trends" in message
        assert "1 model(s)" in message
        assert "disk I/O error" in message
        assert errors[0].exc_info is None, "an expected store failure needs no traceback"
        assert "Config watcher crashed" not in message

        # The watcher (and the next save) is unaffected: the store recovers.
        _rewrite(app_yaml, "interval: 301", "interval: 302")
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="modelwatcher"):
            config.reload_config()
        assert st.c.health_interval == 302
        assert _error_messages(caplog) == []
    finally:
        _restore_analysis_cache(saved)


def test_watcher_consumes_next_change_after_trend_persist_failure(
    app_yaml, monkeypatch, caplog,
):
    """The failure is contained inside reload_config, so awatch keeps running."""
    config.reload_config()
    saved = _seed_analysis_cache()
    payloads: list[dict] = []
    reloads: list[int] = []
    persist_calls: list[int] = []
    real_reload = config.reload_config
    real_persist = db.persist_trends

    def _counting_reload(**kwargs):
        reloads.append(1)
        return real_reload(**kwargs)

    def _fail_once(*args, **kwargs):
        persist_calls.append(1)
        if len(persist_calls) == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real_persist(*args, **kwargs)

    async def fake_awatch(*_args, **_kwargs):
        _rewrite(app_yaml, "weights: { ttft_ms: 0.50, tps: 0.50 }",
                 "weights: { ttft_ms: 0.40, tps: 0.60 }")
        yield {(1, str(app_yaml))}
        await asyncio.sleep(0.05)
        _rewrite(app_yaml, "weights: { ttft_ms: 0.40, tps: 0.60 }",
                 "weights: { ttft_ms: 0.45, tps: 0.55 }")
        yield {(1, str(app_yaml))}
        await asyncio.sleep(30)

    async def fake_apply(_result):
        return True

    async def fake_broadcast(payload):
        payloads.append(payload)

    monkeypatch.setattr(config, "awatch", fake_awatch)
    monkeypatch.setattr(config, "reload_config", _counting_reload)
    monkeypatch.setattr(config, "apply_db_changes", fake_apply)
    monkeypatch.setattr(config.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr(db, "persist_trends", _fail_once)
    monkeypatch.setattr("backend.favicons.start_favicon_fetch", lambda: None)
    monkeypatch.setattr("backend.model_info.start_model_info_fetch", lambda: None)

    try:
        async def run():
            task = asyncio.create_task(config.config_watcher())
            await asyncio.sleep(0.5)
            alive = not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return alive

        with caplog.at_level(logging.ERROR, logger="modelwatcher"):
            alive = asyncio.run(run())
    finally:
        _restore_analysis_cache(saved)

    assert alive, "the watcher stopped after the trend-cache failure"
    assert len(reloads) == 2, "the second change was never consumed"
    assert payloads == [{"type": "config_updated"}, {"type": "config_updated"}]
    assert len(persist_calls) == 2, "the retry did not reach persist_trends"
    errors = _error_messages(caplog)
    assert len(errors) == 1, [r.getMessage() for r in errors]
    assert "persist_trends" in errors[0].getMessage()
    assert "Config watcher crashed" not in errors[0].getMessage()
    assert st.c.scores_speed_weights == {"ttft_ms": 0.45, "tps": 0.55}


def test_trend_persist_programmer_error_still_propagates(
    app_yaml, fresh_db, monkeypatch,
):
    """Only the durable store's failure classes are contained."""
    config.reload_config()
    saved = _seed_analysis_cache()
    try:
        _rewrite(app_yaml, "weights: { ttft_ms: 0.50, tps: 0.50 }",
                 "weights: { ttft_ms: 0.40, tps: 0.60 }")

        def _bug(*_args, **_kwargs):
            raise RuntimeError("bug")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(fresh_db, "persist_trends", _bug)
            with pytest.raises(RuntimeError, match="bug"):
                config.reload_config()
    finally:
        _restore_analysis_cache(saved)


def test_watcher_crash_path_unchanged_for_programmer_error(
    app_yaml, monkeypatch, caplog,
):
    """A ``RuntimeError`` is a bug, not a store outage: the crash path stays."""
    config.reload_config()
    saved = _seed_analysis_cache()
    payloads: list[dict] = []
    reloads: list[int] = []
    real_reload = config.reload_config

    def _counting_reload(**kwargs):
        reloads.append(1)
        return real_reload(**kwargs)

    def _bug(*_args, **_kwargs):
        raise RuntimeError("bug")

    async def fake_awatch(*_args, **_kwargs):
        _rewrite(app_yaml, "weights: { ttft_ms: 0.50, tps: 0.50 }",
                 "weights: { ttft_ms: 0.40, tps: 0.60 }")
        yield {(1, str(app_yaml))}
        await asyncio.sleep(30)

    async def fake_apply(_result):
        return True

    async def fake_broadcast(payload):
        payloads.append(payload)

    monkeypatch.setattr(config, "awatch", fake_awatch)
    monkeypatch.setattr(config, "reload_config", _counting_reload)
    monkeypatch.setattr(config, "apply_db_changes", fake_apply)
    monkeypatch.setattr(config.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr(db, "persist_trends", _bug)
    monkeypatch.setattr("backend.favicons.start_favicon_fetch", lambda: None)
    monkeypatch.setattr("backend.model_info.start_model_info_fetch", lambda: None)

    try:
        async def run():
            task = asyncio.create_task(config.config_watcher())
            await asyncio.sleep(0.3)
            alive = not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return alive

        with caplog.at_level(logging.ERROR, logger="modelwatcher"):
            alive = asyncio.run(run())
    finally:
        _restore_analysis_cache(saved)

    assert alive, "the crash backoff never started"
    assert len(reloads) == 1
    assert payloads == [], "a crashed reload must not announce success"
    crashed = [r for r in _error_messages(caplog)
               if "Config watcher crashed (attempt 1/5)" in r.getMessage()]
    assert len(crashed) == 1, [r.getMessage() for r in _error_messages(caplog)]
    assert crashed[0].exc_info is not None, "a programmer error keeps its traceback"
    assert "bug" in str(crashed[0].exc_info[1])


def test_rejected_reload_never_reaches_trend_persistence(
    app_yaml, fresh_db, monkeypatch,
):
    """Validation still runs before mutation, so no store write is attempted."""
    config.reload_config()
    saved = _seed_analysis_cache()
    calls: list[tuple] = []

    def _spy(*args, **kwargs):
        calls.append((args, kwargs))

    try:
        monkeypatch.setattr(fresh_db, "persist_trends", _spy)
        before_c = copy.deepcopy(st.c.__dict__)
        _rewrite(app_yaml, 'log_level: "info"', 'log_level: "verbose"')
        with pytest.raises(ValueError, match=r"app\.log_level must be one of"):
            config.reload_config()

        assert calls == [], "a rejected document must not persist anything"
        assert st.c.__dict__ == before_c
    finally:
        _restore_analysis_cache(saved)
