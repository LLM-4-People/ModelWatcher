"""Regression guards for frontend behaviors that unit tests cannot execute.

Each assertion exists because the named bug shipped: a browser-only ReferenceError,
a handler attached to the wrong node, a view that plotted the wrong data, and a
tooltip cache that evicted live entries.
"""
import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / "frontend" / "js"


def _read(name: str) -> str:
    return (JS / name).read_text(encoding="utf-8")


def test_tooltip_ids_are_stable_per_model():
    """Regression: `++_tipIdCounter` was never declared, so every card threw.

    Stable ids also stop updateCardDOM from churning the bounded tooltip cache.
    """
    dom = _read("dom.js")
    assert "_tipIdCounter" not in dom
    for prefix in ("caps", "off", "deg"):
        assert f"{prefix}-${{slug(entry.id)}}" in dom


def test_clear_filters_button_has_a_reachable_handler():
    """Regression: the button sits outside #filter-bar, so delegation never fired."""
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'id="filter-empty-clear"' in index
    assert "getElementById('filter-empty-clear')?.addEventListener('click', _clearAll)" in _read("filter.js")


def test_date_picker_escape_runs_in_capture_phase():
    """Regression: the document-level Escape handler closed the whole modal first."""
    ranges = _read("modal-ranges.js")
    assert "document.addEventListener('keydown', _dateRangeEscHandler, true)" in ranges
    assert "document.removeEventListener('keydown', _dateRangeEscHandler, true)" in ranges


def test_card_views_exclude_the_health_view():
    """Card buckets are benchmark-only; a Health pill plotted benchmark TTFT."""
    chart = _read("chart.js")
    card_block = re.search(r"export const CARD_VIEWS = \[(.*?)\];", chart, re.S).group(1)
    assert "health" not in card_block
    assert "speed" in card_block
    modal_block = re.search(r"export const CHART_VIEWS = \[(.*?)\];", chart, re.S).group(1)
    assert "health" in modal_block


def test_card_normalization_is_shared():
    """Datasets and tier zones must use one direction-aware mapping.

    Regression: the zones painted TPS tiers while the dataset plotted TTFT on
    the same normalized axis, so a critical TTFT landed in the Excellent band.
    """
    helpers = _read("chart-helpers.js")
    plugins = _read("chart-plugins.js")
    assert "normalizeCardValue(v, min, max, higherIsBetter)" in helpers
    assert "export function normalizeCardValue(value, min, max, higherIsBetter)" in plugins
    assert "cardZoneBounds(cfg, dMin, dMax)" in plugins
    assert "normalizeCardValue(v, min, max)" not in helpers
    assert "0.05 + ((v - dMin)" not in plugins


def test_tab_trap_is_shared_by_dialogs():
    """One trap implementation, and both dialogs include every open scope.

    The date-range popover renders on document.body, so the modal trap must
    accept extra scopes instead of trapping focus away from it.
    """
    utils = _read("utils.js")
    assert "export function trapTabIn(container, e, extraScopes = [])" in utils
    assert "trapTabIn(modal, e" in _read("modal.js")
    assert "trapTabIn(panel, e)" in _read("help.js")


def test_document_assets_are_same_origin():
    """Regression: a jsdelivr font preload stayed behind after self-hosting Inter.

    `font-src 'self'` meant the fetch could never be used, but the preconnect and
    DNS lookup still leaked the visitor's IP to a third party.
    """
    for name in ("index.html", "sw.js", "manifest.json"):
        text = (ROOT / "frontend" / name).read_text(encoding="utf-8")
        # Anchor hrefs are navigation; <link> hrefs and every src load an asset.
        assets = re.findall(r'<link[^>]*\bhref="(https?://[^"]+)"', text)
        assets += re.findall(r'\bsrc="(https?://[^"]+)"', text)
        assert not assets, f"{name} loads third-party assets: {assets}"


def test_document_meta_tags_are_unique():
    """Duplicate og:image:width/height shipped after an OG edit."""
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    keys = re.findall(r'<meta (?:property|name)="([^"]+)"', index)
    duplicates = sorted({k for k in keys if keys.count(k) > 1})
    assert not duplicates, f"duplicate meta tags: {duplicates}"


def test_csp_trusts_only_the_origin():
    """The policy must not name an origin the app never loads."""
    source = (ROOT / "backend" / "middleware.py").read_text(encoding="utf-8")
    block = re.search(r"csp = \((.*?)\n                    \)", source, re.S).group(1)
    assert "https://" not in block, block
    assert "script-src 'self' 'nonce-{nonce}';" in block
    assert "font-src 'self';" in block
    assert "object-src 'none';" in block


# ── Node harness ───────────────────────────────────────────────────────────────
# modal-ranges.js is the real production module with its four browser imports
# rewritten to stubs, so the race/loading/history contracts run as code rather
# than as string matches. The DOM stub only implements what the module touches.

_NODE = shutil.which("node")

_NODE_PRELUDE = r"""
import assert from 'node:assert/strict';
const makeBtn = (key) => {
  const s = new Set();
  return {
    dataset: { range: key },
    getAttribute: () => key,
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
  _modelMap: {},
  metrics: {},
};
""",
    "utils.mjs": """
export const logError = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
""",
    "api.mjs": """
export function fetchChartData(...a) { return globalThis.__fetchChartData(...a); }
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
""",
}


def _write_ranges_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("modal-ranges.js")
    for target in ("state", "utils", "api", "chart"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "modal-ranges.mjs").write_text(src, encoding="utf-8")


def _run_node(tmp_path: Path, body: str) -> None:
    if not _NODE:
        pytest.skip("node is required for the executable frontend contracts")
    _write_ranges_harness(tmp_path)
    (tmp_path / "run.mjs").write_text(_NODE_PRELUDE + body, encoding="utf-8")
    proc = subprocess.run(
        [_NODE, str(tmp_path / "run.mjs")],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}\n{proc.stdout}"


def _call_chain(src: str, open_paren: int) -> str:
    """Return one JS call chain starting at an opening parenthesis."""
    depth = 0
    i = open_paren
    while i < len(src):
        ch = src[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                j = i + 1
                while j < len(src) and src[j] in " \t\r\n":
                    j += 1
                if j < len(src) and src[j] == ".":
                    nxt = src.find("(", j)
                    if nxt == -1:
                        return src[open_paren:j]
                    i = nxt
                    continue
                return src[open_paren:j]
        elif ch == ";" and depth == 0:
            return src[open_paren:i + 1]
        i += 1
    return src[open_paren:]


def test_modal_focus_trap_covers_open_date_range_popover(tmp_path):
    """Regression: Tab inside the day grid was yanked back into #modal.

    The popover renders on <body>; a trap that only knows #modal makes every
    control after the first day cell unreachable by keyboard.
    """
    utils = _read("utils.js")
    assert "export function trapTabIn(container, e, extraScopes = [])" in utils
    assert "const scopes = [container, ...extraScopes]" in utils
    assert "scopes.some(root => root.contains(active))" in utils
    assert "!container.contains(document.activeElement)" not in utils

    modal = _read("modal.js")
    assert "trapTabIn(modal, e, isDateRangePopoverOpen() ? [getDateRangePopover()] : [])" in modal
    ranges_imports = re.search(r"import \{([^}]*)\} from './modal-ranges.js'", modal, re.S).group(1)
    assert "trapTabIn" not in ranges_imports, "trapTabIn lives in utils.js, not modal-ranges.js"
    assert "trapTabIn" in re.search(r"import \{([^}]*)\} from './utils.js'", modal, re.S).group(1)
    ranges = _read("modal-ranges.js")
    assert "export function isDateRangePopoverOpen()" in ranges
    assert "export function getDateRangePopover()" in ranges

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const base = '2026-03-15';
const d0 = new Date(2026, 2, 15);
assert.equal(R._dateNavTarget(base, 'ArrowLeft'), isoOf(new Date(2026, 2, 14)));
assert.equal(R._dateNavTarget(base, 'ArrowRight'), isoOf(new Date(2026, 2, 16)));
assert.equal(R._dateNavTarget(base, 'ArrowUp'), isoOf(new Date(2026, 2, 8)));
assert.equal(R._dateNavTarget(base, 'ArrowDown'), isoOf(new Date(2026, 2, 22)));
assert.equal(R._dateNavTarget(base, 'Home'), isoOf(new Date(2026, 2, 15 - d0.getDay())));
assert.equal(R._dateNavTarget(base, 'End'), isoOf(new Date(2026, 2, 15 + (6 - d0.getDay()))));
assert.equal(R._dateNavTarget('2026-03-31', 'ArrowRight'), '2026-04-01');
assert.equal(R._dateNavTarget(base, 'PageUp'), null);
console.log('nav ok');
""")


def test_date_range_popover_restores_focus_and_expanded_state():
    """Regression: closing the popover dropped focus on <body>, and month
    navigation discarded the focused control because only a date was restored."""
    ranges = _read("modal-ranges.js")
    assert "let _dateRangeTrigger = null;" in ranges
    assert "_dateRangeTrigger = anchorEl;" in ranges
    assert "anchorEl.setAttribute('aria-haspopup', 'dialog')" in ranges
    assert "_setExpanded(anchorEl, true);" in ranges
    assert "_setExpanded(trigger, false);" in ranges
    assert 'data-tip="customDateRange" aria-haspopup="dialog" aria-expanded="false"' in _read("modal.js")
    assert "if (wasOpen && restoreFocus && trigger && trigger.isConnected) trigger.focus();" in ranges
    assert "function renderFocusKey()" in ranges
    assert "function restorePopoverFocus(key)" in ranges
    assert "const restoreFocusKey = renderFocusKey();" in ranges
    assert "restorePopoverFocus(restoreFocusKey);" in ranges
    assert "focusedIso" not in ranges
    # Modal teardown must not pull focus back into a dialog that is closing.
    assert "_closeDateRangePopover({ restoreFocus: false });" in _read("modal-ranges.js")


def test_slug_is_injective_and_model_lookup_is_exact(tmp_path):
    """Regression: `Prov::gpt-4.1` and `Prov::gpt-4_1` produced one id, so
    getElementById and the modal lookup could select the wrong card."""
    dom = _read("dom.js")
    assert 'data-model-key="${esc(entry.id)}"' in dom
    modal = _read("modal.js")
    assert "state.models.find(m => m.id === key)" in modal
    assert "slug(m.id) === key" not in modal
    app = _read("app.js")
    assert "const modelKey = card.dataset.modelKey;" in app
    assert "if (modelKey) openModal(modelKey);" in app

    if not _NODE:
        pytest.skip("node is required for the executable frontend contracts")
    utils_url = (JS / "utils.js").resolve().as_uri()
    (tmp_path / "slug.mjs").write_text(rf"""
import assert from 'node:assert/strict';
globalThis.document = {{ addEventListener() {{}} }};
globalThis.window = {{}};
Object.defineProperty(globalThis, 'navigator', {{ value: {{ maxTouchPoints: 0 }}, configurable: true }});
const {{ slug }} = await import({utils_url!r});
const a = slug('Prov::gpt-4.1');
const b = slug('Prov::gpt-4_1');
assert.notEqual(a, b, 'slug still collides for keys that sanitize alike');
assert.ok(a.startsWith('Prov__gpt-4_1-'), a);
assert.equal(slug('Prov::gpt-4.1'), a, 'slug is not deterministic');
assert.notEqual(slug('Prov'), slug('Prov '), 'whitespace-only difference collapsed');
console.log('slug ok');
""", encoding="utf-8")
    proc = subprocess.run([_NODE, str(tmp_path / "slug.mjs")], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}\n{proc.stdout}"


def test_status_group_is_not_role_img():
    """Regression: role="img" made the focusable score group presentational."""
    for name in ("dom.js", "modal.js"):
        assert 'role="img"' not in _read(name), f"{name} still wraps content in role=img"
    assert 'role="group" aria-label="${aria}"' in _read("dom.js")


def test_registered_tooltips_escape_exactly_once():
    """Regression: `registerTip(id, esc(text))` + textContent rendered entities
    like `Meta&#39;s model &amp; &lt;beta&gt;`."""
    tips = _read("tooltips.js")
    assert "export function registerTip(id, html)" in tips
    assert "export function registerTextTip(id, text)" in tips
    assert "if (entry.kind === 'text') _tip.textContent = entry.value;" in tips
    assert "else _tip.innerHTML = entry.value;" in tips
    assert "<[a-zA-Z]" not in tips, "tooltips.js must not sniff HTML"
    for name in ("dom.js", "modal.js"):
        src = _read(name)
        assert not re.search(r"registerTip\([^;]*?\besc\(", src), f"{name} double-escapes a rich tip"
        assert not re.search(r"registerTextTip\([^;]*?\besc\(", src), f"{name} escapes a text tip"
    dom = _read("dom.js")
    assert "registerTextTip(id, title)" in dom
    assert "registerTextTip(tipId, tipText)" in dom
    assert "registerTextTip(`mi-${safeId}`, entry.description)" in dom
    # Rich tips keep their markup.
    assert "registerTip(tipId, tip)" in dom
    assert "registerTip(tipId, content)" in dom


def test_provider_tooltip_ids_are_stable():
    """Regression: a counter and Date.now() grew the bounded tip cache on every
    render until live card ids were evicted."""
    dom = _read("dom.js")
    modal = _read("modal.js")
    assert "_provTipSeq" not in dom
    assert "prov-${++" not in dom
    assert "prov-${Date.now()}" not in modal
    assert "const id = `prov-${slug(name)}`;" in dom
    assert "const id = `prov-${slug(entry.provider)}`;" in modal


def test_stale_range_response_cannot_repaint_the_selected_view(tmp_path):
    """Regression: a speed fetch in flight repainted the health chart and left
    the Health pill highlighted with TPS/TTFT datasets."""
    ranges = _read("modal-ranges.js")
    assert "export function beginFetch()" in ranges
    assert ranges.count("const seq = beginFetch();") == 2
    assert "export function isFetchCurrent(seq, view)" in ranges
    assert "!isFetchCurrent(seq, requestedView)" in ranges
    assert "!isFetchCurrent(seq, 'health')" in ranges
    assert "curView" not in ranges and "targetView" not in ranges
    reset_block = re.search(r"export function resetRangeState\(\) \{(.*?)\n\}", ranges, re.S).group(1)
    assert "_fetchSeq = " not in reset_block, "_fetchSeq must never be reset"

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
R.setOpenModelKey('Prov::m');
localStorage.setItem('mw_chart_view', 'speed');
R._fetchForRange('Prov::m', '7d', 'speed');
localStorage.setItem('mw_chart_view', 'health');
R._fetchHealthForRange('Prov::m', null);
assert.equal(pending.length, 2, 'both fetches should be in flight');
pending[1].resolve({ buckets: [{ key: 'ttft-health' }, { key: 'failure' }, { key: 'degraded' }] });
await tick();
assert.equal(globalThis.__chart._view, 'health');
const health = [...globalThis.__chart.datasets];
pending[0].resolve({ buckets: [{ key: 'tps' }, { key: 'ttft' }] });
await tick();
assert.equal(globalThis.__chart._view, 'health', 'stale speed response repainted the chart');
assert.deepEqual(globalThis.__chart.datasets, health, 'stale datasets replaced the health view');
assert.equal(R.isRangeLoading(), false);
console.log('stale view ok');
""")


def test_max_history_range_is_not_pinned_to_the_data_extent(tmp_path):
    """Regression: the oldest returned row was written into `_histSince` (and
    persisted), so "Max" became a bounded query after the first render."""
    ranges = _read("modal-ranges.js")
    assert "_histDataStart = earliest;" in ranges
    assert "_histSince = earliest" not in ranges
    assert "_lsSetOrRemove('mw_hist_since', _histSince);\n      }" not in ranges.replace("  ", "")

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
R.setOpenModelKey('m');
assert.equal(R.getHistSince(), null);
R._updateHistRangeLabel([{ ts_epoch: 991 }, { ts_epoch: 1200 }]);
assert.equal(R.getHistSince(), null, 'data extent leaked into the range filter');
assert.equal(localStorage.getItem('mw_hist_since'), null, 'the extent was persisted');
assert.equal(LABEL.textContent, 'All time', LABEL.textContent);
assert.equal(R.getHistSince(), null, 'the next request would carry a since');
R._applyHistRange('7d');
assert.ok(R.getHistSince() > 0, 'a bounded range must set since');
R._applyHistRange('max');
assert.equal(R.getHistSince(), null, 're-selecting Max must clear the filter');
assert.equal(localStorage.getItem('mw_hist_since'), null);
console.log('history extent ok');
""")


def test_range_loading_clears_when_a_fetch_is_superseded(tmp_path):
    """Regression: the superseding fetch bumped the sequence and returned early
    while the backend was down, so no exit path cleared the loading class."""
    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
R.setOpenModelKey('m');
localStorage.setItem('mw_chart_view', 'speed');
R._fetchForRange('m', '7d', 'speed');
R._fetchForRange('m', '1h', 'speed');
assert.equal(pending.length, 2);
pending[1].reject(new Error('backend down'));
await tick();
assert.equal(R.isRangeLoading(), true, 'the first fetch is still outstanding');
assert.ok(PILLS.every(p => p.classList.contains('loading')));
pending[0].resolve({ buckets: [] });
await tick();
assert.equal(R.isRangeLoading(), false, 'loading stayed on after the last fetch settled');
assert.ok(PILLS.every(p => !p.classList.contains('loading')), 'a pill kept the loading class');
console.log('loading ok');
""")


def test_chart_vendor_load_failure_has_one_reporting_path():
    """Regression: a rejected `_loadChartJS()` left the chart placeholder up
    forever with no local report, so only the global rejection net saw it."""
    for name in ("chart.js", "modal.js"):
        src = _read(name)
        chains = []
        for match in re.finditer(r"_loadChartJS\(\)", src):
            line_start = src.rfind("\n", 0, match.start()) + 1
            if src[line_start:match.start()].lstrip().startswith("export function "):
                continue
            chains.append(_call_chain(src, match.end() - 2))
        assert chains, f"{name} no longer loads the vendored Chart.js bundle"
        for chain in chains:
            assert ".catch(" in chain, f"{name}: _loadChartJS() chain has no .catch()"
            assert "reportChartLoadFailure(" in chain, f"{name}: failure bypasses the owner"

    chart = _read("chart.js")
    assert chart.count("export function reportChartLoadFailure(") == 1
    assert "ph.innerHTML = chartLoadErrorHTML();" in chart
    message = "Chart library failed to load. Reload the page to retry."
    occurrences = sum(
        p.read_text(encoding="utf-8").count(message) for p in JS.glob("*.js")
    )
    assert occurrences == 1, "the vendor-failure message must live in exactly one place"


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
    if not _NODE:
        pytest.skip("node is required for the executable frontend contracts")
    (tmp_path / "run.mjs").write_text(body, encoding="utf-8")
    proc = subprocess.run(
        [_NODE, str(tmp_path / "run.mjs")],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}\n{proc.stdout}"


def _brace_body(src: str, open_brace: int) -> str:
    depth = 0
    i = open_brace
    while i < len(src):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[open_brace + 1:i]
        i += 1
    return src[open_brace + 1:]


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    return text.strip()


def test_date_range_outside_click_dismissal_is_not_one_shot(tmp_path):
    """Regression: `{ once: true }` made the *first* document click consume the
    dismissal handler, so an inside click (status line, month label, empty cell)
    left the popover open to outside clicks until Escape/Apply/Clear."""
    ranges = _read("modal-ranges.js")
    assert "export function _dateRangeOutsideClickCloses(popover, target, trigger)" in ranges
    assert "document.addEventListener('click', _dateRangeClickHandler);" in ranges
    assert "document.removeEventListener('click', _dateRangeClickHandler);" in ranges
    assert "once: true" not in ranges, "the dismissal listener must not be one-shot"

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const inside = { id: 'inside' };
const outside = { id: 'outside' };
const trigger = { id: 'trigger' };
const pop = { contains: (t) => t === inside };
assert.equal(R._dateRangeOutsideClickCloses(pop, inside, trigger), false, 'inside click closed it');
assert.equal(R._dateRangeOutsideClickCloses(pop, outside, trigger), true, 'outside click did not close it');
assert.equal(R._dateRangeOutsideClickCloses(pop, trigger, trigger), false, 'trigger click closed it');
assert.equal(R._dateRangeOutsideClickCloses(null, outside, trigger), false, 'no popover to close');
// Neither judgement consumes the rule: an inside click followed by an outside click closes.
const decisions = [inside, outside].map(t => R._dateRangeOutsideClickCloses(pop, t, trigger));
assert.deepEqual(decisions, [false, true]);
console.log('dismissal ok');
""")


def test_filter_context_labels_match_the_owner():
    """Regression: the static `>1M` label disagreed with CONTEXT_DEFS' `≥1M`.

    The last bucket is inclusive of 1M, so the markup claimed a different
    boundary than the filter applied until init rewrote the button text.
    """
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    block = re.search(r'<div id="filter-ctx".*?</div>', index, re.S).group(0)
    static = {
        key: html.unescape(re.sub(r"<[^>]+>", "", label)).strip()
        for key, label in re.findall(
            r'<button[^>]*data-ctx="([^"]+)"[^>]*>(.*?)</button>', block, re.S)
    }
    defs = re.search(r"export const CONTEXT_DEFS = \[(.*?)\n\];", _read("filter.js"), re.S).group(1)
    owner = {
        key: json.loads(f'"{label}"')
        for key, label in re.findall(
            r"\{\s*key:\s*'([^']+)'\s*,\s*label:\s*'((?:\\.|[^'\\])*)'", defs)
    }
    assert static == owner, f"filter labels drifted from CONTEXT_DEFS: {static} != {owner}"


def test_context_window_buckets_are_gapless_and_include_one_million(tmp_path):
    """Regression: the last bucket used `> 1000000`, so exactly 1,000,000 tokens
    matched no bucket and those models vanished from every context filter."""
    source = _read("filter.js")
    assert "ctx > 1000000" not in source
    assert "ctx >= def.min && (def.max == null || ctx < def.max)" in source
    assert "label: '\\u22651M'" in source
    # The visible buttons are static markup; init rewrites their text from
    # CONTEXT_DEFS so the label cannot disagree with the applied bucket.
    assert "  _renderContextOptions();\n  _renderScoreSegments();" in source

    filter_url = (JS / "filter.js").resolve().as_uri()
    _run_plain_node(tmp_path, _BROWSER_STUB + rf"""
const F = await import({filter_url!r});
const buckets = F.CONTEXT_DEFS.filter(d => d.key !== 'all');
for (const v of [0, 262143, 262144, 999999, 1000000, 1048576]) {{
  const hits = buckets.filter(b => F._matchesContextValue({{ context_window: v }}, b.key));
  assert.equal(hits.length, 1, `${{v}} matched ${{hits.length}} buckets: ${{hits.map(h => h.key)}}`);
}}
assert.equal(F._matchesContextValue({{ context_window: 1000000 }}, 'gte1m'), true);
assert.equal(F._matchesContextValue({{ context_window: 1000000 }}, '262k-1m'), false);
assert.equal(F._matchesContextValue({{ context_window: 999999 }}, '262k-1m'), true);
assert.equal(F._matchesContextValue({{ context_window: 1048576 }}, 'gte1m'), true);
assert.equal(F._matchesContextValue({{}}, 'gte1m'), false, 'missing context must not match');
assert.equal(F._matchesContextValue({{ context_window: 0 }}, 'all'), true);
const gte = buckets.find(b => b.key === 'gte1m');
assert.ok(gte.label.includes('\u22651M'), gte.label);
const labels = Object.fromEntries(
  F.CONTEXT_DEFS.map(d => [d.key, {{ textContent: d.key === 'gte1m' ? '>1M (stale)' : 'stale' }}]),
);
document.querySelector = (sel) => {{
  const m = sel.match(/\[data-ctx="([^"]+)"\]$/);
  return m ? (labels[m[1]] || null) : null;
}};
F._renderContextOptions();
assert.equal(labels.gte1m.textContent, '\u22651M');
assert.equal(labels['262k-1m'].textContent, '262K\u20131M');
assert.equal(labels.all.textContent, 'All');
console.log('context buckets ok');
""")


def test_frontend_has_no_silent_catches():
    """Regression: empty catches hid failed audit/model-info fetches, clipboard
    writes, client-error reports, and RTT probes from the console entirely."""
    allowed = {
        # Chart.register() is idempotent; a second registration for the already
        # registered LogarithmicScale is expected, not a failure worth logging.
        ("chart.js", "already registered"),
    }
    offenders = []
    for path in sorted(JS.glob("*.js")):
        src = path.read_text(encoding="utf-8")
        for match in re.finditer(r"\.catch\(\s*\(\s*\)\s*=>\s*\{", src):
            if not _strip_comments(_brace_body(src, match.end() - 1)):
                offenders.append((path.name, src[:match.start()].count("\n") + 1, ".catch(() => {})"))
        for match in re.finditer(r"catch\s*(?:\([^)]*\))?\s*\{", src):
            body = _brace_body(src, match.end() - 1)
            if _strip_comments(body):
                continue
            if any(path.name == name and marker in body for name, marker in allowed):
                continue
            offenders.append((path.name, src[:match.start()].count("\n") + 1, "empty catch"))
    assert not offenders, f"silent catches: {offenders}"


def test_tooltip_cache_is_lru_and_keeps_hot_ids(tmp_path):
    """Regression: Map insertion order never refreshed on re-registration, so a
    hot id stayed at the front and a burst of one-off `ok-*` ids evicted it."""
    source = _read("tooltips.js")
    assert "_tipHTML.delete(id);" in source
    assert "if (_tipHTML.has(id))" in source

    tips_url = (JS / "tooltips.js").resolve().as_uri()
    _run_plain_node(tmp_path, _BROWSER_STUB + rf"""
const T = await import({tips_url!r});
T.initTooltips();
let seq = 0;
let probeEl = null;
const hover = (id) => {{
  __tip.textContent = '';
  __tip.innerHTML = '';
  probeEl = {{
    id: 'p' + (++seq),
    isConnected: true,
    dataset: {{ tipId: id }},
    closest: (sel) => (sel === '[data-tip], [data-tip-id]' ? probeEl : null),
    getBoundingClientRect: () => ({{ bottom: 0, left: 0, width: 0, height: 0, top: 0 }}),
  }};
  __listeners.mouseover[0]({{ target: probeEl }});
  return __tip.textContent;
}};
T.registerTextTip('hot', 'v0');
for (let i = 0; i < 1999; i++) T.registerTextTip('cold' + i, 'c');
T.registerTextTip('hot', 'v1');          // must move hot to the newest position
T.registerTextTip('cold1999', 'c');      // over the cap: evict the oldest entry
assert.equal(hover('hot'), 'v1', 'hot id was evicted despite being re-registered');
assert.equal(hover('cold0'), '', 'the oldest cold id should have been evicted');
// A long churn of cold ids must not evict the id that keeps being refreshed.
for (let i = 0; i < 2100; i++) {{
  T.registerTextTip('hot', 'h' + i);
  T.registerTextTip('churn' + i, 'x');
}}
assert.equal(hover('hot'), 'h2099', 'hot id did not survive a churn of 2100 cold ids');
console.log('lru ok');
""")


# ── History pagination stays inside the selected time range ──────────────────
# Regression: `_loadMoreHistory()` sent `before` with since/until hard-coded to
# null, so page 2 was answered from all history, and `_hasMore` was forced true
# whenever a since existed. The table could walk back past the range end.

_HISTORY_STUBS = {
    "state.mjs": """
export const state = { _backendDown: false, _apiFailStreak: 0, _suppressDeployReload: false };
export const _etags = {};
""",
    "utils.mjs": """
export const esc = (v) => String(v ?? '');
export const setHTML = (el, html) => { if (el) el.innerHTML = html; };
export const logError = () => {};
export const logDebug = () => {};
export const logWarn = () => {};
export const logInfo = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
""",
    "format.mjs": """
export const STATUS_TEXT = { online: 'text-status-online', degraded: 'text-status-degraded', error: 'text-status-error' };
export const tpsColor = () => '';
export const ttftColor = () => '';
export const stallColor = () => '';
export const p99ItlColor = () => '';
export const tailColor = () => '';
export const batchingColor = () => '';
export const fmtLatency = (v) => String(v ?? '--');
export const fmtTps = (v) => String(v ?? '--');
export const fmtTail = (v) => String(v ?? '--');
export const fmtBatching = (v) => String(v ?? '--');
export const fmtMsCompact = (v) => String(v ?? '--');
export const recordErrorText = () => '';
export const degradedDescHTML = () => '';
""",
    "tooltips.mjs": """
export function registerTip() {}
""",
    "modal-ranges.mjs": """
let _since = null;
let _until = null;
export function __setRange(since, until) { _since = since; _until = until; }
export function getHistSince() { return _since; }
export function getHistUntil() { return _until; }
export function _localDateISO() { return '2026-01-01'; }
export function _updateHistRangeLabel() {}
export function setOpenModelKey() {}
""",
}


def _write_history_harness(tmp_path: Path) -> None:
    """Copy the real api.js + modal-history.js with only their leaf imports stubbed."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _HISTORY_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    api = _read("api.js")
    api = api.replace("'./state.js'", "'./stubs/state.mjs'")
    api = api.replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "api.mjs").write_text(api, encoding="utf-8")
    history = _read("modal-history.js")
    for target in ("utils", "format", "tooltips", "modal-ranges"):
        history = history.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    history = history.replace("'./api.js'", "'./api.mjs'")
    (tmp_path / "modal-history.mjs").write_text(history, encoding="utf-8")


def test_history_load_more_sends_the_live_range_and_trusts_server_has_more(tmp_path):
    """(a) the page URL carries the active range, (b) `_hasMore` comes only from
    the response, (c) appending a page does not change the next page's bounds."""
    source = _read("modal-history.js")
    assignments = re.findall(r"_(?:hasMoreBenchmark|hasMoreHealth)\s*=\s*([^;]+);", source)
    assert assignments
    for expr in assignments:
        assert expr.strip() in {"false", "data.has_more || false"}, expr
    assert "if (!nonDefaultSort && getHistSince() != null)" not in source
    load_more = re.search(r"export function _loadMoreHistory\(\) \{.*?\n\}", source, re.S).group(0)
    assert "getHistSince(), getHistUntil()" in load_more
    assert ", null, null, null)" not in load_more

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve) => globalThis.__fetches.push({ url, resolve }));
const tick = () => new Promise((r) => setImmediate(r));
const H = await import('./modal-history.mjs');
const R = await import('./stubs/modal-ranges.mjs');
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const params = (f) => new URL(f.url, 'https://example.test').searchParams;
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });
const rows = (...ts) => ts.map((t) => ({ ts_epoch: t, success: true }));
const sent = () => H.getBenchmarkHistory().map((r) => r.ts_epoch);

H.setOpenModelKey('P::m');
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
let f = last();
assert.equal(params(f).get('model'), 'P::m');
assert.equal(params(f).get('type'), 'history');
assert.equal(params(f).get('test_type'), 'benchmark');
assert.equal(params(f).get('since'), '1000', 'initial fetch lost since');
assert.equal(params(f).get('until'), null);
reply(f, { has_more: true, history: rows(1005, 1004) });
await tick();
assert.ok(H._loadMoreHTML('tr').includes('Load more'), 'server has_more=true must show pagination');

H._loadMoreHistory();
f = last();
assert.equal(params(f).get('before'), '1004', 'cursor must be the oldest loaded row');
assert.equal(params(f).get('since'), '1000', 'load-more URL dropped the selected since');
assert.equal(params(f).get('until'), null);
reply(f, { has_more: true, history: rows(1003, 1002) });
await tick();
assert.deepEqual(sent(), [1005, 1004, 1003, 1002]);

H._loadMoreHistory();
f = last();
assert.equal(params(f).get('before'), '1002', 'cursor did not follow the appended page');
assert.equal(params(f).get('since'), '1000', 'appending changed the next page range');
reply(f, { has_more: false, history: rows(1001) });
await tick();
assert.deepEqual(sent(), [1005, 1004, 1003, 1002, 1001], 'partially filled last page');
assert.equal(H._loadMoreHTML('tr'), '', 'a partial page with has_more=false must end pagination');
let settled = globalThis.__fetches.length;
H._loadMoreHistory();
assert.equal(globalThis.__fetches.length, settled, 'paginated past the range end');

// A range with exactly one page must not offer Load more even though since is set.
R.__setRange(1004, null);
H._fetchInitialHistory('P::m');
f = last();
assert.equal(params(f).get('since'), '1004');
reply(f, { has_more: false, history: rows(1005, 1004) });
await tick();
assert.equal(H._loadMoreHTML('tr'), '', 'server has_more=false must clear a previously true value');

// until set with no since: both pages keep until and keep sending no since.
R.__setRange(null, 1004);
H._fetchInitialHistory('P::m');
f = last();
assert.equal(params(f).get('since'), null);
assert.equal(params(f).get('until'), '1004');
reply(f, { has_more: true, history: rows(1004, 1003) });
await tick();
H._loadMoreHistory();
f = last();
assert.equal(params(f).get('since'), null);
assert.equal(params(f).get('until'), '1004', 'load-more dropped until');
reply(f, { has_more: false, history: rows(1002) });
await tick();
assert.deepEqual(sent(), [1004, 1003, 1002]);

// Range switch while a page is in flight: the sequence guard drops the stale page.
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
reply(last(), { has_more: true, history: rows(1005, 1004) });
await tick();
H._loadMoreHistory();
const stale = last();
R.__setRange(1004, null);
H._fetchInitialHistory('P::m');
const fresh = last();
reply(stale, { has_more: true, history: rows(1003, 1002) });
await tick();
assert.deepEqual(sent(), [1005, 1004], 'a stale page appended rows from the old range');
assert.equal(H._loadMoreHTML('tr'), '', 'a stale page re-enabled pagination');
reply(fresh, { has_more: false, history: rows(1005, 1004) });
await tick();
assert.deepEqual(sent(), [1005, 1004], 'the new range was not applied');
assert.equal(H._loadMoreHTML('tr'), '');
console.log('history pagination ok');
""")


def test_history_pagination_stays_inside_the_selected_range(fresh_db):
    """Regression proof against the real response builder.

    With rows 900..1005, `since=1004` is one exhausted page. The old client sent
    page 2 with `since=None` and got rows 1003/1002 (outside the range); keeping
    the bounds returns an empty page with has_more=false.
    """
    from backend.config import reload_config
    from backend.metrics import make_cache_entry
    from backend.state import model_cache
    from backend.stats import build_history_response

    reload_config()
    key = "Range::history"
    model_cache[key] = make_cache_entry()
    try:
        for ts in range(900, 1006):
            fresh_db.insert_result(key, {
                "ts_epoch": float(ts),
                "timestamp": f"2026-01-01T00:{ts // 60:02d}:{ts % 60:02d}Z",
                "test_type": "benchmark",
                "available": True,
                "success": True,
                "degraded": False,
                "tps": float(ts),
                "ttft_ms": 100.0,
            })
        fresh_db.commit()

        def page(before, since, until=None, limit=2):
            body = build_history_response(key, before, limit, "benchmark", since, until)
            assert isinstance(body, dict), body
            return [int(r["ts_epoch"]) for r in body["history"]], body["has_more"]

        def walk(since, until=None, limit=2):
            pages, before = [], None
            while True:
                rows, more = page(before, since, until, limit)
                pages.append(rows)
                if not more:
                    return pages
                assert rows, "has_more with an empty page"
                before = rows[-1]
                assert len(pages) < 200, "pagination never terminated"

        # Exactly one page, exhausted.
        assert page(None, 1004) == ([1005, 1004], False)

        # What the old client asked for: the range is dropped and page 2 escapes.
        escaped, escaped_more = page(1004, None)
        assert escaped[:2] == [1003, 1002] and escaped_more is True

        # The fixed request keeps the range: there is nothing left.
        assert page(1004, 1004) == ([], False)

        # Partially filled last page (5 rows in pages of 2).
        assert walk(1001) == [[1005, 1004], [1003, 1002], [1001]]

        # until set but since null: the walk starts at until and stops at 900.
        pages = walk(None, 1004)
        flat = [ts for p in pages for ts in p]
        assert flat[0] == 1004 and flat[-1] == 900
        assert 1005 not in flat
        assert all(ts <= 1004 for ts in flat)
    finally:
        model_cache.pop(key, None)


# ── Frame batching keeps every modal payload ─────────────────────────────────
# Regression: `_d.modal` was a last-write-wins slot. Two results for the open
# model inside one frame (a health check and a benchmark) kept only the second,
# so the first history row never reached the table.

_FRAME_STUBS = {
    "state.mjs": "export const state = { charts: {} };\n",
    "utils.mjs": "export const slug = (s) => String(s);\n",
    "dom.mjs": """
export const updateFleetSummary = () => {};
export const updateProviderCounts = () => {};
export const updateCardDOM = () => {};
export const updateTimeAgoLabels = () => {};
""",
    "help.mjs": "export const updateStatusLegend = () => {};\n",
    "chart.mjs": "export const updateChartForModel = () => {};\n",
    "modal-loader.mjs": """
export const calls = [];
export function updateModalIfNeeded(id, opts = {}) {
  calls.push({ id, ...opts });
  if (opts.record) globalThis.__history.unshift(opts.record.ts_epoch);
}
""",
    "filter.mjs": """
export const applyFilter = () => {};
export const filterActive = () => false;
""",
}


def test_frame_applies_every_modal_payload_in_arrival_order(tmp_path):
    """A frame keeps a list of modal payloads, one flush, both rows land."""
    frame = _read("frame.js")
    assert "_d.modal = modal" not in frame
    assert "modals: []" in frame
    assert "_d.modals.push(modal);" in frame
    assert "_d.modals = [];" in frame

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _FRAME_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = frame
    for target in ("state", "utils", "dom", "help", "chart", "modal-loader", "filter"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "frame.mjs").write_text(src, encoding="utf-8")

    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const frames = [];
globalThis.requestAnimationFrame = (cb) => { frames.push(cb); return frames.length; };
globalThis.document = { getElementById: () => null };
globalThis.__history = [];
const F = await import('./frame.mjs');
const M = await import('./stubs/modal-loader.mjs');
const flush = () => frames.shift()();
const records = () => M.calls.filter((c) => c.record).map((c) => c.record.ts_epoch);

F.scheduleUI({ models: ['P::m'], modal: { modelId: 'P::m', record: { ts_epoch: 10 }, testType: 'health' } });
F.scheduleUI({ models: ['P::m'], modal: { modelId: 'P::m', record: { ts_epoch: 11 }, testType: 'benchmark' } });
assert.equal(frames.length, 1, 'two schedules must coalesce into one RAF');
flush();
assert.deepEqual(records(), [10, 11], 'a record in the frame was dropped or reordered');
assert.deepEqual(globalThis.__history, [11, 10], 'both rows must land, newest first');

// The list is cleared per frame: the next result must not replay the old ones.
assert.equal(frames.length, 0);
F.scheduleUI({ modal: { modelId: 'P::m', record: { ts_epoch: 12 }, testType: 'benchmark' } });
assert.equal(frames.length, 1);
flush();
assert.deepEqual(records(), [10, 11, 12], 'the previous frame leaked into the next one');
assert.deepEqual(globalThis.__history, [12, 11, 10]);

// A metadata-only payload (audit/probe refresh) must not overwrite a record
// queued in the same frame, which the old slot did by last-write-wins.
F.scheduleUI({ modal: { modelId: 'P::m', record: { ts_epoch: 13 }, testType: 'benchmark' } });
F.scheduleUI({ modal: { modelId: 'P::m' } });
flush();
assert.deepEqual(records(), [10, 11, 12, 13], 'a refresh payload dropped the queued record');
assert.deepEqual(globalThis.__history, [13, 12, 11, 10]);
console.log('frame modal queue ok');
""")


# ── History sort ownership + composite cursor ────────────────────────────────
# Regression: a tab switch reset the sort indicator to time/desc but re-rendered
# the array fetched with `sort=-tps`, and load-more then used the tps-ordered
# last row as the cursor. Rows sharing ts_epoch also need the row id in the
# cursor, or the page repeats/skips them.

def test_history_tab_switch_reorders_or_refetches_and_sends_the_composite_cursor(tmp_path):
    modal = _read("modal.js")
    history = _read("modal-history.js")
    assert "export function _syncHistoryOrder(tab = _historyTab)" in history
    assert "_rowsSort[isHealth ? 'health' : 'benchmark'] = sort;" in history
    assert "if (_rowsSort[tab] !== _sortParam()) return;" in history
    assert "field: 'ts_epoch'" in history
    assert "if (_syncHistoryOrder()) _fetchInitialHistory(openId);" in modal
    assert "_syncHistoryOrder('benchmark')" in modal
    assert "_syncHistoryOrder('health')" in modal

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve) => globalThis.__fetches.push({ url, resolve }));
const tick = () => new Promise((r) => setImmediate(r));
const headers = new Map();
for (const sort of ['time', 'ttft', 'tps', 'stalls', 'p99', 'batch', 'tail']) {
  const ind = { textContent: '' };
  const el = {
    dataset: { sort }, handlers: {},
    addEventListener: (t, h) => { el.handlers[t] = h; },
    setAttribute() {}, removeAttribute() {},
    querySelector: (sel) => (sel === '.sort-ind' ? ind : null),
  };
  headers.set(sort, el);
}
document.querySelectorAll = (sel) => (sel === '#history-grid th[data-sort]' ? [...headers.values()] : []);
const H = await import('./modal-history.mjs');
const R = await import('./stubs/modal-ranges.mjs');
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const params = (f) => new URL(f.url, 'https://example.test').searchParams;
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });
const ts = () => H.getBenchmarkHistory().map((r) => r.ts_epoch);

H.setOpenModelKey('P::m');
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
let f = last();
assert.equal(params(f).get('sort'), '-time');
assert.equal(params(f).get('before'), null);
assert.equal(params(f).get('before_id'), null, 'the first page must not invent a cursor');
reply(f, { has_more: false, history: [
  { ts_epoch: 1005, row_id: 15, success: true },
  { ts_epoch: 1004, row_id: 14, success: true },
] });
await tick();

// Sort by TPS: the cached array is now in TPS order, not time order.
headers.get('tps').handlers.click();
f = last();
assert.equal(params(f).get('sort'), '-tps');
reply(f, { has_more: true, history: [
  { ts_epoch: 1004, row_id: 14, tps: 900, success: true },
  { ts_epoch: 1005, row_id: 15, tps: 10, success: true },
] });
await tick();
assert.deepEqual(ts(), [1004, 1005], 'TPS order is not time order');

// Tab round trip resets the requested sort to time/desc while the cache is
// still TPS-ordered. With has_more the set is incomplete: refetch, do not
// re-render TPS rows under a time indicator.
H._setHistoryTab('health');
H._setHistoryTab('benchmark');
assert.equal(H._syncHistoryOrder('benchmark'), true, 'an incomplete set must be refetched');
const queued = globalThis.__fetches.length;
H._fetchInitialHistory('P::m');
assert.equal(globalThis.__fetches.length, queued + 1);
f = last();
assert.equal(params(f).get('sort'), '-time', 'the reset sort was not requested');
assert.equal(params(f).get('before'), null);
reply(f, { has_more: true, history: [
  { ts_epoch: 1005, row_id: 15, success: true },
  { ts_epoch: 1004, row_id: 14, success: true },
] });
await tick();
assert.deepEqual(ts(), [1005, 1004]);
assert.ok(H._loadMoreHTML('tr').includes('Load more'));

// The cursor is the last row of the time-ordered page, with both halves.
H._loadMoreHistory();
f = last();
assert.equal(params(f).get('before'), '1004');
assert.equal(params(f).get('before_id'), '14');
reply(f, { has_more: true, history: [{ ts_epoch: 1003, success: true }] });
await tick();
assert.deepEqual(ts(), [1005, 1004, 1003]);

// A legacy page-2 row has no row_id: omit the id half, keep the timestamp.
H._loadMoreHistory();
f = last();
assert.equal(params(f).get('before'), '1003');
assert.equal(params(f).get('before_id'), null, 'a legacy row must not invent a row id');
reply(f, { has_more: false, history: [] });
await tick();

// Health tab uses the same composite cursor.
H._setHistoryTab('health');
H._fetchInitialHistory('P::m');
f = last();
assert.equal(params(f).get('test_type'), 'health');
reply(f, { has_more: true, history: [
  { ts_epoch: 1002, row_id: 12, success: true },
  { ts_epoch: 1001, row_id: 11, success: true },
] });
await tick();
H._loadMoreHistory();
f = last();
assert.equal(params(f).get('test_type'), 'health');
assert.equal(params(f).get('before'), '1001');
assert.equal(params(f).get('before_id'), '11');
reply(f, { has_more: false, history: [] });
await tick();

// A complete page (has_more false) is re-sorted locally instead of refetched.
H.resetHistoryState();
H.setOpenModelKey('P::m');
H._fetchInitialHistory('P::m');
reply(last(), { has_more: false, history: [
  { ts_epoch: 1005, row_id: 15, success: true },
  { ts_epoch: 1004, row_id: 14, success: true },
] });
await tick();
headers.get('tps').handlers.click();
assert.equal(params(last()).get('sort'), '-tps');
reply(last(), { has_more: false, history: [
  { ts_epoch: 1004, row_id: 14, tps: 900, success: true },
  { ts_epoch: 1005, row_id: 15, tps: 10, success: true },
] });
await tick();
assert.deepEqual(ts(), [1004, 1005]);
H._setHistoryTab('health');
H._setHistoryTab('benchmark');
const settled = globalThis.__fetches.length;
assert.equal(H._syncHistoryOrder('benchmark'), false, 'a complete set must not refetch');
assert.equal(globalThis.__fetches.length, settled, 'a complete set was refetched anyway');
assert.deepEqual(ts(), [1005, 1004], 'cached rows were not re-sorted into time/desc');
console.log('history sort + cursor ok');
""")


# ── Live history rows obey the active sort, and sorted views never paginate ──
# Regression: `prependHistoryRecord` always unshifted, so under `-tps` a
# mid-range result jumped to the top while the header still claimed TPS order;
# the sorted view also offered Load more, whose cursor the backend now rejects.

def test_history_prepend_respects_sort_and_dedupes(tmp_path):
    source = _read("modal-history.js")
    assert "function _sameHistoryRow(a, b)" in source
    assert "return a.tps === b.tps;" in source
    assert "rows.findIndex(r => cmp(r, record) > 0)" in source
    assert "Sorted view shows the latest page" in source

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve) => globalThis.__fetches.push({ url, resolve }));
const tick = () => new Promise((r) => setImmediate(r));
const headers = new Map();
for (const sort of ['time', 'ttft', 'tps', 'stalls', 'p99', 'batch', 'tail']) {
  const ind = { textContent: '' };
  const el = {
    dataset: { sort }, handlers: {},
    addEventListener: (t, h) => { el.handlers[t] = h; },
    setAttribute() {}, removeAttribute() {},
    querySelector: (sel) => (sel === '.sort-ind' ? ind : null),
  };
  headers.set(sort, el);
}
document.querySelectorAll = (sel) => (sel === '#history-grid th[data-sort]' ? [...headers.values()] : []);
const H = await import('./modal-history.mjs');
const R = await import('./stubs/modal-ranges.mjs');
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const params = (f) => new URL(f.url, 'https://example.test').searchParams;
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });
const ts = () => H.getBenchmarkHistory().map((r) => r.ts_epoch);

H.setOpenModelKey('P::m');
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
reply(last(), { has_more: false, history: [
  { ts_epoch: 1005, row_id: 15, tps: 900, success: true },
  { ts_epoch: 1003, row_id: 13, tps: 500, success: true },
  { ts_epoch: 1001, row_id: 11, tps: 100, success: true },
] });
await tick();

headers.get('tps').handlers.click();
assert.equal(params(last()).get('sort'), '-tps');
reply(last(), { has_more: true, history: [
  { ts_epoch: 1005, row_id: 15, tps: 900, success: true },
  { ts_epoch: 1003, row_id: 13, tps: 500, success: true },
  { ts_epoch: 1001, row_id: 11, tps: 100, success: true },
] });
await tick();

// (1) A mid-range live row lands in TPS order, not at the top.
const fetched = globalThis.__fetches.length;
H.prependHistoryRecord({ ts_epoch: 1004, row_id: 14, tps: 700, success: true }, false, 150);
assert.deepEqual(ts(), [1005, 1004, 1003, 1001], 'a mid-range row was unshifted to the top');
assert.equal(globalThis.__fetches.length, fetched, 'placing a row by the active sort must not refetch');

// (2) A sorted view offers no cursor and says why.
assert.ok(!H._loadMoreHTML('tr').includes('Load more'), 'Load more is offered under a non-time sort');
assert.ok(H._loadMoreHTML('tr').includes('Sorted view shows the latest page'), 'the hidden control has no explanation');
H._loadMoreHistory();
assert.equal(globalThis.__fetches.length, fetched, 'a non-time sort sent a cursor');

// (3) Duplicate (ts_epoch, row_id) is not inserted again.
H.prependHistoryRecord({ ts_epoch: 1004, row_id: 14, tps: 700, success: true }, false, 150);
assert.deepEqual(ts(), [1005, 1004, 1003, 1001], 'duplicate (ts, row_id) inserted twice');

// Legacy rows without row_id dedupe on (ts_epoch, tps) only.
H.prependHistoryRecord({ ts_epoch: 1003, tps: 500, success: true }, false, 150);
assert.deepEqual(ts(), [1005, 1004, 1003, 1001], 'legacy duplicate inserted twice');
H.prependHistoryRecord({ ts_epoch: 1003, tps: 501, success: true }, false, 150);
assert.deepEqual(ts(), [1005, 1004, 1003, 1003, 1001], 'a distinct record sharing ts_epoch was dropped');

// A row without the TPS column cannot be placed by a TPS sort: refetch.
const beforeRefetch = globalThis.__fetches.length;
H.prependHistoryRecord({ ts_epoch: 1006, success: false }, false, 150);
assert.equal(globalThis.__fetches.length, beforeRefetch + 1, 'a row without the sort column must refetch');
assert.equal(params(last()).get('sort'), '-tps');
reply(last(), { has_more: true, history: [
  { ts_epoch: 1006, row_id: 16, success: false },
  { ts_epoch: 1005, row_id: 15, tps: 900, success: true },
] });
await tick();
assert.deepEqual(ts(), [1006, 1005]);

// Switching back to a time sort restores Load more and the composite cursor.
headers.get('time').handlers.click();
assert.equal(params(last()).get('sort'), '-time');
reply(last(), { has_more: true, history: [
  { ts_epoch: 1005, row_id: 15, success: true },
  { ts_epoch: 1004, row_id: 14, success: true },
] });
await tick();
assert.ok(H._loadMoreHTML('tr').includes('Load more'), 'time sort did not restore pagination');
H._loadMoreHistory();
const more = last();
assert.equal(params(more).get('before'), '1004');
assert.equal(params(more).get('before_id'), '14');
reply(more, { has_more: false, history: [] });
await tick();
console.log('history prepend + sort cursor ok');
""")


# ── Date-range trigger is a toggle; the modal recovers a missing chart ───────
# Regression: `_openDateRangePicker` always closed first, so a second trigger
# click closed and re-opened in one event (aria-expanded true→false→true) and
# dropped a half-made selection. A click on the trigger's own SVG counted as
# outside, closing the popover it had just opened.

def test_date_range_trigger_toggles_and_never_reopens_in_one_click(tmp_path):
    ranges = _read("modal-ranges.js")
    modal = _read("modal.js")
    assert "export function _toggleDateRangePicker(anchorEl, dataStartEpoch, target = 'chart')" in ranges
    assert "if (isDateRangePopoverOpen() && _dateRangeTrigger === anchorEl) {" in ranges
    assert "typeof trigger.contains === 'function' && trigger.contains(target)" in ranges
    assert "_toggleDateRangePicker(histCustomBtn, dataStartEpoch, 'history')" in modal
    assert "_toggleDateRangePicker(btn, dataStartEpoch, 'chart')" in modal
    assert "_openDateRangePicker(" not in modal, "the modal must not bypass the toggle owner"

    _write_ranges_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const makeClassList = () => {
  const s = new Set();
  return { add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c), toggle: (c, on) => (on ? s.add(c) : s.delete(c)) };
};
const makeEl = () => {
  const attributes = {};
  const el = {
    className: '', innerHTML: '', isConnected: true, offsetHeight: 0, focused: false,
    dataset: {}, style: {}, classList: makeClassList(), attributes,
    setAttribute: (k, v) => { attributes[k] = String(v); },
    getAttribute: (k) => (k in attributes ? attributes[k] : null),
    removeAttribute: (k) => { delete attributes[k]; },
    addEventListener() {}, removeEventListener() {},
    appendChild(child) { child.isConnected = true; },
    querySelector: () => null,
    querySelectorAll: () => [],
    contains: () => false,
    getBoundingClientRect: () => ({ top: 0, left: 0, width: 120, height: 24, bottom: 24 }),
    focus() { this.focused = true; },
    remove() { this.isConnected = false; },
  };
  return el;
};
const listeners = {};
globalThis.document = {
  createElement: () => makeEl(),
  body: { appendChild() {} },
  addEventListener: (t, h) => { (listeners[t] ||= []).push(h); },
  removeEventListener: (t, h) => {
    const a = listeners[t] || [];
    const i = a.indexOf(h);
    if (i >= 0) a.splice(i, 1);
  },
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  activeElement: null,
};
globalThis.window = { innerWidth: 1280, innerHeight: 900 };
globalThis.__fetchChartData = () => Promise.resolve({ buckets: [] });

const R = await import('./modal-ranges.mjs');
const trigger = makeEl();
const child = makeEl();          // the trigger's own SVG <rect>
const inside = makeEl();
const outside = makeEl();
trigger.contains = (t) => t === child;

// First click opens; aria-expanded tracks it.
R._toggleDateRangePicker(trigger, null, 'chart');
assert.equal(R.isDateRangePopoverOpen(), true, 'the first trigger click did not open');
assert.equal(trigger.attributes['aria-expanded'], 'true');
assert.equal(trigger.attributes['aria-haspopup'], 'dialog');
const pop = R.getDateRangePopover();
assert.ok(pop, 'no popover was created');

// A click on the trigger subtree is inside; a real outside click closes.
assert.equal(R._dateRangeOutsideClickCloses(pop, child, trigger), false, 'the trigger SVG counted as outside');
assert.equal(R._dateRangeOutsideClickCloses(pop, outside, trigger), true);
pop.contains = (t) => t === inside;
await new Promise((r) => setTimeout(r, 0));
assert.equal(listeners.click.length, 1, 'the persistent outside-click listener was not armed');
listeners.click[0]({ target: child });
assert.equal(R.isDateRangePopoverOpen(), true, 'a trigger-subtree click closed the popover');
listeners.click[0]({ target: outside });
assert.equal(R.isDateRangePopoverOpen(), false, 'an outside click did not close it');
assert.equal(trigger.attributes['aria-expanded'], 'false', 'aria-expanded did not follow the close');

// A second trigger click closes instead of closing and re-opening.
trigger.focused = false;
R._toggleDateRangePicker(trigger, null, 'chart');
assert.equal(R.isDateRangePopoverOpen(), true);
R._toggleDateRangePicker(trigger, null, 'chart');
assert.equal(R.isDateRangePopoverOpen(), false, 'the trigger click re-opened the popover');
assert.equal(trigger.attributes['aria-expanded'], 'false');
assert.equal(trigger.focused, true, 'focus did not return to the trigger');

// Escape closes only the popover and stops before the modal's handler.
let stopped = false;
R._toggleDateRangePicker(trigger, null, 'chart');
R._dateRangeEscHandler({ key: 'Escape', stopPropagation: () => { stopped = true; } });
assert.equal(R.isDateRangePopoverOpen(), false);
assert.equal(trigger.attributes['aria-expanded'], 'false');
assert.equal(stopped, true, 'Escape would also close the whole modal');
assert.equal(trigger.attributes['aria-expanded'], 'false');

// A different trigger switches the popover rather than only closing it.
const other = makeEl();
R._toggleDateRangePicker(other, null, 'history');
assert.equal(R.isDateRangePopoverOpen(), true, 'a second trigger did not switch the popover');
assert.equal(other.attributes['aria-expanded'], 'true');
R._closeDateRangePopover();
assert.equal(other.attributes['aria-expanded'], 'false');
console.log('date range toggle ok');
""")


def test_modal_chart_reinitializes_once_the_loader_is_ready():
    """Regression: a fetch resolving before the date adapter left no chart."""
    modal = _read("modal.js")
    assert "if (!state.charts['modal-chart'] && _modalBuckets.length > 1)" in modal
    assert "initChart('modal-chart', _modalBuckets, true, view, '', false);" in modal
    # Dead imports the linker flagged: neither is used by this module.
    assert "_applyCustomRange" not in modal
    assert "logError" not in modal
