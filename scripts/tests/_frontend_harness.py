"""Shared executable harness for the split frontend contract suites.

The suites execute real production ES modules under Node with only their leaf
imports stubbed, so they share one repository path table, one JS reader, and the
stub/tmp-tree writers. Owning them here keeps a single copy instead of several
drifting ones.
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / "frontend" / "js"

# One budget for every node contract in the suite. A hung child is a test
# failure, not a reason to drift to 60/90/120 per caller.
NODE_TIMEOUT = 120


def _read(name: str) -> str:
    return (JS / name).read_text(encoding="utf-8")


# ── A harness stub must not lag a production import ──────────────────────────
# A hand-kept `format.mjs` export list drifts the moment a shipped module adds a
# legitimate import, and every unrelated test fails with a misleading Node
# SyntaxError. format.js has no DOM/global dependency (only state.js and
# utils.js), so the executable contracts write the production source with those
# two leaf imports redirected. These helpers are the one owner of that copy and
# of the static export comparison the guard test uses.

_EXPORT_DECL_RE = re.compile(
    r"(?:^|[;{}])\s*export\s+(?:async\s+)?"
    r"(?:const|let|var|function|class)\s+([A-Za-z_$][\w$]*)",
    re.M,
)
_EXPORT_LIST_RE = re.compile(r"(?:^|[;{}])\s*export\s*\{([^}]*)\}", re.M)
_NAMED_IMPORT_RE = re.compile(
    r"import\s*\{([^}]*)\}\s*from\s*['\"]\./(?P<module>[A-Za-z0-9_-]+)\.js['\"]",
    re.S,
)
_HARNESS_IMPORT_FROM_RE = re.compile(
    r"^\s*(?:import|export)\b(?:(?!;)[\s\S])*?\bfrom\s+(['\"])(\.[^'\"]+)\1",
    re.M,
)
_HARNESS_SIDE_EFFECT_IMPORT_RE = re.compile(
    r"^\s*import\s+(['\"])(\.[^'\"]+)\1", re.M)
_HARNESS_DYNAMIC_IMPORT_RE = re.compile(
    r"\bimport\s*\(\s*(['\"])(\.[^'\"]+)\1\s*\)")


def relative_import_specifiers(source: str) -> list[str]:
    """Every relative module specifier a JS source references, once, in order.

    Covers static ``import``/``export ... from`` (including a statement wrapped
    across lines), side-effect imports, and dynamic ``import()``. Only relative
    specifiers (``./`` or ``../``) are returned; package names are ignored.
    """
    specifiers: list[str] = []
    for pattern in (_HARNESS_IMPORT_FROM_RE, _HARNESS_SIDE_EFFECT_IMPORT_RE,
                    _HARNESS_DYNAMIC_IMPORT_RE):
        specifiers.extend(match.group(2) for match in pattern.finditer(source))
    return list(dict.fromkeys(specifiers))


def unresolved_relative_imports(root: Path) -> list[tuple[Path, str]]:
    """Every relative specifier under ``root`` whose target file does not exist.

    The single resolution scan for generated harness trees: each ``.js``/
    ``.mjs`` file is parsed, ``./`` and ``../`` are resolved against its own
    directory, and a specifier without a suffix may resolve to its ``.js`` or
    ``.mjs`` sibling. Returns ``(from_file, specifier)`` pairs in tree order.
    """
    missing: list[tuple[Path, str]] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix not in (".js", ".mjs"):
            continue
        for specifier in relative_import_specifiers(path.read_text(encoding="utf-8")):
            target = path.parent / specifier
            candidates = [target]
            if target.suffix == "":
                candidates += [target.with_suffix(".js"), target.with_suffix(".mjs")]
            if not any(candidate.is_file() for candidate in candidates):
                missing.append((path, specifier))
    return missing


def format_export_names(source: str) -> set[str]:
    """The named exports a module declares, without executing it.

    Handles declaration exports and ``export { ... }`` lists (format.js
    re-exports ``fmtSeconds`` that way). Pure Python, so the guard is
    deterministic and does not need a Node process to prove a link failure.
    """
    names = set(_EXPORT_DECL_RE.findall(source))
    for group in _EXPORT_LIST_RE.findall(source):
        for part in group.split(","):
            part = part.strip()
            if part:
                names.add(part.rsplit(" as ", 1)[-1].strip())
    return names


def named_imports(source: str, module: str) -> set[str]:
    """Every name ``source`` imports from ``./<module>.js``."""
    names: set[str] = set()
    for match in _NAMED_IMPORT_RE.finditer(source):
        if match.group("module") != module:
            continue
        names |= {
            part.strip().split(" as ", 1)[0].strip()
            for part in match.group(1).split(",")
            if part.strip()
        }
    return names


def write_real_module(name: str, dest: Path, *, redirects: dict[str, str]) -> None:
    """Copy a production module with only the listed relative imports redirected.

    Every original relative import must be named in ``redirects`` and every
    redirect must still match the source, so a new production import fails the
    harness setup with the module and specifier named instead of writing a copy
    that links against the wrong file.
    """
    src = _read(f"{name}.js")
    found = set(relative_import_specifiers(src))
    unredirected = sorted(found - set(redirects))
    assert not unredirected, (
        f"{name}.js imports {unredirected} with no harness redirect; "
        "add them to this harness")
    for specifier, replacement in redirects.items():
        replaced = False
        for quote in ("'", '"'):
            old = f"{quote}{specifier}{quote}"
            if old in src:
                src = src.replace(old, f"{quote}{replacement}{quote}")
                replaced = True
        assert replaced, (
            f"{name}.js no longer imports {specifier!r}; update the harness redirects")
    dest.write_text(src, encoding="utf-8")


def assert_harness_module_surface(module: str, consumer: str, harness: Path,
                                  label: str) -> None:
    """Assert a harness copy carries every real export ``consumer`` imports."""
    wanted = named_imports(_read(consumer), module)
    assert wanted, f"{consumer} no longer imports ./{module}.js"
    real = format_export_names(_read(f"{module}.js"))
    generated = format_export_names(harness.read_text(encoding="utf-8"))
    assert not wanted - real, (
        f"{consumer} imports names frontend/js/{module}.js does not export: "
        f"{sorted(wanted - real)}"
    )
    assert not wanted - generated, (
        f"the {label} harness {module} module is missing exports "
        f"{consumer} requires: {sorted(wanted - generated)}"
    )


def brace_body(src: str, open_brace: int) -> str:
    """The text inside the braces that start at ``open_brace``.

    One balanced-brace reader for the executable contract suites; an unbalanced
    source is a failure, never a silently truncated tail.
    """
    depth = 0
    for i in range(open_brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[open_brace + 1:i]
    raise AssertionError("unbalanced braces")


def strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    return text.strip()


# ── Node harness ───────────────────────────────────────────────────────────────
# modal-ranges.js is the real production module with its four browser imports
# rewritten to stubs, so the race/loading/history contracts run as code rather
# than as string matches. The DOM stub only implements what the module touches.

_NODE = shutil.which("node")


def require_node() -> None:
    """The single skip decision for a node-backed contract.

    Skipping is a developer convenience, not a pass. CI sets ``MW_REQUIRE_NODE``
    so a runner that lost Node fails instead of silently converting every
    executable frontend contract into a green skip.
    """
    if _NODE:
        return
    message = "node is required for the executable frontend contracts"
    if os.environ.get("MW_REQUIRE_NODE") == "1":
        pytest.fail(f"{message} (MW_REQUIRE_NODE=1 requires a node binary on PATH)")
    pytest.skip(message)


def run_node_script(script: Path, *, args: list[str] | None = None,
                    cwd: Path | None = None,
                    env: dict | None = None) -> str:
    """Execute one existing script under node; return stdout.

    The single subprocess owner. ``run_node`` writes a temporary ESM source and
    delegates here; suites with a checked-in .mjs runner call it directly. The
    per-script arguments (a module URL, a JSON payload) are data for the
    script, not a second runner: every call keeps the same ``NODE_TIMEOUT``.
    """
    require_node()
    proc = subprocess.run(
        [_NODE, str(script), *(args or [])],
        cwd=cwd or script.parent, capture_output=True, text=True,
        timeout=NODE_TIMEOUT, env={**os.environ, **(env or {})},
    )
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}\n{proc.stdout}"
    return proc.stdout


def run_node(tmp_path: Path, source: str, *, filename: str = "run.mjs",
             env: dict | None = None) -> str:
    """Write one ESM source and execute it under node; return stdout."""
    path = tmp_path / filename
    path.write_text(source, encoding="utf-8")
    return run_node_script(path, cwd=tmp_path, env=env)

_NODE_PRELUDE = r"""
import assert from 'node:assert/strict';
const makeBtn = (key) => {
  const s = new Set();
  return {
    dataset: { range: key },
    getAttribute: () => key,
    // Real buttons answer both; `_updatePillUI` reads hasAttribute and writes
    // aria-pressed, so a stub without them made any _applyChartRange call throw.
    hasAttribute: () => false,
    setAttribute() {},
    classList: {
      add: (c) => s.add(c), remove: (c) => s.delete(c),
      contains: (c) => s.has(c), toggle: (c, on) => (on ? s.add(c) : s.delete(c)),
    },
  };
};
const PILLS = ['1h', '7d', 'custom'].map(makeBtn);
const LABEL = { textContent: '', title: '' };
globalThis.document = {
  querySelectorAll: (sel) => (sel === '[data-range]' ? PILLS : []),
  querySelector: () => null,
  getElementById: (id) => (id === 'hist-range-label' ? LABEL : null),
  addEventListener() {}, removeEventListener() {},
  createElement() { throw new Error('the DOM stub does not build the popover'); },
  body: { appendChild() {} }, activeElement: null,
};
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
  clear: () => store.clear(),
};
globalThis.window = { innerWidth: 1280 };
const tick = () => new Promise(r => setImmediate(r));
const isoOf = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
globalThis.__chart = { _view: null, datasets: [] };
const pending = [];
globalThis.__fetchChartData = (...args) => new Promise((resolve, reject) => pending.push({ resolve, reject, args, args }));
"""

_STUBS = {
    "state.mjs": """
export const state = {
  _backendDown: false,
  timeRanges: [
    { key: '1h', seconds: 3600 },
    { key: '7d', seconds: 604800 },
    { key: 'max', seconds: 0 },
  ],
  timeRangeDefaults: { chart: '7d', chart_mobile: '1h', history: '7d', history_mobile: '1h' },
  _modelMap: {},
  metrics: {},
};
export const LS = {
  CHART_VIEW: 'mw_chart_view',
  CHART_RANGE: 'mw_chart_range',
  CHART_SINCE: 'mw_chart_since',
  CHART_UNTIL: 'mw_chart_until',
  HIST_RANGE: 'mw_hist_range',
  HIST_SINCE: 'mw_hist_since',
  HIST_UNTIL: 'mw_hist_until',
};
export function storageGet(key) {
  try {
    const store = globalThis.localStorage;
    return store ? store.getItem(key) : null;
  } catch (e) { return null; }
}
export function storageSet(key, value) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.setItem(key, String(value));
    return true;
  } catch (e) { return false; }
}
export function storageRemove(key) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.removeItem(key);
    return true;
  } catch (e) { return false; }
}
""",
    "api.mjs": """
export function fetchChartData(...a) { return globalThis.__fetchChartData(...a); }
export function requestRefusal() { return globalThis.__requestRefusal ?? null; }
""",
    "chart.mjs": """
export function _transformModalBuckets(b) { return b; }
export function _calculateBuckets() { return 1; }
export function updateChartView(id, buckets, full, view) {
  globalThis.__chart._view = view;
  globalThis.__chart.datasets = buckets.map(b => b.key ?? b);
  return true;
}
export function initChart(id, buckets, full, view) { return updateChartView(id, buckets, full, view); }
export function setChartPlaceholder(id, html, opts = {}) {
  globalThis.__chartPlaceholder = { id, html, interactive: !!opts.interactive, phState: opts.phState };
  return globalThis.__chartPlaceholderEl ?? { querySelector: () => null };
}
""",
}


def _write_ranges_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    # The placement rule, the breakpoint predicate and the formatters are
    # production code: the date picker's vertical math is
    # `utils.popoverPlacement`, so a hand-written stub would test the stub
    # instead of the shipped rule. utils.js is a leaf with guarded globals.
    (stubs / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    # The real format.js: the empty-state wording owner is production text, so a
    # stub would let the copy drift from what the page prints.
    write_real_module("format", stubs / "format.mjs", redirects={
        "./state.js": "./state.mjs", "./utils.js": "./utils.mjs",
    })
    src = _read("modal-ranges.js")
    for target in ("state", "utils", "api", "chart", "format"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    src = src.replace("'./datepicker.js'", "'./datepicker.mjs'")
    (tmp_path / "modal-ranges.mjs").write_text(src, encoding="utf-8")
    picker = _read("datepicker.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "datepicker.mjs").write_text(picker, encoding="utf-8")


def _run_node(tmp_path: Path, body: str) -> None:
    _write_ranges_harness(tmp_path)
    run_node(tmp_path, _NODE_PRELUDE + body)


# Shared browser stub for modules that only touch the DOM at call time.
_BROWSER_STUB = r"""
import assert from 'node:assert/strict';
globalThis.window = {
  innerWidth: 1280,
  addEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
};
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
const __listeners = {};
const __tip = {
  style: {}, textContent: '', innerHTML: '', id: '', setAttribute() {},
  classList: { add() {}, remove() {} },
  getBoundingClientRect: () => ({ bottom: 0, left: 0, width: 0, height: 0, top: 0 }),
};
globalThis.document = {
  addEventListener: (t, h) => { (__listeners[t] ||= []).push(h); },
  removeEventListener() {},
  createElement: () => __tip,
  body: { appendChild() {} },
  documentElement: { classList: { add() {}, remove() {}, toggle() {} }, style: { setProperty() {} } },
  head: { appendChild() {} },
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
};
globalThis.MutationObserver = class { observe() {} };
globalThis.requestAnimationFrame = (cb) => cb();
globalThis.innerHeight = 720;
globalThis.innerWidth = 1280;
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
"""


def _run_plain_node(tmp_path: Path, body: str) -> None:
    run_node(tmp_path, body)


_HISTORY_STUBS = {
    "state.mjs": """
export const state = {
  _backendDown: false, _apiFailStreak: 0,
  metricLabels: {
    ttft: 'TTFT', tps: 'TPS', stall_count: 'Stalls',
    raw_p99_itl_ms: 'P99 ITL (raw)', chunk_token_ratio: 'Batching',
    effective_itl_tail_ratio: 'Tail ratio (eff.)', network_jitter_ms: 'Net jitter',
  },
};
export const _etags = {};
export const LS = { TABLE_COLS: 'mw_table_cols' };
export function storageGet(key) {
  try {
    const store = globalThis.localStorage;
    return store ? store.getItem(key) : null;
  } catch (e) { return null; }
}
export function storageSet(key, value) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.setItem(key, String(value));
    return true;
  } catch (e) { return false; }
}
export function storageRemove(key) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.removeItem(key);
    return true;
  } catch (e) { return false; }
}
""",
    "utils.mjs": """
export const esc = (v) => String(v ?? '');
export const plainText = (v) => String(v ?? '').replace(/<[^>]+>/g, ' ').replace(/\\s+/g, ' ').trim();
export const _localDateISO = (val) => {
  const d = typeof val === 'number' ? new Date(val * 1000) : new Date(val);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
};
export const setHTML = (el, html) => { if (el) el.innerHTML = html; };
export const withPreservedFocus = (root, render) => render();
export const logError = () => {};
export const logDebug = () => {};
export const logWarn = () => {};
export const logInfo = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const setWSStatusText = () => '';
export const isRendered = (el) => !!el;
export const focusIfRendered = (el) => { if (el && typeof el.focus === 'function') { el.focus(); return true; } return false; };
""",
    "format.mjs": """
import { state } from './state.mjs';
export const STATUS_TEXT = { online: 'text-status-online', degraded: 'text-status-degraded', error: 'text-status-error' };
export const metricLabel = (m) => state.metricLabels?.[m] || m;
export const tpsColor = () => '';
export const ttftColor = () => '';
export const stallColor = () => '';
export const p99ItlColor = () => '';
export const tailColor = () => '';
export const batchingColor = () => '';
export const fmtLatency = (v) => String(v ?? '--');
export const fmtLatencyCompact = (v) => String(v ?? '--');
export const fmtTps = (v) => String(v ?? '--');
export const fmtTail = (v) => String(v ?? '--');
export const fmtBatching = (v) => String(v ?? '--');
export const fmtMsCompact = (v) => String(v ?? '--');
export const fmtClock = (v) => String(v ?? '--');
export const recordErrorText = () => '';
export const degradedDescHTML = () => '';
""",
    "tooltips.mjs": """
export const tips = new Map();
export function registerTip(id, html) { tips.set(id, html); }
""",
    "modal-ranges.mjs": """
let _since = null;
let _until = null;
let _resetFn = null;
// __setRange stands in for the range path: production `_applyHistRange` clears
// both cached tabs, so this stub does the same after moving the window.
export function __setRange(since, until) {
  _since = since;
  _until = until;
  if (_resetFn) _resetFn();
}
export function histWindowTag(since = _since, until = _until) {
  return JSON.stringify([since ?? null, until ?? null]);
}
export function setHistWindowResetFn(fn) { _resetFn = fn; }
export function getHistSince() { return _since; }
export function getHistUntil() { return _until; }
export function _updateHistRangeLabel() {}
export function setHistFetchStatus() {}
export function setOpenModelKey() {}
export function setHistFocusHandoffFn() {}
export function modalChartFocusFallback() { return null; }
""",
}


def _write_history_harness(tmp_path: Path) -> None:
    """Copy real api.js + modal-history.js + history-rows.js with leaf imports stubbed."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _HISTORY_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    api = _read("api.js")
    api = api.replace("'./state.js'", "'./stubs/state.mjs'")
    api = api.replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "api.mjs").write_text(api, encoding="utf-8")
    history = _read("modal-history.js")
    for target in ("state", "utils", "format", "tooltips", "modal-ranges"):
        history = history.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    history = history.replace("'./api.js'", "'./api.mjs'")
    # The pure row owner is real production code with no imports; copy it beside
    # the history module and keep the relative specifier resolvable.
    history = history.replace("'./history-rows.js'", "'./history-rows.mjs'")
    (tmp_path / "history-rows.mjs").write_text(_read("history-rows.js"), encoding="utf-8")
    (tmp_path / "modal-history.mjs").write_text(history, encoding="utf-8")
