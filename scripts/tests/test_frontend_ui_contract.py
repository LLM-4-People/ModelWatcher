"""DOM, accessibility, tooltip, and document-shell guards.

These cover behavior only a browser can exercise: stable element and tooltip
ids, focus containment and date-picker dismissal, filter labels and buckets,
live history row placement, and the served document's same-origin/CSP policy.
"""
import html
import json
import re
import subprocess

import pytest
from _frontend_harness import (
    _BROWSER_STUB,
    _NODE,
    JS,
    ROOT,
    _read,
    _run_node,
    _run_plain_node,
    _write_history_harness,
    _write_ranges_harness,
)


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


def test_range_loading_state_is_visible_on_the_range_pills():
    """Regression: `isRangeLoading()` was exported for tests only, so production
    shipped a loading API with no visible consumer. The one surface is the pill
    class (`button.chart-view-pill.loading` in index.html), toggled by the single
    owner; the helper is gone rather than kept as a second state holder."""
    ranges = _read("modal-ranges.js")
    assert "isRangeLoading" not in ranges, "the test-only loading export came back"
    assert "function _syncRangeLoading()" in ranges
    assert "document.querySelectorAll('[data-range]')" in ranges
    assert "btn.classList.toggle('loading'" in ranges
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert ".chart-view-pill.loading {" in index, "the loading surface has no visible style"


def test_each_frontend_module_imports_a_dependency_once():
    """Regression: modal.js imported './api.js' twice (two module records for
    one dependency, and a second place to update)."""
    offenders = {}
    for path in sorted(JS.glob("*.js")):
        deps = re.findall(
            r"^import\b[^'\"]*?from\s+['\"](\.[^'\"]+)['\"]",
            path.read_text(encoding="utf-8"), re.M | re.S,
        )
        duplicates = sorted({d for d in deps if deps.count(d) > 1})
        if duplicates:
            offenders[path.name] = duplicates
    assert not offenders, f"more than one import statement for one dependency: {offenders}"
    assert _read("modal.js").count("from './api.js'") == 1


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
    block = re.search(r"def _csp\(nonce: str\) -> str:\n    return \((.*?)\n    \)", source, re.S).group(1)
    assert "https://" not in block, block
    assert "script-src 'self' 'nonce-{nonce}'; " in block
    assert "font-src 'self'; " in block
    assert "object-src 'none'; " in block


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


# ── Provider rebuild: charts, deferred sections, and registry pruning ───────
# Regression: `buildProviderSections()` destroyed every chart (including the open
# modal's `_full` chart and cleared the map), never re-armed the provider
# observer it had just disconnected (a provider added by a config reload kept its
# skeleton cards forever), wrote deferred cards into a container captured before
# its await, and left removed models in `state.metrics`/`_modelCaps`.

_DOM_STUBS = {
    "state.mjs": """
export const state = {
  models: [], metrics: {}, _modelMap: {}, providerOrder: [], providerSummaries: {},
  providerUrls: {}, providerLogos: {}, providerTitles: {},
  fetchedProviders: new Set(), _providerDataAt: {}, _modelCaps: null,
  charts: {}, timeRanges: [], timeRangeDefaults: {}, colorThresholds: {},
  healthInterval: 60, healthEnabled: true, benchmarkInterval: 3600,
  auditEnabled: false, auditInterval: 21600,
};
export const LS = { COLLAPSED: 'mw_collapsed' };
export function recalcCounts() {}
export function setMetrics(metrics) {
  for (const [k, v] of Object.entries(metrics || {})) state.metrics[k] = v;
}
""",
    "utils.mjs": """
export const slug = (s) => String(s ?? '').replace(/[^a-zA-Z0-9]/g, '_');
export const esc = (v) => String(v ?? '');
export const logError = () => {};
export const logDebug = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const chevronSVG = () => '';
export const setHTML = (el, html) => { if (el) el.innerHTML = html; };
export const setClass = () => {};
export const setText = () => {};
""",
    "format.mjs": """
const s = (v) => String(v ?? '');
export const tpsColor = () => ''; export const ttftColor = () => '';
export const uptimeColor = () => ''; export const p99ItlColor = () => '';
export const scoreColor = () => ''; export const trendArrow = () => '';
export const trendColor = () => ''; export const trendDelta = () => '';
export const fmtTps = s; export const fmtScore = s; export const fmtTTFT = s;
export const fmtUptime = s; export const fmtSeconds = s; export const fmtMsCompact = s;
export const timeAgo = () => ''; export const fmtContext = s; export const fmtCritical = (m, v, t) => t;
export const STATUS_TEXT = { online: '', degraded: '', error: '', testing: '', unknown: '' };
export const degradedDescHTML = () => ''; export const recordErrorText = () => '';
export const freshnessTextCls = () => ''; export const fmtEventTime = () => '';
export const fmtSince = () => ''; export const metricCellHTML = (o) => '<span>' + (o.valueHTML || '') + '</span>';
""",
    "help.mjs": "export const updateStatusLegend = () => {};\n",
    "chart.mjs": """
export const events = [];
export const observeChart = (id, model) => events.push({ type: 'observe', id, model });
export const unobserveChartsInContainer = () => {};
export const initPendingChartsInContainer = () => {};
export const disconnectLazyChartObserver = () => {};
export const CARD_VIEWS = [];
export const getCardView = () => 'speed';
export const switchCardView = () => {};
export const _fetchMetaClear = () => {};
export const chartPhHTML = () => '';
""",
    "api.mjs": """
export const calls = { metrics: [], info: 0 };
export function fetchProviderMetrics(names) {
  return new Promise((resolve) => calls.metrics.push({ names, resolve }));
}
export function fetchModelInfoCapabilities() { calls.info++; return Promise.resolve(null); }
export async function fetchProviders() { return null; }
""",
    "tooltips.mjs": """
export const registerTip = () => {};
export const registerTextTip = () => {};
""",
    "filter.mjs": """
export const applyFilter = () => {};
export const invalidateFilterCache = () => {};
""",
}


def _write_dom_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _DOM_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("dom.js")
    for target in ("state", "utils", "format", "help", "chart", "api", "tooltips", "filter"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "dom.mjs").write_text(src, encoding="utf-8")


_DOM_PRELUDE = r"""
import assert from 'node:assert/strict';
const tick = () => new Promise((r) => setImmediate(r));
const makeClassList = () => {
  const s = new Set();
  return { add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c), toggle() {} };
};
const makeEl = (extra = {}) => ({
  className: '', innerHTML: '', isConnected: true, dataset: {}, style: {},
  classList: makeClassList(),
  setAttribute() {}, removeAttribute() {}, addEventListener() {}, remove() { this.isConnected = false; },
  querySelector: () => null, querySelectorAll: () => [], contains: () => false,
  getBoundingClientRect: () => ({ top: 0, left: 0, width: 0, height: 0, bottom: 0 }),
  ...extra,
});
const makeContent = (id) => {
  const grid = makeEl({ dataset: {} });
  return makeEl({ id, querySelector: (sel) => (sel === '.grid' ? grid : null), _grid: grid });
};
const makeSection = (slugId, content) => makeEl({
  dataset: { providerSlug: slugId },
  closest(sel) { return sel === '.provider-section' ? this : null; },
  querySelector: (sel) => (sel === '.provider-content' ? content : null),
});
const byId = new Map();
let sections = [];
const observers = [];
globalThis.__sections = (list) => { sections = list; };
globalThis.__observers = observers;
globalThis.__byId = byId;
globalThis.IntersectionObserver = class {
  constructor(cb, opts) { this.cb = cb; this.opts = opts; this.observed = []; observers.push(this); }
  observe(el) { this.observed.push(el); }
  unobserve(el) { this.observed = this.observed.filter((x) => x !== el); }
  disconnect() { this.observed = []; }
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.window = { innerWidth: 1280, addEventListener() {}, removeEventListener() {} };
globalThis.document = {
  getElementById: (id) => byId.get(id) ?? null,
  querySelectorAll: (sel) => (sel === '.provider-section' ? sections : []),
  querySelector: () => null,
  createElement: () => makeEl(),
  addEventListener() {}, removeEventListener() {},
  body: { appendChild() {} },
  documentElement: { classList: makeClassList(), style: { setProperty() {} } },
  head: { appendChild() {} },
};
globalThis.__makeEl = makeEl;
globalThis.__makeContent = makeContent;
globalThis.__makeSection = makeSection;
"""


# ── The schedule header never invents a backend interval ─────────────────────
# Regression: state.js seeded the four intervals with copies of app.yaml values
# and renderSchedule()/modalCheckLineHTML() re-defaulted with `|| 3600`, so a
# failed /api/config still asserted "Bench: 1h" — a number the server never had.

_SCHEDULE_STUBS = {
    **_DOM_STUBS,
    "utils.mjs": _DOM_STUBS["utils.mjs"] + "export const _EPHEMERAL = [];\n",
}


def test_schedule_header_renders_config_values_only(tmp_path):
    state_src = _read("state.js")
    dom_src = _read("dom.js")
    for field in ("health", "benchmark", "audit", "probe"):
        assert not re.search(rf"{field}Interval:\s*\d", state_src), \
            f"state.js seeds the backend's {field} interval"
        if field != "probe":
            assert not re.search(rf"state\.{field}Interval\s*\|\|", dom_src), \
                f"dom.js fabricates a {field} interval before /api/config lands"

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _SCHEDULE_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    (tmp_path / "state.mjs").write_text(
        state_src.replace("'./utils.js'", "'./stubs/utils.mjs'"), encoding="utf-8")
    dom_src = dom_src.replace("'./state.js'", "'./state.mjs'")
    for target in ("utils", "format", "help", "chart", "api", "tooltips", "filter"):
        dom_src = dom_src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "dom.mjs").write_text(dom_src, encoding="utf-8")

    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const el = { innerHTML: '' };
globalThis.document = { getElementById: (id) => (id === 'schedule-info' ? el : null) };
const D = await import('./dom.mjs');
const S = await import('./state.mjs');

// Before /api/config the header must not claim any cadence.
S.state.benchmarkInterval = null;
S.state.healthInterval = null;
S.state.auditInterval = null;
D.renderSchedule();
assert.ok(!/\d/.test(el.innerHTML), `the header invented an interval with no config: ${el.innerHTML}`);
assert.ok(el.innerHTML.includes('Bench'), 'the bench slot must stay visible as unknown');

// After /api/config the claim is exactly the shipped value.
S.applyConfig({ benchmark_interval_seconds: 10800, health_interval_seconds: 60, health_enabled: true });
D.renderSchedule();
assert.ok(el.innerHTML.includes('Bench: 10800'), el.innerHTML);
assert.ok(el.innerHTML.includes('Health: 60'), el.innerHTML);
assert.ok(!/Bench: 1h|Bench: 3600/.test(el.innerHTML), `a fabricated 1h claim came back: ${el.innerHTML}`);
console.log('schedule header ok');
""")


def test_provider_rebuild_preserves_the_open_modal_chart(tmp_path):
    """A config reload rebuilt the sections while the modal was open and
    destroyed its `_full` chart with no path to re-create it."""
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const sectionEl = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', sectionEl);
globalThis.__sections([]);

const destroyed = [];
S.state.charts = {
  'modal-chart': { _full: true, destroy() { destroyed.push('modal-chart'); } },
  'chart-card': { _full: false, destroy() { destroyed.push('chart-card'); } },
};
D.buildProviderSections();
assert.deepEqual(destroyed, ['chart-card'], 'the rebuild destroyed the wrong charts: ' + destroyed);
assert.ok(S.state.charts['modal-chart'], 'the open modal chart was dropped from state.charts');
assert.equal('chart-card' in S.state.charts, false, 'a destroyed card chart stayed in state.charts');
console.log('modal chart survival ok');
""")


def test_provider_rebuild_reobserves_and_fetches_a_deferred_section(tmp_path):
    """`initScrollObserver` was only called once at init; a rebuild replaced the
    section elements, so a new provider stayed on skeleton cards. The deferred
    fetch also wrote into the container captured before its await."""
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const A = await import('./stubs/api.mjs');
const U = await import('./stubs/utils.mjs');

const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
S.state.models = [{ id: 'New::m1', provider: 'NewProv', model_id: 'm1', name: 'M1' }];
S.state.providerOrder = ['NewProv'];
S.state.metrics = {};
S.state._modelCaps = {};
S.state.fetchedProviders = new Set();

const ps = U.slug('NewProv');
const content = globalThis.__makeContent(`content-${ps}`);
globalThis.__byId.set(`content-${ps}`, content);
// The DOM this rebuild is about to create:
const builtSection = globalThis.__makeSection(ps, content);
globalThis.__sections([builtSection]);

D.buildProviderSections();
assert.ok(container.innerHTML.includes('skeleton-card'), 'the new provider did not render deferred cards');
const obs = globalThis.__observers[globalThis.__observers.length - 1];
assert.ok(obs, 'buildProviderSections did not re-arm the provider observer');
assert.equal(obs.observed.length, 1, 'the deferred provider section was not observed');

// Scroll it into view: it must issue a metrics request for that provider.
obs.cb([{ isIntersecting: true, target: builtSection }]);
assert.deepEqual(A.calls.metrics.map((c) => c.names), [['NewProv']],
  'no metrics fetch was issued for the deferred provider');

// A rebuild lands mid-fetch: the old container is detached and the cards must
// go to the new one.
const stale = content;
const fresh = globalThis.__makeContent(`content-${ps}`);
globalThis.__byId.set(`content-${ps}`, fresh);
A.calls.metrics[0].resolve({ 'New::m1': { status: 'online', last_test: { success: true } } });
await tick();

assert.ok(fresh._grid.innerHTML.includes('New::m1'), 'cards were not rendered into the current container');
assert.equal(stale._grid.innerHTML, '', 'cards were written into the detached container');
assert.ok(S.state.fetchedProviders.has('NewProv'), 'the provider was not marked fetched');
assert.ok(S.state._providerDataAt.NewProv, 'the provider data timestamp was not stored');
console.log('deferred provider fetch ok');
""")


def test_provider_registry_prune_drops_removed_models(tmp_path):
    """`setMetrics`/`applyProvidersData` only merged, so a model removed by a
    config change kept its metrics, capabilities, and fetch bookkeeping."""
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');

S.state.providerOrder = ['A', 'Gone'];
S.state.models = [];
S.state._modelMap = {};
S.state.metrics = { 'A::m1': { status: 'online' }, 'Gone::x': { status: 'online' } };
S.state._modelCaps = { 'A::m1': { supports_tools: true }, 'Gone::x': { supports_tools: true } };
S.state.fetchedProviders = new Set(['A', 'Gone']);
S.state._providerDataAt = { A: 1, Gone: 2 };

D.applyProvidersData({
  A: { api_url: 'https://a.test', models: [{ id: 'A::m1', provider: 'A', model_id: 'm1', name: 'M1' }] },
});

assert.deepEqual(Object.keys(S.state.metrics), ['A::m1'], 'removed metrics survived the registry rebuild');
assert.deepEqual(Object.keys(S.state._modelCaps), ['A::m1'], 'removed capabilities survived the rebuild');
assert.equal(S.state.fetchedProviders.has('Gone'), false, 'a removed provider stayed marked fetched');
assert.equal('Gone' in S.state._providerDataAt, false, 'a removed provider kept its fetch timestamp');
console.log('registry prune ok');
""")


# ── History sequence: monotonic, and an old open cannot repaint the table ───

def test_history_sequence_is_monotonic_across_modal_opens(tmp_path):
    """Regression: `resetHistoryState()` set `_histSeq = 0`, so the first request
    of a reopen reused the sequence of an in-flight request from the previous
    open; the stale page then overwrote the new rows, sort, and has_more."""
    history = _read("modal-history.js")
    reset_block = re.search(r"export function resetHistoryState\(\) \{(.*?)\n\}", history, re.S).group(1)
    assert "_histSeq = " not in reset_block, "resetHistoryState rewinds the monotonic history sequence"
    assert "if (!data || _openModelKey !== modelId || _openGen !== gen || _histSeq !== seq) return;" in history
    assert "export function resetHistoryForOpen() {\n  _openGen++;" in history

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve) => globalThis.__fetches.push({ url, resolve }));
const tick = () => new Promise((r) => setImmediate(r));
const H = await import('./modal-history.mjs');
const R = await import('./stubs/modal-ranges.mjs');
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });
const ts = () => H.getBenchmarkHistory().map((r) => r.ts_epoch);

// A close/reopen of the SAME model must never let the old request render, even
// when it resolves last (the reported 3 s vs 0.8 s ordering).
H.setOpenModelKey('P::m');
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
const stale = last();
H.resetHistoryState();          // closeModal
H.setOpenModelKey('P::m');
H.resetHistoryForOpen();        // openModal
R.__setRange(2000, null);
H._fetchInitialHistory('P::m');
const fresh = last();
assert.notEqual(stale, fresh);

reply(fresh, { has_more: false, history: [{ ts_epoch: 9001, success: true }] });
await tick();
assert.deepEqual(ts(), [9001]);

reply(stale, { has_more: true, history: [{ ts_epoch: 5001, success: true }, { ts_epoch: 5002, success: true }] });
await tick();
assert.deepEqual(ts(), [9001], 'a superseded response from the previous open repainted the table');
assert.equal(H._loadMoreHTML('tr'), '', 'the stale page re-enabled pagination');

// The sequence itself never decreases: a request started before a bare
// resetHistoryState() (same open generation) must still be superseded by the
// next one, which only holds if the counter kept rising.
H.setOpenModelKey('P::m');
H._fetchInitialHistory('P::m');
const beforeReset = last();
H.resetHistoryState();
H.setOpenModelKey('P::m');
H._fetchInitialHistory('P::m');
const afterReset = last();
reply(afterReset, { has_more: false, history: [{ ts_epoch: 7777, success: true }] });
await tick();
reply(beforeReset, { has_more: false, history: [{ ts_epoch: 6666, success: true }] });
await tick();
assert.deepEqual(ts(), [7777], 'the history sequence restarted and accepted an older request');
console.log('history sequence ok');
""")


# ── The modal opens at the top of the new model's body ─────────────────────

def test_open_modal_resets_the_scroll_container():
    """Regression: `#modal-scroll` is static markup, so opening another model
    kept the previous offset (the new modal opened scrolled to the bottom)."""
    modal = _read("modal.js")
    assert "function _resetModalScroll()" in modal
    assert "const ms = document.getElementById('modal-scroll');\n  if (ms) ms.scrollTop = 0;" in modal
    assert modal.count("scrollTop = 0") == 1, "the scroll reset must have one owner"
    open_block = re.search(r"export function openModal\(key\) \{(.*?)\n\}", modal, re.S).group(1)
    assert open_block.count("_resetModalScroll();") == 2, \
        "openModal must reset the scroll after the body rebuild and after the deferred history slot"


# ── Closed surfaces leave the tab order and the accessibility tree ──────────
# Regression: `#help-panel` was hidden only by an off-screen transform, so while
# closed it still published `aria-modal="true"` and kept six controls tabbable;
# `collapsibleHTML` height-clipped closed accordions with no aria-hidden/inert,
# so screen readers read them as visible and their controls stayed reachable.

def _rule_bodies(selector: str) -> list[str]:
    import test_design_tokens as design

    return [
        body
        for _context, rule_selector, body in design._style_rules(
            (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        )
        if rule_selector == selector
    ]


_HELP_STUBS = {
    "format.mjs": """
export const tierScaleHTML = () => '';
export const FRESHNESS_TIERS = [];
export const TIER_DOT_BG = {};
export const STATUS_DOT = { online: '', degraded: '', error: '', testing: '', unknown: '' };
""",
    "state.mjs": """
export const state = { colorThresholds: null };
export const _NOTIF_OPTS = [];
""",
}

_HELP_PRELUDE = r"""
import assert from 'node:assert/strict';
const makeClassList = () => {
  const s = new Set();
  return {
    add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c),
    toggle: (c, on) => { if (on === undefined) { s.has(c) ? s.delete(c) : s.add(c); } else if (on) { s.add(c); } else { s.delete(c); } },
  };
};
const makeEl = (extra = {}) => ({
  dataset: {}, attributes: {}, hidden: false, style: {}, className: '', innerHTML: '',
  classList: makeClassList(), focused: false, offsetParent: {}, offsetWidth: 100,
  setAttribute(k, v) { this.attributes[k] = String(v); },
  getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
  removeAttribute(k) { delete this.attributes[k]; },
  addEventListener(t, h) { (this.handlers ||= {}); (this.handlers[t] ||= []).push(h); },
  removeEventListener() {},
  querySelector() { return null; },
  querySelectorAll() { return []; },
  focus() { this.focused = true; },
  getBoundingClientRect: () => ({ top: 0, left: 0, width: 0, height: 0, bottom: 0 }),
  ...extra,
});
const fire = (el, type, event = {}) => {
  const handlers = (el.handlers || {})[type] || [];
  assert.ok(handlers.length, `no ${type} handler was registered`);
  for (const h of handlers) h({ target: el, preventDefault() {}, stopPropagation() {}, ...event });
};
const panel = makeEl();
const closeBtn = makeEl();
const helpBtn = makeEl();
const backdrop = makeEl({ classList: makeClassList() });
const tabs = [
  makeEl({ dataset: { tab: 'legend' } }),
  makeEl({ dataset: { tab: 'glossary' } }),
];
tabs[0].setAttribute('aria-selected', 'true');
tabs[1].setAttribute('aria-selected', 'false');
const tabPanels = [
  makeEl({ id: 'help-tab-legend' }),
  makeEl({ id: 'help-tab-glossary' }),
  ];
tabPanels[1].hidden = true;
panel.querySelectorAll = (sel) => {
  if (sel === '.help-tab') return tabs;
  if (sel === '.help-tab-content') return tabPanels;
  return [];
};
panel.querySelector = (sel) => (sel === '.help-close-btn' ? closeBtn : null);
const byId = new Map([
  ['help-panel', panel], ['help-btn', helpBtn], ['help-backdrop', backdrop],
]);
globalThis.document = {
  addEventListener() {}, removeEventListener() {},
  getElementById: (id) => byId.get(id) ?? null,
  querySelector: () => null, querySelectorAll: () => [],
  body: { classList: makeClassList(), appendChild() {} },
  activeElement: null,
};
globalThis.window = { innerWidth: 1280, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
"""


def _write_help_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _HELP_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    # utils.js is the real collapsible owner (a leaf module), so the accordion
    # semantics are exercised as code rather than as a string match.
    (tmp_path / "utils.js").write_text(_read("utils.js"), encoding="utf-8")
    src = _read("help.js")
    for target in ("format", "state"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "help.mjs").write_text(src, encoding="utf-8")


def test_help_panel_closed_state_removes_dialog_semantics_and_tab_stops(tmp_path):
    """The panel's DOM and visual state are owned by help.js; both must agree."""
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    panel_tag = re.search(r"<div id=\"help-panel\"[^>]*>", index).group(0)
    assert 'hidden' in panel_tag, "the closed panel must start hidden"
    assert 'inert' in panel_tag, "the closed panel must start inert"
    assert 'aria-hidden="true"' in panel_tag, "the closed panel must start aria-hidden"
    assert "aria-modal" not in panel_tag, "a closed panel must not publish aria-modal"
    assert _rule_bodies("#help-panel[hidden]"), "index.html must define #help-panel[hidden]"

    help_js = _read("help.js")
    assert "panel.setAttribute('aria-modal', 'true')" in help_js
    assert "panel.removeAttribute('inert')" in help_js
    assert "panel.removeAttribute('aria-hidden')" in help_js
    assert "panel.setAttribute('inert', '')" in help_js
    assert "panel.setAttribute('aria-hidden', 'true')" in help_js
    assert "panel.hidden = true;" in help_js
    assert "panel.addEventListener('transitionend', _onPanelTransitionEnd)" in help_js
    assert "setTimeout(_finishClose, _CLOSE_FALLBACK_MS)" in help_js

    _write_help_harness(tmp_path)
    _run_plain_node(tmp_path, _HELP_PRELUDE + r"""
const H = await import('./help.mjs');
H.initHelpPanel();
assert.equal(panel.hidden, false, 'the static markup hidden flag is the initial state');

// Closed -> opening removes every closed-state declaration before the slide.
H.closeHelpPanel();                       // no-op while closed: never opened yet
assert.equal(H.isHelpPanelOpen(), false);
fire(helpBtn, 'click');
assert.equal(H.isHelpPanelOpen(), true, 'the help button did not open the panel');
assert.equal(panel.hidden, false, 'open panel is still hidden');
assert.equal(panel.getAttribute('inert'), null, 'open panel is still inert');
assert.equal(panel.getAttribute('aria-hidden'), null, 'open panel is still aria-hidden');
assert.equal(panel.getAttribute('aria-modal'), 'true', 'open panel lost aria-modal');
assert.ok(panel.classList.contains('open'), 'the slide class was not applied');

// Open -> closing drops the dialog semantics and tab stops immediately, then
// removes the box once the slide is over.
fire(panel, 'click', { target: { closest: (sel) => (sel === '.help-close-btn' ? closeBtn : null) } });
assert.equal(H.isHelpPanelOpen(), false);
assert.equal(panel.getAttribute('aria-modal'), null, 'closed panel still publishes aria-modal');
assert.equal(panel.getAttribute('inert'), '', 'closed panel is not inert during/after close');
assert.equal(panel.getAttribute('aria-hidden'), 'true', 'closed panel is not aria-hidden');
assert.equal(panel.hidden, false, 'hidden must wait for the slide to finish');
await new Promise((r) => setTimeout(r, 360));
assert.equal(panel.hidden, true, 'the fallback timer did not remove the closed box');

// Reopening after the close restores everything.
fire(helpBtn, 'click');
assert.equal(panel.hidden, false);
assert.equal(panel.getAttribute('inert'), null);
assert.equal(panel.getAttribute('aria-hidden'), null);
assert.equal(panel.getAttribute('aria-modal'), 'true');
console.log('help panel lifecycle ok');
""")


_ACCORDION_STUB = r"""
const makeEl = (extra = {}) => ({
  dataset: {}, attributes: {},
  setAttribute(k, v) { this.attributes[k] = String(v); },
  getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
  removeAttribute(k) { delete this.attributes[k]; },
  ...extra,
});
"""


def test_collapsed_accordion_bodies_leave_the_accessibility_tree(tmp_path):
    """A 0fr grid clips the box but not the tab order or the a11y tree."""
    utils = _read("utils.js")
    assert 'aria-hidden="true" inert' in utils, "closed bodies must carry aria-hidden + inert"
    assert "body.removeAttribute('inert')" in utils
    assert "body.removeAttribute('aria-hidden')" in utils
    assert "body.setAttribute('inert', '')" in utils
    assert "body.setAttribute('aria-hidden', 'true')" in utils
    # help.js used to re-implement the collapse and only flip data-state.
    help_js = _read("help.js")
    toggle_block = re.search(r"function _toggleSection\(sectionId\) \{(.*?)\n\}", help_js, re.S).group(1)
    assert "toggleCollapsible(btn)" in toggle_block
    assert not re.search(r"\.dataset\.state\s*=(?!=)", toggle_block), (
        "help.js must not re-implement the collapse owner"
    )

    (tmp_path / "utils.js").write_text(utils, encoding="utf-8")
    _run_plain_node(tmp_path, _BROWSER_STUB + _ACCORDION_STUB + r"""
const U = await import('./utils.js');
const bodyTag = (html) => html.match(/<div class="acc-body"[^>]*>/)[0];
const closed = U.collapsibleHTML({ id: 'x', title: 'T', bodyHTML: '<a href="#x">go</a>', open: false });
assert.match(bodyTag(closed), /aria-hidden="true"/, closed);
assert.match(bodyTag(closed), /\binert\b/, 'a closed body must be inert');
const opened = U.collapsibleHTML({ id: 'x', title: 'T', bodyHTML: '<a href="#x">go</a>', open: true });
assert.ok(!/aria-hidden|inert/.test(bodyTag(opened)), 'an open body must stay exposed: ' + bodyTag(opened));
assert.match(bodyTag(opened), /data-state="open"/);

const body = makeEl({ dataset: { state: 'closed' } });
body.setAttribute('aria-hidden', 'true');
body.setAttribute('inert', '');
const btn = makeEl({ dataset: { state: 'closed' }, nextElementSibling: body });
assert.equal(U.toggleCollapsible(btn), true);
assert.equal(btn.getAttribute('aria-expanded'), 'true');
assert.equal(body.dataset.state, 'open');
assert.equal(body.getAttribute('inert'), null, 'opening left the body inert');
assert.equal(body.getAttribute('aria-hidden'), null, 'opening left the body aria-hidden');
assert.equal(U.toggleCollapsible(btn), false);
assert.equal(btn.getAttribute('aria-expanded'), 'false');
assert.equal(body.dataset.state, 'closed');
assert.equal(body.getAttribute('inert'), '', 'closing did not make the body inert');
assert.equal(body.getAttribute('aria-hidden'), 'true', 'closing left the body in the a11y tree');
console.log('accordion semantics ok');
""")


def _tag_attributes(tag: str) -> dict[str, str]:
    attrs = dict(re.findall(r'([\w:-]+)="([^"]*)"', tag))
    for boolean in ("hidden", "inert", "disabled"):
        if re.search(rf"\s{boolean}(?=[\s/>])", tag):
            attrs[boolean] = ""
    return attrs


def test_help_tabs_follow_the_tabs_pattern(tmp_path):
    """Regression: Legend/Glossary were class-only buttons with no selected state."""
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert re.search(r'<div class="help-tab-bar"[^>]*role="tablist"', index), "missing tablist"
    tab_tags = re.findall(r"<button[^>]*\bclass=\"help-tab[^\"]*\"[^>]*>", index)
    assert len(tab_tags) == 2, tab_tags
    tabs = [_tag_attributes(tag) for tag in tab_tags]
    for tab in tabs:
        assert tab.get("role") == "tab"
        assert tab.get("aria-controls") in ("help-tab-legend", "help-tab-glossary")
        assert tab.get("aria-selected") in ("true", "false")
        assert tab.get("tabindex") in ("0", "-1")
    assert [t["aria-selected"] for t in tabs] == ["true", "false"], "exactly one tab starts selected"

    panel_tags = re.findall(r'<div id="(help-tab-(?:legend|glossary))"[^>]*>', index)
    assert len(panel_tags) == 2
    controls = {t["aria-controls"] for t in tabs}
    panels: dict[str, dict[str, str]] = {}
    for panel_id in re.findall(r'id="(help-tab-(?:legend|glossary))"', index):
        tag = re.search(rf'<div id="{panel_id}"[^>]*>', index).group(0)
        panels[panel_id] = _tag_attributes(tag)
        assert panels[panel_id].get("role") == "tabpanel"
        assert panels[panel_id].get("aria-labelledby") in {t["id"] for t in tabs}
        assert panels[panel_id].get("tabindex") == "0"
    assert controls == set(panels), f"aria-controls does not resolve: {controls} vs {set(panels)}"
    assert [("hidden" in panels[p]) for p in ("help-tab-legend", "help-tab-glossary")] == [False, True]
    assert _rule_bodies(".help-tab-content[hidden]"), "a hidden tabpanel needs an explicit display rule"

    help_js = _read("help.js")
    assert "b.setAttribute('aria-selected', String(on))" in help_js
    assert "b.setAttribute('tabindex', on ? '0' : '-1')" in help_js
    assert "c.hidden = !on" in help_js
    assert "e.key === 'ArrowRight'" in help_js and "e.key === 'Home'" in help_js and "e.key === 'End'" in help_js

    _write_help_harness(tmp_path)
    _run_plain_node(tmp_path, _HELP_PRELUDE + r"""
const H = await import('./help.mjs');
H.initHelpPanel();
const selected = () => tabs.filter((t) => t.getAttribute('aria-selected') === 'true');
assert.equal(selected().length, 1);
assert.equal(tabs[0].getAttribute('tabindex'), '0');
assert.equal(tabs[1].getAttribute('tabindex'), '-1');

fire(tabs[1], 'click');
assert.deepEqual(selected(), [tabs[1]], 'the clicked tab is not the only selected one');
assert.equal(tabs[1].getAttribute('tabindex'), '0');
assert.equal(tabs[0].getAttribute('tabindex'), '-1');
assert.equal(tabPanels[1].hidden, false, 'the selected tabpanel is hidden');
assert.equal(tabPanels[0].hidden, true, 'the inactive tabpanel is still exposed');

let prevented = 0;
fire(tabs[1], 'keydown', { key: 'ArrowRight', preventDefault: () => { prevented++; } });
assert.equal(prevented, 1, 'ArrowRight was not handled');
assert.deepEqual(selected(), [tabs[0]], 'ArrowRight did not wrap to the first tab');
assert.equal(tabs[0].focused, true, 'the newly selected tab was not focused');

fire(tabs[0], 'keydown', { key: 'End', preventDefault() {} });
assert.deepEqual(selected(), [tabs[1]]);
fire(tabs[1], 'keydown', { key: 'Home', preventDefault() {} });
assert.deepEqual(selected(), [tabs[0]]);
fire(tabs[0], 'keydown', { key: 'ArrowLeft', preventDefault() {} });
assert.deepEqual(selected(), [tabs[1]], 'ArrowLeft did not wrap to the last tab');

fire(tabs[0], 'keydown', { key: 'Tab', preventDefault() {} });
assert.deepEqual(selected(), [tabs[1]], 'unhandled keys must not change the tab');
console.log('help tabs ok');
""")


def test_help_accordion_click_after_tab_switch_uses_the_dom_state(tmp_path):
    """Regression: `_switchTab()` nulled `_expandedSection` but left the section
    open, so the next click on the visibly-open header was a no-op (the first
    click only re-synced the private variable; a second click closed it)."""
    help_js = _read("help.js")
    toggle_block = re.search(r"function _toggleSection\(sectionId\) \{(.*?)\n\}", help_js, re.S).group(1)
    assert "clickedBtn?.dataset.state === 'open'" in toggle_block, (
        "the next state is still derived from the private _expandedSection"
    )
    assert "_expandedSection === sectionId" not in toggle_block

    _write_help_harness(tmp_path)
    _run_plain_node(tmp_path, _HELP_PRELUDE + r"""
const H = await import('./help.mjs');
H.initHelpPanel();

const body = makeEl({ dataset: {} });
const btn = makeEl({ dataset: { state: 'open' } });
btn.setAttribute('aria-expanded', 'true');
btn.nextElementSibling = body;
body.dataset.state = 'open';
const sec = makeEl({ dataset: { section: 'legend-status' } });
sec.querySelector = (sel) => (sel === '.acc-btn' ? btn : null);
btn.closest = (sel) => (sel === '.acc-section' ? sec : null);
panel.querySelectorAll = (sel) => {
  if (sel === '.acc-section') return [sec];
  if (sel === '.help-tab') return tabs;
  if (sel === '.help-tab-content') return tabPanels;
  return [];
};

// A user expands a legend section, visits Glossary, and returns: the DOM owns
// the open state while the private pointer was reset.
fire(tabs[1], 'click');
fire(tabs[0], 'click');
assert.equal(btn.dataset.state, 'open', 'setup: the legend section is visibly open');

const target = { closest: (sel) => (sel === '.acc-btn' ? btn : sel === '.acc-section' ? sec : null) };
fire(panel, 'click', { target });
assert.equal(btn.dataset.state, 'closed',
  'the first click after a tab switch was swallowed; the section is still open');
assert.equal(btn.getAttribute('aria-expanded'), 'false');
assert.equal(body.getAttribute('aria-hidden'), 'true',
  'the closed section did not leave the accessibility tree');

// A closed section opens on the first click, and the next click closes it.
fire(panel, 'click', { target });
assert.equal(btn.dataset.state, 'open', 'a closed section needed two clicks to open');
fire(panel, 'click', { target });
assert.equal(btn.dataset.state, 'closed', 'an open section needed two clicks to close');
console.log('help accordion switch ok');
""")


_MODAL_STUBS = {
    "state.mjs": """
export const state = { providerLogos: {}, providerUrls: {}, providerTitles: {}, metrics: {}, models: [], _modelCaps: null, charts: {} };
export const LS = {};
""",
    "utils.mjs": """
export const slug = (s) => String(s ?? '').replace(/[^a-zA-Z0-9]/g, '_');
export const esc = (v) => String(v ?? '');
export const HELP = { customDateRange: 'Select a custom date range.' };
export const logWarn = () => {}; export const logDebug = () => {}; export const logTag = (...a) => a.join(' ');
export const collapsibleHTML = () => ''; export const toggleCollapsible = () => true;
export const BP_SM = 640; export const kvRow = () => ''; export const kvSep = () => ''; export const kvGrids = () => '';
export const setHTML = (el, html) => { if (el) el.innerHTML = html; };
export const trapTabIn = () => false;
""",
    "format.mjs": """
const s = (v) => String(v ?? '');
export const _tierColor = () => ''; export const tpsColor = () => ''; export const ttftColor = () => '';
export const uptimeColor = () => ''; export const p99ItlColor = () => ''; export const tailColor = () => '';
export const batchingColor = () => ''; export const stallColor = () => '';
export const fmtNum = s; export const fmtTps = s; export const fmtTTFT = s; export const fmtUptime = s;
export const fmtTail = s; export const fmtBatching = s; export const fmtCritical = (m, v, t) => t;
export const fmtMsCompact = s; export const fmtContext = s; export const fmtPrice = s; export const fmtPricePair = () => '';
export const fmtEventTime = s; export const timeAgo = s; export const STATUS_TEXT = {};
export const recordErrorText = () => ''; export const degradedDescHTML = () => '';
export const metricCellHTML = () => ''; export const moeDetail = () => '';
""",
    "chart.mjs": """
export const _loadChartJS = () => Promise.resolve(); export const initChart = () => {}; export const updateChartView = () => {};
export const CHART_VIEWS = []; export const clearModelChartCache = () => {}; export const chartPhHTML = () => '';
export const reportChartLoadFailure = () => {};
""",
    "dom.mjs": """
export const cardBadges = () => ''; export const reliableIndicator = () => ''; export const modalCheckLineHTML = () => '';
export const providerName = (p) => '<span>' + p + '</span>'; export const _statusMessage = () => '';
export const _eventTimestamp = () => null; export const _healthErrorIfNewer = () => null;
export const statusDecorState = () => ''; export const applyStatusDecor = () => {};
""",
    "api.mjs": """
export const api = () => Promise.resolve(null); export const fetchModelInfoDetail = () => Promise.resolve(null);
export const HISTORY_PAGE_SIZE = 50;
""",
    "tooltips.mjs": "export const registerTextTip = () => {}; export const clearTips = () => {};\n",
    "modal-ranges.mjs": """
export const _sinceForRange = () => null; export const _rangeLabel = () => ''; export const _updateRangeUI = () => {};
export const _rangePillsHTML = () => ''; export const _applyChartRange = () => {};
export const _fetchForRange = () => {}; export const _fetchHealthForRange = () => {}; export const _updateChartViewUI = () => {};
export const _toggleDateRangePicker = () => {}; export const _isRangeEligible = () => true;
export const _isHistoryRangeEligible = () => true; export const isDateRangePopoverOpen = () => false;
export const getDateRangePopover = () => null;
export const setHistFetchFn = () => {}; export const setModalBucketsFn = () => {}; export const setModalInfoHTMLFn = () => {};
export const setOpenModelKey = () => {}; export const setHealthBuckets = () => {};
export const getHealthBuckets = () => null; export const getHistSince = () => null; export const getHistUntil = () => null;
export const getChartSince = () => null; export const getTimeRange = () => '1h';
export const resetRangeState = () => {}; export const initRangeStateForOpen = () => {}; export const defaultRangeKeys = () => ({});
""",
    "modal-history.mjs": """
export const _historyRowsHTML = () => ''; export const _renderSortedData = () => {}; export const _bindSortHeaders = () => {};
export const _updateSortHeaders = () => {}; export const _fetchInitialHistory = () => {}; export const _bindAccordionToggles = () => {};
export const _bindDaySepClicks = () => {}; export const _measureTheadHeight = () => {}; export const _showTier2 = () => {};
export const _headerHTML = () => ''; export const _accordionItems = () => ''; export const _activeHistory = () => [];
export const BENCH_COLS = []; export const setOpenModelKey = () => {}; export const prependHistoryRecord = () => {};
export const resetHistoryState = () => {}; export const resetHistoryForOpen = () => {}; export const _syncHistoryOrder = () => {};
export const getHistoryTab = () => 'benchmark'; export const _setHistoryTab = () => {};
export const getBenchmarkHistory = () => []; export const getHealthTableRows = () => [];
""",
}

_MODAL_TARGETS = ("state", "utils", "format", "chart", "dom", "api", "tooltips", "modal-ranges", "modal-history")


def _write_modal_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _MODAL_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("modal.js")
    for target in _MODAL_TARGETS:
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "modal.mjs").write_text(src, encoding="utf-8")


def test_modal_title_is_phrasing_content_with_one_separator(tmp_path):
    """A <div> inside the <h2> was invalid and the name ran the parts together."""
    modal = _read("modal.js")
    title_block = re.search(r"(?:export )?function _modalTitleHTML\(entry\) \{(.*?)\n\}", modal, re.S).group(1)
    assert "<div" not in title_block, "_modalTitleHTML still emits a block element"
    assert 'class="visually-hidden">model id: ' in title_block, "the model id needs its one separator label"
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert re.search(r'<h2 id="modal-title"', index), "#modal-title must stay a heading"
    assert _rule_bodies(".visually-hidden"), "index.html must own the visually-hidden rule"
    assert "titleEl.innerHTML = _modalTitleHTML(entry);" in modal
    assert "setHTML(document.getElementById('modal-title'), _modalTitleHTML(entry));" in modal
    _write_modal_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.window = { innerWidth: 1280, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.document = {
  addEventListener() {}, removeEventListener() {}, getElementById: () => null, querySelector: () => null,
  querySelectorAll: () => [], createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, setAttribute() {} }),
  body: { appendChild() {} },
};
globalThis.localStorage = { getItem: () => null, setItem() {} };
const M = await import('./modal.mjs');
const html = M._modalTitleHTML({ provider: 'Prov', name: 'Flash', model_id: 'deepseek-v4.1-flash' });
const tags = [...html.matchAll(/<\/?([a-zA-Z][\w-]*)/g)].map((m) => m[1].toLowerCase());
const block = [...new Set(tags)].filter((t) => !['span', 'a', 'img', 'svg', 'path'].includes(t));
assert.deepEqual(block, [], 'heading content is not phrasing-only: ' + block);
const text = html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
assert.ok(text.endsWith('Flash model id: deepseek-v4.1-flash'), 'accessible name: ' + text);
assert.ok(!text.includes('Flashdeepseek'), 'the display name and model id ran together: ' + text);
assert.equal((text.match(/model id:/g) || []).length, 1, 'the name has more than one separator: ' + text);
console.log('modal title ok');
""")


def test_toast_dismiss_meets_the_24px_target():
    """WCAG 2.2 target size: the dismiss glyph was ~14x16 CSS px."""
    bodies = _rule_bodies(".toast-dismiss")
    assert len(bodies) >= 2, "expected the base rule and the mobile override"
    base = next((body for body in bodies if "font-size" in body), None)
    assert base, "the .toast-dismiss base rule is missing"
    for prop in ("min-width", "min-height"):
        match = re.search(rf"{prop}:\s*(\d+)px", base)
        assert match, f".toast-dismiss has no {prop}"
        assert int(match.group(1)) >= 24, f".toast-dismiss {prop} is below 24px"
    assert re.search(r"display:\s*flex", base)
    assert re.search(r"align-items:\s*center", base)
    assert re.search(r"justify-content:\s*center", base)
    for body in bodies:
        if body is base:
            continue
        assert not re.search(r"(?:^|[;{])\s*(?:min-)?(?:width|height)\s*:", body), (
            "a responsive override must not shrink the dismiss target"
        )


# ── The full audit result survives a stripped /api/metrics poll ─────────────
# Regression: `setMetrics` merged the ephemeral fields only when the incoming one
# was undefined, but `/api/metrics` always ships `last_audit_result` through
# `stats.lightweight_audit()` (no `suites`). The modal's full result from
# `/api/audit` was overwritten and LAST AUDITS vanished on the next re-render.

def _write_modal_audit_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _MODAL_STUBS.items():
        if name == "state.mjs":
            continue
        (stubs / name).write_text(body, encoding="utf-8")
    # state.js and utils.js are the real modules (leaf chain): the merge owner
    # and the collapsible renderer must run as code.
    (tmp_path / "utils.js").write_text(_read("utils.js"), encoding="utf-8")
    state_src = _read("state.js")
    (tmp_path / "state.mjs").write_text(state_src, encoding="utf-8")
    src = _read("modal.js").replace("'./state.js'", "'./state.mjs'")
    for target in ("format", "chart", "dom", "api", "tooltips", "modal-ranges", "modal-history"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "modal.mjs").write_text(src, encoding="utf-8")


def test_metrics_poll_keeps_the_full_audit_result(tmp_path):
    modal = _read("modal.js")
    assert "export function _modalInfoHTML(entry, data)" in modal

    _write_modal_audit_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.window = { innerWidth: 1280, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.document = {
  addEventListener() {}, removeEventListener() {}, getElementById: () => null, querySelector: () => null,
  querySelectorAll: () => [], createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, setAttribute() {} }),
  body: { appendChild() {} },
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };

const S = await import('./state.mjs');
const M = await import('./modal.mjs');
S.state.auditEnabled = true;
const entry = { id: 'P::m', provider: 'P', name: 'M', model_id: 'm' };
S.state._modelMap['P::m'] = entry;
S.state.models = [entry];

// /api/audit (modal open) ships suites + evals.
S.setMetrics({ 'P::m': {
  last_audit_epoch: 100,
  last_audit_result: {
    ts_epoch: 100,
    suites: [{ suite: 'synbad', passed: 2, total: 2, pass_rate: 1, evals: [{ name: 'reasoning/tone', passed: true }] }],
  },
} });
const before = M._modalInfoHTML(entry, S.state.metrics['P::m']);
assert.ok(before.includes('LAST AUDITS'), 'the full audit section did not render: ' + before);
assert.ok(before.includes('reasoning/tone'), 'the full audit evals did not render: ' + before);

// The next /api/metrics poll carries the lightweight summary (no suites).
S.setMetrics({ 'P::m': {
  last_audit_epoch: 100,
  last_audit_result: { ts_epoch: 100, passed: 2, total: 2, pass_rate: 1 },
} });
const after = M._modalInfoHTML(entry, S.state.metrics['P::m']);
assert.ok(after.includes('LAST AUDITS'), 'a stripped metrics poll erased LAST AUDITS');
assert.ok(after.includes('reasoning/tone'), 'a stripped metrics poll erased the audit evals');
assert.equal(S.state.metrics['P::m'].last_audit_result.suites.length, 1,
  'setMetrics replaced the full result with the summary');
console.log('audit merge ok');
""")


# ── History sort headers and day separators are keyboard operable ────────────

def test_history_sort_headers_and_day_separators_are_keyboard_controls(tmp_path):
    """Regression: sortable `<th>` elements had no focus target (only some had a
    tooltip tabindex) and day separators were pointer-only `<div>`/`<tr>` rows,
    so neither could be operated from the keyboard."""
    history = _read("modal-history.js")
    assert '<button type="button" class="hist-sort-btn"' in history
    assert 'aria-sort="none"' in history
    assert "el.setAttribute('aria-sort', 'none')" in history
    assert "data-day-toggle aria-expanded=\"true\"" in history
    assert "toggle.setAttribute('aria-expanded', String(!collapsed))" in history
    assert "toggle.setAttribute('aria-expanded', 'false')" in history

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = () => new Promise(() => {});
const attrs = new Map();
const headers = new Map();
for (const sort of ['time', 'ttft', 'tps', 'stalls', 'p99', 'batch', 'tail']) {
  const ind = { textContent: '' };
  const el = {
    dataset: { sort },
    setAttribute(k, v) { attrs.set(sort + ':' + k, String(v)); },
    getAttribute(k) { return attrs.get(sort + ':' + k) ?? null; },
    removeAttribute(k) { attrs.delete(sort + ':' + k); },
    querySelector: (sel) => (sel === '.sort-ind' ? ind : null),
  };
  headers.set(sort, el);
}
document.querySelectorAll = (sel) => (sel === '#history-grid th[data-sort]' ? [...headers.values()] : []);
const H = await import('./modal-history.mjs');

const html = H._headerHTML();
const ths = [...html.matchAll(/<th\b([^>]*)>([\s\S]*?)<\/th>/g)];
assert.ok(ths.length >= 2, 'no sortable headers rendered');
for (const [, tagAttrs, body] of ths) {
  if (!/data-sort="/.test(tagAttrs)) continue;
  assert.match(tagAttrs, /aria-sort="none"/, 'a sortable header has no aria-sort');
  assert.match(body, /<button type="button" class="hist-sort-btn"/,
    'a sortable header has no focusable control: ' + body);
}

H._updateSortHeaders();
assert.equal(attrs.get('time:aria-sort'), 'descending');
for (const sort of ['ttft', 'tps', 'stalls', 'p99', 'batch', 'tail']) {
  assert.equal(attrs.get(sort + ':aria-sort'), 'none', sort + ' did not reset aria-sort to none');
}

const row = { timestamp: '2026-01-01T12:00:00.000Z', ts_epoch: 1767268800, success: true, tps: 1 };
const rows = H._historyRowsHTML([row]);
assert.match(rows, /<button type="button" class="hist-day-inner" data-day-toggle aria-expanded="true"/,
  'the table day separator is not a focusable control: ' + rows);
const accordion = H._accordionItems([row]);
assert.match(accordion, /<button type="button" class="day-sep-acc"[^>]*data-day-toggle aria-expanded="true"/,
  'the accordion day separator is not a focusable control: ' + accordion);
console.log('history keyboard controls ok');
""")


# ── Every modal button carries an accessible name ───────────────────────────

def test_every_modal_button_has_an_accessible_name(tmp_path):
    """The two icon-only date-range buttons announced nothing but their SVG."""
    failures = []
    for name in ("modal.js", "modal-ranges.js"):
        source = _read(name)
        for tag_attrs, body in re.findall(r"<button\b([^>]*)>(.*?)</button>", source, re.S):
            if re.search(r'aria-label="[^"]+"', tag_attrs) or "aria-labelledby=" in tag_attrs:
                continue
            text = re.sub(r"<[^>]+>", "", body).strip()
            if not text:
                failures.append(f"{name}: <button{tag_attrs}>")
    assert not failures, "modal buttons with no accessible name:\n" + "\n".join(failures)

    modal = _read("modal.js")
    ranges = _read("modal-ranges.js")
    assert 'aria-label="${esc(HELP.customDateRange)}"' in modal
    assert 'aria-label="${customLabel}"' in ranges
    assert "_rangePillsHTML(ranges, rangeKey, availableRanges, 'range', esc(HELP.customDateRange))" in modal

    _write_ranges_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const R = await import('./modal-ranges.mjs');
const ranges = [
  { key: '1h', label: '1h', seconds: 3600 },
  { key: 'max', label: 'Max', seconds: 0 },
];
const html = R._rangePillsHTML(ranges, 'max', ['1h', 'max'], 'range', 'Select a custom date range');
const buttons = [...html.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)];
assert.equal(buttons.length, 3);
for (const [, tagAttrs, body] of buttons) {
  const label = (tagAttrs.match(/aria-label="([^"]*)"/) || [])[1] || '';
  const text = body.replace(/<[^>]+>/g, '').trim();
  assert.ok(label || text, 'a range pill has no accessible name: <button' + tagAttrs + '>');
}
const custom = buttons.find(([, a]) => /data-range="custom"/.test(a));
assert.ok(custom, 'the custom-range pill is missing');
assert.match(custom[1], /aria-label="Select a custom date range"/);
console.log('range pill names ok');
""")


# ── The mobile notification sheet is a modal dialog ─────────────────────────
# Regression: `_openNotifPanel` showed the backdrop on small screens but the
# panel never published aria-modal and nothing trapped Tab, so keyboard focus
# walked into the page behind the sheet.

_NOTIF_STUBS = {
    "format.mjs": """
export const TIER_TEXT = {};
export const TIER_BG = {};
export const timeAgo = () => '';
""",
    "api.mjs": """
export const api = async () => null;
export const pushValidateAction = () => 'keep';
export const validatePushSubscription = async () => 'unknown';
""",
    "cache.mjs": "export const cacheGet = async () => null;\nexport const cacheSet = () => {};\n",
    "modal-loader.mjs": "export const openModal = () => {};\n",
    "prefs.mjs": """
export const buildNotifPrefs = () => ({ enabled: false });
export const syncWSPrefs = () => {};
""",
}


def _write_notif_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _NOTIF_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    # state.js and utils.js are the real leaf modules: the prefs store and the
    # focus-trap owner must run as code.
    (tmp_path / "state.js").write_text(_read("state.js"), encoding="utf-8")
    (tmp_path / "utils.js").write_text(_read("utils.js"), encoding="utf-8")
    src = _read("notifications.js")
    for target in ("format", "api", "cache", "modal-loader", "prefs"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "notifications.mjs").write_text(src, encoding="utf-8")


_NOTIF_PRELUDE = r"""
import assert from 'node:assert/strict';
const listeners = {};
const makeClassList = () => {
  const s = new Set();
  return {
    add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c),
    toggle: (c, on) => { if (on === undefined) { s.has(c) ? s.delete(c) : s.add(c); } else if (on) s.add(c); else s.delete(c); },
  };
};
const makeEl = (extra = {}) => {
  const attrs = {};
  const el = {
    id: '', innerHTML: '', textContent: '', style: {}, dataset: {}, hidden: false,
    offsetParent: {}, focused: false, handlers: {}, classList: makeClassList(),
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(t, h) { (el.handlers[t] ||= []).push(h); },
    removeEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    focus() { el.focused = true; },
    getBoundingClientRect: () => ({ top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }),
    contains() { return false; },
    appendChild() {}, remove() {},
    ...extra,
  };
  return el;
};
const byId = new Map();
const panel = makeEl({ id: 'notif-panel' });
const backdrop = makeEl({ id: 'notif-backdrop' });
const notifyBtn = makeEl({ id: 'notify-btn' });
const settingsBody = makeEl({ id: 'notif-settings-body' });
byId.set('notif-panel', panel);
byId.set('notif-backdrop', backdrop);
byId.set('notify-btn', notifyBtn);
byId.set('notif-settings-body', settingsBody);
globalThis.document = {
  addEventListener(t, h) { (listeners[t] ||= []).push(h); },
  removeEventListener() {},
  getElementById(id) {
    if (!byId.has(id)) byId.set(id, makeEl({ id }));
    return byId.get(id);
  },
  querySelector: () => null,
  querySelectorAll: () => [],
  body: { classList: makeClassList(), appendChild() {} },
  activeElement: null,
};
globalThis.window = {
  innerWidth: 360, addEventListener() {}, removeEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
};
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
globalThis.requestAnimationFrame = (cb) => cb();
globalThis.setTimeout = (cb) => { cb(); return 0; };
globalThis.clearTimeout = () => {};
const fire = (el, type, event = {}) => {
  const handlers = (el.handlers || {})[type] || [];
  assert.ok(handlers.length, `no ${type} handler was registered`);
  for (const h of handlers) h({ target: el, preventDefault() {}, stopPropagation() {}, ...event });
};
"""


def test_mobile_notification_sheet_traps_focus_and_is_modal(tmp_path):
    notif = _read("notifications.js")
    assert "_setPanelModal(!!(backdrop && isSheet))" in notif
    assert "_setPanelModal(false);" in notif
    assert "trapTabIn(panel, e)" in notif

    _write_notif_harness(tmp_path)
    _run_plain_node(tmp_path, _NOTIF_PRELUDE + r"""
const N = await import('./notifications.mjs');
N.initNotifSystem();

fire(notifyBtn, 'click');
assert.ok(panel.classList.contains('open'), 'the bell did not open the panel');
assert.ok(backdrop.classList.contains('open'), 'the mobile backdrop is not shown');
assert.equal(panel.getAttribute('aria-modal'), 'true', 'the mobile sheet is not a modal dialog');

// Tab from the last focusable stays inside the sheet.
const first = makeEl();
const last = makeEl();
panel.querySelectorAll = () => [first, last];
document.activeElement = last;
let prevented = 0;
listeners.keydown[0]({ key: 'Tab', shiftKey: false, preventDefault: () => { prevented++; } });
assert.equal(prevented, 1, 'Tab escaped the mobile sheet');
assert.equal(first.focused, true, 'focus did not wrap to the first control');

N.closeNotifPanel();
assert.equal(panel.getAttribute('aria-modal'), null, 'closing the sheet left aria-modal behind');
document.activeElement = last;
prevented = 0;
listeners.keydown[0]({ key: 'Tab', shiftKey: false, preventDefault: () => { prevented++; } });
assert.equal(prevented, 0, 'the trap stayed active after the sheet closed');

// The desktop popover is not modal and does not trap Tab.
window.innerWidth = 1280;
fire(notifyBtn, 'click');
assert.equal(panel.getAttribute('aria-modal'), null, 'the desktop popover was marked modal');
document.activeElement = last;
prevented = 0;
listeners.keydown[0]({ key: 'Tab', shiftKey: false, preventDefault: () => { prevented++; } });
assert.equal(prevented, 0, 'the desktop popover trapped Tab');
console.log('notif sheet modal ok');
""")


def test_every_notification_switch_has_a_non_empty_accessible_name(tmp_path):
    _write_notif_harness(tmp_path)
    _run_plain_node(tmp_path, _NOTIF_PRELUDE + r"""
const N = await import('./notifications.mjs');
N.initNotifSystem();
const html = settingsBody.innerHTML;
assert.ok(html.includes('role="switch"'), 'the settings body rendered no switches');

const idText = new Map();
for (const [, id, text] of html.matchAll(/\bid="([^"]+)"[^>]*>([^<]*)</g)) {
  idText.set(id, text.replace(/<[^>]+>/g, '').trim());
}
const switches = [...html.matchAll(/<button\b([^>]*\brole="switch"[^>]*)>/g)];
assert.ok(switches.length >= 4, 'expected the master, alert, popup, and push switches');
for (const [, tag] of switches) {
  const ariaLabel = (tag.match(/aria-label="([^"]*)"/) || [])[1];
  const labelledBy = (tag.match(/aria-labelledby="([^"]*)"/) || [])[1];
  let name = '';
  if (ariaLabel !== undefined) name = ariaLabel.trim();
  else if (labelledBy) name = labelledBy.split(/\s+/).map((id) => idText.get(id) || '').join(' ').trim();
  assert.ok(name, 'a switch has an empty accessible name: <button' + tag + '>');
}
const push = switches.find(([, tag]) => /id="toggle-push"/.test(tag));
assert.ok(push, 'the push switch is missing');
assert.match(push[1], /aria-labelledby="push-status-label"/);
console.log('notif switch names ok');
""")
