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
