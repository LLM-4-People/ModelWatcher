"""Config contracts and documentation claims that must match the code.

Round 7 audit-9 findings: an enabled audit with no suites validated and ran
nothing (53); the docs said an invalid hot reload kept the old config while the
watcher exits (54); ``request_options``/``headers`` were unvalidated (55);
``reset_epoch`` stripping ignored ``MW_MODELS_YAML`` (56); the AGENTS module
table drifted from the code (57); the push table documented defaults for
required keys (58); the audits example named the wrong failure mode (59);
``scripts/README.md`` understated the transport-import rule (60); release notes
described round-5 changes as new (61); and ``time_ranges`` rejected the
frontend's existing open-ended ``max`` range (66).

Every assertion is derived from the owner (validator, consumer, gate script,
or JS exports), so a doc or contract edit that disagrees fails here.
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import logging
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
DOCS = ROOT / "docs"
AGENTS = ROOT / "AGENTS.md"
CONFIGURATION = DOCS / "CONFIGURATION.md"
DEPLOYMENT = DOCS / "DEPLOYMENT.md"
SCRIPTS_README = ROOT / "scripts" / "README.md"
AUDITS_EXAMPLE = CONFIG_DIR / "audits.yaml.example"
APP_EXAMPLE = CONFIG_DIR / "app.yaml.example"
MODELS_EXAMPLE = CONFIG_DIR / "models.yaml.example"

VALID_SUITE = {"enabled": True, "stream": True, "count": 1, "url": "https://example.invalid/synbad"}


def _flat(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def _plain(path: Path) -> str:
    """Flat prose with markdown emphasis markers removed."""
    return re.sub(r"\*\*|__", "", _flat(path))


def _example(path: Path) -> str:
    """Flat example-file prose with leading comment markers removed."""
    lines = [re.sub(r"^\s*#\s?", "", line) for line in path.read_text(encoding="utf-8").splitlines()]
    return " ".join(" ".join(lines).split())


def _app_cfg() -> dict:
    from backend.config import _load_yaml

    return _load_yaml("app.yaml")


def _models_cfg() -> dict:
    from backend.config import _load_yaml

    return _load_yaml("models.yaml")


# ── 53: an enabled audit must name an enabled suite ─────────────────────────


@pytest.mark.parametrize(
    "label,audit",
    [
        ("missing suites", {"enabled": True, "interval": 3600}),
        ("empty suites", {"enabled": True, "interval": 3600, "suites": {}}),
        (
            "all suites disabled",
            {"enabled": True, "interval": 3600, "suites": {"synbad": {**VALID_SUITE, "enabled": False}}},
        ),
    ],
)
def test_enabled_audit_requires_an_enabled_suite(label, audit):
    from backend.config import _validate_audits_cfg

    with pytest.raises(ValueError, match=r"audits\.audit\.suites"):
        _validate_audits_cfg({"audit": audit})


def test_disabled_audit_may_omit_suites():
    from backend.config import _validate_audits_cfg

    cfg = _validate_audits_cfg({"audit": {"enabled": False, "interval": 3600}})
    assert cfg["enabled"] is False


def test_valid_audit_with_enabled_suite_is_accepted():
    from backend.config import _validate_audits_cfg

    cfg = _validate_audits_cfg({"audit": {"enabled": True, "interval": 3600, "suites": {"synbad": VALID_SUITE}}})
    assert cfg["suites"]["synbad"]["enabled"] is True


def test_audit_available_warns_when_runtime_state_has_no_enabled_suite(monkeypatch, caplog):
    """Defense in depth: a state forced past the validator still explains itself."""
    from backend import audit
    from backend import state as st

    monkeypatch.setattr(st.c, "audit_enabled", True, raising=False)
    monkeypatch.setattr(st.c, "audit_suites", {"synbad": {**VALID_SUITE, "enabled": False}}, raising=False)
    monkeypatch.setattr(audit, "_audit_no_suites_logged", 0.0)
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        assert audit.audit_available() is False
    messages = [record.getMessage() for record in caplog.records]
    assert any("no suite is enabled" in message for message in messages), messages


# ── 54: invalid hot reload keeps serving; the docs say the same ─────────────


def test_invalid_hot_reload_keeps_serving_and_does_not_apply_partial_config(tmp_path, monkeypatch):
    import backend.config as cfg
    from backend import state as st

    cfg.reload_config()
    before_name = st.c.app_name

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    bad_app = config_dir / "app.yaml"
    bad_app.write_text("app:\n  name: 3\n", encoding="utf-8")
    models = config_dir / "models.yaml"
    models.write_text(MODELS_EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")

    monkeypatch.setattr(cfg, "CONFIG_DIR", config_dir)
    monkeypatch.setenv("MW_APP_YAML", str(bad_app))
    monkeypatch.setenv("MW_MODELS_YAML", str(models))

    async def fake_awatch(*_args, **_kwargs):
        yield {(1, str(bad_app))}
        await asyncio.sleep(30)

    monkeypatch.setattr(cfg, "awatch", fake_awatch)

    async def run():
        task = asyncio.create_task(cfg.config_watcher())
        await asyncio.sleep(0.2)
        assert st.c.app_name == before_name, "a rejected reload partially applied app.yaml"
        assert not task.done(), "the watcher exited instead of keeping the previous config"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())


def test_hot_reload_docs_describe_the_recovery_contract():
    config_text = _plain(CONFIGURATION)
    assert "FATAL: invalid config" in config_text
    assert "previous config is not partially applied" in config_text
    assert "keeps serving the last applied config" in config_text
    assert "keeps watching" in config_text


# ── 55: request_options and headers match their consumer ────────────────────


def _models_with_provider(block: str, value):
    doc = copy.deepcopy(_models_cfg())
    doc["providers"][0][block] = value
    return doc


def _models_with_model_option(options):
    doc = copy.deepcopy(_models_cfg())
    doc["providers"][0]["models"][0]["request_options"] = options
    return doc


@pytest.mark.parametrize(
    "label,options",
    [
        ("string max_tokens", {"max_tokens": "512"}),
        ("zero max_tokens", {"max_tokens": 0}),
        ("negative max_tokens", {"max_tokens": -1}),
        ("string stream_options", {"stream_options": "false"}),
        ("string logprobs", {"logprobs": "true"}),
        ("typo token_param", {"token_param": "completions"}),
        ("unknown option", {"token": "x"}),
    ],
)
def test_invalid_request_options_are_rejected(label, options):
    from backend.config import _validate_models_cfg

    with pytest.raises(ValueError, match=r"request_options"):
        _validate_models_cfg(_models_with_provider("request_options", options))
    with pytest.raises(ValueError, match=r"models\[0\]\.request_options"):
        _validate_models_cfg(_models_with_model_option(options))


@pytest.mark.parametrize(
    "label,headers",
    [
        ("string block", "X-Test: 1"),
        ("non-string value", {"X-Test": 1}),
        ("non-string name", {1: "x"}),
    ],
)
def test_invalid_headers_are_rejected(label, headers):
    from backend.config import _validate_models_cfg

    with pytest.raises(ValueError, match=r"headers"):
        _validate_models_cfg(_models_with_provider("headers", headers))


def test_documented_request_options_validate():
    from backend.config import _validate_models_cfg

    doc = copy.deepcopy(_models_cfg())
    doc["providers"][0]["headers"] = {"X-Custom": "value"}
    doc["providers"][0]["request_options"] = {
        "max_tokens": 512,
        "token_param": "legacy",
        "stream_options": False,
        "logprobs": False,
    }
    doc["providers"][0]["models"][0]["request_options"] = {"token_param": "completion"}
    _validate_models_cfg(doc)


def test_accepted_options_cannot_break_the_token_path(monkeypatch):
    """Any accepted option set must be buildable and safe for the token limit."""
    from backend import state as st
    from backend.streaming import _build_stream_request, extract_completion_tokens

    for name, value in (
        ("test_timeout", 30),
        ("health_max_tokens", 10),
        ("benchmark_target_tokens", 100),
        ("anthropic_thinking_budget", None),
    ):
        monkeypatch.setattr(st.c, name, value, raising=False)

    option_sets = [
        {},
        {"max_tokens": 512},
        {"token_param": "both"},
        {"token_param": "completion"},
        {"token_param": "legacy"},
        {"stream_options": False, "logprobs": False},
        {"max_tokens": 1, "token_param": "legacy", "stream_options": True, "logprobs": True},
    ]
    for api_url in ("https://api.example.invalid/v1", "https://api.anthropic.invalid/v1"):
        for options in option_sets:
            for model_options in ({}, {"token_param": "completion"}):
                for test_type in ("health", "benchmark"):
                    provider = {
                        "api_url": api_url,
                        "api_key": "k",
                        "model_id": "m",
                        "headers": {"X-Test": "1"},
                        "request_options": options,
                        "_model_request_options": model_options,
                    }
                    _url, _body, _headers, limit, is_anthropic, _timeout = _build_stream_request(
                        provider, "hello", test_type
                    )
                    assert isinstance(limit, int) and limit > 0
                    usage = {"output_tokens": limit} if is_anthropic else {"completion_tokens": limit}
                    assert extract_completion_tokens(usage, is_anthropic, limit) == limit


# ── 56: reset_epoch strips the file the loader read ─────────────────────────


def test_reset_epoch_strips_the_loaded_override(tmp_path, monkeypatch):
    import backend.config as cfg

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    override = tmp_path / "models-override.yaml"
    decoy = config_dir / "models.yaml"
    reset_models = """\
providers:
  - name: "Override"
    api_url: "https://example.invalid/v1"
    models:
      - id: "m"
        reset_epoch: true
"""
    decoy_models = """\
providers:
  - name: "Decoy"
    api_url: "https://example.invalid/v2"
    models:
      - id: "other"
        reset_epoch: true
"""
    override.write_text(reset_models, encoding="utf-8")
    decoy.write_text(decoy_models, encoding="utf-8")

    fixture_models = os.environ["MW_MODELS_YAML"]
    fixture_config_dir = cfg.CONFIG_DIR
    monkeypatch.setattr(cfg, "CONFIG_DIR", config_dir)
    monkeypatch.setenv("MW_MODELS_YAML", str(override))
    try:
        first = cfg.reload_config()
        assert first["reset_keys"] == {"Override::m"}
        cfg._strip_reset_epoch_from_yaml()
        assert "reset_epoch: true" not in override.read_text(encoding="utf-8")
        assert "reset_epoch: true" in decoy.read_text(encoding="utf-8"), "rewrote an unrelated file"
        second = cfg.reload_config()
        assert second["reset_keys"] == set(), "the loaded override still forces a retest"
    finally:
        # Put the shared config namespace back on the test fixtures before the
        # monkeypatch fixture unwinds the environment overrides.
        cfg.CONFIG_DIR = fixture_config_dir
        os.environ["MW_MODELS_YAML"] = fixture_models
        cfg.reload_config()


# PyYAML resolves every one of these to a real bool, and the loader treats a
# real True as the one-shot reset directive. The stripper must recognise the
# same vocabulary, otherwise `reset_epoch: True` (the spelling a YAML dump of a
# Python True emits) survives the rewrite and fires on every later reload.
RESET_EPOCH_TRUE_SPELLINGS = (
    "true", "True", "TRUE", "yes", "Yes", "on", "On",
    # YAML's explicit boolean tag: PyYAML resolves it to a real True, so
    # the stripper must remove it too.
    "!!bool true", "!!bool True",
)
RESET_EPOCH_FALSE_SPELLINGS = ("false", "False", "no", "Off")


def test_reset_epoch_strips_every_yaml_true_spelling(tmp_path, monkeypatch):
    import backend.config as cfg

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    override = tmp_path / "models-override.yaml"
    models = [
        f'      - id: "m{index}"\n'
        f"        reset_epoch: {spelling}{'   # one-shot retest' if index == 0 else ''}\n"
        for index, spelling in enumerate(RESET_EPOCH_TRUE_SPELLINGS)
    ]
    models.extend(
        f'      - id: "keep{index}"\n        reset_epoch: {spelling}\n'
        for index, spelling in enumerate(RESET_EPOCH_FALSE_SPELLINGS)
    )
    override.write_text(
        "providers:\n"
        '  - name: "Override"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n" + "".join(models) +
        '  - name: "ProviderLevel"\n'
        '    api_url: "https://example.invalid/v2"\n'
        "    reset_epoch: TRUE\n"
        "    models:\n"
        '      - id: "all"\n'
        '      - id: "documented"\n'
        "        # reset_epoch: yes   (a comment, not a directive)\n",
        encoding="utf-8",
    )
    expected = {f"Override::m{index}" for index in range(len(RESET_EPOCH_TRUE_SPELLINGS))}
    expected |= {"ProviderLevel::all", "ProviderLevel::documented"}

    fixture_models = os.environ["MW_MODELS_YAML"]
    fixture_config_dir = cfg.CONFIG_DIR
    monkeypatch.setattr(cfg, "CONFIG_DIR", config_dir)
    monkeypatch.setenv("MW_MODELS_YAML", str(override))
    try:
        first = cfg.reload_config()
        assert first["reset_keys"] == expected
        cfg._strip_reset_epoch_from_yaml()
        remaining = override.read_text(encoding="utf-8")
        assert "m0" in remaining and "reset_epoch: true" not in remaining
        assert "reset_epoch: True" not in remaining
        assert "reset_epoch: TRUE" not in remaining
        assert "reset_epoch: On" not in remaining
        assert "reset_epoch: yes   (a comment" in remaining, "removed a documented comment"
        for spelling in RESET_EPOCH_FALSE_SPELLINGS:
            assert f"reset_epoch: {spelling}\n" in remaining, spelling
        second = cfg.reload_config()
        assert second["reset_keys"] == set(), "a stripped file still forces a retest"
    finally:
        cfg.CONFIG_DIR = fixture_config_dir
        os.environ["MW_MODELS_YAML"] = fixture_models
        cfg.reload_config()


# ── 57: the AGENTS frontend module table matches the JS exports ─────────────


def _frontend_module_table() -> list[tuple[str, str, str]]:
    text = AGENTS.read_text(encoding="utf-8")
    start = text.index("### Module responsibilities", text.index("## Frontend Module Architecture"))
    end = text.index("### Shared conventions", start)
    rows: list[tuple[str, str, str]] = []
    for line in text[start:end].splitlines():
        if not line.startswith("| `"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 4:
            continue
        module = re.fullmatch(r"`([\w.-]+)`", cells[0])
        if module:
            rows.append((module.group(1), cells[1], cells[3]))
    return rows


def _js_exports(module: str) -> set[str]:
    source = (ROOT / "frontend" / "js" / module).read_text(encoding="utf-8")
    names: set[str] = set()
    for match in re.finditer(r"^export\s+(?:async\s+)?(?:function|const|let|class)\s+([A-Za-z_$][\w$]*)", source, re.M):
        names.add(match.group(1))
    for match in re.finditer(r"^export\s*\{([^}]*)\}", source, re.M):
        for part in match.group(1).split(","):
            part = part.strip()
            if part:
                names.add(part.split(" as ")[-1].strip())
    return names


def _strip_parens(text: str) -> str:
    out: list[str] = []
    depth = 0
    for char in text:
        if char == "(":
            depth += 1
            continue
        if char == ")" and depth:
            depth -= 1
            continue
        if not depth:
            out.append(char)
    return "".join(out)


def test_agents_module_table_names_real_exports():
    if not AGENTS.exists():
        pytest.skip("AGENTS.md is local/untracked and absent in CI")
    rows = _frontend_module_table()
    assert len(rows) >= 20, f"frontend module table has only {len(rows)} rows"
    failures = []
    for module, exports_cell, _role in rows:
        exported = _js_exports(module)
        for name in re.findall(r"`([A-Za-z_$][\w$]*)`", _strip_parens(exports_cell)):
            if name not in exported:
                failures.append(f"{module}: {name}")
        for stale in ("_TYPE_LABELS", "METRIC_LABELS"):
            assert stale not in exports_cell, f"{module} claims a frontend-owned {stale}"
    assert not failures, "AGENTS.md lists identifiers the JS module does not export: " + ", ".join(failures)


def test_agents_prefs_field_list_matches_the_builder():
    if not AGENTS.exists():
        pytest.skip("AGENTS.md is local/untracked and absent in CI")
    row = next(role for module, _exports, role in _frontend_module_table() if module == "prefs.js")
    match = re.search(r"\((\d+) fields: ([^)]*)\)", row)
    assert match, "prefs.js row no longer states its field count and names"
    count, names = int(match.group(1)), [name.strip() for name in match.group(2).split(",")]
    source = (ROOT / "frontend" / "js" / "prefs.js").read_text(encoding="utf-8")
    body = source.split("return {", 1)[1].split("};", 1)[0]
    built = re.findall(r"^\s*([A-Za-z_]\w*):", body, re.M)
    assert count == len(built) == 16, f"AGENTS says {count} fields; buildNotifPrefs returns {len(built)}"
    assert set(names) == set(built), f"AGENTS fields {sorted(set(names) ^ set(built))} differ from the builder"


# ── 58: the app.yaml Default column is the validator's contract ─────────────


def _table_cells(line: str) -> list[str]:
    """Split a markdown table row on unescaped pipes."""
    return [cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def _configuration_tables_with_defaults():
    """Yield (section, key, default_cell, description_cell) for every app.yaml Default table."""
    text = CONFIGURATION.read_text(encoding="utf-8")
    text = text.split("## app.yaml", 1)[1].split("## models.yaml", 1)[0]
    section = None
    header = None
    for line in text.splitlines():
        heading = re.match(r"^#{3,4} `([a-z_][a-z0-9_.]*)`", line)
        if heading:
            section = heading.group(1)
            header = None
            continue
        if line.startswith("|") and "Default" in line and "Field" in line:
            header = _table_cells(line)
            continue
        if header and line.startswith("|"):
            cells = _table_cells(line)
            if len(cells) != len(header) or cells[0].startswith("---"):
                continue
            match = re.fullmatch(r"`([a-z_][a-z0-9_.]*)`", cells[0])
            if match and section:
                default_idx = header.index("Default")
                description_idx = header.index("Description")
                yield section, match.group(1), cells[default_idx], cells[description_idx]
        elif header and not line.startswith("|"):
            header = None


def _without_leaf(cfg: dict, path: str) -> None:
    parts = path.split(".")
    node = cfg
    for part in parts[:-1]:
        node = node[part]
    del node[parts[-1]]


def test_app_yaml_default_column_matches_the_validator():
    from backend.config import _load_yaml, _validate_config

    cfg = _load_yaml("app.yaml")
    seen_required = set()
    seen_optional = set()
    for section, key, default_cell, _description in _configuration_tables_with_defaults():
        path = f"{section}.{key}"
        if any(token in key for token in ("<", "[", "]", "metrics.")):
            continue
        omission = copy.deepcopy(cfg)
        try:
            _without_leaf(omission, path)
        except KeyError:
            pytest.fail(f"documented row {path!r} is not a leaf of the shipped app.yaml")
        if "(required)" in default_cell.lower():
            with pytest.raises(ValueError, match=re.escape(path)):
                _validate_config(omission)
            seen_required.add(path)
        else:
            _validate_config(omission)
            seen_optional.add(path)
    push_keys = {
        f"notifications.push.{key}"
        for key in ("max_per_client", "max_total", "retention_days", "dispatch_concurrency", "dispatch_timeout")
    }
    assert push_keys <= seen_required, f"push keys not documented as required: {sorted(push_keys - seen_required)}"
    assert seen_optional, "no optional key with a documented default is covered"


def test_documented_validation_section_order_matches_the_executed_order():
    """The published order is the validator's call order (A3).

    ``auto_archive`` is validated after ``stalls`` and immediately before
    ``server``; the reference used to list it last, which mattered as soon as
    a future pre-pass or first-error explanation relied on the order.
    """
    text = _plain(CONFIGURATION).replace("`", "")
    assert (
        "app, testing, metrics, stalls, auto_archive, server, websocket, "
        "notifications, color_thresholds, scores, and time_ranges last"
    ) in text


def test_every_required_app_key_has_a_documented_row():
    """Every required ``APP_KEYS`` leaf in a Default table has a row.

    The existing default-column test proves documented -> validator; this is
    the missing reverse direction. Without it, round 10 shipped three
    startup-fatal keys (``testing.max_stream_bytes``,
    ``metrics.recent_history_max_records``, ``websocket.send_timeout_seconds``)
    with no published row, and the suite stayed green.

    Shape triage (verified against the pre-round-10 document, where this check
    flags exactly those three):
    * only sections that expose a ``Field | Type | Default`` table are checked
      (the color-threshold index and shape tables have no Default column);
    * a required key that names its own documented section is skipped (for
      example ``testing.benchmark.prompts``);
    * a dotted row in the ancestor section satisfies a leaf
      (``prompts.suffix``).
    """
    from backend import config_validation

    documented: dict[str, set[str]] = {}
    for section, key, _default, _description in _configuration_tables_with_defaults():
        documented.setdefault(section, set()).add(key)

    missing = []
    for section, spec in config_validation.APP_KEYS.items():
        if section == "root" or section not in documented:
            continue
        rows = documented[section]
        for key in spec.required:
            if key in rows:
                continue
            if any(row.startswith(f"{key}.") for row in rows):
                continue
            if f"{section}.{key}" in config_validation.APP_KEYS:
                continue
            missing.append(f"{section}.{key}")
    assert not missing, (
        "required app.yaml keys with no documented Default-table row: "
        f"{sorted(missing)} - add the row (a missing key fails startup)"
    )


def test_a_required_row_never_claims_a_default():
    """A ``(required)`` row must not also say "Default `X`" in its description.

    ``test_app_yaml_default_column_matches_the_validator`` proves the
    ``(required)`` cell means "omitting this fails validation". A reader who
    omits a required key gets a startup failure, so a number in the description
    is the example's value, not a loader default (R7-6: ``testing.probe.
    retry_backoff`` said ``Default 900`` while the validator rejected its
    absence).
    """
    offenders = [
        f"{section}.{key}"
        for section, key, default_cell, description in _configuration_tables_with_defaults()
        if "(required)" in default_cell.lower() and re.search(r"\bDefault\s+`", description)
    ]
    assert not offenders, (
        "required rows claim a default in their description - state the example "
        f"value instead: {offenders}"
    )


# ── 66/R7-2/R7-3: every accepted model/webhook key is documented ───────────

# Optional model keys that are intentionally absent from the Model fields
# table. Empty today: every accepted key has a row. Add an entry only with the
# reason it is undocumented - the assertion below is the drift guard.
MODEL_KEY_DOC_EXCLUSIONS: frozenset[str] = frozenset()


def _documented_fields(heading: str) -> set[str]:
    """Field names of the markdown table under ``heading`` in CONFIGURATION.md."""
    text = CONFIGURATION.read_text(encoding="utf-8")
    section = text.split(heading, 1)[1].split("\n### ", 1)[0]
    return {
        _table_cells(line)[0].strip("`")
        for line in section.splitlines()
        if line.startswith("| `")
    }


def test_every_optional_model_key_is_documented():
    """Every accepted models.yaml model key has a Model fields row.

    The validator permits exactly ``MODEL_KEYS.allowed``; a permitted key with
    no documentation is an undiscoverable user surface (R7-2: the nine
    metadata overrides were accepted and silently coerced).
    """
    from backend import config_validation

    documented = _documented_fields("### Model fields")
    missing = set(config_validation.MODEL_KEYS.optional) - documented - MODEL_KEY_DOC_EXCLUSIONS
    assert not missing, f"optional models.yaml keys with no Model fields row: {sorted(missing)}"
    stale = documented - set(config_validation.MODEL_KEYS.allowed)
    assert not stale, f"Model fields rows that are not accepted model keys: {sorted(stale)}"


def test_every_webhook_key_is_documented():
    """Every accepted webhook key has a row in the notifications.webhooks table."""
    from backend import config_validation

    documented = {
        field.split(".", 1)[0]
        for field in _documented_fields("#### `notifications.webhooks`")
    }
    allowed = set(config_validation.APP_KEYS["notifications.webhooks"].allowed)
    assert documented == allowed, (
        "notifications.webhooks documentation differs from the validator: "
        f"missing={sorted(allowed - documented)} extra={sorted(documented - allowed)}"
    )


def test_request_options_documented_defaults_are_the_consumer_defaults(monkeypatch):
    """Omitted request_options resolve to the documented consumer defaults."""
    from backend import state as st
    from backend.streaming import _build_stream_request

    section = CONFIGURATION.read_text(encoding="utf-8").split("### `request_options`", 1)[1].split("```yaml", 1)[0]
    documented = {}
    for line in section.splitlines():
        if not line.startswith("| `"):
            continue
        cells = _table_cells(line)
        if len(cells) >= 2:
            documented[cells[0].strip("`")] = cells[1].strip("`")
    assert documented == {
        "token_param": '"both"',
        "stream_options": "true",
        "logprobs": "true",
        "max_tokens": "null",
    }, documented

    for name, value in (
        ("test_timeout", 30),
        ("health_max_tokens", 10),
        ("benchmark_target_tokens", 100),
        ("anthropic_thinking_budget", None),
    ):
        monkeypatch.setattr(st.c, name, value, raising=False)
    provider = {"api_url": "https://api.example.invalid/v1", "api_key": "k", "model_id": "m"}
    _url, body, _headers, limit, _anthropic, _timeout = _build_stream_request(provider, "hi", "benchmark")
    # token_param: "both", stream_options: true, logprobs: true,
    # max_tokens: null -> benchmark target (the documented behaviour).
    assert body["max_completion_tokens"] == body["max_tokens"] == 100
    assert body["stream_options"] == {"include_usage": True}
    assert body["logprobs"] is True
    # health wins over the benchmark target when max_tokens is omitted.
    _url, body, _headers, limit, _anthropic, _timeout = _build_stream_request(provider, "hi", "health")
    assert limit == 10 and body["max_tokens"] == 10


# ── 59: the audits example names the validator's real failure mode ──────────


def test_audits_example_describes_the_validator_failure_mode():
    from backend.config import _validate_audits_cfg

    text = _example(AUDITS_EXAMPLE)
    assert "disables audits entirely" not in text
    assert "fails fast" in text
    assert "exits on hot reload" not in text
    assert "rejects only that save" in text
    assert "keeps the last valid config" in text
    with pytest.raises(ValueError, match=r"audits\.audit\.interval"):
        _validate_audits_cfg({"audit": {"enabled": True, "interval": "6h", "suites": {"synbad": VALID_SUITE}}})


# ── 60: scripts/README names every transport module ────────────────────────


def _import_gate():
    path = ROOT / "scripts" / "util" / "_check_imports.py"
    spec = importlib.util.spec_from_file_location("_check_imports_gate", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    # The gate resolves the backend directory from argv; pytest's argv would
    # point it at this test file instead of ../backend.
    original_argv = sys.argv
    sys.argv = [str(path)]
    try:
        spec.loader.exec_module(module)
    finally:
        sys.argv = original_argv
    return module


def test_scripts_readme_names_every_transport_module():
    gate = _import_gate()
    row = next(
        line for line in SCRIPTS_README.read_text(encoding="utf-8").splitlines()
        if line.startswith("| `util/_check_imports.py`")
    )
    missing = sorted(name for name in gate.TRANSPORT_MODULES if name not in row)
    assert not missing, f"scripts/README.md omits transport modules: {missing}"


# ── 61: release notes are historical, not claims about the current diff ─────


def test_deployment_release_notes_are_historical():
    text = _flat(DEPLOYMENT)
    assert "This release adds" not in text
    assert "Recent releases added" in text


# ── 66: the open-ended max range is configurable ────────────────────────────


def _cfg_with_ranges(*extra):
    cfg = copy.deepcopy(_app_cfg())
    cfg["time_ranges"] = [entry for entry in cfg["time_ranges"] if entry["key"] != "max"]
    cfg["time_ranges"].extend(copy.deepcopy(list(extra)))
    return cfg


def test_max_time_range_is_accepted():
    from backend.config import _validate_config

    _validate_config(_cfg_with_ranges({"key": "max", "label": "All"}))
    _validate_config(_cfg_with_ranges({"key": "max", "label": "All", "seconds": None}))


def test_duplicate_max_time_range_is_rejected():
    from backend.config import _validate_config

    with pytest.raises(ValueError, match=r"only one 'max' entry"):
        _validate_config(_cfg_with_ranges({"key": "max", "label": "All"}, {"key": "max", "label": "All"}))


@pytest.mark.parametrize("seconds", [1, 3600, 0, -1])
def test_max_time_range_rejects_seconds(seconds):
    from backend.config import _validate_config

    with pytest.raises(ValueError, match=r"seconds must be absent or null"):
        _validate_config(_cfg_with_ranges({"key": "max", "label": "All", "seconds": seconds}))


def test_normal_duration_still_validates():
    from backend.config import _validate_config

    _validate_config(_cfg_with_ranges({"key": "180d", "label": "180d"}))


def test_reload_normalizes_max_seconds_to_null(tmp_path, monkeypatch):
    import yaml

    import backend.config as cfg
    from backend import state as st

    example = yaml.safe_load(APP_EXAMPLE.read_text(encoding="utf-8"))
    example["time_ranges"] = [entry for entry in example["time_ranges"] if entry["key"] != "max"]
    example["time_ranges"].append({"key": "max", "label": "All"})
    app_path = tmp_path / "app.yaml"
    app_path.write_text(yaml.safe_dump(example), encoding="utf-8")

    monkeypatch.setenv("MW_APP_YAML", str(app_path))
    try:
        cfg.reload_config()
        entry = next(r for r in st.c.time_ranges if r["key"] == "max")
        assert entry["seconds"] is None
        assert entry["label"] == "All"
    finally:
        monkeypatch.undo()
        cfg.reload_config()


def test_max_range_is_documented_and_shipped_in_the_template():
    assert re.search(r'key:\s*"max"', APP_EXAMPLE.read_text(encoding="utf-8"))
    section = CONFIGURATION.read_text(encoding="utf-8").split("### `time_ranges`", 1)[1].split("#### Eligible ranges", 1)[0]
    assert '"max"' in section
    assert "at most one" in section


def test_reset_epoch_flow_style_is_rewritten_in_place(tmp_path, monkeypatch):
    """A flow mapping is a scalar span, not a documented permanent caveat.

    A flow-style directive applies (the loader sees a real boolean) and the
    node-marked rewriter flips the value's own columns, so the next reload
    sees ``false`` instead of firing the reset again.
    """
    import backend.config as cfg

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    override = tmp_path / "models-flow.yaml"
    override.write_text(
        "providers:\n"
        '  - name: "Flow"\n'
        '    api_url: "https://example.invalid/v1"\n'
        "    models:\n"
        '      - {id: "flow", reset_epoch: true}\n',
        encoding="utf-8",
    )

    fixture_models = os.environ["MW_MODELS_YAML"]
    fixture_config_dir = cfg.CONFIG_DIR
    monkeypatch.setattr(cfg, "CONFIG_DIR", config_dir)
    monkeypatch.setenv("MW_MODELS_YAML", str(override))
    try:
        assert cfg.reload_config()["reset_keys"] == {"Flow::flow"}
        cfg._strip_reset_epoch_from_yaml()
        remaining = override.read_text(encoding="utf-8")
        assert '      - {id: "flow", reset_epoch: false}\n' in remaining, remaining
        assert cfg.reload_config()["reset_keys"] == set(), (
            "the rewritten flow mapping still forces a retest"
        )
    finally:
        cfg.CONFIG_DIR = fixture_config_dir
        os.environ["MW_MODELS_YAML"] = fixture_models
        cfg.reload_config()
