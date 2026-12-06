"""Round-28 docs/config drift tests.

The Round-28 claims below were split out of ``test_docs_config_contract.py`` so
that module stays near its pre-round-28 size. Every test imports the shared
readers and constants from that module instead of duplicating them; the
assertions themselves are unchanged and still derive each fact from its owner.
"""
from __future__ import annotations

import ast
import copy
import logging
import re
import subprocess
import sys
from pathlib import Path

import pytest
from test_docs_config_contract import (
    APP_EXAMPLE,
    CONFIG_DIR,
    CONFIGURATION,
    DEPLOYMENT,
    DOCS,
    MODELS_EXAMPLE,
    ROOT,
    _app_cfg,
    _example,
    _models_cfg,
    _plain,
    _table_cells,
)

DEVELOPMENT = DOCS / "DEVELOPMENT.md"
API_DOC = DOCS / "API.md"
ARCHITECTURE_DOC = DOCS / "ARCHITECTURE.md"
QUALITY_DOC = DOCS / "QUALITY.md"

# ── Round 28: examples, ceilings, framing, and recovery claims ──────────────
#
# Every assertion below derives its fact from the owner (state constant,
# validator table, middleware message, lifespan AST, workflow pin, storage
# classifier, or shipped JS) rather than copying a second literal into prose.


def test_no_example_claims_the_window_readers_are_raw_only():
    """The raw window is a fold frontier; no example may call it reader-only."""
    for path in sorted(CONFIG_DIR.glob("*.example")):
        assert "read raw rows only" not in _example(path), path
    text = _example(APP_EXAMPLE)
    assert "fold frontier" in text
    assert "fast-path" in text
    assert "union cold_chunks" in text or "cold bridge" in text


_CACHE_FORMULA = re.compile(
    r"`?rows x \((\d+) B \+ (\d+) B x width\) \+ (\d+) B x strings "
    r"\+ string bytes \+ 2 x payload_len`?"
)


def _documented_cache_formula(document: str) -> tuple[int, int, int]:
    match = _CACHE_FORMULA.search(document)
    assert match, "the documented cache charge lost the rows x (...) shape"
    return tuple(int(group) for group in match.groups())


def _documented_cache_charge(
    formula: tuple[int, int, int], *, rows: int, width: int,
    strings: int, string_bytes: int, payload_len: int,
) -> int:
    row_base, per_column, per_string = formula
    return (rows * (row_base + per_column * width) + per_string * strings
            + string_bytes + 2 * payload_len)


def test_the_example_cost_estimates_match_the_coldstore_owners():
    """The cache charge is the decoder's per-row width/string formula.

    The documented expression is evaluated, not merely searched for parts:
    the same literals and row multiplier must produce the owner's answer for a
    one-row and a two-row chunk. A per-chunk base (the old wrong formula) is
    short by the row count, so either row case fails it.
    """
    import yaml

    from backend import coldstore

    # The measured S8-2 shape: 20,000 rows x 53 columns, 10 text columns of 19
    # characters, and a 0.54 MiB compressed payload.
    row = {f"f{index}": 1 for index in range(53)}
    for index in range(0, 50, 5):
        row[f"f{index}"] = "text-value-19chars!"
    width = len(row)
    strings = sum(1 for value in row.values() if isinstance(value, str))
    string_bytes = sum(len(value) for value in row.values() if isinstance(value, str))
    payload_len = int(0.54 * 2**20)
    owner_literals = (
        coldstore._ROW_BYTES_ESTIMATE,
        coldstore._ROW_BYTES_PER_COLUMN,
        coldstore._STRING_BYTES_OVERHEAD,
    )
    documents = {
        "example": _example(APP_EXAMPLE),
        "configuration": _plain(CONFIGURATION),
        "quality": _plain(QUALITY_DOC),
    }
    for name, document in documents.items():
        formula = _documented_cache_formula(document)
        assert formula == owner_literals, f"{name} cache literals {formula}"
        for rows in (1, 2):
            documented = _documented_cache_charge(
                formula, rows=rows, width=width, strings=strings * rows,
                string_bytes=string_bytes * rows, payload_len=payload_len,
            )
            owner = coldstore._decoded_cache_bytes([row] * rows, payload_len)
            assert documented == owner, f"{name}: {rows} rows {documented} != {owner}"

    per_row = coldstore._decoded_cache_bytes([row], 0)
    charge = per_row * 20_000 + 2 * payload_len
    assert round(charge / 2**20) == 81
    text = documents["example"]
    assert "~81 MiB" in text
    assert "64 MB default evicts it" in text
    widths = {int(value) for value in re.findall(r"x\s*(\d+)\s*KiB decoded bytes", text)}
    assert widths == {coldstore._DECODED_ROW_BYTES // 1024}, widths

    config = yaml.safe_load(APP_EXAMPLE.read_text(encoding="utf-8"))
    period = config["metrics"]["cold_chunk_period_seconds"]
    year_chunks = -(-(365 * 86_400) // period)
    match = re.search(r"one chunk a day and (\d+) a year", text)
    assert match, "the example no longer states its yearly chunk count"
    assert int(match.group(1)) == year_chunks


def test_the_provider_block_required_and_optional_sets_match_the_validator():
    """The example's provider headings are the validator's two key sets."""
    from backend import config_validation

    text = MODELS_EXAMPLE.read_text(encoding="utf-8")
    start = text.index("# ── Provider fields")
    end = text.index("# ── Model fields")
    groups = {"required": set(), "optional": set()}
    group = None
    for line in text[start:end].splitlines():
        if line.startswith("# Required:"):
            group = "required"
            continue
        if line.startswith("# Optional:"):
            group = "optional"
            continue
        if group is None:
            continue
        match = re.match(r"^# {3}([a-z_]+)\s{2,}\S", line)
        if match:
            groups[group].add(match.group(1))
    assert groups["required"] == set(config_validation.PROVIDER_KEYS.required)
    assert groups["optional"] == set(config_validation.PROVIDER_KEYS.optional)


def test_the_request_options_split_holds_for_both_api_formats(monkeypatch):
    """max_tokens reaches both formats; the three OpenAI-only keys do not."""
    from backend import state as st
    from backend.streaming import _build_stream_request

    for name, value in (
        ("test_timeout", 30),
        ("health_max_tokens", 10),
        ("benchmark_target_tokens", 100),
        ("anthropic_thinking_budget", None),
    ):
        monkeypatch.setattr(st.c, name, value, raising=False)
    options = {
        "max_tokens": 777,
        "token_param": "legacy",
        "stream_options": False,
        "logprobs": False,
    }
    provider = {
        "api_url": "https://api.anthropic.invalid/v1",
        "api_key": "k",
        "model_id": "m",
        "request_options": options,
    }
    _url, body, _headers, limit, is_anthropic, _timeout = _build_stream_request(
        provider, "hi", "benchmark")
    assert is_anthropic
    assert body["max_tokens"] == limit == 777
    assert not ({"max_completion_tokens", "stream_options", "logprobs"} & body.keys())

    provider["api_url"] = "https://api.example.invalid/v1"
    _url, body, _headers, limit, is_anthropic, _timeout = _build_stream_request(
        provider, "hi", "benchmark")
    assert not is_anthropic
    assert body["max_tokens"] == limit == 777
    assert "max_completion_tokens" not in body  # legacy
    assert "stream_options" not in body and "logprobs" not in body

    example = _example(MODELS_EXAMPLE)
    assert "token_param, stream_options, and logprobs apply to" in example
    assert "max_tokens applies to both API formats" in example
    toc = next(
        line.strip() for line in CONFIGURATION.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("- [request_options]")
    )
    assert "OpenAI-compatible only" in toc
    assert "max_tokens applies to both" in toc


def test_the_stagger_floor_is_the_named_constant_and_the_docs_state_it():
    """The interval/stagger rows name the constant and the archived rule."""
    from backend import config_validation as cv

    section = CONFIGURATION.read_text(encoding="utf-8").split(
        "#### `testing.benchmark`", 1)[1].split("\n#### ", 1)[0]
    rows = {}
    for line in section.splitlines():
        if not line.startswith("| `"):
            continue
        cells = _table_cells(line)
        if len(cells) >= 4:
            rows[cells[0].strip("`")] = cells[3]
    floor = f"{cv.STAGGER_SECONDS_PER_MODEL} s"
    for key in ("interval", "stagger"):
        assert floor in rows[key], (key, rows[key])
    assert "archived" in rows["interval"].lower()

    app = copy.deepcopy(_app_cfg())
    models = copy.deepcopy(_models_cfg())
    count = sum(len(provider.get("models", [])) for provider in models["providers"])
    bench = app["testing"]["benchmark"]
    bench["stagger"] = True
    bench["interval"] = count * cv.STAGGER_SECONDS_PER_MODEL
    cv.validate_benchmark_stagger(app, models)
    bench["interval"] -= 1
    with pytest.raises(ValueError, match=re.escape(str(count * cv.STAGGER_SECONDS_PER_MODEL))):
        cv.validate_benchmark_stagger(app, models)

    models["providers"][0]["models"][0]["archived"] = True
    archived_count = sum(len(provider.get("models", [])) for provider in models["providers"])
    assert archived_count == count, "an archived model must still count"
    bench["interval"] = archived_count * cv.STAGGER_SECONDS_PER_MODEL
    cv.validate_benchmark_stagger(app, models)
    bench["stagger"] = False
    bench["interval"] = 1
    cv.validate_benchmark_stagger(app, models)


def _two_tier_config(tier_count: int) -> dict:
    from backend import config_validation as cv

    cfg = copy.deepcopy(_app_cfg())
    colors = cfg["color_thresholds"]
    colors["tiers"] = colors["tiers"][:tier_count]
    for metric in cv.COLOR_METRIC_KEYS:
        colors[metric]["thresholds"] = colors[metric]["thresholds"][:tier_count]
    cfg["notifications"]["degraded_tps_tier"] = 0
    cfg["notifications"]["degraded_ttft_tier"] = 0
    return cfg


def test_the_tier_minimum_is_the_named_constant_and_the_docs_state_it():
    """Two tiers are the floor; the reference says it and the validator enforces it."""
    from backend import config_validation as cv
    from backend.config import _validate_config

    words = {2: "two", 3: "three", 4: "four", 5: "five"}
    text = _plain(CONFIGURATION)
    assert f"{words[cv.MIN_TIER_COUNT]} or more tiers work" in text

    _validate_config(_two_tier_config(cv.MIN_TIER_COUNT))
    with pytest.raises(ValueError, match=rf"at least {cv.MIN_TIER_COUNT} tiers"):
        _validate_config(_two_tier_config(cv.MIN_TIER_COUNT - 1))


def _startup_node(source: str) -> ast.AsyncFunctionDef:
    return next(
        node for node in ast.parse(source).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_startup"
    )


def _lifespan_task_names() -> set[str]:
    """The task names the non-disabled `_startup` branch actually starts."""
    source = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    startup = _startup_node(source)
    branch = next(
        node for node in ast.walk(startup)
        if isinstance(node, ast.If) and "_disable_tests" in ast.unparse(node.test)
    )
    names: set[str] = set()
    for statement in branch.orelse:
        for call in ast.walk(statement):
            if not isinstance(call, ast.Call):
                continue
            function = ast.unparse(call.func)
            for keyword in call.keywords:
                if (keyword.arg == "name" and isinstance(keyword.value, ast.Constant)
                        and isinstance(keyword.value.value, str)):
                    names.add(keyword.value.value)
            if function.endswith("broadcast_batcher.start"):
                names.add("BroadcastBatcher")
            elif function.endswith("start_favicon_fetch"):
                names.add("favicons")
            elif function.endswith("start_model_info_fetch"):
                names.add("model_info")
    return names


def _normalized_words(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def _missing_task_names(text: str, expected: set[str]) -> list[str]:
    """Lifespan task names absent from a hand-maintained copy of the set."""
    words = _normalized_words(text)
    return sorted(
        name for name in expected if _normalized_words(name) not in words
    )


def test_the_disabled_test_tables_and_log_name_every_lifespan_task():
    """Every MW_DISABLE_TESTS copy enumerates the same lifespan tasks."""
    expected = _lifespan_task_names()
    assert {"scheduler", "BroadcastBatcher", "config_watcher", "favicons",
            "model_info", "cold_fold"} <= expected, expected
    for label, path in (("CONFIGURATION", CONFIGURATION), ("DEPLOYMENT", DEPLOYMENT)):
        row = next(
            line for line in path.read_text(encoding="utf-8").splitlines()
            if line.startswith("| `MW_DISABLE_TESTS`")
        )
        assert not (missing := _missing_task_names(row, expected)), (
            label, missing, row)
        assert "cold storage does not advance" in row

    env_row = next(
        line for line in (ROOT / ".env.example").read_text(
            encoding="utf-8").splitlines()
        if line.startswith("# MW_DISABLE_TESTS")
    )
    assert not (missing := _missing_task_names(env_row, expected)), (
        "ENV_EXAMPLE", missing, env_row)
    assert _missing_task_names(
        env_row.replace("cold_fold", "cold storage"), expected) == ["cold_fold"], (
        "a row mutation that drops a lifespan task must fail the gate")

    source = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    start_doc = ast.get_docstring(_startup_node(source), clean=False) or ""
    assert not (missing := _missing_task_names(start_doc, expected)), (
        "STARTUP_DOC", missing)
    assert _missing_task_names(
        start_doc.replace("cold_fold", "cold storage"), expected) == ["cold_fold"], (
        "a docstring mutation that drops a lifespan task must fail the gate")

    log_line = next(
        ast.literal_eval(node.args[0])
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith("log.info")
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and "MW_DISABLE_TESTS" in node.args[0].value
    )
    for name in expected:
        assert _normalized_words(name) in _normalized_words(log_line), (name, log_line)
    assert "ping" not in log_line


def test_api_rate_limit_sentences_name_the_config_key_without_numbers():
    """API.md carries no second copy of a shipped per-minute value."""
    import yaml

    api = _plain(API_DOC)
    assert not re.search(r"\b\d+\s*/\s*min\b", api)
    example = yaml.safe_load(APP_EXAMPLE.read_text(encoding="utf-8"))
    keys = set(example["notifications"]["rate_limits"])
    named = set(re.findall(r"notifications\.rate_limits\.([a-z_]+)", api))
    assert named == keys, (sorted(named), sorted(keys))


def test_architecture_registry_retry_does_not_claim_track_fail():
    """The registry retry records its own load fact; it never feeds trackFail."""
    text = _plain(ARCHITECTURE_DOC)
    assert "state.registryLoad = 'failed'` through `setRegistryLoad()`" in text
    assert "setRegistryLoad" in text
    assert "registryLoad = 'failed'" in text
    assert "deliberately feeds neither `trackFail()`" in text

    app_js = (ROOT / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
    code = "\n".join(
        line for line in app_js.splitlines() if not line.lstrip().startswith("//")
    )
    assert "setRegistryLoad('failed')" in code
    assert "trackFail(" not in code


def test_configuration_history_reader_claim_names_the_raw_overlay_exception():
    """No unqualified 'every reader' absolute while db.raw_read exists."""
    from backend import db

    assert hasattr(db, "raw_read")
    text = _plain(CONFIGURATION)
    assert "every history/chart/aggregate reader unions raw and cold rows" not in text
    assert "raw-only" in text
    assert "overlay" in text


def test_cold_ceiling_claims_are_derived_from_the_state_owners():
    """Every cold ceiling in prose is the state constant, and the remedies exist."""
    from backend import coldstore
    from backend import state as st

    documents = {
        "CONFIGURATION": CONFIGURATION,
        "ARCHITECTURE": ARCHITECTURE_DOC,
        "DEPLOYMENT": DEPLOYMENT,
        "QUALITY": QUALITY_DOC,
    }
    for label, path in documents.items():
        text = _plain(path)
        assert f"{st.MAX_DECODE_ROWS:,}" in text, label
        assert f"{st.MAX_DECODE_BYTES:,}" in text, label
        assert f"{st.MAX_DECODE_STRINGS:,}" in text, label
        # A stale cold ceiling, not the unrelated pricing rescale (x1,000,000).
        assert not re.search(r"1,000,000\s*(?:rows|\))", text), label
        assert "8 GiB" not in text, label
        assert "clamp" in text.lower(), label
        assert "export" in text and "rebuild" in text, label
        assert "quarantin" in text.lower(), label
        width = coldstore._DECODED_ROW_BYTES // 1024
        assert f"{width} KiB" in text, label

    configuration = _plain(CONFIGURATION)
    assert "assert_group_fits" in configuration
    assert "encode_rows()" in configuration
    assert "cold_fold_refusals()" in configuration


def test_api_documents_the_framing_400s_and_close_contract():
    """The published framing contract is the middleware's messages and rules."""
    from backend import middleware

    api = _plain(API_DOC)
    assert middleware.AMBIGUOUS_FRAMING_400_MESSAGE in api
    assert middleware.UNSUPPORTED_TRANSFER_ENCODING_400_MESSAGE in api
    assert "before the body is used" in api
    assert "Identical duplicate" in api
    assert "keep-alive" in api
    assert "never carries" in api and "close" in api
    assert "httptools" in api and "nginx" in api
    # The over-cap 413 and the direct-ASGI CL+TE 400 drain a bounded prefix;
    # the budget and deadline are the middleware's constants, not prose.
    assert f"{middleware._DRAIN_SLACK_BYTES // 1024} KiB" in api
    assert f"{middleware._DRAIN_DEADLINE_S * 1000:g} ms" in api
    assert "bounded prefix" in api
    assert "best-effort" in api and "reset" in api
    assert "Expect: 100-continue" in api


def test_boot_resource_exhaustion_message_is_documented():
    """FULL/NOMEM are resource errors in the classifier and in the docs."""
    import sqlite3

    from backend import storage

    fragments = (
        "disk or process memory is exhausted",
        "not a damaged database",
        "The file was not changed.",
    )
    documents = (_plain(CONFIGURATION), _plain(ARCHITECTURE_DOC), _plain(DEPLOYMENT))
    for code in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_NOMEM):
        error = sqlite3.OperationalError("resource exhausted")
        error.sqlite_errorcode = code
        message = str(storage.database_boot_error(Path("metrics.db"), error))
        for fragment in fragments:
            assert fragment in message
            for text in documents:
                assert fragment in text or fragment.rstrip(".") in text
        assert "restore" not in message.lower()
        assert "remove it" not in message.lower()


def test_frontend_recovery_contract_is_documented():
    """A failed page re-arms only through Retry; a re-request restores epoch."""
    text = _plain(ARCHITECTURE_DOC)
    assert "_loadMoreFailed" in text
    assert "never re-arms" in text
    assert "Retry is the only path" in text
    assert "successful page" in text and "re-arms" in text
    assert "last_audit_result" in text and "last_audit_epoch" in text
    assert "restores both" in text

    history = (ROOT / "frontend" / "js" / "modal-history.js").read_text(encoding="utf-8")
    assert "!_loadMoreFailed" in history
    modal = (ROOT / "frontend" / "js" / "modal.js").read_text(encoding="utf-8")
    assert "md.last_audit_epoch = latest.ts_epoch" in modal


def test_durability_docs_name_the_round28_owners():
    """The architecture names the generation/purge/CAS/guard owners in code."""
    from backend import cold_db, coltypes, config, db

    text = _plain(ARCHITECTURE_DOC)
    for symbol in (
        "database_generation",
        "history_purge_generation",
        "cache_history_lock",
        "stale_generation_drops",
        "_expected_generation",
        "numeric_sql_guard",
        "validate_stored_cold_geometry",
        "WS_ORIGINS_EMPTY_WARNING",
    ):
        assert symbol in text, symbol
    for owner, name in (
        (db, "database_generation"),
        (db, "history_purge_generation"),
        (db, "cache_history_lock"),
        (coltypes, "numeric_sql_guard"),
        (cold_db, "validate_stored_cold_geometry"),
        (config, "warn_if_ws_origins_empty"),
    ):
        assert hasattr(owner, name), (owner.__name__, name)


def test_one_ws_origins_warning_owner_and_one_startup_call():
    """The literal lives once; startup calls the shared owner rather than copying it."""
    from backend import config

    literal = config.WS_ORIGINS_EMPTY_WARNING
    owners = [
        path.name for path in (ROOT / "backend").glob("*.py")
        if literal in path.read_text(encoding="utf-8")
    ]
    assert owners == ["config.py"], owners
    source = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    calls = [
        ast.unparse(node) for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
    ]
    assert "warn_if_ws_origins_empty(st.c.allowed_ws_origins)" in calls


def test_hot_reload_to_an_empty_ws_allowlist_logs_the_shared_warning(
        tmp_path, monkeypatch, caplog):
    """A reload that empties the allowlist emits the one diagnostic exactly once."""
    import yaml

    import backend.config as cfg

    cfg.reload_config()
    document = yaml.safe_load(APP_EXAMPLE.read_text(encoding="utf-8"))
    document["websocket"]["allowed_origins"] = []
    app_path = tmp_path / "app.yaml"
    app_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    try:
        monkeypatch.setenv("MW_APP_YAML", str(app_path))
        with caplog.at_level(logging.WARNING, logger="modelwatcher"):
            cfg.reload_config(log_changes=True)
        messages = [record.getMessage() for record in caplog.records]
        assert messages.count(cfg.WS_ORIGINS_EMPTY_WARNING) == 1
        caplog.clear()
        monkeypatch.undo()
        with caplog.at_level(logging.WARNING, logger="modelwatcher"):
            cfg.reload_config(log_changes=True)
        messages = [record.getMessage() for record in caplog.records]
        assert messages.count(cfg.WS_ORIGINS_EMPTY_WARNING) == 0
    finally:
        monkeypatch.undo()
        cfg.reload_config()


def test_release_and_lock_step_lists_are_pinned_and_documented():
    """Each pinned step list has its documented count; extra/reorder/substitution/folding are rejected."""
    import _workflow_invocations as wi
    import yaml

    words = {
        1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six",
        7: "seven", 8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve",
    }
    lock_steps = len(wi.REQUIRED_LOCK_STEP_PINS)
    release_steps = len(wi.REQUIRED_RELEASE_STEP_PINS)
    docs = _plain(DEVELOPMENT) + " " + _plain(QUALITY_DOC)
    assert (
        f"{words[lock_steps]} lock steps and {words[release_steps]} release steps"
        in docs
    ), "the documented step counts no longer match the pinned lists"
    for phrase in (
        "inserted", "rewritten", "reordered", "missing step",
        "SHA substitution", "comment-line-backslash", "folded one-line guard",
        "quoted/ordinary-comment", "backslash continuations",
    ):
        assert phrase in docs, phrase

    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    assert wi.required_ci_jobs_errors(ci) == []

    extra = copy.deepcopy(ci)
    extra["jobs"]["lock"]["steps"].insert(
        1, {"name": "Hide the lock diff",
            "run": "git update-index --assume-unchanged requirements.lock"})
    assert wi.required_ci_jobs_errors(extra)

    reordered = copy.deepcopy(ci)
    steps = reordered["jobs"]["lock"]["steps"]
    steps[3], steps[4] = steps[4], steps[3]
    assert wi.required_ci_jobs_errors(reordered)

    missing = copy.deepcopy(ci)
    missing["jobs"]["lock"]["steps"].pop()
    assert wi.required_ci_jobs_errors(missing)

    release_doc = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(encoding="utf-8"))
    assert wi.release_gate_errors(release_doc) == []
    gate = next(
        step for step in release_doc["jobs"]["release"]["steps"]
        if step.get("name") == "Verify CI passed for this commit")
    assert wi.release_gate_step_errors(gate) == []

    substituted = copy.deepcopy(release_doc)
    gate = next(
        step for step in substituted["jobs"]["release"]["steps"]
        if step.get("name") == "Verify CI passed for this commit")
    gate["run"] = gate["run"].replace('"${RESOLVED_SHA}"', '"deadbeef"')
    assert wi.release_gate_step_errors(gate)

    extra_release = copy.deepcopy(release_doc)
    extra_release["jobs"]["release"]["steps"].insert(
        1, {"name": "Rewrite the verifier", "run": "true"})
    assert wi.release_gate_errors(extra_release)


def _collected_tests(paths: list[str]) -> int:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", *paths, "-o", "addopts=", "-q",
         "--collect-only", "-p", "no:cacheprovider"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    match = re.search(r"(\d+) tests collected", result.stdout)
    assert match, result.stdout
    return int(match.group(1))


def _count_claim_errors(text: str, workflow: int, updater_preflight: int,
                        installer: int) -> list[str]:
    """Every occurrence of a repeated suite-count claim must equal its owner.

    Presence-only checks let one stale duplicate survive while the correct
    sibling satisfies the substring. Extracting every match and comparing the
    set makes a duplicate (or a mixed old/new pair) fail.
    """
    errors = []
    for label, pattern, expected in (
        ("workflow/release", r"(\d+) workflow/release|workflow/release set is (\d+)",
         workflow),
        ("updater/preflight deploy",
         r"(\d+) updater/preflight deploy tests", updater_preflight),
        ("installer", r"(\d+) installer tests", installer),
    ):
        found = {
            int(value)
            for match in re.finditer(pattern, text)
            for value in match.groups()
            if value
        }
        if found != {expected}:
            errors.append(f"{label} counts {sorted(found)} != {expected}")
    return errors


def test_documented_workflow_and_deploy_counts_are_the_collected_counts():
    """The prose counts are collected from the suites, not hand-copied."""
    workflow = _collected_tests([
        "scripts/tests/test_workflow_pipelines.py",
        "scripts/tests/test_workflow_security.py",
        "scripts/tests/test_workflow_contracts_round27.py",
        "scripts/tests/test_release_pipeline.py",
        "scripts/tests/test_release_tooling.py",
    ])
    updater_preflight = _collected_tests([
        "scripts/tests/test_deploy_update.py",
        "scripts/tests/test_deploy_config_preflight.py",
    ])
    installer = _collected_tests(["scripts/tests/test_deploy_install.py"])
    quality = _plain(QUALITY_DOC)
    development = _plain(DEVELOPMENT)
    for text in (quality, development):
        assert _count_claim_errors(
            text, workflow, updater_preflight, installer) == [], (
            _count_claim_errors(text, workflow, updater_preflight, installer))
        # Name both deploy populations: the gate's old "deploy tests" label
        # reproduced only the updater/preflight subset, so a stale 144 looked
        # complete while the installer's suite was counted separately.
        assert "deploy tests" not in text.replace(
            "updater/preflight deploy tests", "")
    # A single stale duplicate fails even though a correct occurrence remains.
    mutants = {
        "workflow": (
            quality,
            quality.replace(
                f"workflow/release set is {workflow}",
                f"workflow/release set is {workflow - 1}", 1)),
        "updater": (
            quality,
            quality.replace(
                f"{updater_preflight} updater/preflight deploy tests",
                f"{updater_preflight - 1} updater/preflight deploy tests", 1)),
        "installer": (
            development,
            development.replace(
                f"{installer} installer tests",
                f"{installer - 1} installer tests", 1)),
    }
    for name, (source, mutant) in mutants.items():
        assert mutant != source, f"the {name} mutant changed nothing"
        assert _count_claim_errors(
            mutant, workflow, updater_preflight, installer), (
            f"the {name} stale duplicate stayed green")
