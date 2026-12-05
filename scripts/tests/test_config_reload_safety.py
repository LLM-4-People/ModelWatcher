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
import threading
import time

import _cold_helpers as h
import pytest

from backend import config, db, stats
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
    assert config._strip_reset_epoch_text(unrelated) == unrelated
    # An alias used as a mapping key ends before its colon; the tokenizer's
    # boundary is exact, so inlining a shared anchor cannot eat the separator.
    shared = "entry:\n  reset_epoch: &f true\n  *f: value\n"
    assert config._strip_reset_epoch_text(shared) == (
        "entry:\n  reset_epoch: &f false\n  true: value\n")


def test_reset_epoch_never_strips_inside_a_block_scalar(tmp_path, monkeypatch):
    """A model name can *contain* ``reset_epoch: true`` as text.

    The line-based rewriter removed it from a literal/folded block scalar,
    silently corrupting the name and leaving the real directive's semantics
    ambiguous. The rewrite is context-aware now: only a structural key line is
    removed, while a more-indented block body (including blank lines) is data.
    """
    import yaml

    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        '  - name: "Block"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n"
        '      - id: "literal"\n'
        "        name: |\n"
        "          reset_epoch: true\n"
        "          second line\n"
        "        reset_epoch: true\n"
        '      - id: "folded"\n'
        "        name: >-\n"
        "          reset_epoch: true\n"
        "          is just a name\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        assert config.reload_config()["reset_keys"] == {"Block::literal"}
        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        assert "reset_epoch: true\n          second line" in remaining, remaining
        assert "reset_epoch: true\n          is just a name" in remaining, remaining

        parsed = yaml.safe_load(remaining)
        literal, folded = parsed["providers"][0]["models"]
        assert literal["name"] == "reset_epoch: true\nsecond line\n"
        assert folded["name"] == "reset_epoch: true is just a name"
        assert literal["reset_epoch"] is False, "the real directive survived the rewrite"
        assert "reset_epoch" not in folded, "text inside a block scalar became a key"
        assert config.reload_config()["reset_keys"] == set(), (
            "a stripped file still forces a retest"
        )
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()


def test_reset_epoch_never_strips_inside_a_quoted_scalar(tmp_path, monkeypatch):
    """A multi-line quoted name can contain the directive text as content.

    The line scanner skipped indented block scalars but still deleted a line
    inside a double-quoted scalar, silently shortening the name and dropping
    its second half. The rewrite selects only the lines PyYAML reports as a
    true ``reset_epoch`` key node, so quote style and line breaks cannot fool
    it.
    """
    import yaml

    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        '  - name: "Quoted"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n"
        '      - id: "named"\n'
        '        name: "first line\n'
        "reset_epoch: true\n"
        'second line"\n'
        "        reset_epoch: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        assert config.reload_config()["reset_keys"] == {"Quoted::named"}
        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        assert "reset_epoch: true\nsecond line" in remaining, remaining

        entry = yaml.safe_load(remaining)["providers"][0]["models"][0]
        assert entry["name"] == "first line reset_epoch: true second line"
        assert entry["reset_epoch"] is False, "the real directive survived the rewrite"
        assert config.reload_config()["reset_keys"] == set(), (
            "a stripped file still forces a retest"
        )
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()


def test_reset_epoch_sequence_entry_is_rewritten_not_deleted(tmp_path, monkeypatch):
    """A model whose first key is the directive parses as ``- reset_epoch: true``.

    Deleting that line would leave the entry's remaining mapping keys without
    their sequence entry and corrupt the document. The rewriter must instead
    flip the boolean in place, preserving the dash, indentation, key spelling,
    and comment: the current reload consumed the directive in memory, and the
    next reload pops a false value instead of forcing another retest.
    """
    import yaml

    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        '  - name: "Dash"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n"
        '      - reset_epoch: true   # first key\n'
        '        id: "plain"\n'
        '      - "reset_epoch" : true\n'
        '        id: "quoted"\n'
        '      - id: "second"\n'
        "        reset_epoch: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        first = config.reload_config()
        assert first["reset_keys"] == {"Dash::plain", "Dash::quoted", "Dash::second"}

        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        assert "      - reset_epoch: false   # first key\n" in remaining, remaining
        assert '      - "reset_epoch" : false\n' in remaining, remaining
        assert "reset_epoch: true" not in remaining, remaining

        parsed = yaml.safe_load(remaining)
        plain, quoted, second = parsed["providers"][0]["models"]
        assert [m["id"] for m in (plain, quoted, second)] == ["plain", "quoted", "second"]
        assert plain["reset_epoch"] is False
        assert quoted["reset_epoch"] is False

        assert config.reload_config()["reset_keys"] == set(), (
            "the rewritten sequence entry still forces a retest"
        )
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()


def test_reset_epoch_anchors_and_aliases_keep_the_document_parseable(
    tmp_path, monkeypatch,
):
    """Anchored values and merge keys are structure, not a line to delete.

    The line rewriter left ``reset_epoch: &flag true`` untouched (the reset
    re-fired on every reload) and deleted the directive from a sole-key
    anchored mapping consumed by ``<<:``, leaving ``<<: &d`` with a null value
    and an unparseable file. Both are rewritten structurally now: the scalar
    becomes ``false``, the anchor stays, and an alias reference is flipped on
    its own line instead of mutating the shared anchor.
    """
    import yaml

    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        '  - name: "Anchor"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    reset_epoch: &flag true\n"
        "    models:\n"
        '      - id: "direct"\n'
        "        reset_epoch: *flag\n"
        '      - <<: &defaults\n'
        "          reset_epoch: true\n"
        '        id: "merged"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        first = config.reload_config()
        assert first["reset_keys"] == {"Anchor::direct", "Anchor::merged"}
        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        assert "reset_epoch: &flag false" in remaining, remaining
        assert "reset_epoch: *flag" not in remaining, remaining
        assert "reset_epoch: true" not in remaining, remaining
        parsed = yaml.safe_load(remaining)
        provider = parsed["providers"][0]
        assert provider["reset_epoch"] is False
        direct, merged = provider["models"]
        assert direct["reset_epoch"] is False
        assert merged["reset_epoch"] is False and merged["id"] == "merged"
        assert config.reload_config()["reset_keys"] == set(), (
            "the rewritten anchors still force a retest"
        )
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()


def test_a_same_line_alias_flips_without_touching_its_sibling(
    tmp_path, monkeypatch,
):
    """The value node of an alias names its anchor, which may share the line.

    Treating the node's end mark as a direct value rewrote the *anchor's*
    scalar (a sibling key such as ``archived``) and left the directive in
    place. The token after the colon is the reference; only that flips.
    """
    import yaml

    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        '  - name: "Cross"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n"
        '      - {id: "m", archived: &flag true, reset_epoch: *flag}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        assert config.reload_config()["reset_keys"] == {"Cross::m"}
        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        assert "archived: &flag true" in remaining, remaining
        assert "reset_epoch: false" in remaining, remaining
        entry = yaml.safe_load(remaining)["providers"][0]["models"][0]
        assert entry["archived"] is True, "the sibling anchor was flipped"
        assert entry["reset_epoch"] is False
        assert config.reload_config()["reset_keys"] == set(), (
            "the same-line alias still forces a retest"
        )
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()


def test_two_aliases_of_one_anchor_do_not_rewrite_the_same_span_twice(
    tmp_path, monkeypatch,
):
    """Two directives sharing an anchor each flip their own token.

    Recording the anchor's span for both references applied the replacement
    twice (``&f falsee``) and made the next reload unparseable. One directive
    is the anchor's owner; the other is a next-line alias.
    """
    import yaml

    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        '  - name: "Dup"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n"
        '      - {id: "a", reset_epoch: &f true}\n'
        '      - id: "b"\n'
        "        reset_epoch:\n"
        "          *f\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        first = config.reload_config()
        assert first["reset_keys"] == {"Dup::a", "Dup::b"}
        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        assert "reset_epoch: &f false" in remaining, remaining
        assert "reset_epoch:\n          false" in remaining, remaining
        parsed = yaml.safe_load(remaining)["providers"][0]["models"]
        assert [entry["reset_epoch"] for entry in parsed] == [False, False]
        assert config.reload_config()["reset_keys"] == set(), (
            "the aliased directives still force a retest"
        )
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()


def test_an_anchored_directive_with_its_value_below_is_flipped(
    tmp_path, monkeypatch,
):
    """An anchor or tag may end the key's line with the scalar below it.

    PyYAML resolves ``reset_epoch: &flag`` (newline) ``true`` to a real
    boolean, so the loader consumed the directive; the rewriter used the key
    line's first value character as the scalar and skipped the next line. The
    reset then re-fired on every reload. A sibling alias of that anchor must
    also keep the value it already resolved to.
    """
    import yaml

    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        '  - name: "Anchored"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n"
        '      - id: "anchor"\n'
        "        reset_epoch: &flag\n"
        "          true\n"
        '      - id: "tagged"\n'
        "        reset_epoch: !!bool &other\n"
        '          "true"\n'
        "        archived: *other\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        assert config.reload_config()["reset_keys"] == {
            "Anchored::anchor", "Anchored::tagged"}
        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        assert "reset_epoch: &flag\n          false" in remaining, remaining
        assert "reset_epoch: !!bool &other\n          false" in remaining, remaining
        parsed = yaml.safe_load(remaining)["providers"][0]["models"]
        assert [entry["reset_epoch"] for entry in parsed] == [False, False]
        assert parsed[1]["archived"] is True, "the sibling anchor was flipped"
        assert config.reload_config()["reset_keys"] == set(), (
            "an anchored directive still forces a retest"
        )
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()


def test_a_strip_chomped_block_scalar_directive_is_flipped(
    tmp_path, monkeypatch,
):
    """A tagged block scalar with strip chomping resolves to a real bool.

    ``!!bool >-`` followed by ``true`` on its own line is consumed by the
    loader (the resolved value is exactly ``true``), so the content token is
    the directive; the block indicator and indentation stay untouched.
    """
    import yaml

    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        '  - name: "Block"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n"
        '      - id: "fold"\n'
        "        reset_epoch: !!bool >-\n"
        "          true\n"
        '      - id: "literal"\n'
        "        reset_epoch: !!bool |-\n"
        "          TRUE\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        assert config.reload_config()["reset_keys"] == {
            "Block::fold", "Block::literal"}
        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        assert "reset_epoch: !!bool >-\n          false" in remaining, remaining
        assert "reset_epoch: !!bool |-\n          false" in remaining, remaining
        parsed = yaml.safe_load(remaining)["providers"][0]["models"]
        assert [entry["reset_epoch"] for entry in parsed] == [False, False]
        assert config.reload_config()["reset_keys"] == set(), (
            "a block-scalar directive still forces a retest"
        )
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()


def test_a_sibling_alias_keeps_its_value_when_the_directive_owns_the_anchor(
    tmp_path, monkeypatch,
):
    """Flipping a shared anchor must not turn an aliasing sibling off.

    ``reset_epoch: &flag true, archived: *flag`` shares one scalar node, so
    rewriting the node changed ``archived`` to false as well; the next reload
    then read that as a force-unarchive. The directive flips and the sibling
    alias is inlined with the true value it already had.
    """
    import yaml

    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        '  - name: "Shared"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n"
        '      - {id: "a", reset_epoch: &flag true, archived: *flag}\n'
        '      - id: "b"\n'
        "        reset_epoch: &second\n"
        "          true\n"
        "        archived: *second\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        assert config.reload_config()["reset_keys"] == {
            "Shared::a", "Shared::b"}
        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        parsed = yaml.safe_load(remaining)["providers"][0]["models"]
        assert parsed[0]["reset_epoch"] is False
        assert parsed[0]["archived"] is True, "the sibling alias was flipped"
        assert parsed[1]["reset_epoch"] is False
        assert parsed[1]["archived"] is True, "the sibling alias was flipped"
        assert config.reload_config()["reset_keys"] == set(), (
            "a shared anchor still forces a retest"
        )
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()


def test_next_line_and_tagged_quoted_true_values_are_flipped(
    tmp_path, monkeypatch,
):
    """Accepted boolean spellings may not sit on the key's own line.

    A plain scalar on the following line and an explicitly tagged quoted
    ``"true"`` both parse as real booleans, so the loader consumed them; the
    rewriter skipped both and every later reload re-fired the reset.
    """
    import yaml

    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        '  - name: "Leak"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n"
        '      - id: "next"\n'
        "        reset_epoch:\n"
        "          true\n"
        '      - id: "tagged"\n'
        '        reset_epoch: !!bool "true"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        assert config.reload_config()["reset_keys"] == {
            "Leak::next", "Leak::tagged"}
        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        assert "reset_epoch:\n          false" in remaining, remaining
        assert "reset_epoch: !!bool false" in remaining, remaining
        parsed = yaml.safe_load(remaining)["providers"][0]["models"]
        assert [entry["reset_epoch"] for entry in parsed] == [False, False]
        assert config.reload_config()["reset_keys"] == set(), (
            "an accepted spelling still forces a retest"
        )
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()


def test_reset_epoch_flow_style_is_rewritten_in_place(tmp_path, monkeypatch):
    """A flow mapping has a source span like any other scalar value.

    The old caveat said a flow-style directive is applied but never stripped,
    so it fired on every reload. The node-marked rewrite knows the value's
    columns inside the mapping and flips exactly that token.
    """
    import yaml

    original_models = os.environ["MW_MODELS_YAML"]
    models = tmp_path / "models.yaml"
    models.write_text(
        "providers:\n"
        '  - name: "Flow"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n"
        '      - {id: "flow", reset_epoch: true}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MW_MODELS_YAML", str(models))
    try:
        assert config.reload_config()["reset_keys"] == {"Flow::flow"}
        config._strip_reset_epoch_from_yaml()
        remaining = models.read_text(encoding="utf-8")
        assert '      - {id: "flow", reset_epoch: false}\n' in remaining, remaining
        assert yaml.safe_load(remaining)["providers"][0]["models"][0][
            "reset_epoch"] is False
        assert config.reload_config()["reset_keys"] == set(), (
            "the rewritten flow mapping still forces a retest"
        )
    finally:
        os.environ["MW_MODELS_YAML"] = original_models
        config.reload_config()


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
        with caplog.at_level(logging.WARNING, logger="modelwatcher"), \
                pytest.raises(ValueError, match=r"providers\[0\]\.api_url"):
            # An unresolved placeholder in the URL is now a field-level
            # validation failure (the value is not an absolute URL), but the
            # resolution warning must still name the variable and the field.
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


def _seed_backoff(key: str, monkeypatch) -> None:
    """Seed the real no-progress path; the 50 ms floor would expire mid-test."""
    monkeypatch.setattr(sch, "_MIN_LOOP_WAIT", 60.0)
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
        _seed_backoff(key, monkeypatch)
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
        _seed_backoff(key, monkeypatch)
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


# ── Live batcher limits: a reload must not keep constructor values ──────────


def test_applied_reload_updates_both_live_batchers(app_yaml, monkeypatch):
    """``write_batch_*`` landed on ``c`` while the running batchers kept
    constructor values, so the reload was announced as applied but flushes and
    capacity still followed the old document."""
    config.reload_config()
    write = db.WriteBatcher(flush_interval=2.0, max_buffer=200, max_pending=1000)
    broadcast = sch.BroadcastBatcher(flush_interval=2.0)
    monkeypatch.setattr(db, "write_batcher", write)
    monkeypatch.setattr(sch, "broadcast_batcher", broadcast)
    try:
        _rewrite(app_yaml, "write_batch_interval: 2.0", "write_batch_interval: 7.5")
        _rewrite(app_yaml, "write_batch_max_buffer: 200", "write_batch_max_buffer: 25")
        _rewrite(app_yaml, "write_batch_max_pending: 1000", "write_batch_max_pending: 40")

        config.reload_config()

        assert st.c.write_batch_interval == 7.5
        assert st.c.write_batch_max_buffer == 25
        assert st.c.write_batch_max_pending == 40
        assert write._flush_interval == 7.5
        assert broadcast._flush_interval == 7.5
        assert write._max_buffer == 25
        assert write._max_pending == 40
    finally:
        config.reload_config()


def test_lowering_the_pending_cap_drains_without_revoking_held_slots(fresh_db):
    """The cap is a bound on new work, not a retraction of buffered work."""
    from backend import streaming

    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200, max_pending=1000)
    state = {"status": "online"}
    for index in range(5):
        record = streaming.make_result(
            available=True, success=True, test_type=st.TEST_BENCHMARK,
            timestamp="2026-11-30T00:00:00Z", ts_epoch=1.0 + index,
        )
        assert batcher.add(f"P::m{index}", record, dict(state)) == "buffered"

    batcher.set_buffer_limits(max_buffer=2, max_pending=2)
    assert batcher.pending_count() == 5, "a held slot was revoked"
    assert batcher.is_saturated() is True
    record = streaming.make_result(
        available=True, success=True, test_type=st.TEST_BENCHMARK,
        timestamp="2026-11-30T00:00:06Z", ts_epoch=2.0,
    )
    assert batcher.add("P::m6", record, dict(state)) == "rejected"

    assert asyncio.run(batcher.flush()) is True
    assert batcher.pending_count() == 0
    assert len(db.get_model_history("P::m0", limit=5)) == 1
    assert db.get_model_history("P::m6", limit=5) == []


def test_an_impossible_capacity_pair_is_refused_not_applied(fresh_db):
    batcher = db.WriteBatcher(flush_interval=2.0, max_buffer=10, max_pending=20)
    with pytest.raises(ValueError, match=r"max_pending must be >= max_buffer"):
        batcher.set_buffer_limits(max_buffer=30, max_pending=20)
    assert (batcher._max_buffer, batcher._max_pending) == (10, 20)


# ── Hot-reload analysis: in-memory on the loop, durable on the executor ─────


def test_reload_refreshes_analysis_without_blocking_on_the_write_lock(
        app_yaml, fresh_db, monkeypatch,
):
    """The watcher runs ``reload_config()`` on the event loop.

    The old helper called ``db.persist_trends()`` there, which acquires
    ``_write_lock``: one unrelated commit blocked HTTP, WebSocket, and
    ``/livez`` for its duration. The reload must only refresh memory; the
    write happens later, on the db-owned executor.
    """
    import threading

    class _TrackingLock:
        """Count acquisitions through the module attribute ``db._write_lock``.

        A wall-clock bound here was a throughput ceiling: it failed under CPU
        contention without proving the contract. The reload must not reach the
        durable lock at all, so observing the acquisition is exact and
        machine-speed independent. The proxy delegates to the real ``RLock``,
        which keeps the later async write path working.
        """

        def __init__(self, inner):
            self._inner = inner
            self.acquired = 0

        def acquire(self, *args, **kwargs):
            self.acquired += 1
            return self._inner.acquire(*args, **kwargs)

        def release(self):
            self._inner.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *_exc_info):
            self.release()

    config.reload_config()
    _seed_analysis_cache()
    persisted: list[str] = []
    threads: list[str] = []
    real_run_write = db.run_write
    seen_targets: list[str] = []

    def _persist_spy(*_args, **_kwargs):
        threads.append(threading.current_thread().name)
        persisted.append("called")

    async def _run_write_spy(fn, *args, **kwargs):
        seen_targets.append(getattr(fn, "__name__", repr(fn)))
        return await real_run_write(fn, *args, **kwargs)

    _rewrite(app_yaml, "weights: { ttft_ms: 0.50, tps: 0.50 }",
             "weights: { ttft_ms: 0.40, tps: 0.60 }")
    original_lock = db._write_lock
    tracked_lock = _TrackingLock(original_lock)
    db._write_lock = tracked_lock
    try:
        result = config.reload_config()
    finally:
        db._write_lock = original_lock

    assert tracked_lock.acquired == 0, (
        "reload_config acquired the durable write lock on the event-loop thread"
    )
    assert result["trends"] or result["reliability"]

    monkeypatch.setattr(db, "persist_trends", _persist_spy)
    monkeypatch.setattr(db, "run_write", _run_write_spy)
    assert asyncio.run(config.apply_db_changes(result)) is True
    assert persisted == ["called"], "the async post-apply path never persisted"
    assert "_persist_trends_captured" in seen_targets
    assert threads and threads[0] != threading.main_thread().name, (
        "the analysis write ran on the event-loop thread"
    )


def test_a_buffered_pre_reload_snapshot_cannot_overwrite_the_reload_analysis(
        app_yaml, fresh_db, monkeypatch,
):
    """The batcher flush is the ordering barrier.

    A buffered result snapshot carries the trend map from before the reload.
    Persisting the refreshed analysis first and flushing afterwards let that
    stale snapshot overwrite it (its ``write_seq`` is newer than the stored
    row, and ``persist_trends`` does not advance the sequence).
    """
    from backend import streaming

    config.reload_config()
    key = st.model_registry[0]["id"]
    old_trends = db._serialize_trends({"tps": {"direction": "stable", "change": 0.0}})
    history = [
        {"ts_epoch": 1.0 + index, "test_type": "benchmark", "available": True,
         "success": True, "tps": 10.0 + index * 8.0,
         "timestamp": "2026-11-30T00:00:00Z"}
        for index in range(12)
    ]
    entry = make_cache_entry(
        status="online", total_tests=12, total_success=12, reliability_score=50.0,
        trends={"tps": {"direction": "stable", "change": 0.0}},
        recent_history=history, _write_seq=0,
    )
    saved = dict(st.model_cache)
    st.model_cache.clear()
    st.model_cache[key] = entry
    asyncio.run(db.run_write(db.upsert_model_state, key, {
        "status": "online", "trends_json": old_trends, "write_seq": 0,
        "total_tests": 12, "total_success": 12,
    }))

    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200, max_pending=1000)
    monkeypatch.setattr(db, "write_batcher", batcher)
    record = streaming.make_result(
        available=True, success=True, test_type=st.TEST_BENCHMARK,
        timestamp="2026-11-30T00:00:00Z", ts_epoch=0.5,
    )
    assert batcher.add(key, record, {
        "status": "online", "trends_json": old_trends, "write_seq": 1,
        "total_tests": 12, "total_success": 12, "reliability_score": 50.0,
    }) == "buffered"

    try:
        _rewrite(app_yaml, "weights: { ttft_ms: 0.50, tps: 0.50 }",
                 "weights: { ttft_ms: 0.40, tps: 0.60 }")
        result = config.reload_config()
        refreshed = result["trends"][key]
        assert refreshed != old_trends

        assert asyncio.run(config.apply_db_changes(result)) is True
        assert batcher.pending_count() == 0, "the pre-reload snapshot was not flushed"
        assert asyncio.run(batcher.flush()) is True

        stored = db.get_all_model_states()[key]["trends_json"]
        assert stored == refreshed, (
            "the buffered pre-reload snapshot overwrote the reload's analysis"
        )
    finally:
        _restore_analysis_cache(saved)


# ── R27-I4: a raised history window refills the live cache ──────────────────


def _raise_the_history_windows(app_yaml) -> None:
    """A valid document that raises every window together (validation shape)."""
    _rewrite(app_yaml, "raw_detail_window_seconds: 2592000  # 30 days",
             "raw_detail_window_seconds: 604800  # 7 days")
    _rewrite(app_yaml, "uptime_window: 86400  # 24 hours",
             "uptime_window: 518400  # 6 days")
    _rewrite(app_yaml, "recent_history: 2d", "recent_history: 6d")


def _seed_window_raise(monkeypatch, key: str):
    """Fold chunk-only rows under the old windows; leave one raw row.

    One row is older than the raised 6-day window and supplies
    ``first_ts_epoch``; four sit inside it; the raw row is the only record the
    pre-reload cache holds. Returns ``(now, first_ts, raw_record)``.
    """
    from backend import cold_db, coldstore

    config.reload_config()
    cold_db.reset_generation()
    coldstore.clear_cache()
    h.configure(monkeypatch, window=3 * h.DAY, period=86_400, batch=8, cache_mb=8)
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 5000)
    monkeypatch.setattr(st.c, "max_retries", 0)
    monkeypatch.setattr(st.c, "recent_history_seconds", 2 * h.DAY)
    monkeypatch.setattr(st.c, "uptime_window", h.DAY)
    now = time.time()
    period = 86_400
    start_old = float(int((now - 7 * h.DAY) // period) * period)
    start_recent = float(int((now - 5 * h.DAY) // period) * period)
    rows = [h.record(start_old + 60)]
    rows.extend(
        h.record(start_recent + 60 + index * 60, tps=40.0 + index,
                 available=index != 2, success=index != 2)
        for index in range(4)
    )
    raw = h.record(now - 60)
    rows.append(raw)
    h.seed({key: rows})
    db.reconcile_model_state(full=True)
    assert h.fold(now)["rows"] == 5
    assert h.raw_count(key) == 1
    return now, start_old + 60, raw


def test_a_raised_history_window_refills_the_cached_window(
        app_yaml, fresh_db, monkeypatch):
    """A raise must reload chunk-only rows before the next write publishes.

    ``_refresh_cached_analysis`` only trims, so the old fast path answered from
    the single raw row (100%) while the cold union said 80%, and the card
    default stayed at that raw record. The post-flush refill merges the startup
    loader's window through ``db.merge_recent_history`` and persists the
    recomputed trends.
    """
    key = st.model_registry[0]["id"]
    saved = dict(st.model_cache)
    st.model_cache.clear()
    try:
        now, first_ts, raw = _seed_window_raise(monkeypatch, key)
        entry = make_cache_entry(
            status="online", first_ts_epoch=first_ts,
            recent_history=[db._history_record(dict(raw))],
            total_tests=6, total_success=5,
        )
        st.model_cache[key] = entry

        _raise_the_history_windows(app_yaml)
        result = config.reload_config()
        assert result["history_refill"] is True
        assert len(entry["recent_history"]) == 1, (
            "the synchronous phase must only trim")

        assert asyncio.run(config.apply_db_changes(result)) is True
        assert len(entry["recent_history"]) == 5, (
            "the raised window did not reach the chunk-only rows")
        assert entry["recent_history"][0]["ts_epoch"] > now - 6 * h.DAY
        assert db.calc_uptime_pct(key) == 80.0, (
            "the fast path still published the old short-window rate")

        cold_entry = st.model_cache.pop(key)
        try:
            with db._ReadConn() as conn:
                cold = db.calc_uptime_pct(key, conn=conn)
        finally:
            st.model_cache[key] = cold_entry
        assert cold == 80.0

        plan = stats.plan_chart_read(key, None, None, "card", "benchmark")
        assert plan is not None
        oldest = entry["recent_history"][0]["ts_epoch"]
        assert plan.since == oldest, (
            "the card default did not follow the refilled window's oldest record")
        assert plan.history_covers is True
        assert plan.wide is False
        assert now - plan.since > 4 * h.DAY, (
            "the card default still followed the short pre-raise window")
        stored = db.get_all_model_states()[key]["trends_json"]
        assert stored == db._serialize_trends(entry.get("trends"))
        assert stored is not None, "the refilled window produced no trends"
        assert stored != result["trends"].get(key), (
            "the persisted trends are still the pre-refill map")
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved)


def test_a_first_result_inside_the_window_keeps_the_fast_path(
        app_yaml, fresh_db, monkeypatch):
    """The raised window is intersected with the model's data, not widened."""
    key = st.model_registry[0]["id"]
    saved = dict(st.model_cache)
    st.model_cache.clear()
    try:
        config.reload_config()
        now = time.time()
        first = now - h.DAY
        rows = [
            h.record(first),
            h.record(first + 60, available=False, success=False),
        ]
        h.seed({key: rows})
        db.reconcile_model_state(full=True)
        entry = make_cache_entry(
            status="online", first_ts_epoch=first,
            recent_history=[db._history_record(dict(row)) for row in rows],
            total_tests=2, total_success=1,
        )
        st.model_cache[key] = entry

        _raise_the_history_windows(app_yaml)
        result = config.reload_config()
        assert result["history_refill"] is True
        assert asyncio.run(config.apply_db_changes(result)) is True

        assert len(entry["recent_history"]) == 2
        assert entry["recent_history"][0]["ts_epoch"] == first
        assert db.calc_uptime_pct(key) == 50.0
        plan = stats.plan_chart_read(key, None, None, "card", "benchmark")
        assert plan is not None
        assert plan.since == first, "the card default widened past the data"
        assert plan.history_covers is True
        assert plan.wide is False
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved)


def test_a_failed_refill_read_is_a_contained_cache_failure(
        app_yaml, fresh_db, monkeypatch, caplog):
    """The synchronous maps still persist when the post-flush read fails."""
    key = st.model_registry[0]["id"]
    saved = dict(st.model_cache)
    st.model_cache.clear()
    try:
        config.reload_config()
        now = time.time()
        rows = [h.record(now - 3600 + index * 60, tps=40.0 + index)
                for index in range(6)]
        h.seed({key: rows})
        db.reconcile_model_state(full=True)
        entry = make_cache_entry(
            status="online", first_ts_epoch=rows[0]["ts_epoch"],
            recent_history=[db._history_record(dict(row)) for row in rows],
            total_tests=6, total_success=6,
        )
        st.model_cache[key] = entry

        _raise_the_history_windows(app_yaml)
        result = config.reload_config()
        assert result["history_refill"] is True
        sync_trends = result["trends"][key]

        def _fail(_model_key):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(db, "load_recent_history_for_model", _fail)
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="modelwatcher"):
            assert asyncio.run(config.apply_db_changes(result)) is True

        errors = _error_messages(caplog)
        assert len(errors) == 1, [record.getMessage() for record in errors]
        message = errors[0].getMessage()
        assert "Recent-history refill" in message
        assert "1 model(s)" in message
        assert "disk I/O error" in message
        assert errors[0].exc_info is None
        # The cache stays trimmed (the next reload/startup repairs it), and the
        # synchronous map is what reached the durable row.
        assert len(entry["recent_history"]) == 6
        stored = db.get_all_model_states()[key]["trends_json"]
        assert stored == sync_trends
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved)


def test_a_failed_flush_skips_the_refill_and_the_persist(
        app_yaml, fresh_db, monkeypatch, caplog):
    """The flush is the ordering barrier: without it, neither half may run."""
    key = st.model_registry[0]["id"]
    saved = dict(st.model_cache)
    st.model_cache.clear()
    try:
        config.reload_config()
        now = time.time()
        rows = [h.record(now - 3600 + index * 60, tps=40.0 + index)
                for index in range(6)]
        h.seed({key: rows})
        db.reconcile_model_state(full=True)
        entry = make_cache_entry(
            status="online", first_ts_epoch=rows[0]["ts_epoch"],
            recent_history=[db._history_record(dict(row)) for row in rows],
            total_tests=6, total_success=6,
        )
        st.model_cache[key] = entry

        _raise_the_history_windows(app_yaml)
        result = config.reload_config()
        assert result["history_refill"] is True

        batcher = db.WriteBatcher(
            flush_interval=3600, max_buffer=200, max_pending=1000)

        async def _fail():
            return False

        monkeypatch.setattr(batcher, "flush", _fail)
        monkeypatch.setattr(db, "write_batcher", batcher)
        refills: list[int] = []
        real_load = db.load_all_recent_history

        def _spy(**kwargs):
            refills.append(1)
            return real_load(**kwargs)

        monkeypatch.setattr(db, "load_all_recent_history", _spy)
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="modelwatcher"):
            assert asyncio.run(config.apply_db_changes(result)) is True

        assert refills == [], "the refill ran without the flush barrier"
        errors = _error_messages(caplog)
        assert len(errors) == 1, [record.getMessage() for record in errors]
        message = errors[0].getMessage()
        assert "persist_trends" in message
        assert "history refill is skipped too" in message
        assert len(entry["recent_history"]) == 6
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved)


# ── R4: durable trend persistence is a contained cache failure ──────────────


def _seed_analysis_cache():
    """Install one registered cached model so a reload refreshes its analysis.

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
                result = config.reload_config()
                assert asyncio.run(config.apply_db_changes(result)) is True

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
    app_yaml, fresh_db, monkeypatch, caplog,
):
    """The failure is contained inside apply_db_changes, so awatch keeps running."""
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

    async def fake_broadcast(payload):
        payloads.append(payload)

    monkeypatch.setattr(config, "awatch", fake_awatch)
    monkeypatch.setattr(config, "reload_config", _counting_reload)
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
            result = config.reload_config()
            with pytest.raises(RuntimeError, match="bug"):
                asyncio.run(config.apply_db_changes(result))
    finally:
        _restore_analysis_cache(saved)


def test_watcher_crash_path_contains_an_exception_outside_the_reload(
    app_yaml, monkeypatch, caplog,
):
    """An exception outside ``reload_config`` is still a watcher crash.

    The reload's own unexpected errors are contained (one tracebacked line, the
    watcher keeps watching - see ``test_config_round11``). A bug in the
    post-apply path is outside that boundary: it consumes one restart, keeps
    its traceback, and announces nothing.
    """
    config.reload_config()
    payloads: list[dict] = []
    reloads: list[int] = []
    real_reload = config.reload_config

    def _counting_reload(**kwargs):
        reloads.append(1)
        return real_reload(**kwargs)

    async def fake_awatch(*_args, **_kwargs):
        yield {(1, str(app_yaml))}
        await asyncio.sleep(30)

    async def _bug(_result):
        raise RuntimeError("bug")

    async def fake_broadcast(payload):
        payloads.append(payload)

    monkeypatch.setattr(config, "awatch", fake_awatch)
    monkeypatch.setattr(config, "reload_config", _counting_reload)
    monkeypatch.setattr(config, "apply_db_changes", _bug)
    monkeypatch.setattr(config.ws_mgr, "broadcast", fake_broadcast)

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


# ── A hot reload must not lower the live fold cap under stored chunks ──────
# The live encode cap is ``cold_fold_max_rows * (1 + max_retries)``; a chunk
# written under a larger cap keeps its own ``decode_row_cap`` for reads, but a
# candidate cap below its ``row_count`` would make the next fold of a
# comparable period refuse and back off forever. ``reload_config()`` takes the
# largest stored row count as an explicit argument (the watcher reads
# ``db.max_cold_chunk_row_count()``); the startup calls pass nothing.

GUARD_KEY = "Guard::model"


def _fold_a_500_row_chunk(monkeypatch) -> None:
    """Fold one real 500-row health chunk through the production path."""
    import _cold_helpers as h

    from backend import cold_db, coldstore

    config.reload_config()
    cold_db.reset_generation()
    coldstore.clear_cache()
    # The fold uses the document's own 86400 s period: the period is fixed for
    # the process lifetime, so a test helper must not move it away from the
    # template (a later reload would be refused and the fixture could not
    # restore the suite's config). 500 health rows over 2500 s fit one day.
    h.configure(monkeypatch, window=30 * h.DAY, period=86_400)
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 5000)
    monkeypatch.setattr(st.c, "max_retries", 3)
    start = float(int((time.time() - 40 * h.DAY) // 86_400) * 86_400)
    h.seed({GUARD_KEY: [
        h.record(start + 5 * i, test_type="health", ttft_ms=100.0 + i)
        for i in range(500)
    ]})
    assert h.fold()["rows"] == 500
    assert db.max_cold_chunk_row_count() == 500


def _lower_the_cold_cap(app_yaml) -> None:
    """A document that is valid on its own but yields a 100-row live cap.

    At the document's 86400 s period the health contribution (288) alone would
    exceed a 100-row bound, so the valid low-cap document disables health
    checks; the stored 500-row chunk still makes the candidate cap too small.
    """
    _rewrite(app_yaml, "cold_fold_max_rows: 5000", "cold_fold_max_rows: 100")
    _rewrite(app_yaml, "max_retries: 3", "max_retries: 0")
    _rewrite(
        app_yaml,
        "enabled: true           # true/false - enables lightweight health checks",
        "enabled: false          # true/false - enables lightweight health checks",
    )


def test_a_cold_cap_reduction_below_a_stored_chunk_is_rejected(
    fresh_db, app_yaml, monkeypatch,
):
    """max_rows=100 x (1 + 0) = 100 < 500 must raise before any mutation."""
    _fold_a_500_row_chunk(monkeypatch)
    before = _state_fingerprint()
    _lower_the_cold_cap(app_yaml)

    with pytest.raises(ValueError) as excinfo:
        config.reload_config(cold_store_max_rows=db.max_cold_chunk_row_count())

    message = str(excinfo.value)
    for needle in (
        "metrics.cold_fold_max_rows", "testing.max_retries",
        "100", "500", "keep the current value",
    ):
        assert needle in message, message
    assert _state_fingerprint() == before, "a rejected reload mutated runtime state"
    assert st.c.cold_fold_max_rows == 5000
    assert st.app_cfg["metrics"]["cold_fold_max_rows"] == 5000


def test_a_cold_cap_that_still_covers_the_stored_chunk_applies(
    fresh_db, app_yaml, monkeypatch,
):
    """max_rows=400 x (1 + 3) = 1600 >= 500, so the reload is applied."""
    _fold_a_500_row_chunk(monkeypatch)
    _rewrite(app_yaml, "cold_fold_max_rows: 5000", "cold_fold_max_rows: 400")

    config.reload_config(cold_store_max_rows=db.max_cold_chunk_row_count())

    assert st.c.cold_fold_max_rows == 400
    assert st.app_cfg["metrics"]["cold_fold_max_rows"] == 400
    assert st.c.max_retries == 3


def test_no_stored_count_skips_the_guard(fresh_db, app_yaml, monkeypatch):
    """None is the startup/test path: the chosen cap is accepted."""
    _fold_a_500_row_chunk(monkeypatch)
    _lower_the_cold_cap(app_yaml)

    config.reload_config(cold_store_max_rows=None)

    assert st.c.cold_fold_max_rows == 100
    assert st.c.max_retries == 0


def test_startup_reload_does_not_read_the_cold_store(
    fresh_db, app_yaml, monkeypatch,
):
    """No argument is the startup path: no query, and the chosen cap is accepted."""
    import inspect

    parameter = inspect.signature(config.reload_config).parameters["cold_store_max_rows"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is None

    _fold_a_500_row_chunk(monkeypatch)
    _lower_the_cold_cap(app_yaml)

    def _must_not_be_called():
        raise AssertionError("a startup reload must not query the cold store")

    monkeypatch.setattr(fresh_db, "max_cold_chunk_row_count", _must_not_be_called)
    config.reload_config()  # no keyword argument

    assert st.c.cold_fold_max_rows == 100


def test_watcher_refuses_the_reduction_and_applies_the_next_save(
    fresh_db, app_yaml, monkeypatch, caplog,
):
    """A guard rejection is one line, not a crash; the next save still applies."""
    _fold_a_500_row_chunk(monkeypatch)
    original = app_yaml.read_text(encoding="utf-8")
    before = _state_fingerprint()
    snapshots: dict[str, object] = {}
    payloads: list[dict] = []

    async def fake_awatch(*_args, **_kwargs):
        _lower_the_cold_cap(app_yaml)
        yield {(1, str(app_yaml))}
        await asyncio.sleep(0.05)
        snapshots["after_invalid"] = _state_fingerprint()
        snapshots["payloads_after_invalid"] = list(payloads)
        # Restore the original row bound and period; only the name changes, so
        # the corrected save exercises cap recovery under the running period.
        restored = original.replace(
            'name: "ModelWatcher"', 'name: "Reloaded ModelWatcher"', 1)
        app_yaml.write_text(restored, encoding="utf-8")
        yield {(1, str(app_yaml))}
        await asyncio.sleep(30)

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        broadcasts = _run_watcher(monkeypatch, fake_awatch, payloads)

    messages = [record.getMessage() for record in caplog.records
                if record.levelno >= logging.ERROR]
    fatal = [message for message in messages
             if "FATAL: invalid config hot-reload rejected" in message]
    assert len(fatal) == 1, messages
    assert "metrics.cold_fold_max_rows" in fatal[0], fatal[0]
    assert "testing.max_retries" in fatal[0], fatal[0]
    assert "500" in fatal[0], fatal[0]
    assert not any("Config watcher crashed" in message for message in messages), messages

    assert snapshots["payloads_after_invalid"] == [], (
        "a refused cold-cap reduction was announced as applied")
    assert snapshots["after_invalid"] == before, (
        "a refused cold-cap reduction mutated runtime state")
    assert st.app_cfg["app"]["name"] == "Reloaded ModelWatcher", (
        "the watcher stopped after the refusal")
    assert broadcasts == [{"type": "config_updated"}], broadcasts


# ── The cold chunk period is fixed for the process lifetime ───────────
# ``cold_chunks`` identity is (kind, model_key, test_type, period_start);
# ``period_seconds`` is not in the key, so rows folded under two periods cannot
# share one store (a new sub-period can share an existing chunk's start and the
# merge never verifies). The running period therefore never changes: a reload
# refuses any difference before mutation, and the startup check owns the
# comparison with the durable store. No store read is involved, so a failed
# read cannot bypass the rule and a first fold already in flight cannot commit
# an old-period chunk behind an empty-store snapshot.


def test_a_cold_period_change_is_rejected(fresh_db, app_yaml, monkeypatch):
    """The running 86400 s period must not become a document's 3600 s."""
    _fold_a_500_row_chunk(monkeypatch)
    _rewrite(app_yaml, "cold_chunk_period_seconds: 86400",
             "cold_chunk_period_seconds: 3600")
    before = _state_fingerprint()

    with pytest.raises(ValueError) as excinfo:
        config.reload_config()

    message = str(excinfo.value)
    assert "metrics.cold_chunk_period_seconds" in message, message
    assert "(3600s)" in message, message
    assert "running period (86400s)" in message, message
    assert "Restart the service" in message, message
    assert _state_fingerprint() == before, "a rejected reload mutated runtime state"
    assert st.c.cold_chunk_period_seconds == 86400


def test_a_both_changed_reload_with_an_admissible_cap_refuses_the_period(
    fresh_db, app_yaml, monkeypatch,
):
    """The guards are ordered: a cap that still fits passes, then the period fires."""
    _fold_a_500_row_chunk(monkeypatch)
    _rewrite(app_yaml, "cold_fold_max_rows: 5000", "cold_fold_max_rows: 400")
    _rewrite(app_yaml, "cold_chunk_period_seconds: 86400",
             "cold_chunk_period_seconds: 3600")

    with pytest.raises(ValueError) as excinfo:
        config.reload_config(cold_store_max_rows=db.max_cold_chunk_row_count())

    message = str(excinfo.value)
    assert "metrics.cold_chunk_period_seconds" in message, message
    assert "running period (86400s)" in message, message
    assert "metrics.cold_fold_max_rows" not in message, message


def test_a_reload_with_the_same_period_applies(
    fresh_db, app_yaml, monkeypatch,
):
    _fold_a_500_row_chunk(monkeypatch)
    _rewrite(app_yaml, 'name: "ModelWatcher"', 'name: "Reloaded ModelWatcher"')

    config.reload_config()

    assert st.c.cold_chunk_period_seconds == 86400
    assert st.app_cfg["app"]["name"] == "Reloaded ModelWatcher"


def test_a_folding_change_applies_when_the_period_is_unchanged(
    fresh_db, app_yaml, monkeypatch,
):
    """Disabling folding is hot-reloadable; the geometry owner is unchanged."""
    _fold_a_500_row_chunk(monkeypatch)
    _rewrite(app_yaml, "raw_detail_window_seconds: 2592000",
             "raw_detail_window_seconds: null")

    config.reload_config()

    assert st.c.raw_detail_window_seconds is None
    assert st.c.cold_chunk_period_seconds == 86400


def test_watcher_refuses_the_period_change_and_applies_the_next_save(
    fresh_db, app_yaml, monkeypatch, caplog,
):
    """A period change is one line, not a crash; a corrected save applies."""
    _fold_a_500_row_chunk(monkeypatch)
    before = _state_fingerprint()
    snapshots: dict[str, object] = {}
    payloads: list[dict] = []

    _rewrite(app_yaml, "cold_chunk_period_seconds: 86400",
             "cold_chunk_period_seconds: 3600")

    async def fake_awatch(*_args, **_kwargs):
        yield {(1, str(app_yaml))}  # candidate 3600 vs running 86400
        await asyncio.sleep(0.05)
        snapshots["after_invalid"] = _state_fingerprint()
        snapshots["payloads_after_invalid"] = list(payloads)
        _rewrite(app_yaml, "cold_chunk_period_seconds: 3600",
                 "cold_chunk_period_seconds: 86400")
        _rewrite(app_yaml, 'name: "ModelWatcher"',
                 'name: "Reloaded ModelWatcher"')
        yield {(1, str(app_yaml))}
        await asyncio.sleep(30)

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        broadcasts = _run_watcher(monkeypatch, fake_awatch, payloads)

    messages = [record.getMessage() for record in caplog.records
                if record.levelno >= logging.ERROR]
    fatal = [message for message in messages
             if "FATAL: invalid config hot-reload rejected" in message]
    assert len(fatal) == 1, messages
    assert "metrics.cold_chunk_period_seconds" in fatal[0], fatal[0]
    assert "(3600s)" in fatal[0], fatal[0]
    assert "running period (86400s)" in fatal[0], fatal[0]
    assert "Restart the service" in fatal[0], fatal[0]
    assert not any("Config watcher crashed" in message for message in messages), messages

    assert snapshots["payloads_after_invalid"] == [], (
        "a refused cold-period change was announced as applied")
    assert snapshots["after_invalid"] == before, (
        "a refused cold-period change mutated runtime state")
    assert st.app_cfg["app"]["name"] == "Reloaded ModelWatcher", (
        "the watcher stopped after the refusal")
    assert st.app_cfg["metrics"]["cold_chunk_period_seconds"] == 86400
    assert broadcasts == [{"type": "config_updated"}], broadcasts


def test_the_period_guard_needs_no_store_read(
    fresh_db, app_yaml, monkeypatch, caplog,
):
    """A failed store read cannot skip the period rule: it has no read."""
    _fold_a_500_row_chunk(monkeypatch)

    def _fail():
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(fresh_db, "max_cold_chunk_row_count", _fail)
    _rewrite(app_yaml, "cold_chunk_period_seconds: 86400",
             "cold_chunk_period_seconds: 3600")

    async def fake_awatch(*_args, **_kwargs):
        yield {(1, str(app_yaml))}
        await asyncio.sleep(30)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        broadcasts = _run_watcher(monkeypatch, fake_awatch)

    warnings = [record.getMessage() for record in caplog.records
                if "skipping the cold-cap guard" in record.getMessage()]
    assert len(warnings) == 1, [record.getMessage() for record in caplog.records]
    assert "disk I/O error" in warnings[0], warnings[0]
    assert broadcasts == [], broadcasts
    assert st.c.cold_chunk_period_seconds == 86400, (
        "a failed store read let the period change through")


def test_watcher_skips_the_guard_when_the_stored_count_read_fails(
    fresh_db, app_yaml, monkeypatch, caplog,
):
    """A failed read is one bounded warning; the valid reload still applies."""
    _fold_a_500_row_chunk(monkeypatch)
    _lower_the_cold_cap(app_yaml)

    def _fail():
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(fresh_db, "max_cold_chunk_row_count", _fail)

    async def fake_awatch(*_args, **_kwargs):
        yield {(1, str(app_yaml))}
        await asyncio.sleep(30)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        broadcasts = _run_watcher(monkeypatch, fake_awatch)

    warnings = [record.getMessage() for record in caplog.records
                if "skipping the cold-cap guard" in record.getMessage()]
    assert len(warnings) == 1, [record.getMessage() for record in caplog.records]
    assert "disk I/O error" in warnings[0], warnings[0]
    assert broadcasts == [{"type": "config_updated"}], broadcasts
    assert st.c.cold_fold_max_rows == 100, "the valid reload did not apply"


# ── S3-2: empty WebSocket allowlist on hot reload ──────────────────────────


def test_a_hot_reload_to_an_empty_ws_allowlist_warns_once(app_yaml, caplog):
    """The startup diagnostic must survive the watcher path, once per apply."""
    config.reload_config()
    assert st.c.allowed_ws_origins, "the template ships one origin"
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        config.reload_config()  # startup-shaped: main._startup owns that warning
    assert not [
        record for record in caplog.records
        if config.WS_ORIGINS_EMPTY_WARNING in record.getMessage()
    ], "the apply path duplicated the startup warning"

    _rewrite(
        app_yaml,
        "  allowed_origins:\n    - *site_url",
        "  allowed_origins: []",
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        config.reload_config(log_changes=True)

    warnings = [
        record for record in caplog.records
        if record.levelno == logging.WARNING
        and config.WS_ORIGINS_EMPTY_WARNING in record.getMessage()
    ]
    assert len(warnings) == 1, [record.getMessage() for record in caplog.records]
    assert st.c.allowed_ws_origins == set()
    assert "allowed_ws_origins: 1 → 0 origins (all origins accepted)" in caplog.text
    assert "Config reloaded: no runtime changes" not in caplog.text

    # A watch of an already-empty document that still applies logs it again:
    # the dangerous state is re-announced on every watcher apply, never hidden.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        config.reload_config(log_changes=True)
    assert len([
        record for record in caplog.records
        if record.levelno == logging.WARNING
        and config.WS_ORIGINS_EMPTY_WARNING in record.getMessage()
    ]) == 1


# ── S1-2: the refill must not resurrect a concurrent purge ─────────────────


def _refill_entry(key, rows, *, status="online"):
    entry = make_cache_entry(
        status=status,
        first_ts_epoch=rows[0]["ts_epoch"],
        total_tests=len(rows),
        total_success=sum(1 for row in rows if row.get("success")),
        _write_seq=len(rows),
        uptime_pct=round(
            sum(1 for row in rows if row.get("success")) * 100.0 / len(rows), 1),
    )
    entry["recent_history"] = [db._history_record(dict(row)) for row in rows]
    entry["last_test"] = db._history_record(dict(rows[-1]))
    entry["last_benchmark_epoch"] = rows[-1]["ts_epoch"]
    entry["last_success_test"] = db._history_record(dict(rows[-1]))
    entry["last_success_epoch"] = rows[-1]["ts_epoch"]
    st.model_cache[key] = entry
    return entry


def _durable_uptime(key):
    cached = st.model_cache.pop(key)
    try:
        with db._ReadConn() as conn:
            return db.calc_uptime_pct(key, conn=conn)
    finally:
        st.model_cache[key] = cached


@pytest.mark.parametrize("when", ["before_read", "after_read"])
def test_a_refill_read_cannot_resurrect_a_retention_purge(
        app_yaml, fresh_db, monkeypatch, when):
    """The purge lands before the read and between the read and the merge."""
    config.reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    key = "R28::refill-retention"
    saved = dict(st.model_cache)
    st.model_cache.clear()
    try:
        now = time.time()
        old = h.record(now - 7200, request_id="old", available=False)
        rows = [h.record(now - 300 + index * 30, request_id=f"new{index}",
                         tps=40.0 + index) for index in range(6)]
        h.seed({key: [old, *rows]})
        db.upsert_model_state(key, {
            "status": "online",
            "first_ts_epoch": old["ts_epoch"],
            "total_tests": 7,
            "total_success": 6,
            "write_seq": 7,
            "uptime_pct": 50.0,
        })
        db.commit()
        entry = _refill_entry(key, rows)
        entry["recent_history"].insert(0, db._history_record(dict(old)))
        entry["first_ts_epoch"] = old["ts_epoch"]

        real_load = db.load_recent_history_for_model
        purges: list[int] = []

        def racing_load(model_key):
            if when == "before_read":
                purges.append(db.delete_old_results(
                    now - 3600, db.cache_stamp(), archived_cutoff_epoch=-1))
            snapshot = real_load(model_key)
            if when == "after_read":
                purges.append(db.delete_old_results(
                    now - 3600, db.cache_stamp(), archived_cutoff_epoch=-1))
            return snapshot

        monkeypatch.setattr(db, "load_recent_history_for_model", racing_load)
        maps = asyncio.run(config._refill_cached_history())
        assert maps is not None, "the retry did not produce a merge"

        assert purges[0] == 1, purges
        assert all(deleted == 0 for deleted in purges[1:]), purges
        assert "old" not in [
            record["request_id"] for record in entry["recent_history"]
        ], "the refill resurrected the purged row"
        assert entry["first_ts_epoch"] == pytest.approx(rows[0]["ts_epoch"])
        assert db.calc_uptime_pct(key) == 100.0
        assert _durable_uptime(key) == 100.0, (
            "the cache uptime disagrees with the durable window")

        trends, reliability = maps
        db.persist_trends(trends, reliability)
        stored = db.get_all_model_states()[key]["trends_json"]
        assert stored == db._serialize_trends(entry.get("trends"))
        assert entry["trends"]["since_ts"] == pytest.approx(rows[0]["ts_epoch"])
        assert entry["trends"]["since_ts"] != old["ts_epoch"], (
            "the persisted trends still name the purged start")
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved)


def test_a_refill_read_cannot_resurrect_an_archive_prune(
        app_yaml, fresh_db, monkeypatch):
    """``prune_failures: true`` deletes the trailing failure before the merge."""
    config.reload_config()
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    key = "R28::refill-archive"
    saved = dict(st.model_cache)
    st.model_cache.clear()
    try:
        now = time.time()
        good = [h.record(now - 900 + index * 60, request_id=f"good{index}",
                         tps=40.0 + index) for index in range(5)]
        bad = h.record(now - 120, request_id="bad", available=False)
        h.seed({key: [*good, bad]})
        db.upsert_model_state(key, {
            "status": "error",
            "first_ts_epoch": good[0]["ts_epoch"],
            "total_tests": 6,
            "total_success": 5,
            "write_seq": 6,
            "uptime_pct": 83.3,
        })
        db.commit()
        entry = _refill_entry(key, good, status="error")
        entry["recent_history"].append(db._history_record(dict(bad)))

        real_load = db.load_recent_history_for_model
        prunes: list[dict] = []

        def racing_load(model_key):
            snapshot = real_load(model_key)
            prunes.append(dict(db.prune_trailing_failures_and_set_archived(
                [model_key], "auto")))
            return snapshot

        monkeypatch.setattr(db, "load_recent_history_for_model", racing_load)
        maps = asyncio.run(config._refill_cached_history())
        assert maps is not None
        assert prunes and prunes[0].get(key) == 1, prunes

        assert "bad" not in [
            record["request_id"] for record in entry["recent_history"]
        ], "the refill resurrected the pruned trailing failure"
        assert entry["first_ts_epoch"] == pytest.approx(good[0]["ts_epoch"])
        assert db.calc_uptime_pct(key) == 100.0
        assert _durable_uptime(key) == 100.0

        trends, reliability = maps
        db.persist_trends(trends, reliability)
        stored = db.get_all_model_states()[key]["trends_json"]
        assert stored == db._serialize_trends(entry.get("trends"))
        assert entry["trends"]["since_ts"] == pytest.approx(good[0]["ts_epoch"])
        assert entry["trends"]["since_ts"] != bad["ts_epoch"]
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved)


def test_a_purge_and_refill_under_contention_finish_and_keep_a_newer_write(
        app_yaml, fresh_db, monkeypatch):
    """The purge must not stall behind the refill read, and the union keeps a
    concurrent result write while dropping the pre-delete row."""
    config.reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 30 * h.DAY)
    key = "R28::contention"
    saved = dict(st.model_cache)
    st.model_cache.clear()
    try:
        now = time.time()
        old = h.record(now - 7200, request_id="old", available=False)
        mid = h.record(now - 600, request_id="mid")
        new = h.record(now - 30, request_id="new")
        h.seed({key: [old, mid]})
        db.upsert_model_state(key, {
            "status": "online",
            "first_ts_epoch": old["ts_epoch"],
            "total_tests": 2,
            "total_success": 1,
            "write_seq": 2,
            "uptime_pct": 50.0,
        })
        db.commit()
        entry = _refill_entry(key, [mid])
        entry["recent_history"].insert(0, db._history_record(dict(old)))
        entry["first_ts_epoch"] = old["ts_epoch"]
        stamp = db.cache_stamp()

        real_load = db.load_recent_history_for_model
        entered = threading.Event()
        release = threading.Event()
        calls = {"count": 0}

        def gated_load(model_key):
            calls["count"] += 1
            snapshot = real_load(model_key)  # may predate the purge
            if calls["count"] == 1:
                entered.set()
                assert release.wait(10), "the refill read was never released"
            return snapshot

        monkeypatch.setattr(db, "load_recent_history_for_model", gated_load)
        outcome = {}

        def refill():
            outcome["maps"] = asyncio.run(config._refill_cached_history())

        refill_thread = threading.Thread(target=refill, name="r28-refill")
        refill_thread.start()
        batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200)
        monkeypatch.setattr(db, "write_batcher", batcher)
        deleted = []

        def purge():
            deleted.append(db.delete_old_results(
                now - 3600, stamp, archived_cutoff_epoch=-1))

        try:
            assert entered.wait(5), "the refill never reached its read"
            purge_thread = threading.Thread(target=purge, name="r28-purge")
            purge_thread.start()
            purge_thread.join(5)
            assert not purge_thread.is_alive(), (
                "the purge stalled behind the refill's read")
            assert deleted == [1], deleted

            asyncio.run(db.record_result_async(
                key, new, True, st.model_cache))
            assert batcher.pending_count() == 1
        finally:
            release.set()
            refill_thread.join(10)

        assert not refill_thread.is_alive(), "the refill did not finish"
        assert outcome.get("maps") is not None
        assert [record["request_id"] for record in entry["recent_history"]] == [
            "mid", "new"], "the refill dropped the newer write or kept the purge"
        assert db.calc_uptime_pct(key) == 100.0
        assert asyncio.run(batcher.flush()) is True
        assert [record["request_id"] for record in entry["recent_history"]] == [
            "mid", "new"]
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved)
