"""Cross-language vocabularies must have one owner, read from the owner.

The frontend and backend share four vocabularies without importing each other:
history sort keys, chart view keys, notification preference keys, and the
history column `field:` names. Before this suite the only contracts were
Python-internal (route vs `state.CHART_VIEWS`, route vs `db.sort_keys()`), so a
JS-only addition or typo was invisible until a user saw the wrong order, a
missing chart pill, a dropped preference, or `--` in a history cell.

Each helper parses JS source text; each test compares the parsed set to the
Python owner. Negative controls feed a fabricated source with an extra key and
require inequality, so a parser that returns the owner's own answer cannot pass.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from backend import db, state

ROOT = Path(__file__).resolve().parents[2]
FRONTEND_JS = ROOT / "frontend" / "js"

# The history table may render a value that is not a `test_results` column only
# if it is explicitly listed here as display-only. Today every field maps to a
# column, so the allowlist is empty on purpose.
DISPLAY_ONLY_HISTORY_FIELDS: frozenset[str] = frozenset()


def _text(name: str) -> str:
    return (FRONTEND_JS / name).read_text(encoding="utf-8")


def _skip_string(text: str, start: int) -> int:
    quote = text[start]
    i = start + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i + 1
        i += 1
    return i


def _block(text: str, marker: str, opener: str) -> str:
    """The balanced ``[...]`` or ``{...}`` that follows ``marker``."""
    start = text.index(marker)
    i = text.index(opener, start)
    closer = "]" if opener == "[" else "}"
    depth = 0
    while i < len(text):
        char = text[i]
        if char in "'\"`":
            i = _skip_string(text, i)
            continue
        if char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return text[text.index(opener, start):i + 1]
        i += 1
    raise AssertionError(f"unbalanced block after {marker!r}")


def history_sort_keys(source: str) -> set[str]:
    """Every `sort:` id declared by BENCH_COLS or HEALTH_COLS."""
    keys: set[str] = set()
    for name in ("BENCH_COLS", "HEALTH_COLS"):
        block = _block(source, f"export const {name} =", "[")
        keys.update(re.findall(r"\bsort:\s*'([^']+)'", block))
    return keys


def history_fields(source: str) -> set[str]:
    """Every `field:` record key declared by BENCH_COLS or HEALTH_COLS."""
    fields: set[str] = set()
    for name in ("BENCH_COLS", "HEALTH_COLS"):
        block = _block(source, f"export const {name} =", "[")
        fields.update(re.findall(r"\bfield:\s*'([^']+)'", block))
    return fields


def chart_view_keys(source: str, const: str) -> list[str]:
    block = _block(source, f"export const {const} =", "[")
    return re.findall(r"\bkey:\s*'([^']+)'", block)


def pref_keys(source: str) -> set[str]:
    """Keys of the object returned by buildNotifPrefs()."""
    start = source.index("export function buildNotifPrefs(")
    block = _block(source[start:], "return {", "{")
    return set(re.findall(r"^\s*([a-z_]+)\s*:", block, re.M))


def settings_keys(state_source: str) -> set[str]:
    block = _block(state_source, "_notifSettings: {", "{")
    return set(re.findall(r"^\s*([a-z_]+)\s*:", block, re.M))


def s_reads(prefs_source: str) -> set[str]:
    return set(re.findall(r"\bs\.([a-z_]+)\b", prefs_source))


def test_history_sort_keys_match_the_db_owner():
    keys = history_sort_keys(_text("modal-history.js"))
    assert keys == set(db.sort_keys()), (
        f"modal-history.js sort ids {sorted(keys)} != db.sort_keys() {sorted(db.sort_keys())}"
    )
    for key in keys:
        column = db._SORT_COLUMNS[key]
        assert db.parse_sort(key).startswith(column)
        assert db.parse_sort("-" + key).startswith(column + " DESC")


def test_history_sort_field_mapping_matches_the_db_owner():
    source = _text("modal-history.js")
    for name in ("BENCH_COLS", "HEALTH_COLS"):
        block = _block(source, f"export const {name} =", "[")
        for sort_key, field in re.findall(r"\bsort:\s*'([^']+)',\s*field:\s*'([^']+)'", block):
            assert db._SORT_COLUMNS[sort_key] == field, (
                f"{name} sorts on {field!r} for {sort_key!r}, "
                f"but the db owner maps it to {db._SORT_COLUMNS[sort_key]!r}"
            )


def test_chart_views_match_the_state_owner():
    chart = _text("chart.js")
    views = chart_view_keys(chart, "CHART_VIEWS")
    assert views == list(state.CHART_VIEWS)
    cards = chart_view_keys(chart, "CARD_VIEWS")
    assert cards == [view for view in views if view != "health"]


def test_notification_prefs_match_the_sanitizer_owner():
    prefs_source = _text("prefs.js")
    keys = pref_keys(prefs_source)
    assert keys == set(state.VALID_PREFS), (
        f"prefs.js fields {sorted(keys)} != state.VALID_PREFS {sorted(state.VALID_PREFS)}"
    )
    settings = settings_keys(_text("state.js"))
    missing = s_reads(prefs_source) - settings
    assert not missing, f"buildNotifPrefs reads undefined _notifSettings keys: {sorted(missing)}"


def test_history_field_names_exist_in_the_api_row_schema():
    # `SCHEMA_SQL` is the single schema owner; PRAGMA reports what it creates.
    conn = sqlite3.connect(":memory:")
    conn.executescript(db.SCHEMA_SQL)
    schema = {row[1] for row in conn.execute("PRAGMA table_info(test_results)")}
    fields = history_fields(_text("modal-history.js"))
    assert fields, "no history fields were parsed"
    unknown = fields - schema - DISPLAY_ONLY_HISTORY_FIELDS
    assert not unknown, (
        f"history columns read keys that the API row does not carry: {sorted(unknown)}"
    )


def test_fabricated_sort_drift_fails_the_contract():
    fabricated = """
export const BENCH_COLS = [
  { id: 'time', sort: 'time', field: 'ts_epoch' },
  { id: 'jitter', sort: 'jitter', field: 'network_jitter_ms' },
];
export const HEALTH_COLS = [];
"""
    assert history_sort_keys(fabricated) != set(db.sort_keys())


def test_fabricated_view_drift_fails_the_contract():
    fabricated = "export const CHART_VIEWS = [{ key: 'speed' }, { key: 'jitter' }];"
    assert chart_view_keys(fabricated, "CHART_VIEWS") != list(state.CHART_VIEWS)


def test_fabricated_pref_drift_fails_the_contract():
    fabricated = """
export function buildNotifPrefs() {
  return {
    enabled: s.enabled,
    jitter_tier: s.jitter_tier,
  };
}
"""
    assert pref_keys(fabricated) != set(state.VALID_PREFS)


def test_fabricated_history_field_drift_fails_the_contract():
    fabricated = """
export const BENCH_COLS = [
  { id: 'tps', sort: 'tps', field: 'tps_typo' },
];
export const HEALTH_COLS = [];
"""
    conn = sqlite3.connect(":memory:")
    conn.executescript(db.SCHEMA_SQL)
    schema = {row[1] for row in conn.execute("PRAGMA table_info(test_results)")}
    assert history_fields(fabricated) - schema - DISPLAY_ONLY_HISTORY_FIELDS
