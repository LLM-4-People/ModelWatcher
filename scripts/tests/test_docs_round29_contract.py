"""Round-29 documentation drift tests.

Every figure below is derived from its owner rather than copied into prose:
the root README's counts come from the OpenAPI document, ``config/app.yaml.example``,
and ``backend.state``; the QUALITY round index comes from its own headings; the
mono role comes from DESIGN.md's frontmatter, prose, and shipped role table; the
cold ceilings and BUSY/LOCKED sentence come from ``backend.state`` and
``backend.storage``; and the scale-test generator is validated through the same
``validate_documents()`` sequence the deploy preflight calls. AGENTS.md is
deliberately untracked, so its contract skips when the local briefing is absent.
"""
from __future__ import annotations

import copy
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"
QUALITY = ROOT / "docs" / "QUALITY.md"
API = ROOT / "docs" / "API.md"
DEPLOYMENT = ROOT / "docs" / "DEPLOYMENT.md"
DESIGN = ROOT / "DESIGN.md"
AGENTS = ROOT / "AGENTS.md"
APP_EXAMPLE = ROOT / "config" / "app.yaml.example"
SCALE_SCRIPT = ROOT / "scripts" / "util" / "scale_test_db.py"

_NUMBER_WORDS = {
    1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six",
    7: "seven", 8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve",
}


def _flat(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def _word(count: int) -> str:
    word = _NUMBER_WORDS.get(count)
    assert word, f"extend the number-word map for {count}"
    return word


def _openapi_counts() -> tuple[int, int]:
    from backend.main import app

    spec = app.openapi()
    operations = [
        (path, method)
        for path, item in spec["paths"].items()
        for method in item
        if method in {"get", "post", "put", "delete", "patch"}
    ]
    tags = {
        tag
        for item in spec["paths"].values()
        for operation in item.values()
        if isinstance(operation, dict)
        for tag in operation.get("tags", [])
    }
    return len(operations), len(tags)


def _count_claims() -> dict[str, str]:
    """The exact README phrasings for every mutable count claim."""
    import backend.state as st

    app = yaml.safe_load(APP_EXAMPLE.read_text(encoding="utf-8"))
    tiers = [tier["label"] for tier in app["color_thresholds"]["tiers"]]
    views = list(st.CHART_VIEWS)
    test_types = {st.TEST_BENCHMARK, st.TEST_AUDIT, st.TEST_PROBE, st.TEST_HEALTH}
    configs = sorted((ROOT / "config").glob("*.yaml.example"))
    endpoints, tags = _openapi_counts()
    return {
        "endpoints": f"{endpoints} REST endpoints",
        "tags": f"across {tags} tags",
        "tiers": f"{_word(len(tiers))} shipped: {' / '.join(tiers)}",
        "views": f"{_word(len(views))} views ({', '.join(views[:-1])}, {views[-1]})",
        "configs": f"{_word(len(configs))} YAML config files",
        "test_types": f"{_word(len(test_types))} test types",
    }


def _readme_count_errors(text: str) -> list[str]:
    claims = _count_claims()
    errors = [f"README lost its {name} claim: {claim!r}"
              for name, claim in claims.items() if claim not in text]
    endpoint_values = set(re.findall(r"(\d+) REST endpoints", text))
    expected_endpoints = claims["endpoints"].split()[0]
    if endpoint_values != {expected_endpoints}:
        errors.append(
            f"README REST-endpoint counts {sorted(endpoint_values)} != "
            f"{expected_endpoints}")
    return errors


def test_root_readme_counts_match_their_owners_and_mutations_fail():
    """A changed endpoint/tag/tier/view/config/test-type count must fail."""
    text = _flat(README)
    assert _readme_count_errors(text) == [], _readme_count_errors(text)

    claims = _count_claims()
    mutants = {
        "endpoints": text.replace(claims["endpoints"], "99 REST endpoints"),
        "tags": text.replace(claims["tags"], "across 42 tags"),
        "tiers": text.replace(claims["tiers"], "seven shipped: Excellent / Good"),
        "views": text.replace(claims["views"], "nine views (speed, health)"),
        "configs": text.replace(claims["configs"], "twelve YAML config files"),
        "test_types": text.replace(claims["test_types"], "nine test types"),
    }
    for name, mutant in mutants.items():
        assert mutant != text, f"the {name} mutation changed nothing"
        assert _readme_count_errors(mutant), f"the {name} mutation stayed green"


def _anchor(heading: str) -> str:
    anchor = heading.strip().lower()
    anchor = re.sub(r"[^\w\s-]", "", anchor)
    return re.sub(r"[\s]+", "-", anchor)


def test_quality_toc_lists_every_round_and_the_intro_names_the_latest():
    """Every round heading is reachable and the intro range ends at the last one."""
    text = QUALITY.read_text(encoding="utf-8")
    headings = re.findall(r"^### ((?:Round|Rounds) .+ follow-up)$", text, re.M)
    assert headings, "docs/QUALITY.md lost its round headings"
    toc_start = text.index("## Table of contents")
    toc = text[toc_start:text.index("## Purpose", toc_start)]
    missing = [heading for heading in headings
               if f"(#{_anchor(heading)})" not in toc]
    assert not missing, f"QUALITY TOC omits round headings: {missing}"

    latest = max(int(value) for heading in headings
                 for value in re.findall(r"\d+", heading))
    last = headings[-1]
    last_number = max(int(value) for value in re.findall(r"\d+", last))
    assert last_number == latest, (
        f"QUALITY's last round heading is {last!r}, not the newest round-{latest}")
    match = re.search(r"round-6 through round-(\d+) follow-up", _flat(QUALITY))
    assert match, "QUALITY intro no longer states its round range"
    assert int(match.group(1)) == latest, (
        f"QUALITY intro ends at round-{match.group(1)}; last heading is round-{latest}")


def test_release_summaries_state_the_default_branch_ancestry_rule():
    """README/DEVELOPMENT summary wording matches the workflow's Latest rule."""
    phrase = ("previous release's commit is an ancestor of the released commit "
              "on the default branch")
    readme = _flat(README)
    development = _flat(ROOT / "docs" / "DEVELOPMENT.md")
    for label, text in (("README", readme), ("DEVELOPMENT", development)):
        assert phrase in text, f"{label} lost the Latest ancestry rule"
        assert "by commit order" not in text, f"{label} still says by commit order"
    assert "`make_latest` follows commit order" not in development
    assert "commit-order `make_latest`" not in development


def _design_mono_errors(text: str) -> list[str]:
    block = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert block, "DESIGN.md must start with YAML frontmatter"
    mono = yaml.safe_load(block.group(1))["typography"]["mono"]
    size = float(str(mono["fontSize"]).replace("px", ""))
    line_box = round(size * float(mono["lineHeight"]), 1)
    errors = []
    if round(size, 1) != 12.0:
        errors.append(f"frontmatter mono size is {size}, not 12")
    if int(mono["fontWeight"]) != 400:
        errors.append(f"frontmatter mono weight is {mono['fontWeight']}, not 400")
    if line_box != 16.0:
        errors.append(f"frontmatter mono line box is {line_box}px, not 16px")
    if "**Mono** (400, 12 px, 16 px line box / 1.333)" not in " ".join(text.split()):
        errors.append("DESIGN.md prose no longer documents the mono 16px line box")
    row = "| Model id line | Mono | 12 / 400 / 16 |"
    if row not in text:
        errors.append("DESIGN.md role table no longer states 12 / 400 / 16")
    return errors


def test_design_mono_frontmatter_prose_and_role_table_agree():
    """One documented mono role; a mutant frontmatter leading fails."""
    text = DESIGN.read_text(encoding="utf-8")
    assert _design_mono_errors(text) == [], _design_mono_errors(text)
    mutant = text.replace("    lineHeight: 1.333", "    lineHeight: 2.7", 1)
    assert mutant != text, "the mono frontmatter line moved"
    assert _design_mono_errors(mutant), "a 2.7 mono lineHeight stayed green"


def _busy_message(code: int) -> str:
    from backend import storage

    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = code
    return str(storage.database_boot_error(Path("metrics.db"), error))


def test_busy_locked_message_is_quoted_from_the_classifier():
    """The documented lock sentence is the shipped one, not a paraphrase."""
    fragments = (
        "Another process holds a lock on it",
        "stop the other process and retry",
        "Nothing was changed.",
    )
    documents = [("DEPLOYMENT", _flat(DEPLOYMENT))]
    if AGENTS.exists():
        documents.append(("AGENTS", _flat(AGENTS)))
    for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        message = _busy_message(code)
        for fragment in fragments:
            assert fragment in message, (code, message)
            for label, text in documents:
                assert fragment in text, f"{label} lost the shipped lock fragment {fragment!r}"
    for label, text in documents:
        assert "database is in use by another process" not in text, label


def test_agents_cold_ceilings_match_the_state_owners_when_present():
    """AGENTS.md is local; when present, every cold number is the state owner."""
    if not AGENTS.exists():
        pytest.skip("AGENTS.md is not present in this checkout")
    import backend.state as st

    text = AGENTS.read_text(encoding="utf-8")
    for name in ("MAX_DECODE_ROWS", "MAX_DECODE_BYTES", "MAX_DECODE_STRINGS"):
        value = getattr(st, name)
        assert name in text, f"AGENTS.md does not name {name}"
        assert f"{value:,}" in text, f"AGENTS.md does not state {name}={value:,}"
    assert "MAX_DECODE_ROWS × 8 KiB" not in text
    assert "MAX_DECODE_ROWS x 8 KiB" not in text
    assert not re.search(r"1,000,000\s*(?:rows|\))", text)

    # Both state export surfaces must carry the byte and string owners.
    prefixes = (
        "- `state.py`: Root of the dependency tree",
        "| `state.py` | `c` (empty SimpleNamespace",
    )
    export_lines = [
        line for line in text.splitlines() if line.startswith(prefixes)
    ]
    assert len(export_lines) == 2, "AGENTS.md state export lists moved"
    for line in export_lines:
        for name in ("MAX_DECODE_BYTES", "MAX_DECODE_STRINGS"):
            assert name in line, f"AGENTS.md state export list omits {name}"


def test_security_pii_wording_matches_the_scrubber():
    """The PII sentence names the shipped prefix classes and its residual."""
    from backend import security

    text = _flat(ROOT / "SECURITY.md")
    pattern = security._PII_RE.pattern
    for fragment in ("AIza", "xai-", "Bearer\\s+", "org-", "proj_",
                     "[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"):
        assert fragment in pattern, f"security._PII_RE lost {fragment!r}"
    for claim in ("AIza", "xai-", "Bearer ", "org IDs", "project IDs", "UUIDs"):
        assert claim in text, f"SECURITY.md lost the PII claim {claim!r}"
    assert "recognised prefix" in text
    assert "not guaranteed to be redacted" in text


def test_push_per_source_cap_is_documented_from_its_owners():
    """The config example, validator key set, API error, and prose agree."""
    from backend import config_validation as cv
    from backend import ipbucket, push_routes

    example = yaml.safe_load(APP_EXAMPLE.read_text(encoding="utf-8"))
    push = example["notifications"]["push"]
    assert push["max_per_source"] == 3
    cv.validate_app_config(copy.deepcopy(example))
    invalid = copy.deepcopy(example)
    invalid["notifications"]["push"]["max_per_source"] = 0
    with pytest.raises(ValueError, match="max_per_source"):
        cv.validate_app_config(invalid)
    assert "max_per_source" in cv.APP_KEYS["notifications.push"].required
    api = _flat(API)
    configuration = _flat(ROOT / "docs" / "CONFIGURATION.md")
    assert "notifications.push.max_per_source" in api
    assert push_routes.ERR_SOURCE_SUB_LIMIT in api
    assert "the example uses `3`" in configuration
    assert "durable `max_total`" in configuration
    deployment = _flat(DEPLOYMENT)
    assert "Round 29 adds one more required key" in deployment
    assert "notifications.push.max_per_source" in deployment
    if AGENTS.exists():
        assert "notifications.push.max_per_source" in _flat(AGENTS)

    # Every address-keyed bucket is one client source: the IPv4/`/64` spelling
    # comes from ip_bucket, not a second literal. The per-source 429 is the
    # documented subscribe refusal, not only a rate-limit line.
    assert ipbucket.ip_bucket("203.0.113.7").startswith("v4:")
    prefix = ipbucket.ip_bucket("2001:db8::1").rsplit("/", 1)[1]
    source = f"one IPv4 address or one IPv6 /{prefix}"
    assert source in configuration
    assert source in api
    for key in ("prefs_per_minute", "subscribe_per_minute", "validate_per_minute",
                "client_error_per_minute"):
        row = re.search(rf"\| `{key}` \| int \| ([^|]+)\|",
                        (ROOT / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8"))
        assert row, f"CONFIGURATION lost the {key} row"
        assert "client source" in row.group(1), (key, row.group(1))
    assert "not per client source" in configuration
    raw_example = APP_EXAMPLE.read_text(encoding="utf-8")
    assert "per IP" not in raw_example
    assert "per client source" in raw_example
    if AGENTS.exists():
        agents = _flat(AGENTS)
        assert "per client source" in agents
        assert f"IPv6 /{prefix}" in agents
        assert "429" in agents
        assert push_routes.ERR_SOURCE_SUB_LIMIT in agents
        assert "ERR_SOURCE_SUB_LIMIT" in agents

    # S7-6: only an absent/empty address shares the raw bucket; each
    # unparseable spelling keeps its own. Only the two named modules import
    # ipbucket directly; HTTP/push reach it through the client_bucket bridge.
    architecture = _flat(ROOT / "docs" / "ARCHITECTURE.md")
    for name, text in (("CONFIGURATION.md", configuration),
                       ("ARCHITECTURE.md", architecture)):
        assert "absent or empty" in text, name
        assert "shared `raw:` bucket" in text, name
        assert "each unparseable spelling" in text, name
        assert "`raw:<text>` bucket" in text, name
        assert "one shared `raw:` bucket" not in text, name
        assert "missing/unparseable" not in text, name
    direct = "`http_utils.py` and `websocket.py` are the only direct importers"
    assert direct in architecture
    assert "`http_utils.client_bucket()` is the HTTP and push bridge" in architecture
    assert "`websocket.py` is the WebSocket caller" in architecture
    assert "all import this stdlib-only leaf" not in architecture


def _admission_models(count: int) -> dict:
    return {
        "providers": [{
            "name": "P",
            "api_url": "https://p.invalid/v1",
            "models": [{"id": f"m{index}"} for index in range(count)],
        }],
    }


def _history_budget_facts() -> dict:
    """Every history-admission figure the docs may state, derived from owners."""
    from backend import config_validation as cv
    from backend import hostlimits
    from backend.state import history_cap

    app = yaml.safe_load(APP_EXAMPLE.read_text(encoding="utf-8"))
    metrics, testing = app["metrics"], app["testing"]
    health = testing["health_check"]
    cap = history_cap(
        cv.parse_duration(metrics["recent_history"]),
        health["interval"],
        testing["benchmark"]["interval"],
        health["enabled"],
    )
    container_mib = hostlimits.CONTAINER_MEMORY_FALLBACK_MIB
    budget_limit = (
        metrics["recent_history_memory_budget_mb"] * cv._BYTES_PER_MB
        // cv._history_budget_bytes(1, cap)
    )
    cache_mib = metrics["cold_cache_mb"]
    worst_limit = cv._history_worst_model_limit(cap, cache_mib, container_mib)
    history_limit = min(budget_limit, worst_limit)
    bench = testing["benchmark"]
    shipped_limit = bench["interval"] // cv.STAGGER_SECONDS_PER_MODEL
    # The stagger-true mapping: the first whole second at which the owner
    # admits 56 and 57 models (the cap falls, so the container bound rises).
    available = (container_mib - cv._history_reserved_mib(cache_mib)) * cv._BYTES_PER_MB

    def cap_at(interval: int) -> int:
        return history_cap(
            cv.parse_duration(metrics["recent_history"]),
            health["interval"], interval, health["enabled"])

    def min_interval(models: int) -> int:
        return next(
            interval for interval in range(
                models * cv.STAGGER_SECONDS_PER_MODEL, 300_000)
            if models * cap_at(interval) * cv._HISTORY_WORST_RECORD_BYTES
            <= available
        )

    stagger_56 = min_interval(56)
    stagger_57 = min_interval(57)
    health_only_cap = cap_at(300_000)
    health_only_limit = cv._history_worst_model_limit(
        health_only_cap, cache_mib, container_mib)
    return {
        "cv": cv,
        "cap": cap,
        "container_mib": container_mib,
        "budget_limit": budget_limit,
        "worst_limit": worst_limit,
        "history_limit": history_limit,
        "shipped_limit": shipped_limit,
        "cache_mib": cache_mib,
        "stagger_56": stagger_56,
        "stagger_56_cap": cap_at(stagger_56),
        "stagger_57": stagger_57,
        "stagger_57_cap": cap_at(stagger_57),
        "health_only_cap": health_only_cap,
        "health_only_limit": health_only_limit,
        "limit_1024": cv._history_worst_model_limit(cap, cache_mib, 1024),
        "per_model": (
            cv._history_budget_bytes(1, metrics["recent_history_max_records"])
            / cv._BYTES_PER_MB
        ),
    }


def _history_doc_errors(facts: dict, documents: dict[str, str]) -> list[str]:
    """Every history figure the prose must carry, plus contradictory variants.

    ``documents`` maps ``configuration``/``architecture``/``deployment``/
    ``example`` to flattened text. All occurrences of a repeated claim are
    compared as sets, so one stale duplicate fails even when a correct sibling
    remains.
    """
    cv = facts["cv"]
    errors: list[str] = []
    container = facts["container_mib"]
    history = facts["history_limit"]
    budget = facts["budget_limit"]
    shipped = facts["shipped_limit"]
    baseline = cv._HISTORY_BASELINE_MIB
    chart = cv._HISTORY_MAX_CHART_MIB
    record = cv._HISTORY_RECORD_BYTES
    worst = cv._HISTORY_WORST_RECORD_BYTES

    expected_record_units = {
        "configuration": f"{record:,} bytes/record",
        "architecture": f"{record:,} B/record",
        "deployment": f"{record:,} B/record",
    }
    expected_worst_units = {
        "configuration": f"{worst:,} bytes/record",
        "architecture": f"{worst:,} B/record",
        "deployment": f"{worst:,} B/record",
    }
    for name in ("configuration", "architecture", "deployment"):
        text = documents[name]
        for claim in (
            expected_record_units[name],
            expected_worst_units[name],
            f"{container} MiB container bound",
            f"{history} models",
            f"{shipped} models",
            "stagger: false",
            "real cgroup memory limit",
            f"{baseline} MiB",
            f"{chart} MiB",
            "486-model registry is rejected",
        ):
            if claim not in text:
                errors.append(f"{name} lost {claim!r}")
        if (f"{facts['stagger_56']:,}" not in text
                and str(facts["stagger_56"]) not in text):
            errors.append(f"{name} lost the {facts['stagger_56']}-second stagger pair")
        # A repeated number must be the one owner value everywhere it appears.
        if set(re.findall(r"([\d,]+) (?:B|bytes)/record", text)) != {
                f"{record:,}", f"{worst:,}"}:
            errors.append(
                f"{name} B/record values {sorted(set(re.findall(r'([\d,]+) (?:B|bytes)/record', text))) }"
                f" != {{{record:,}, {worst:,}}}")
        if set(re.findall(r"(\d+) MiB baseline", text)) != {str(baseline)}:
            errors.append(f"{name} baseline figure is not {baseline} MiB")
        if set(re.findall(r"one (\d+) MiB chart", text)) != {str(chart)}:
            errors.append(f"{name} chart figure is not {chart} MiB")
        if "2,864" in text or "13,950" in text:
            errors.append(f"{name} still carries a pre-round-30 history number")
    for name in ("configuration", "deployment"):
        if f"budget {budget}" not in documents[name]:
            errors.append(f"{name} lost the budget-only {budget}-model figure")
        boundary = set(re.findall(r"(\d+)/(\d+) history boundary",
                                  documents[name]))
        if boundary != {(str(history), str(history + 1))}:
            errors.append(f"{name} history boundary is not {history}/{history + 1}")
        if str(facts["stagger_57"]) not in documents[name]:
            errors.append(f"{name} lost the {facts['stagger_57']}-second 57 pair")
        if f"{facts['limit_1024']} models" not in documents[name]:
            errors.append(f"{name} lost the 1024 MiB {facts['limit_1024']}-model bound")
    upgrading = documents["upgrading"]
    for claim in (f"{worst:,} B/record", f"{history} models", str(budget),
                  str(facts["limit_1024"]), f"{facts['stagger_56']:,}",
                  f"{facts['stagger_57']:,}"):
        if claim not in upgrading:
            errors.append(f"UPGRADING v1.2.7 lost {claim!r}")
    bound = set(re.findall(r"history bound is \*{0,2}(\d+) models",
                           documents["configuration"]))
    if bound != {str(history)}:
        errors.append(f"CONFIGURATION history-bound figure is not {history}")

    example = documents["example"]
    example_claims = (
        f"{history} models by history",
        f"({budget} by budget alone)",
        f"{shipped} models",
        "stagger: false",
        f"56 needs benchmark.interval >= {facts['stagger_56']}",
        f"{worst:,} bytes/record",
        f"{container}M",
    )
    for claim in example_claims:
        if claim not in example:
            errors.append(f"config/app.yaml.example lost {claim!r}")
    by_history = set(re.findall(r"(\d+) models by history", example))
    if by_history != {str(history)}:
        errors.append(f"example history figure {sorted(by_history)} != {history}")
    if "121 models by history" in example:
        errors.append("example advertises the budget-only 121 as the history bound")
    # The remedy is the interval alone: disabling stagger lowers the per-model
    # slice but cannot raise the container-derived history bound, so a "56 needs
    # stagger: false" claim sends the operator into a refused boot.
    if re.search(r"56\s+needs\s+stagger:\s*false", example):
        errors.append("example claims 56 models need stagger: false")
    return errors


def _read_history_documents() -> dict[str, str]:
    return {
        "configuration": _flat(ROOT / "docs" / "CONFIGURATION.md"),
        "architecture": _flat(ROOT / "docs" / "ARCHITECTURE.md"),
        "deployment": _flat(DEPLOYMENT),
        "upgrading": _flat(ROOT / "docs" / "UPGRADING.md"),
        "example": _flat(APP_EXAMPLE),
    }


def test_history_budget_docs_use_the_measured_rss_owner():
    """Every documented admission figure derives from the measured owners."""
    facts = _history_budget_facts()
    cv = facts["cv"]

    # The full-document boundaries reproduce through the one loader entry point,
    # with an injected container so the host cannot decide them.
    app = yaml.safe_load(APP_EXAMPLE.read_text(encoding="utf-8"))
    assert facts["cap"] == 720
    assert facts["budget_limit"] == 121
    assert facts["history_limit"] == 55
    assert facts["shipped_limit"] == 48
    assert facts["stagger_56"] == 8_400
    assert facts["stagger_56_cap"] == 715
    assert facts["stagger_57"] == 16_200
    assert facts["stagger_57_cap"] == 703
    assert facts["health_only_limit"] == 58
    assert facts["health_only_cap"] == 691
    assert facts["limit_1024"] == 310

    cv.validate_documents(app, _admission_models(facts["shipped_limit"]), {},
                          container_mib=facts["container_mib"])
    with pytest.raises(ValueError, match=r"stagger") as excinfo:
        cv.validate_documents(
            app, _admission_models(facts["shipped_limit"] + 1), {},
            container_mib=facts["container_mib"])
    assert f"need >= {(facts['shipped_limit'] + 1) * cv.STAGGER_SECONDS_PER_MODEL}s" in str(
        excinfo.value)
    stagger_off = copy.deepcopy(app)
    stagger_off["testing"]["benchmark"]["stagger"] = False
    cv.validate_documents(
        stagger_off, _admission_models(facts["history_limit"]), {},
        container_mib=facts["container_mib"])
    for count in (facts["history_limit"] + 1,
                  facts["health_only_limit"] + 1):
        with pytest.raises(
                ValueError, match=rf"{facts['container_mib']} MB container"):
            cv.validate_documents(
                stagger_off, _admission_models(count), {},
                container_mib=facts["container_mib"])

    # The stagger-true mapping is loadable at the derived intervals and
    # rejects one more at the same container.
    longer = copy.deepcopy(app)
    longer["testing"]["benchmark"]["interval"] = facts["stagger_56"]
    cv.validate_documents(longer, _admission_models(56), {},
                          container_mib=facts["container_mib"])
    # 57 at the 56-model interval is still below the stagger floor; longer_57
    # below exercises the container boundary at 57's own interval.
    with pytest.raises(ValueError, match=r"stagger"):
        cv.validate_documents(longer, _admission_models(57), {},
                              container_mib=facts["container_mib"])
    longer_57 = copy.deepcopy(app)
    longer_57["testing"]["benchmark"]["interval"] = facts["stagger_57"]
    cv.validate_documents(longer_57, _admission_models(57), {},
                          container_mib=facts["container_mib"])
    with pytest.raises(
            ValueError, match=rf"{facts['container_mib']} MB container"):
        cv.validate_documents(longer_57, _admission_models(58), {},
                              container_mib=facts["container_mib"])

    documents = _read_history_documents()
    assert _history_doc_errors(facts, documents) == [], _history_doc_errors(
        facts, documents)
    config_text = documents["configuration"]
    assert f"~{facts['per_model']:.2f} MB/model" in config_text
    # The remedy ownership is stated, not just the numbers: this key moves the
    # budget bound only, while the compose/cgroup limit owns the container.
    assert "The container bound does not move with this key" in config_text
    assert "not a code constant" in config_text
    assert "not a code constant" in documents["architecture"]
    assert "The 128 MB budget does not move that bound" in documents["deployment"]
    assert "383 bytes/record" not in config_text
    assert "383 B/record" not in documents["deployment"]

    if AGENTS.exists():
        agents = _flat(AGENTS)
        assert f"{cv._HISTORY_WORST_RECORD_BYTES:,} B/record" in agents
        assert "cgroup" in agents
        assert f"{facts['container_mib']}M" in agents
        assert f"{facts['shipped_limit']} models" in agents
        assert "stagger: false" in agents
        assert "raising the compose limit" in agents
        assert "never a runtime clamp" in agents


def test_history_budget_doc_mutants_are_rejected():
    """Every owner-derived history figure has a failing mutant."""
    facts = _history_budget_facts()
    documents = _read_history_documents()
    assert _history_doc_errors(facts, documents) == []

    mutants = {
        "baseline": ("configuration", f"{facts['cv']._HISTORY_BASELINE_MIB} MiB",
                     "100 MiB"),
        "chart": ("configuration", f"{facts['cv']._HISTORY_MAX_CHART_MIB} MiB",
                  "50 MiB"),
        "constant": ("architecture",
                     f"{facts['cv']._HISTORY_WORST_RECORD_BYTES:,}",
                     "2,864"),
        "example-count": ("example", f"{facts['history_limit']} models by history",
                          f"{facts['budget_limit']} models by history"),
        "example-remedy": ("example",
                           f"56 needs benchmark.interval >= {facts['stagger_56']}",
                           "56 needs stagger: false or benchmark.interval >= "
                           f"{facts['stagger_56']}"),
        "stagger-interval": ("configuration", str(facts['stagger_57']),
                             "13950"),
        "history-count": ("deployment", f"{facts['history_limit']} models",
                          f"{facts['history_limit'] - 1} models"),
        "upgrading-history": ("upgrading", f"{facts['history_limit']} models",
                              "93 models"),
    }
    for name, (document, old, new) in mutants.items():
        text = documents[document]
        assert old in text, f"the {name} mutant target moved"
        mutated = dict(documents)
        mutated[document] = text.replace(old, new)
        assert _history_doc_errors(facts, mutated), (
            f"the {name} mutant stayed green")


def test_generated_scale_config_passes_the_current_preflight(tmp_path):
    """The generator's app template is validated, not merely written."""
    from backend.config_validation import validate_documents

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copy(APP_EXAMPLE, config_dir / "app.yaml")
    result = subprocess.run(
        [
            sys.executable, str(SCALE_SCRIPT),
            "--providers", "1", "--models-per", "1", "--months", "0.1",
            "--data-dir", str(tmp_path / "data"), "--config-dir", str(config_dir),
        ],
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    app_path = config_dir / "app-scale-test.yaml"
    models_path = config_dir / "models-scale-test.yaml"
    assert app_path.is_file() and models_path.is_file()
    app = yaml.safe_load(app_path.read_text(encoding="utf-8"))
    models = yaml.safe_load(models_path.read_text(encoding="utf-8"))
    # The deploy preflight's one sequence; a generated file missing a required
    # key (the stale 2026-12-01 copy) raises here instead of merely existing.
    validate_documents(app, models, {})

    stale = copy.deepcopy(app)
    del stale["metrics"]["purge_removed_models"]
    with pytest.raises(ValueError, match="purge_removed_models"):
        validate_documents(stale, models, {})
