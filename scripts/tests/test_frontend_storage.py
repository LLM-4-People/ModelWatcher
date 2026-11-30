"""The single-owner gate for persisted browser storage keys.

``state.js`` is the only module allowed to spell a ``mw_*`` localStorage key.
The render-blocking FOUC bootstrap in ``routes.py`` and cache.js's IndexedDB
database name are the two documented non-importing surfaces. These tests freeze
the persisted spellings, require every entry to have a consumer, and prove both
gates fail on injected drift.
"""
import re
from pathlib import Path

from _frontend_harness import JS, ROOT, _read

# ── One spelling per localStorage key ────────────────────────────────────────
# Regression: LS was documented as the sole owner, but 11 of its 14 entries had
# no consumers while modules wrote raw literals. Two surfaces cannot import it:
# the render-blocking FOUC bootstrap in routes.py (no ES modules yet) and
# cache.js (its `mw_cache` is an IndexedDB database). Both are held to the map
# here rather than duplicated into it.

SW = ROOT / "frontend" / "sw.js"
_LS_OWNER = "state.js"

# Frozen client-data spellings: renaming one silently drops every browser's
# saved state, so this is a compatibility contract, not a second owner. A new
# key is added here deliberately with its LS entry.
_PERSISTED_LS_KEYS = {
    "mw_client_id", "mw_collapsed", "mw_theme",
    "mw_notif_settings", "mw_notif_history", "mw_notif_read_ids",
    "mw_notif_enabled_at", "mw_notif_local", "mw_notif_enabled_once",
    "mw_sw_cleanup_done", "mw_push_opt_out",
    "mw_chart_range", "mw_chart_view", "mw_chart_since", "mw_chart_until",
    "mw_hist_range", "mw_hist_since", "mw_hist_until",
    "mw_table_cols", "mw_card_view", "mw_acc_collapsed",
    "mw_filters", "mw_buckets2_modal",
}

# Deleted, never read: pre-module theme/push FOUC keys. Keeping the cleanup is
# the migration behavior; they are not application state.
_LS_BOOTSTRAP_LEGACY = {"mw_dh", "mw_pf"}

_LS_NON_LOCALSTORAGE = {
    ("cache.js", "mw_cache"): "IndexedDB database name, not a localStorage key",
}

_LS_ENTRY_RE = re.compile(r"^\s*([A-Z][A-Z0-9_]*):\s*'([^']+)',", re.M)
_LS_LITERAL_RE = re.compile(r"""(['"`])(mw_[a-z0-9_]+)\1""")


def _ls_map() -> dict[str, str]:
    src = _read(_LS_OWNER)
    block = re.search(r"export const LS = \{(.*?)\n\};", src, re.S)
    assert block, "state.js no longer exports an LS object literal"
    return dict(_LS_ENTRY_RE.findall(block.group(1)))


def _stray_ls_literals(paths: list[Path]) -> list[str]:
    """A raw mw_* literal outside the owner, unless it is a declared exception."""
    ls_values = set(_ls_map().values())
    offenders = []
    for path in paths:
        if path.name == _LS_OWNER:
            continue
        src = path.read_text(encoding="utf-8")
        for match in _LS_LITERAL_RE.finditer(src):
            key = match.group(2)
            if key in ls_values or (path.name, key) in _LS_NON_LOCALSTORAGE:
                continue
            offenders.append(f"{path.name}:{src.count(chr(10), 0, match.start()) + 1}: {key}")
    return offenders


def _shipped_frontend_modules() -> list[Path]:
    return [*sorted(JS.glob("*.js")), SW]


def _bootstrap_literals(source: str) -> set[str]:
    block = re.search(r"fouc_script = \((.*?)\n        \)", source, re.S)
    assert block, "routes.py no longer builds the FOUC bootstrap in fouc_script"
    return {m.group(2) for m in _LS_LITERAL_RE.finditer(block.group(1))}


def _unowned_bootstrap_keys(literals: set[str]) -> list[str]:
    ls_values = set(_ls_map().values())
    return sorted(k for k in literals if k not in ls_values and k not in _LS_BOOTSTRAP_LEGACY)


def test_ls_owns_every_persisted_localstorage_key():
    ls = _ls_map()
    values = list(ls.values())
    assert len(values) == len(set(values)), f"two LS entries share a key: {values}"
    assert all(v.startswith("mw_") for v in values), values
    assert set(values) == _PERSISTED_LS_KEYS, (
        "the persisted key spellings changed; existing browsers would lose their state"
    )


def test_only_ls_spells_a_localstorage_key():
    stray = _stray_ls_literals(_shipped_frontend_modules())
    assert not stray, (
        "raw mw_* literals outside state.js: " + ", ".join(stray)
        + "; use LS.<NAME> from state.js, or add a documented non-localStorage exception"
    )


def test_every_ls_entry_has_a_consumer():
    """The original defect: 11 of 14 entries had no consumer at all."""
    ls = _ls_map()
    sources = [
        p.read_text(encoding="utf-8")
        for p in _shipped_frontend_modules()
        if p.name != _LS_OWNER
    ]
    unused = [
        name for name in ls
        if not any(re.search(rf"\bLS\.{name}\b", src) for src in sources)
    ]
    assert not unused, f"LS entries with no consumer: {unused}"


def test_inline_bootstrap_keys_come_from_the_ls_map():
    source = (ROOT / "backend" / "routes.py").read_text(encoding="utf-8")
    literals = _bootstrap_literals(source)
    assert {"mw_theme", "mw_notif_settings", "mw_notif_local"} <= literals
    assert not _unowned_bootstrap_keys(literals)


def test_localstorage_key_gates_catch_injected_literals(tmp_path):
    """Positive fixtures: both gates fail on the drift they exist to catch."""
    injected = tmp_path / "theme.js"
    injected.write_text("const k = localStorage.getItem('mw_injected');\n", encoding="utf-8")
    assert _stray_ls_literals([injected]) == ["theme.js:1: mw_injected"]

    allowed = tmp_path / "cache.js"
    allowed.write_text('const _DB_NAME = "mw_cache";\n', encoding="utf-8")
    assert _stray_ls_literals([allowed]) == []

    owner = tmp_path / "state.js"
    owner.write_text("export const LS = { THEME: 'mw_owner_defined' };\n", encoding="utf-8")
    assert _stray_ls_literals([owner]) == []

    bootstrap = '''        fouc_script = (
            \'var t=ls("mw_theme");\'
            \'var n=ls("mw_notif_drifted");\'
            \'localStorage.removeItem("mw_dh")\'
        )
'''
    literals = _bootstrap_literals(bootstrap)
    assert literals == {"mw_theme", "mw_notif_drifted", "mw_dh"}
    assert _unowned_bootstrap_keys(literals) == ["mw_notif_drifted"]
