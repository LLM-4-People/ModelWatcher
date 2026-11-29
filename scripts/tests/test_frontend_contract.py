"""Regression guards for frontend behaviors that unit tests cannot execute.

Each assertion exists because the named bug shipped: a browser-only ReferenceError,
a handler attached to the wrong node, a view that plotted the wrong data, and a
tooltip cache that evicted live entries.
"""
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
