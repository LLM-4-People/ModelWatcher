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
    match = re.search(r"round-6 through round-(\d+) follow-up", _flat(QUALITY))
    assert match, "QUALITY intro no longer states its round range"
    assert int(match.group(1)) == latest, (
        f"QUALITY intro ends at round-{match.group(1)}; last heading is round-{latest}")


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
    from backend import push_routes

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


def test_history_budget_docs_use_the_measured_rss_owner():
    """The documented arithmetic, both bounds, and example fit derive from owners."""
    from backend import config_validation as cv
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
    budget_limit = (
        metrics["recent_history_memory_budget_mb"] * cv._BYTES_PER_MB
        // cv._history_budget_bytes(1, cap)
    )
    worst_limit = cv._history_worst_model_limit(cap, metrics["cold_cache_mb"])
    accepted = min(budget_limit, worst_limit)
    per_model = (
        cv._history_budget_bytes(1, metrics["recent_history_max_records"])
        / cv._BYTES_PER_MB
    )
    assert cap == 720
    assert budget_limit == 121
    assert worst_limit == 93
    assert accepted == 93
    config = _flat(ROOT / "docs" / "CONFIGURATION.md")
    architecture = _flat(ROOT / "docs" / "ARCHITECTURE.md")
    deployment = _flat(DEPLOYMENT)
    assert f"{cv._HISTORY_RECORD_BYTES:,} bytes/record" in config
    assert f"{cv._HISTORY_RECORD_BYTES:,} B/record" in architecture
    assert f"{cv._HISTORY_WORST_RECORD_BYTES:,} bytes/record" in config
    assert f"{cv._HISTORY_WORST_RECORD_BYTES:,} B/record" in architecture
    assert f"{cv._HISTORY_CONTAINER_MIB} MiB container bound" in config
    assert f"{cv._HISTORY_CONTAINER_MIB} MiB container bound" in architecture
    assert f"{cv._HISTORY_CONTAINER_MIB} MiB container bound" in deployment
    assert f"~{per_model:.2f} MB/model" in config
    assert f"{accepted} models" in config
    assert f"{accepted} models" in architecture
    assert f"{accepted} models" in deployment
    assert "383 bytes/record" not in config
    assert "383 B/record" not in deployment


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
