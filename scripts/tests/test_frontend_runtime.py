"""Executable guards for chart and service-worker runtime failures.

Each test reproduces the defect it protects: a canvas poisoned by an aborted
Chart.js construction, malformed server bucket rows that blanked the pane, a
score tooltip without its unit, a swallowed service-worker resubscribe, and any
catch block that neither logs nor re-throws.
"""
import json
import re
import time
from pathlib import Path

import pytest
from _frontend_harness import (
    _read,
    _write_history_harness,
    _write_ranges_harness,
    assert_harness_module_surface,
    brace_body,
    strip_comments,
    unresolved_relative_imports,
    write_real_module,
)
from _frontend_harness import run_node as _run_node
from _node_fixtures import node_fixture_module_type  # noqa: F401 - autouse fixture
from test_frontend_ui_contract import (
    _DOM_PRELUDE,
    _NOTIF_PRELUDE,
    _run_plain_node,
    _write_archived_harness,
    _write_card_metric_harness,
    _write_dom_harness,
    _write_filter_harness,
    _write_help_harness,
    _write_modal_audit_harness,
    _write_modal_harness,
    _write_modal_runtime_harness,
    _write_notif_harness,
)

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / "frontend" / "js"
SW = ROOT / "frontend" / "sw.js"


# ── D2: a failed construction must not poison the canvas for the session ─────

_CHART_STUBS = {
    "state.mjs": """
export const state = { charts: {}, metrics: {}, _modelMap: {}, colorThresholds: null };
// Live binding, like the real state.js: the loader memo must survive a second
// call or every caller starts another vendor load.
export let _chartReady = null;
export const LS = { CARD_VIEW: 'mw_card_view' };
export function setChartReady(promise) { _chartReady = promise; }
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
export const slug = (s) => String(s).replace(/[^a-zA-Z0-9]/g, '_');
export const logError = () => {};
export const logWarn = () => {};
export const logDebug = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const esc = (v) => String(v ?? '');
export const plainText = (v) => String(v ?? '').replace(/<[^>]+>/g, ' ').replace(/\\s+/g, ' ').trim();
export const fmtSeconds = (s) => String(s);
export const focusIfRendered = () => false;
""",
    "chart-plugins.mjs": """
export const evenTimeTicksPlugin = { id: 'evenTimeTicks' };
export const dayBoundaryPlugin = { id: 'dayBoundary' };
export const thresholdPlugin = { id: 'threshold' };
export const cardZonesPlugin = { id: 'cardZones' };
export const gradientPlugin = { id: 'gradientFill' };
export const glowPlugin = { id: 'glow' };
""",
    "chart-helpers.mjs": """
export const _buildDatasets = () => [];
export const chartOptions = () => ({ scales: { x: {} } });
export const _phId = (id) => 'ph-' + id;
export const chartPhHTML = () => '';
export const chartAriaLabel = () => '';
""",
    "chart-scale.mjs": """
export const _axisConfig = () => ({});
export const _dataRange = () => ({ min: null, max: null });
export const _transformCardBuckets = () => [];
export const _transformModalBuckets = () => [];
export const _calculateBuckets = () => 10;
export const _hasCardViewData = () => false;
export const _readParentSize = () => ({ w: 300, h: 150 });
""",
    "theme.mjs": """
export const chartColors = () => ({ tick: '#999' });
""",
    # Overwritten with the real module by _write_chart_harness; the inline
    # harnesses in this file only need the export to exist.
    "format.mjs": "export const emptyChartText = () => 'No data yet';\n",
}

_CHART_PRELUDE = r"""
import assert from 'node:assert/strict';
const claimed = new WeakMap();
const charts = [];
const placeholders = {};
const canvases = {};
const canvasFor = (id) => (canvases[id] ||= {
  id, width: 0, height: 0, style: {},
  getContext: () => ({ canvas: canvases[id], clearRect() {} }),
  classList: { add() {}, remove() {} },
});
const placeholderFor = (id) => (placeholders[id] ||= {
  dataset: {},
  classList: {
    hidden: false,
    add() { this.hidden = true; },
    remove() { this.hidden = false; },
    toggle(c, on) { if (c === 'pointer-events-none') this.noPointer = on; },
    contains(c) { return c === 'hidden' ? this.hidden : false; },
  },
});
globalThis.document = {
  getElementById: (id) => (id.startsWith('ph-') ? placeholderFor(id) : canvasFor(id)),
  createElement: () => ({ onload: null, onerror: null }),
  head: { appendChild() {} },
  querySelectorAll: () => [],
};
globalThis.window = { __STATIC_PREFIX__: '', addEventListener() {}, removeEventListener() {} };
globalThis.requestAnimationFrame = (cb) => cb();
globalThis.cancelAnimationFrame = () => {};
globalThis.__failMessage = null;
globalThis.__failNext = false;
class FakeChart {
  // Chart.js publishes these defaults; chart.js applies the page font/color to
  // them, so the fake must model the same surface.
  static defaults = { font: {}, color: '#666' };
  constructor(ctx, cfg) {
    const canvas = ctx.canvas;
    if (claimed.has(canvas)) throw new Error('Canvas is already in use: ' + canvas.id);
    const inst = {
      canvas, data: cfg.data, options: cfg.options, destroyed: false,
      update() {}, resize() {},
      destroy() {
        inst.destroyed = true;
        if (claimed.get(canvas) === inst) claimed.delete(canvas);
      },
    };
    claimed.set(canvas, inst);
    charts.push(inst);
    if (globalThis.__failNext) {
      globalThis.__failNext = false;
      throw new Error(globalThis.__failMessage || 'Invalid time value');
    }
    return inst;
  }
  static getChart(canvas) { return claimed.get(canvas) || null; }
}
globalThis.Chart = FakeChart;
globalThis.__charts = charts;
globalThis.__claimed = claimed;
"""


def _write_chart_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _CHART_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    # The real format.js owns the empty-state text; a stub copy would let it
    # drift from what the page prints.
    fmt = _read("format.js")
    fmt = fmt.replace("'./state.js'", "'./state.mjs'")
    fmt = fmt.replace("'./utils.js'", "'./utils.mjs'")
    (stubs / "format.mjs").write_text(fmt, encoding="utf-8")
    src = _read("chart.js")
    for target in ("state", "utils", "chart-plugins", "chart-helpers", "chart-scale", "theme", "format"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "chart.mjs").write_text(src, encoding="utf-8")


def test_init_chart_recovers_a_canvas_poisoned_by_a_failed_construction(tmp_path):
    """Regression: `new Chart` claimed the canvas, then the time scale threw
    because the vendored adapter had not registered yet. The assignment to
    `state.charts` never ran, so every later init threw "Canvas is already in
    use" and the modal chart stayed dead for the session."""
    _write_chart_harness(tmp_path)
    _run_node(tmp_path, _CHART_PRELUDE + r"""
const C = await import('./chart.mjs');
const S = await import('./stubs/state.mjs');
const buckets = [{ timestamp: '2026-01-01T00:00:00.000Z', count: 2, tps: 1 },
                 { timestamp: '2026-01-01T00:01:00.000Z', count: 2, tps: 2 }];

// First construction claims the canvas, then fails like the unregistered adapter.
globalThis.__failNext = true;
assert.throws(() => C.initChart('modal-chart', buckets, true, 'speed', 'P::m'),
  /Invalid time value/);
assert.equal(FakeChart.getChart(canvases['modal-chart']).destroyed, false,
  'the failed instance should still own the canvas');
assert.equal(S.state.charts['modal-chart'], undefined, 'no healthy chart was recorded');

// A retry after the adapter registers must self-repair instead of throwing.
C.initChart('modal-chart', buckets, true, 'speed', 'P::m');
const healthy = S.state.charts['modal-chart'];
assert.ok(healthy, 'the retry did not register a chart');
assert.equal(healthy.destroyed, false);
assert.equal(FakeChart.getChart(canvases['modal-chart']), healthy);

// The orphan sweep is scoped to the canvas being built: another card's chart
// that state.charts owns must survive.
C.initChart('card-chart', buckets, false, 'speed', 'P::m');
assert.equal(healthy.destroyed, false, 'init on another canvas destroyed a healthy chart');
assert.equal(S.state.charts['modal-chart'], healthy);

// Repeated init on the same canvas stays safe and leaves exactly one live chart.
C.initChart('modal-chart', buckets, true, 'speed', 'P::m');
assert.equal(healthy.destroyed, true, 'the previous instance leaked');
assert.notEqual(S.state.charts['modal-chart'], healthy);
assert.equal(FakeChart.getChart(canvases['modal-chart']), S.state.charts['modal-chart']);

// The empty-data path must clear the placeholder and release a poisoned canvas,
// so a range switch with no points can still rebuild later.
globalThis.__failNext = true;
assert.throws(() => C.initChart('empty-chart', buckets, true, 'speed', 'P::m'));
C.initChart('empty-chart', [], true, 'speed', 'P::m');
assert.equal(FakeChart.getChart(canvases['empty-chart']), null,
  'the placeholder path left the canvas claimed');
assert.equal(placeholders['ph-empty-chart'].classList.hidden, false,
  'the placeholder stayed hidden on the empty path');
console.log('cold-cache recovery ok');
""")


# ── One bucket is data with no line to draw, not an empty model ─────────────
# Regression: `initChart()` treated every `buckets.length < 2` response as
# "No data yet" even though one benchmark row exists and its tiles are rendered.

def test_init_chart_explains_a_single_bucket_without_overwriting_a_richer_state(tmp_path):
    _write_chart_harness(tmp_path)
    _run_node(tmp_path, _CHART_PRELUDE + r"""
const C = await import('./chart.mjs');
const one = [{ timestamp: '2026-01-01T00:00:00.000Z', count: 1, tps: 42 }];

// Card placeholder: the default auto state becomes the too-few state.
C.initChart('card-chart', one, false, 'speed', 'P::m');
const cardPh = placeholders['ph-card-chart'];
assert.equal(cardPh.textContent, 'Not enough samples to plot');
assert.equal(cardPh.dataset.state, 'tooFew');
assert.equal(cardPh.classList.hidden, false);
assert.equal(FakeChart.getChart(canvases['card-chart']), null,
  'one bucket must not construct a chart');

// Full placeholder: the pending label becomes the too-few state too.
const modalPh = placeholderFor('ph-modal-chart');
modalPh.textContent = 'Loading chart\u2026';
modalPh.dataset.state = 'auto';
C.initChart('modal-chart', one, true, 'speed', 'P::m');
assert.equal(modalPh.textContent, 'Not enough samples to plot');
assert.equal(modalPh.dataset.state, 'tooFew');

// A caller that already knows a richer fact keeps its explanation.
const archived = placeholderFor('ph-arch-chart');
archived.textContent = 'Archived \u2014 recorded history is in the detail view';
archived.dataset.state = 'archived';
C.initChart('arch-chart', one, false, 'speed', 'P::m');
assert.equal(archived.textContent, 'Archived \u2014 recorded history is in the detail view');
assert.equal(archived.dataset.state, 'archived');

const failed = placeholderFor('ph-fail-chart');
failed.textContent = 'Could not load this chart';
failed.dataset.state = 'failed';
C.initChart('fail-chart', one, false, 'speed', 'P::m');
assert.equal(failed.textContent, 'Could not load this chart');
assert.equal(failed.dataset.state, 'failed');
console.log('single bucket state ok');
""")

# Regression: `updateChartView` trusted `state.charts[canvasId]` without checking
# that the chart still owns the canvas now in the document. `openModal` rebuilds
# #modal-body (a new `<canvas id="modal-chart">`) and then a range fetch updated
# the detached canvas, leaving the visible chart blank.

def test_update_chart_view_releases_a_replaced_canvas_and_init_reclaims_it(tmp_path):
    _write_chart_harness(tmp_path)
    _run_node(tmp_path, _CHART_PRELUDE + r"""
const C = await import('./chart.mjs');
const S = await import('./stubs/state.mjs');
const first = [
  { timestamp: '2026-01-01T00:00:00.000Z', count: 2, tps: 1 },
  { timestamp: '2026-01-01T00:01:00.000Z', count: 2, tps: 2 },
];
const second = [
  { timestamp: '2026-01-01T00:02:00.000Z', count: 2, tps: 3 },
  { timestamp: '2026-01-01T00:03:00.000Z', count: 2, tps: 4 },
];
C.initChart('modal-chart', first, true, 'speed', 'P::m');
const oldChart = S.state.charts['modal-chart'];
const oldCanvas = canvases['modal-chart'];
assert.ok(oldChart && oldCanvas);

// openModal replaces #modal-body: the id now resolves to a new element.
delete canvases['modal-chart'];
const newCanvas = canvasFor('modal-chart');
assert.notEqual(newCanvas, oldCanvas);

assert.equal(C.updateChartView('modal-chart', second, true, 'consistency'), false,
  'updateChartView kept a chart attached to the detached canvas');
assert.equal(oldChart.destroyed, true, 'the stale chart was not destroyed');
assert.equal(S.state.charts['modal-chart'], undefined, 'the stale chart stayed registered');

// The caller's initChart() then claims the canvas that is actually on screen.
C.initChart('modal-chart', second, true, 'consistency', 'P::m');
const live = S.state.charts['modal-chart'];
assert.ok(live, 'initChart did not register the replacement canvas');
assert.equal(live.canvas, newCanvas);
assert.equal(FakeChart.getChart(newCanvas), live);
console.log('modal canvas replacement ok');
""")


# ── A card view switch must rename the canvas it repaints ────────────────────
# Regression: `switchCardView` swapped datasets and `_view` but never called the
# naming owner, so a live chart could plot consistency while its accessible name
# still said "Speed sparkline". The name belongs to the branch that actually
# rebuilt the datasets: a chart skipped for lack of view data keeps its own.

def test_switch_card_view_renames_the_canvas_it_rebuilt(tmp_path):
    _write_chart_harness(tmp_path)
    stubs = tmp_path / "stubs"
    (stubs / "chart-helpers.mjs").write_text(
        _CHART_STUBS["chart-helpers.mjs"].replace(
            "export const chartAriaLabel = () => '';",
            "export const chartAriaLabel = (buckets, view) => `${view} sparkline`;",
        ),
        encoding="utf-8",
    )
    (stubs / "chart-scale.mjs").write_text(
        _CHART_STUBS["chart-scale.mjs"]
        .replace("export const _transformCardBuckets = () => [];",
                 "export const _transformCardBuckets = (cb, view) => (cb && cb[view]) || [];")
        .replace("export const _hasCardViewData = () => false;",
                 "export const _hasCardViewData = (cb, view) => !!(cb && cb[view]);"),
        encoding="utf-8",
    )
    _run_node(tmp_path, _CHART_PRELUDE + r"""
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
const C = await import('./chart.mjs');
const S = await import('./stubs/state.mjs');
const bucket = (ts, n) => ({ timestamp: ts, count: 2, tps: n, ttft_ms: n, raw_p99_itl_ms: n });
const pair = (n) => [
  bucket('2026-01-01T00:00:00.000Z', n),
  bucket('2026-01-01T00:01:00.000Z', n + 1),
];
const mkChart = (id, modelId) => {
  const attrs = {};
  const canvas = {
    id, attrs,
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
  };
  return {
    canvas, _modelId: modelId, _full: false, _view: 'speed', _buckets: [], _bucketed: false,
    data: { labels: [], datasets: [] }, options: { scales: { x: {} } },
    updates: 0, update() { this.updates += 1; },
  };
};

S.state.metrics['P::m'] = { card_buckets: { speed: pair(10), consistency: pair(20) } };
const swapped = mkChart('chart-P__m', 'P::m');
S.state.charts['chart-P__m'] = swapped;

// This model has no consistency buckets, so the switch must leave its name alone.
S.state.metrics['Q::m'] = { card_buckets: { speed: pair(30) } };
const skipped = mkChart('chart-Q__m', 'Q::m');
S.state.charts['chart-Q__m'] = skipped;

C.switchCardView('consistency');
assert.equal(swapped._view, 'consistency', 'the switch did not claim the new view');
assert.equal(swapped.updates, 1, 'the switched chart did not repaint');
assert.equal(swapped.canvas.getAttribute('role'), 'img', 'the repainted canvas carries no image role');
assert.equal(swapped.canvas.getAttribute('aria-label'), 'consistency sparkline',
  'the canvas kept the old view name: ' + swapped.canvas.getAttribute('aria-label'));
assert.equal(skipped.canvas.getAttribute('aria-label'), null,
  'a chart skipped for lack of view data was relabelled');
console.log('card view naming ok');
""")


# ── A model archived mid-session releases its live card chart ───────────────
# Regression: `state.applyArchivedProjection` drops `card_buckets`, but the
# already-painted sparkline instance stayed on the canvas, so an archived card
# kept presenting a live-looking series until a full provider rebuild.

def test_archiving_releases_the_live_card_chart_only(tmp_path):
    dom = _read("dom.js")
    chart = _read("chart.js")
    assert "releaseCardChart(entry.id, emptyChartText({ archived: true, hasData: data.data_start_epoch != null }), 'archived')" in dom
    assert "export function releaseCardChart(modelId, html, phState = 'auto', focusFallback = null)" in chart
    assert "const canvasId = `chart-${slug(modelId)}`;" in chart

    _write_chart_harness(tmp_path)
    _run_node(tmp_path, _CHART_PRELUDE + r"""
const C = await import('./chart.mjs');
const S = await import('./stubs/state.mjs');
let cardDestroyed = 0;
let modalDestroyed = 0;
S.state.charts['chart-P__m'] = { destroy() { cardDestroyed += 1; } };
S.state.charts['modal-chart'] = { destroy() { modalDestroyed += 1; } };

C.releaseCardChart('P::m', 'Archived — recorded history is in the detail view');
assert.equal(cardDestroyed, 1, 'the live card chart was not destroyed');
assert.equal(S.state.charts['chart-P__m'], undefined, 'the released chart stayed registered');
assert.equal(modalDestroyed, 0, 'archiving a card destroyed the open modal chart');
assert.ok(S.state.charts['modal-chart'], 'the modal chart lost its registration');
assert.equal(document.getElementById('ph-chart-P__m').innerHTML,
  'Archived — recorded history is in the detail view');

// A card that never had a chart (or no model at all) is a harmless no-op.
S.state.charts['chart-Q__n'] = { destroy() { cardDestroyed += 10; } };
C.releaseCardChart('', 'x');
assert.equal(cardDestroyed, 1, 'an empty model key touched a chart');
console.log('archive card chart release ok');
""")


# ── D4: one malformed bucket row must not abort the transform ────────────────
_HELPER_STUBS = {
    "state.mjs": """
export const state = {
  colorThresholds: {}, metrics: {}, _modelMap: {},
  statusLabels: { degraded: 'Degraded' },
  metricLabels: {
    tps: 'TPS', ttft: 'TTFT', raw_p99_itl_ms: 'P99 ITL (raw)',
    chunk_token_ratio: 'Batching', consistency_score: 'Consistency',
    speed_score: 'Speed', reliability: 'Reliability',
  },
};
export const LS = { BUCKET_CACHE: 'mw_buckets2_modal' };
export const CC = {
  tps: '#0ff', ttft: '#a0f', uptime: '#fa0', tails: '#f0a',
  batching: '#0aa', scoreC: '#1', scoreS: '#2', scoreR: '#3',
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
    "utils.mjs": """
export const esc = (v) => String(v ?? '');
export const plainText = (v) => String(v ?? '').replace(/<[^>]+>/g, ' ').replace(/\\s+/g, ' ').trim();
export const fmtSeconds = (s) => String(s);
export const BP_SM = 640;
export const isMobileViewport = () => false;
export const isTouchDevice = () => false;
export const logWarn = () => {};
""",
    "tooltips.mjs": """
export function showTip(html) { globalThis.__tip = html; }
export function hideTip() { globalThis.__tip = ''; }
""",
    "theme.mjs": (
        "export const chartColors = () => ({ failure: '#ef4444', degraded: '#f59e0b', tick: '#999',\n"
        "  tps: '#06b6d4', ttft: '#8b5cf6', tails: '#ec4899', batching: '#14b8a6',\n"
        "  scoreC: '#14b8a6', scoreS: '#3b82f6', scoreR: '#22c55e' });\n"
        "export function setDatasetRecolor() {}\n"
    ),
    "chart-palette.mjs": """
export const _lineColor = () => '#06b6d4';
export const _endpointDotColor = () => '#22c55e';
export const recolorChartDatasets = () => {};
""",
    "chart-plugins.mjs": """
export const _hexToRgba = () => 'rgba(0,0,0,1)';
export const _ZONE_TIERS = [];
export const _SCORE_THRESHOLDS = {};
export const normalizeCardValue = (v) => v;
export const normalizeCardScore = (v) => v;
export const metricHigherIsBetter = () => true;
""",
}


def _write_helper_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _HELPER_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    write_real_module("format", stubs / "format.mjs", redirects={
        "./state.js": "./state.mjs", "./utils.js": "./utils.mjs",
    })
    write_real_module("status", tmp_path / "status.mjs", redirects={
        "./state.js": "./stubs/state.mjs", "./format.js": "./stubs/format.mjs",
    })
    src = _read("chart-helpers.js")
    for target in ("state", "utils", "format", "tooltips", "theme", "chart-plugins", "chart-palette"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    src = src.replace("'./status.js'", "'./status.mjs'")
    src = src.replace("'./chart-scale.js'", "'./chart-scale.mjs'")
    (tmp_path / "chart-helpers.mjs").write_text(src, encoding="utf-8")
    scale = _read("chart-scale.js")
    for target in ("state", "utils", "format"):
        scale = scale.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "chart-scale.mjs").write_text(scale, encoding="utf-8")


def test_helper_harnesses_carry_every_import(tmp_path):
    """chart-helpers and modal must execute the real format/status modules.

    A hand-kept export list (and a missing status.mjs) made the chart-helper and
    raw-row contracts fail with Node link errors instead of naming the missing
    symbol.
    """
    _write_helper_harness(tmp_path)
    for module in ("format", "status"):
        harness = (tmp_path / "stubs" / f"{module}.mjs" if module == "format"
                   else tmp_path / f"{module}.mjs")
        assert_harness_module_surface(module, "chart-helpers.js", harness,
                                       "chart-helpers")
    measure = tmp_path / "measure"
    measure.mkdir()
    _write_measure_harness(measure, "modal.js", "_rawRow")
    assert_harness_module_surface("status", "modal.js",
                                   measure / "stubs" / "status.mjs", "measure-modal")


def test_every_generated_harness_tree_resolves_its_imports(tmp_path):
    """One resolution scan for every harness writer the two suites use.

    A stub a writer forgot used to surface as an unrelated suite's Node
    ``ERR_MODULE_NOT_FOUND``/link error. Building each tree through its real
    writer and scanning every generated ``.js``/``.mjs`` reports the source file
    and relative specifier that do not resolve, once.
    """
    writers = (
        ("shared-history", _write_history_harness, ()),
        ("shared-ranges", _write_ranges_harness, ()),
        ("ui-dom", _write_dom_harness, ()),
        ("ui-card-metric", _write_card_metric_harness, ()),
        ("ui-modal", _write_modal_harness, ()),
        ("ui-modal-audit", _write_modal_audit_harness, ()),
        ("ui-notif", _write_notif_harness, ()),
        ("ui-modal-runtime", _write_modal_runtime_harness, ()),
        ("ui-archived", _write_archived_harness, ()),
        ("ui-filter", _write_filter_harness, ()),
        ("ui-help", _write_help_harness, ()),
        ("rt-helper", _write_helper_harness, ()),
        ("rt-range", _write_range_harness, ()),
        ("rt-adapter", _write_adapter_harness, ()),
        ("rt-api", _write_api_harness, ()),
        ("rt-app", _write_app_harness, ()),
        ("rt-archive-ws", _write_archive_ws_harness, ()),
        ("rt-cache", _write_cache_harness, ()),
        ("rt-chart", _write_chart_harness, ()),
        ("rt-format", _write_format_harness, ()),
        ("rt-storm", _write_storm_harness, ()),
        ("rt-ws-last-success", _write_ws_last_success_harness, ()),
        # The one writer with extra arguments: the module to copy and the export
        # names its harness asserts, passed exactly as its own tests pass them.
        ("rt-measure-modal", _write_measure_harness, ("modal.js", "_rawRow")),
        ("rt-measure-notifications", _write_measure_harness,
         ("notifications.js", "_tierLabel, _renderTierPicker")),
    )
    missing: list[str] = []
    for label, writer, args in writers:
        root = tmp_path / label
        root.mkdir()
        writer(root, *args)
        for source, specifier in unresolved_relative_imports(root):
            missing.append(f"{label}: {source.relative_to(root)} -> {specifier}")
    assert not missing, (
        "generated harness trees contain unresolved relative imports:\n"
        + "\n".join(missing)
    )


def test_malformed_bucket_rows_are_dropped_not_thrown(tmp_path):
    """Regression: `_transformModalBuckets` guarded values with `_finiteMetric`
    but not the row or `ts`, so `[null, {ts:'oops'}]` threw inside `new Date()`
    and blanked the whole pane with no placeholder."""
    _write_helper_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const H = await import('./chart-helpers.mjs');
const S = await import('./chart-scale.mjs');
const rows = S._transformModalBuckets([null, { ts: 'oops' }, { ts: 1000, tps: 5 }]);
assert.equal(rows.length, 1, 'malformed rows were not dropped');
assert.equal(rows[0]._ts, 1000);
assert.equal(rows[0].tps, 5);
assert.equal(rows[0].timestamp, new Date(1000 * 1000).toISOString());

// Numeric strings are accepted, because the server has sent them.
const numeric = S._transformModalBuckets([{ ts: '2000', tps: 3 }]);
assert.equal(numeric.length, 1);
assert.equal(numeric[0]._ts, 2000);

// An all-malformed payload is an empty result, not an exception: the caller's
// bucket-count guard then shows the placeholder state.
assert.deepEqual(S._transformModalBuckets([null, { ts: 'oops' }]), []);
assert.deepEqual(S._transformModalBuckets(null), []);
assert.deepEqual(S._transformModalBuckets([undefined, 42, {}, { ts: NaN }]), []);

// The flat card transform shares the boundary.
assert.deepEqual(S._transformCardBuckets([null, { ts: 'x' }, { ts: 1000, tps: 5 }], 'speed').length, 1);
console.log('malformed buckets ok');
""")


def test_failure_only_buckets_extend_the_x_domain(tmp_path):
    """Regression: `_dataRange` keyed the domain off the series value, so a
    retained failure-only bucket (count > 0, null primary metric) sat outside
    the plotted range and its marker was invisible."""
    _write_helper_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const H = await import('./chart-helpers.mjs');
const S = await import('./chart-scale.mjs');

// Health: a failed check at t=1000 (no TTFT) and a success at t=1200.
const health = S._transformModalBuckets([
  { ts: 1000, count: 2, available_rate: 0, ttft_ms: null },
  { ts: 1200, count: 2, available_rate: 1, ttft_ms: 30 },
]);
assert.equal(health[0].failure_count, 2);
const domain = S._dataRange(health, 'health');
assert.equal(domain.min, 1000 * 1000, 'the domain started at the last successful point');
assert.equal(domain.max, 1200 * 1000);
const datasets = H._buildDatasets(health, true, 'health');
const ttft = datasets.find(d => d.label === 'TTFT');
assert.equal(ttft.data[0], null, 'the failure-only bucket invented a metric value');
assert.equal(ttft.data[1], 30);
const failure = datasets.find(d => d.label === 'Failure');
assert.ok(failure, 'the failure marker dataset is missing');
assert.equal(failure.data.filter(v => v != null).length, 1);

// Speed: a failed benchmark bucket (no TPS) must widen the domain the same way.
const speed = S._transformModalBuckets([
  { ts: 5000, count: 1, available_rate: 0, tps: null, ttft_ms: null },
  { ts: 9000, count: 1, available_rate: 1, tps: 40, ttft_ms: 20 },
]);
const sDomain = S._dataRange(speed, 'speed');
assert.equal(sDomain.min, 5000 * 1000);
assert.equal(sDomain.max, 9000 * 1000);
const tps = H._buildDatasets(speed, true, 'speed').find(d => d.label === 'TPS');
assert.equal(tps.data[0], null, 'the failed bucket invented a TPS value');
assert.equal(tps.data[1], 40);
console.log('failure bucket domain ok');
""")


def test_score_tooltip_uses_the_points_unit(tmp_path):
    """Regression: the score tooltip rendered `Consistency: 72` while cards,
    score-group tips and deltas all read `72pts`."""
    _write_helper_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const H = await import('./chart-helpers.mjs');
// Datasets are built the way _buildDatasets() builds them: the metric key is
// the label owner, the bucket key selects the value. Passing only a display
// label here would test a shape the chart never produces.
const tip = (metricKey, bucketKey, label, bucket) => H.formatTooltipItem({
  dataset: { label, _metricKey: metricKey, _bucketKey: bucketKey }, dataIndex: 0,
  chart: { _buckets: [bucket], _bucketed: false },
});
const score = tip('consistency_score', 'cs', 'Consistency', { cs: 72, count: 1 });
assert.ok(score.includes('pts'), 'score tooltip lost its unit: ' + score);
assert.ok(score.includes('72'), score);
for (const [metricKey, bucketKey, label] of [
  ['speed_score', 'ss', 'Speed'],
  ['reliability', 'rs', 'Reliability'],
]) {
  assert.ok(tip(metricKey, bucketKey, label, { ss: 60, rs: 60, count: 1 }).includes('pts'),
    label + ' tooltip lost its unit');
}
const tps = tip('tps', 'tps', 'TPS', { tps: 42.5, count: 1 });
assert.ok(!tps.includes('pts'), 'a TPS tooltip gained a score unit: ' + tps);
assert.ok(tps.includes('42.5'), tps);
const ms = tip('ttft', 'ttft', 'TTFT', { ttft: 1234, count: 1 });
assert.ok(!ms.includes('pts'), 'a TTFT tooltip gained a score unit: ' + ms);
console.log('score tooltip unit ok');
""")


# ── D5: a failed resubscribe POST must be logged ─────────────────────────────

def test_service_worker_resubscribe_failure_is_logged(tmp_path):
    """Regression: `}).catch(() => {}))` around the resubscribe POST swallowed a
    409/500, losing the subscription with no trace in the console."""
    source = SW.read_text(encoding="utf-8")
    assert ".catch(() => {}))" not in source
    assert "console.error('[SW] resubscribe POST failed', err)" in source

    sw_url = SW.resolve().as_uri()
    _run_node(tmp_path, rf"""
import assert from 'node:assert/strict';
const handlers = {{}};
const errors = [];
console.error = (...args) => errors.push(args);
const realError = console.error;
globalThis.self = {{
  addEventListener: (type, handler) => {{ handlers[type] = handler; }},
  skipWaiting() {{}},
  registration: {{
    showNotification: async () => {{}},
    pushManager: {{ subscribe: async () => ({{ toJSON: () => ({{ endpoint: 'https://push.test/e' }}) }}) }},
  }},
}};
globalThis.caches = {{ keys: async () => [], delete: async () => true }};
globalThis.clients = {{
  claim: async () => {{}},
  openWindow: async () => {{}},
  matchAll: async () => [{{
    postMessage(msg, ports) {{ ports[0].emit({{ client_id: 'c_abc12345', prefs: {{ enabled: true }} }}); }},
  }}],
}};
globalThis.MessageChannel = class {{
  constructor() {{
    const port1 = {{ onmessage: null, start() {{}} }};
    this.port1 = port1;
    this.port2 = {{ emit: (data) => {{ if (port1.onmessage) port1.onmessage({{ data }}); }} }};
  }}
}};
globalThis.fetch = () => Promise.reject(new Error('HTTP 409 Conflict'));
await import({sw_url!r});
assert.ok(handlers['pushsubscriptionchange'], 'the resubscribe listener was not registered');
let done;
handlers['pushsubscriptionchange']({{
  oldSubscription: {{ options: {{ applicationServerKey: 'AQAB' }} }},
  waitUntil: (p) => {{ done = p; }},
}});
await done;
assert.ok(errors.some((args) => args[0] === '[SW] resubscribe POST failed'),
  'a rejected resubscribe POST was not logged: ' + JSON.stringify(errors));
assert.ok(errors.some((args) => args[1]?.message === 'HTTP 409 Conflict'));
realError('logged');
console.log('sw resubscribe log ok');
process.exit(0);
""")


# ── D6: every catch must log or re-throw ─────────────────────────────────────

# `reportChartLoadFailure` reports through `logError` and owns the vendor-load
# placeholder, so a chain that calls it is logging.
_LOG_CALL = re.compile(
    r"\b(?:logError|logWarn|logInfo|logDebug|reportChartLoadFailure)\s*\("
    r"|console\.(?:error|warn|log)\s*\(|\bthrow\b"
)

# Files outside this writer's scope that still swallow a fallback. The owner
# keeps the api.js recovery probe's boolean signal silent; remove the entry once
# that call site logs (see `api.js`, `recoverBackend`).
_CROSS_OWNER_EXEMPT = {("api.js", "() => false")}

# The one guarded storage accessor returns its documented sentinel when the
# browser denies storage (a throwing getter, null localStorage, or a failed
# write). That is the supported degradation, not an actionable failure: the
# render-blocking bootstrap has exactly the same contract, and logging every
# blocked read would be the noise rather than the signal.
_STORAGE_CATCH_EXEMPT = {
    ("state.js", "return null;"),
    ("state.js", "return false;"),
}


def _paren_body(src: str, open_paren: int) -> str:
    depth = 0
    for i in range(open_paren, len(src)):
        if src[i] == "(":
            depth += 1
        elif src[i] == ")":
            depth -= 1
            if depth == 0:
                return src[open_paren + 1:i]
    return src[open_paren + 1:]


def test_every_frontend_catch_logs_or_rethrows():
    """The frontend analogue of the backend error-logging gate.

    A catch that neither logs nor re-throws is invisible to the global
    window.onerror/unhandledrejection nets, so its failure never reaches the
    console. A body may assign a fallback as long as it also logs.
    """
    files = [*sorted(JS.glob("*.js")), SW]
    offenders = []
    for path in files:
        src = path.read_text(encoding="utf-8")
        for match in re.finditer(r"catch\s*(?:\([^)]*\))?\s*\{", src):
            body = strip_comments(brace_body(src, match.end() - 1))
            if not _LOG_CALL.search(body):
                if (path.name, " ".join(body.split())) in _STORAGE_CATCH_EXEMPT:
                    continue
                offenders.append((path.name, src[:match.start()].count("\n") + 1,
                                  "catch {" + " ".join(body.split())[:80] + "}"))
        for match in re.finditer(r"\.catch\(", src):
            handler = strip_comments(_paren_body(src, match.end() - 1))
            if _LOG_CALL.search(handler):
                continue
            if (path.name, handler) in _CROSS_OWNER_EXEMPT:
                continue
            offenders.append((path.name, src[:match.start()].count("\n") + 1,
                              ".catch(" + " ".join(handler.split())[:80] + ")"))
    assert not offenders, f"unlogged catches: {offenders}"


def test_empty_catch_allowlist_is_gone():
    """`Chart.register` is idempotent, so the old comment-only catch around it
    hid real registration errors; it must not come back."""
    chart = _read("chart.js")
    assert "already registered" not in chart
    assert "try { Chart.register(Chart.LogarithmicScale); }" not in chart
    assert "Chart.register(Chart.LogarithmicScale);" in chart


# ── History default: a table window, not a chart window ─────────────────────

_RANGE_STUBS = {
    "state.mjs": """
export const state = { timeRanges: [], timeRangeDefaults: {} };
export const LS = {
  CHART_RANGE: 'mw_chart_range', CHART_SINCE: 'mw_chart_since', CHART_UNTIL: 'mw_chart_until',
  HIST_RANGE: 'mw_hist_range', HIST_SINCE: 'mw_hist_since', HIST_UNTIL: 'mw_hist_until',
  CHART_VIEW: 'mw_chart_view',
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
export const fetchChartData = async () => null;
export const requestRefusal = () => null;
""",
    "chart.mjs": """
export const _transformModalBuckets = () => [];
export const _calculateBuckets = () => 10;
export const initChart = () => {};
export const updateChartView = () => false;
export const setChartPlaceholder = () => null;
""",
}


def _write_range_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _RANGE_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    # Production placement/formatter code: the picker's vertical math is now
    # `utils.popoverPlacement`, so the harness must run the shipped rule.
    (stubs / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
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


def test_history_default_is_wired_to_history_ranges_not_available_ranges():
    """Regression: openModal built one predicate from available_ranges and used it
    for chart pills, the chart default, and the history default. With a 4h
    benchmark interval the chart floor is 16h, so the configured 4h mobile
    history default could never be selected."""
    modal = _read("modal.js")
    assert "const historyRanges = data.history_ranges || [];" in modal
    assert "const isHistoryEligible = (r) => _isHistoryRangeEligible(r, historyRanges);" in modal
    # Chart resolution keeps its own list; the two questions are not merged.
    assert "const isChartEligible = (r) => _isRangeEligible(r, availableRanges);" in modal
    assert "_rangePillsHTML(ranges, rangeKey, availableRanges, 'range', esc(HELP.customDateRange))" in modal


def test_configured_mobile_history_default_survives_the_chart_floor(tmp_path):
    """Executable fixture: chart list rejects 4h/12h, history list accepts them,
    and the shipped default_history_mobile (4h) is what the modal selects."""
    from backend import state as st
    from backend.config import reload_config

    reload_config()
    assert st.c.time_range_defaults["history_mobile"] == "4h", "shipped mobile history default moved"
    ranges = [{"key": r["key"], "label": r["label"], "seconds": r["seconds"]} for r in st.c.time_ranges]
    defaults = st.c.time_range_defaults

    _write_range_harness(tmp_path)
    source = r"""
import assert from 'node:assert/strict';
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
globalThis.window = { innerWidth: 390 };

const R = await import('./modal-ranges.mjs');
const S = await import('./stubs/state.mjs');

const ranges = __RANGES__;
S.state.timeRanges = ranges;
S.state.timeRangeDefaults = __DEFAULTS__;

// Server payload for a model benchmarked 1h ago with 3 days of data and a 4h
// benchmark interval: the chart floor (16h) excludes 4h and 12h.
const availableRanges = ranges.filter(r => r.seconds >= 24 * 3600).map(r => r.key);
const historyRanges = ranges.map(r => r.key);

const picked = R.defaultRangeKeys();
assert.equal(picked.history, '4h', 'fixture no longer carries the 4h mobile default');
assert.equal(picked.chart, S.state.timeRangeDefaults.chart_mobile);

const chartEligible = (r) => R._isRangeEligible(r, availableRanges);
const historyEligible = (r) => R._isHistoryRangeEligible(r, historyRanges);
for (const key of ['4h', '12h']) {
  const r = ranges.find((x) => x.key === key);
  assert.equal(chartEligible(r), false, 'chart list must still reject ' + key);
  assert.equal(historyEligible(r), true, 'history list must accept ' + key);
}

const before = Date.now() / 1000;
const state = R.initRangeStateForOpen(picked.chart, ranges, historyEligible, picked.history);
assert.equal(state.histRangeKey, '4h', 'history default was replaced by the chart floor');
assert.ok(Math.abs(state.histSince - (before - 4 * 3600)) < 5, 'history since is not the 4h window');
console.log('history default ok');
"""
    source = source.replace("__RANGES__", json.dumps(ranges)).replace("__DEFAULTS__", json.dumps(defaults))
    _run_node(tmp_path, source)


# ── Push validate: only a definitive answer may destroy a subscription ───────
# Regression: `api()` returns null for 304, every non-2xx (including 429),
# transport errors and the backend-down short-circuit. Both push call sites read
# that as "not registered" and unsubscribed, permanently deleting a working
# subscription after one rate-limited or failed validate.

_API_STUBS = {
    "state.mjs": """
export const state = { _backendDown: false, _apiFailStreak: 0, _deployVersion: null };
export const _etags = {};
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
export const logError = () => {};
export const logDebug = () => {};
export const logWarn = () => {};
export const logInfo = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const setWSStatusText = () => '';
""",
}


def _write_api_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _API_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("api.js")
    for target in ("state", "utils"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "api.mjs").write_text(src, encoding="utf-8")


def test_push_validate_only_unsubscribes_on_an_explicit_invalid_answer(tmp_path):
    """429/500/network/backend-down are 'unknown' and must never unsubscribe."""
    _write_api_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const A = await import('./api.mjs');
const S = await import('./stubs/state.mjs');

// Outcome classification: only an explicit `200 {valid:false}` is definitive.
assert.equal(A.pushValidateOutcome(200, { valid: true }), 'valid');
assert.equal(A.pushValidateOutcome(200, { valid: false }), 'invalid');
for (const [status, body] of [[304, null], [429, { error: 'Rate limited' }], [500, null], [503, { error: 'down' }], [0, null]]) {
  assert.equal(A.pushValidateOutcome(status, body), 'unknown', `status ${status} was treated as an answer`);
}
assert.equal(A.pushValidateOutcome(200, null), 'unknown', 'an empty 200 body is not a valid answer');
assert.equal(A.pushValidateOutcome(200, { valid: 'false' }), 'unknown', 'a stringified flag was coerced');
assert.equal(A.pushValidateOutcome(200, { valid: 0 }), 'unknown', 'a numeric flag was coerced');

// The permitted consequence has one owner too.
assert.equal(A.pushValidateAction('invalid'), 'unsubscribe');
assert.equal(A.pushValidateAction('unknown'), 'keep');
assert.equal(A.pushValidateAction('valid'), 'resync');

// Transport failure: unknown, so the caller must keep the subscription.
globalThis.fetch = async () => { throw new Error('network down'); };
assert.equal(await A.validatePushSubscription('c_00000000'), 'unknown');
assert.equal(A.pushValidateAction(await A.validatePushSubscription('c_00000000')), 'keep');

// Backend-down short-circuit: no request at all, still unknown (keep).
S.state._backendDown = true;
let requested = 0;
globalThis.fetch = async () => { requested++; return { status: 200, json: async () => ({ valid: false }) }; };
assert.equal(await A.validatePushSubscription('c_00000000'), 'unknown');
assert.equal(requested, 0, 'validate ran while the backend was marked down');
S.state._backendDown = false;

for (const status of [304, 429, 500]) {
  globalThis.fetch = async () => ({ status, json: async () => ({ valid: false, error: 'not an answer' }) });
  const action = A.pushValidateAction(await A.validatePushSubscription('c_00000000'));
  assert.equal(action, 'keep', `HTTP ${status} unsubscribed the browser subscription`);
}

globalThis.fetch = async () => ({ status: 200, json: async () => ({ valid: false }) });
assert.equal(A.pushValidateAction(await A.validatePushSubscription('c_00000000')), 'unsubscribe',
  'a definitive invalid answer did not unsubscribe');

// The URL and the rule live in api.js; both call sites only execute the action.
console.log('push validate ok');
""")
    notes = _read("notifications.js")
    assert notes.count("pushValidateAction(await validatePushSubscription(_getClientId(), _pushAuthKey(sub)))") == 2, \
        "both push call sites must share the validate decision and its read proof"
    assert "if (!v || !v.valid)" not in notes, "the 'falsy means dead' branch came back"
    assert "/api/push/validate" not in notes, "the validate URL belongs to api.js"


# ── A 304 config must be a no-op, not a TypeError in the recovery path ───────

_STATE_STUBS = {"utils.mjs": "export const _EPHEMERAL = [];\n"}


def test_apply_config_tolerates_a_missing_config(tmp_path):
    """Regression: `_applyCfg(await api('/api/config'))` dereferenced cfg on a
    304 (`api()` returns null by contract) and threw from the recovery timer."""
    app = _read("app.js")
    assert "function _applyCfg(cfg, { confirmed = false, gen = null } = {}) {" in app, (
        "the private config applier must not assume a caller's body is a network answer"
    )
    assert "if (!cfg) { renderSchedule(); return false; }" in app, (
        "a missing config must render the schedule placeholder and stop before applyConfig"
    )
    assert "applyConfig(cfg, { confirmed, gen })" in app, (
        "the config owner no longer receives the caller's provenance/generation"
    )
    # Every network site says so explicitly through the acceptance hook; no
    # caller may rely on the default. Phase 2, backend recovery and the 15 s
    # tick all hand the generation-checked apply to the API owner, which files
    # the validator only after this hook accepts the body.
    assert app.count("accept: c => _applyCfg(c, { confirmed: true, gen: cfgGen })") == 3, (
        "a config call site lost the acceptance hook/generation"
    )
    assert app.count("_applyCfg(c, { confirmed: true, gen: cfgGen })") == 3, (
        "the config call sites must confirm the network body explicitly"
    )
    assert "_applyCfg(c)" not in app and "_applyCfg(cfg)" not in app

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _STATE_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("state.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "state.mjs").write_text(src, encoding="utf-8")
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const S = await import('./state.mjs');
assert.doesNotThrow(() => S.applyConfig(null), 'applyConfig(null) threw');
assert.equal(S.state.autoArchiveRecheckSeconds, null, 'a missing config invented a recheck cadence');
S.state.configConfirmed = false;
S.applyConfig({ benchmark_interval_seconds: 1234 });
assert.equal(S.state.configConfirmed, false,
  'applyConfig confirmed a body whose provenance was not stated');
S.applyConfig({ benchmark_interval_seconds: 1235 }, { confirmed: true });
assert.equal(S.state.configConfirmed, true,
  'an explicitly confirmed network body did not set the fact');
S.applyConfig({});
S.applyConfig({
  benchmark_interval_seconds: 1234,
  auto_archive_offline_seconds: 7200,
  auto_archive_recheck_seconds: 300,
});
assert.equal(S.state.benchmarkInterval, 1234);
assert.equal(S.state.autoArchiveOfflineSeconds, 7200);
assert.equal(S.state.autoArchiveRecheckSeconds, 300);
S.applyConfig({ auto_archive_recheck_seconds: null });
assert.equal(S.state.autoArchiveRecheckSeconds, null, 'null did not disable rechecks');
assert.equal(S.state.autoArchiveOfflineSeconds, 7200, 'an absent field cleared the offline window');
console.log('cfg guard ok');
""")


# ── An older poll must never overwrite a newer WS result ────────────────────

def test_phase_two_compares_the_cache_rendered_registry():
    """S1: `prevKeys` was captured after `applyProvidersData(providersData)`, so
    the Phase-2 comparison saw the network set twice and a stale cached card
    could survive the whole session."""
    app = _read("app.js")
    cache_capture = app.index("cachedKeys = modelKeys();")
    # The network registry apply is the Phase-2 acceptance owner (`registry` is
    # the fetch outcome; the cache render applies its copy earlier).
    network_apply = app.index("acceptRegistryAnswer(registry, registrySeq)")
    assert cache_capture < network_apply, (
        "the cache-rendered key set must be captured before the network providers replace it"
    )
    assert "const prevKeys = renderedFromCache ? cachedKeys : null;" in app
    assert "prevKeys = renderedFromCache ? modelKeys()" not in app


def test_metrics_merge_keeps_the_newer_snapshot(tmp_path):
    """The sequence the measurement-epoch guess used to protect, kept.

    `setMetrics` once field-merged every incoming entry, so a Phase-2/reconnect
    poll that started before a WS result left `last_test` older than
    `last_success_test` while scores and uptime came from the poll. The guess
    compared the newest measurement epoch inside an entry; it is replaced by the
    envelope's server build stamp, which also orders the cases the guess could
    not see. This is the original sequence: older rejected, equal merged, newer
    wins, first load installs.
    """
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "utils.mjs").write_text("export const _EPHEMERAL = [];\n", encoding="utf-8")
    src = _read("state.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "state.mjs").write_text(src, encoding="utf-8")
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const S = await import('./state.mjs');
const entry = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
S.state.models = [entry];
S.state._modelMap = { 'P::a': entry };
S.state.providerOrder = ['P'];
S.state.providerSummaries = {};
S.setMetrics({ _snapshot_ts: 200, 'P::a': {
  status: 'online', last_test: { tps: 111.1 }, last_success_test: { tps: 111.1 },
  scores: { consistency: 99, speed: 99, reliability: 99 }, uptime_pct: 99.9,
  last_benchmark_epoch: 200, last_success_epoch: 200, health_ts_epoch: 150,
} });

// Older build: measurements survive, but an archive it carries still applies.
S.setMetrics({ _snapshot_ts: 100, 'P::a': {
  status: 'online', last_test: { tps: 222.2 }, scores: { consistency: 50, speed: 50, reliability: 50 },
  uptime_pct: 50, health_ts_epoch: 100, last_success_epoch: 100, last_benchmark_epoch: 100,
  archived: true, archived_by: 'auto',
} });
const m = S.state.metrics['P::a'];
assert.equal(m.last_test.tps, 111.1, 'the older poll overwrote the newer measurement');
assert.equal(m.scores.consistency, 99, 'the older poll overwrote newer scores');
assert.equal(m.uptime_pct, 99.9, 'the older poll overwrote newer uptime');
assert.equal(m.last_benchmark_epoch, 200);
assert.equal(entry.archived, true, 'a stale snapshot that carries an archive must still apply it');
assert.equal(entry.archived_by, 'auto');

// Equal stamp: a merge is allowed.
S.setMetrics({ _snapshot_ts: 200, 'P::a': {
  status: 'online', last_test: { tps: 333.3 }, scores: { consistency: 88, speed: 88, reliability: 88 },
  uptime_pct: 88, last_benchmark_epoch: 200, last_success_epoch: 200, health_ts_epoch: 150,
} });
assert.equal(S.state.metrics['P::a'].last_test.tps, 333.3, 'an equal snapshot must merge');

// Newer: the incoming snapshot wins.
S.setMetrics({ _snapshot_ts: 300, 'P::a': {
  status: 'online', last_test: { tps: 444.4 }, scores: { consistency: 77, speed: 77, reliability: 77 },
  uptime_pct: 77, last_benchmark_epoch: 300, last_success_epoch: 300, health_ts_epoch: 320,
} });
assert.equal(S.state.metrics['P::a'].last_test.tps, 444.4, 'a newer snapshot was rejected');

// First load: no current entry means the payload installs unconditionally.
S.state.metrics = {};
S.setMetrics({ _snapshot_ts: 400, 'P::a': { status: 'online', last_test: { tps: 555.5 }, last_benchmark_epoch: 400 } });
assert.equal(S.state.metrics['P::a'].last_test.tps, 555.5);

// recalcCounts owns membership: a metrics key with no registry entry is dropped.
S.state.metrics['P::ghost'] = { status: 'online' };
S.recalcCounts();
assert.equal('P::ghost' in S.state.metrics, false, 'an unregistered metrics key survived recalcCounts');
assert.deepEqual(S.state._counts, { online: 1, degraded: 0, error: 0, testing: 0 });
console.log('metrics freshness ok');
""")


def test_set_metrics_ignores_a_missing_payload(tmp_path):
    """`api()` returns null for a 304 and for transport failure; neither is data.

    `setMetrics` runs on both paths, and a null payload used to throw before it
    could be ignored, dropping the poll loop into its error handler and leaving
    the page on stale data.
    """
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "utils.mjs").write_text("export const _EPHEMERAL = [];\n", encoding="utf-8")
    src = _read("state.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "state.mjs").write_text(src, encoding="utf-8")
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const S = await import('./state.mjs');
S.state.models = [{ id: 'P::a', provider: 'P', model_id: 'a' }];
S.state._modelMap = { 'P::a': { id: 'P::a', provider: 'P', model_id: 'a' } };
S.state.metrics = { 'P::a': { status: 'online', tps: 42.0 } };
const before = S.state.metrics;
const shape = JSON.stringify(before);

S.setMetrics(null);
S.setMetrics(undefined);

assert.equal(S.state.metrics, before, 'a missing payload replaced the metrics map');
assert.equal(JSON.stringify(S.state.metrics), shape, 'a missing payload mutated metrics');
console.log('missing metrics payload ok');
""")


def test_a_missing_config_still_renders_the_schedule_placeholder(tmp_path):
    """A cold load with `/api/config` down left #schedule-info empty.

    ``init()`` only called ``_applyCfg`` when the fetch returned a body, and
    ``_applyCfg`` was the only init-time caller of ``renderSchedule()``. The
    header therefore showed an empty box instead of the documented em-dash
    placeholder. The render is now unconditional; ``applyConfig`` still runs
    only for a real body, so no cadence is invented.
    """
    _write_app_harness(tmp_path)
    stubs = tmp_path / "app" / "stubs"
    (stubs / "state.mjs").write_text("""
export const state = {
  providerOrder: [], metrics: {}, fetchedProviders: new Set(), ws: null,
  _deployVersion: null, _backendDown: false, clientRTT: null, registryLoad: 'loading',
  healthInterval: null, benchmarkInterval: null, auditInterval: null, probeInterval: null,
};
export const _etags = {};
export function setMetrics() {}
export function applyConfig(cfg) { (globalThis.__applied ??= []).push(cfg); }
export const beginConfigRequest = () => 1;
export const configRequestInFlight = () => false;
export const settleConfigRequest = () => {};
export const LS = { COLLAPSED: 'mw_collapsed', CLIENT_ID: 'mw_client_id' };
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
""", encoding="utf-8")
    (stubs / "dom.mjs").write_text("""
import { state } from './state.mjs';
export function renderSchedule() {
  (globalThis.__schedule ??= []).push([state.healthInterval, state.benchmarkInterval]);
}
export function toggleProvider() {}
export function toggleAllProviders() {}
export function applyProvidersData() {}
export function modelKeys() { return new Set(); }
export function buildProviderSections() {}
export function setScheduleUI() {}
export function mergeModelInfo() { return true; }
export function beginRegistryRefresh() { return (state._registryRequestSeq = (state._registryRequestSeq || 0) + 1); }
export function beginCapsRefresh() { return (state._capsRequestSeq = (state._capsRequestSeq || 0) + 1); }
export function acceptRegistryAnswer(answer, seq) {
  if (seq != null && seq < (state._registryAppliedSeq || 0)) return false;
  if (seq != null) state._registryAppliedSeq = seq;
  if (answer.providers) { applyProvidersData(answer.providers); return true; }
  state.registryLoad = answer.ok ? 'ready' : 'failed';
  return true;
}
export function setRegistryLoad(s) { state.registryLoad = s; }
export function updateFleetSummary() {}
""", encoding="utf-8")
    _run_node(tmp_path, _APP_PRELUDE + r"""
globalThis.__api = async () => null;
await import('./app/app.mjs');
const tick = () => new Promise(r => setImmediate(r));
for (let i = 0; i < 30; i++) await tick();

assert.equal((globalThis.__schedule || []).length, 1,
  'init() did not render the schedule when /api/config was unavailable');
assert.deepEqual(globalThis.__schedule[0], [null, null],
  'the placeholder render must not claim an interval before config lands');
assert.equal(globalThis.__applied, undefined,
  'applyConfig ran without a config body');
console.log('missing config schedule placeholder ok');
""")


def test_a_failed_registry_fetch_is_recorded_and_retried_with_a_warm_cache(tmp_path):
    """F12-3a: a cache render made a failed `/api/providers` invisible.

    `setRegistryLoad('failed')` ran only when nothing was rendered, so with a
    warm Phase-1 cache the network answer never reached the load state, and the
    recovery tick was gated on `_backendDown` (three consecutive failures). One
    transient registry failure therefore pinned the page to its cached registry
    for the session: the retired model kept its card and its count. The tick now
    also covers "the registry has never answered" and reruns the same owner.
    """
    _write_app_harness(tmp_path)
    stubs = tmp_path / "app" / "stubs"
    # The load fact is written where the result is known (dom.setRegistryLoad),
    # so the stub must record it into the shared state like production does.
    (stubs / "state.mjs").write_text(
        "export const state = { providerOrder: [], metrics: {}, fetchedProviders: new Set(),\n"
        "  _deployVersion: null, _backendDown: false, clientRTT: null, registryLoad: 'loading' };\n"
        "export function setMetrics() {}\n"
        "export const beginConfigRequest = () => 1;\n"
        "export const configRequestInFlight = () => false;\n"
        "export const settleConfigRequest = () => {};\nexport function applyConfig() {}\n"
        "export const LS = { COLLAPSED: 'mw_collapsed', CLIENT_ID: 'mw_client_id' };\n"
        "export function storageGet(key) {\n  try {\n    const store = globalThis.localStorage;\n    return store ? store.getItem(key) : null;\n  } catch (e) { return null; }\n}\nexport function storageSet(key, value) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.setItem(key, String(value));\n    return true;\n  } catch (e) { return false; }\n}\nexport function storageRemove(key) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.removeItem(key);\n    return true;\n  } catch (e) { return false; }\n}\n",
        encoding="utf-8")
    (stubs / "api.mjs").write_text("""
export { deployVersionAction } from '../../api/api.mjs';
export const calls = { providers: 0, metrics: 0 };
export const api = async () => null;
export const probeBackend = async () => true;
export const probeLiveness = async () => true;
export const fetchProviderMetrics = async () => { calls.metrics++; return null; };
export const fetchProviders = async () => { calls.providers++; return { ok: false, unchanged: false, providers: null }; };
export const fetchModelInfoCapabilities = async () => null;
export const trackFail = () => { (globalThis.__trackFail ??= []).push(1); };
""", encoding="utf-8")
    (stubs / "cache.mjs").write_text("""
export async function cacheGet(key) {
  if (key === 'providers_full') return { P: { api_url: 'https://p.test', models: [
    { id: 'P::live', provider: 'P', model_id: 'live', name: 'live' },
    { id: 'P::retired', provider: 'P', model_id: 'retired', name: 'retired' } ] } };
  return null;
}
export async function cacheSet() {}
""", encoding="utf-8")
    (stubs / "dom.mjs").write_text("""
import { state } from './state.mjs';
export const registry = { load: [] };
export function renderSchedule() {}
export function toggleProvider() {}
export function toggleAllProviders() {}
export function applyProvidersData(p) { if (p) state.registryLoad = 'ready'; }
export function modelKeys() { return new Set(); }
export function buildProviderSections() {}
export function setScheduleUI() {}
export function mergeModelInfo() { return true; }
export function beginRegistryRefresh() { return (state._registryRequestSeq = (state._registryRequestSeq || 0) + 1); }
export function beginCapsRefresh() { return (state._capsRequestSeq = (state._capsRequestSeq || 0) + 1); }
export function acceptRegistryAnswer(answer, seq) {
  if (seq != null && seq < (state._registryAppliedSeq || 0)) return false;
  if (seq != null) state._registryAppliedSeq = seq;
  if (answer.providers) { applyProvidersData(answer.providers); return true; }
  setRegistryLoad(answer.ok ? 'ready' : 'failed');
  return true;
}
export function setRegistryLoad(s) { registry.load.push(s); state.registryLoad = s; }
export function updateFleetSummary() {}
""", encoding="utf-8")
    (stubs / "ws.mjs").write_text("""
import { fetchProviders } from './api.mjs';
export function connectWS() {}
export function updateWSStatus() {}
export function refreshCardBuckets() {}
export function setConfigAcceptedHook(fn) { globalThis.__configAcceptedHook = fn; }
export function syncRegistry() {
  (globalThis.__syncRegistry ??= []).push(1);
  return fetchProviders(null).then(p => (p.ok ? { changed: true, metrics: null } : null));
}
""", encoding="utf-8")
    _run_node(tmp_path, _APP_PRELUDE + r"""
await import('./app/app.mjs');
const API = await import('./app/stubs/api.mjs');
const DOM = await import('./app/stubs/dom.mjs');
const S = await import('./app/stubs/state.mjs');
const tick = () => new Promise(r => setImmediate(r));
const settle = async () => { for (let i = 0; i < 30; i++) await tick(); };
await settle();

assert.equal(API.calls.providers, 1, 'init() did not ask for the registry exactly once');
assert.equal(S.state.registryLoad, 'failed',
  'a warm-cache render hid the failed registry load: ' + JSON.stringify(DOM.registry.load));
assert.deepEqual(DOM.registry.load, ['failed'], 'the cache apply recorded a successful load');

// Drive every interval init() registered except the 60 s deploy poll. Three
// rounds must reach the registry: one failed attempt is not a settled page.
const timers = globalThis.__intervals.filter(i => i.ms !== 60000);
const intervalsBefore = globalThis.__intervals.length;
for (let round = 0; round < 3; round++) {
  for (const t of timers) t.cb();
  await settle();
}
assert.equal(globalThis.__intervals.length, intervalsBefore,
  'the retry registered a second timer family');
assert.equal(globalThis.__intervals.filter(i => i.ms === 15000).length, 1,
  'the page owns more than one recovery tick');
assert.ok(API.calls.providers > 1,
  'the failed registry fetch was never retried: ' + API.calls.providers);
assert.equal(API.calls.providers, 4, 'the retry did not run once per recovery tick');
assert.equal((globalThis.__syncRegistry || []).length, 3,
  'the retry did not go through the registry owner (syncRegistry)');
console.log('failed registry load retried ok');
""")


def test_a_polled_snapshot_clears_the_server_owned_keys_it_omits(tmp_path):
    """F12-1: the server ships a nullable field only when it is non-None.

    `setMetrics` merged every incoming entry additively, so `health_error` (and
    the degradation timestamps) outlived the check that produced them: a health
    check that failed and later succeeded kept printing the failed one on the
    card and in the modal until a reload. The entry is the server's full
    projection, so an omitted server-owned key is empty and must not survive;
    every client-maintained (`_EPHEMERAL`) value must, because the poll never
    ships it and is not ordered against the socket.
    """
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    src = _read("state.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "state.mjs").write_text(src, encoding="utf-8")
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const S = await import('./state.mjs');
const entry = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
S.state.models = [entry];
S.state._modelMap = { 'P::a': entry };
S.state.providerOrder = ['P'];
S.state.providerSummaries = {};

// Poll 1: a health check failed, so every nullable field is present.
S.setMetrics({ _snapshot_ts: 1000, 'P::a': {
  status: 'error', health_error: 'Connection timed out', degraded_source: 'benchmark',
  degraded_since: 10, tps_degraded_since: 11, ttft_degraded_since: 12,
  health_ts_epoch: 2000, health_success: false, last_benchmark_epoch: 1000,
} });
let m = S.state.metrics['P::a'];
assert.equal(m.health_error, 'Connection timed out');
assert.equal(m.degraded_since, 10);

// Client-maintained mirrors the poll never ships must not be dropped.
m.retry_attempt = 2; m.retry_total = 3; m.testing = true; m.testing_type = 'benchmark';
m.last_probe_result = { supports_tools: true }; m.last_success_test = { tps: 5 };
m.card_buckets = [{ ts: 1 }];

// Poll 2: same generation (epochs equal), the next health check succeeded, so
// the server omits all five nullable keys.
S.setMetrics({ _snapshot_ts: 1500, 'P::a': {
  status: 'online', health_ts_epoch: 2100, health_success: true,
  last_benchmark_epoch: 1000, last_success_epoch: 1000,
} });
m = S.state.metrics['P::a'];
for (const k of ['health_error', 'degraded_source', 'degraded_since', 'tps_degraded_since', 'ttft_degraded_since']) {
  assert.equal(k in m, false, k + ' survived the poll that stopped sending it');
}
assert.equal(m.retry_attempt, 2, 'a poll dropped a client-owned retry marker');
assert.equal(m.retry_total, 3);
assert.equal(m.testing, true, 'a poll dropped a client-owned testing flag');
assert.equal(m.testing_type, 'benchmark');
assert.deepEqual(m.last_probe_result, { supports_tools: true }, 'a poll dropped the probe slot');
assert.deepEqual(m.last_success_test, { tps: 5 }, 'a poll dropped the success slot');
assert.deepEqual(m.card_buckets, [{ ts: 1 }], 'a poll dropped the sparkline payload');

// An OLDER snapshot may not clear anything: the displayed generation wins.
S.setMetrics({ _snapshot_ts: 1200, 'P::a': {
  status: 'error', health_error: 'stale', health_ts_epoch: 100,
  last_benchmark_epoch: 50 } });
m = S.state.metrics['P::a'];
assert.equal('health_error' in m, false, 'an older snapshot re-introduced a cleared field');
assert.equal(m.health_ts_epoch, 2100, 'an older snapshot overwrote the displayed generation');

// A newer snapshot that carries the field again installs it...
S.setMetrics({ _snapshot_ts: 1800, 'P::a': { status: 'error', health_error: 'Connection reset',
                         health_ts_epoch: 2200, last_benchmark_epoch: 1000 } });
assert.equal(S.state.metrics['P::a'].health_error, 'Connection reset');
// ...and an archive projection still removes it on both poll and broadcast.
S.setMetrics({ _snapshot_ts: 1900, 'P::a': { status: 'error', health_error: 'Connection reset', archived: true,
                         health_ts_epoch: 2300, last_benchmark_epoch: 1000 } });
assert.equal('health_error' in S.state.metrics['P::a'], false, 'an archived entry kept a health error');
console.log('server-omitted merge rule ok');
""")


def test_a_partial_metrics_poll_never_recomputes_an_unasked_provider(tmp_path):
    """R2-4-01: the ownership set is scoped by the REQUEST, not the body.

    `setMetrics` replaced `_serverProviderSummaries` with the payload's
    providers, so the routine single-provider fetch (the lazy provider render,
    "expand all") demoted every other provider to "not server-owned" and
    `recalcCounts()` rebuilt that header from the cached registry — which may be
    older than the last full payload. A retired model then inflated `total`
    (reproduced 1 -> 2). A partial answer may add ownership; only a full poll
    may withdraw it.
    """
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    state_src = _read("state.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "state.mjs").write_text(state_src, encoding="utf-8")
    api_src = _read("api.js").replace("'./state.js'", "'./state.mjs'") \
                           .replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "api.mjs").write_text(api_src, encoding="utf-8")

    # The wiring: both partial call sites ask the one request-shape owner.
    dom = _read("dom.js")
    assert "setMetrics(metricsData, requestedMetricsScope([providerName]))" in dom, (
        "the lazy provider render still feeds a single-provider body to setMetrics as full"
    )
    assert "setMetrics(data, requestedMetricsScope(unfetched))" in dom, (
        "expand-all still feeds a subset body to setMetrics as full"
    )

    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const S = await import('./state.mjs');
const A = await import('./api.mjs');

const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });
// The registry lists two P models; the server's last payload already dropped
// the retired one (its total is 1). A registry-derived recompute would say 2.
const pLive = { id: 'P::live', provider: 'P', model_id: 'live', name: 'live' };
const pRetired = { id: 'P::retired', provider: 'P', model_id: 'retired', name: 'retired' };
const q1 = { id: 'Q::q1', provider: 'Q', model_id: 'q1', name: 'q1' };
S.state.models = [pLive, pRetired, q1];
S.state._modelMap = { 'P::live': pLive, 'P::retired': pRetired, 'Q::q1': q1 };
S.state.providerOrder = ['P', 'Q'];

// Full poll: the server's own counts for both providers.
S.setMetrics({
  providers: { P: { counts: counts({ online: 1 }), total: 1, scores: { consistency: 80 } },
               Q: { counts: counts({ degraded: 1 }), total: 1 } },
  'P::live': { status: 'online' },
  'Q::q1': { status: 'degraded' },
});
assert.equal(S.state.providerSummaries.P.total, 1);
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1 }));
assert.deepEqual([...S.state._serverProviderSummaries].sort(), ['P', 'Q']);
assert.deepEqual(S.state._counts, counts({ online: 1, degraded: 1 }));

// A routine single-provider poll for Q. P was not asked about: its header is
// the server's answer from the last full payload, not a registry recompute.
S.setMetrics({
  providers: { Q: { counts: counts({ online: 1 }), total: 1 } },
  'Q::q1': { status: 'online' },
}, 'partial');
assert.equal(S.state.providerSummaries.P.total, 1,
  'a partial poll recomputed a provider it never asked about (retired model counted)');
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1 }),
  'a partial poll rewrote another provider\'s counts');
assert.deepEqual(S.state.providerSummaries.P.scores, { consistency: 80 },
  'a partial poll dropped another provider\'s scores');
assert.ok(S.state._serverProviderSummaries.has('P'),
  'a partial poll withdrew P from the server-owned set');
assert.deepEqual(S.state.providerSummaries.Q.counts, counts({ online: 1 }),
  'a partial poll did not update the provider it did carry');

// The request-shape owner: all providers = full, any subset = partial.
assert.equal(A.requestedMetricsScope(['P', 'Q']), 'full');
assert.equal(A.requestedMetricsScope(['Q']), 'partial');
assert.equal(A.requestedMetricsScope(['P', 'Q', 'R']), 'partial');
assert.equal(A.requestedMetricsScope([]), 'partial');

// A full poll replaces the ownership set: a provider the body omits is no
// longer server-owned, so the all-archived zero projection can take over.
S.setMetrics({
  providers: { Q: { counts: counts({ online: 1 }), total: 1 } },
  'Q::q1': { status: 'online' },
});
assert.deepEqual([...S.state._serverProviderSummaries], ['Q'],
  'a full poll did not prune the ownership of a provider it did not carry');
console.log('metrics scope ok');
""")


# ── One server-time watermark orders every payload and live event ──────────
# The client used to order copies of a model by guessing from measurement
# timestamps (benchmark/health/success epochs). That guess cannot see a test
# start, an audit, or a first result with no epochs at all, and it never gated
# the provider summaries merged beside the entries. The server now stamps the
# collection envelope (`_snapshot_ts`) and every model-scoped WS event
# (`_ts_epoch`) with its own clock; `state._serverStamp[model]` /
# `state._serverStampAll` keep the newest accepted stamp.


def test_one_server_watermark_orders_payloads_and_events(tmp_path):
    """A payload is accepted only when its stamp is at least the displayed one.

    The per-model stamp is independent (an older envelope may still carry the
    newest data for a model no live event has touched), while the provider
    summaries are one envelope-wide fact. A live event advances both.
    """
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});
const send = (msg) => ws.onmessage({ data: JSON.stringify(msg) });
const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
const b = { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' };
S.state.models = [a, b];
S.state._modelMap = { 'P::a': a, 'P::b': b };
S.state.providerOrder = ['P'];
S.state.metrics = {};
S.state.providerSummaries = {};
S.state._serverProviderSummaries = new Set();
S.state._serverStamp = {};
S.state._serverStampAll = null;
S.recalcCounts();

S.setMetrics({ _snapshot_ts: 100,
  providers: { P: { counts: counts({ online: 1 }), total: 2 } },
  'P::a': { status: 'online', last_benchmark_epoch: 10 },
  'P::b': { status: 'online', last_benchmark_epoch: 10 } });
assert.equal(S.state._serverStamp['P::a'], 100, 'the accepted payload did not record its stamp');
assert.equal(S.state._serverStampAll, 100);
assert.equal('_snapshot_ts' in S.state.metrics, false,
  'the envelope stamp was installed as a model entry');

// An equal stamp is a tie, not an older copy: last arrival wins.
S.setMetrics({ _snapshot_ts: 100, 'P::a': { status: 'degraded', last_benchmark_epoch: 20 } });
assert.equal(S.state.metrics['P::a'].status, 'degraded', 'an equal-stamp payload was rejected');

// Older than the displayed generation: neither the entry nor the summary moves.
S.setMetrics({ _snapshot_ts: 90,
  providers: { P: { counts: counts({ online: 2 }), total: 2 } },
  'P::a': { status: 'error', last_benchmark_epoch: 30 },
  'P::b': { status: 'error', last_benchmark_epoch: 30 } });
assert.equal(S.state.metrics['P::a'].status, 'degraded', 'an older payload overwrote the model');
assert.equal(S.state.metrics['P::b'].status, 'online', 'an older payload overwrote a second model');
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1 }),
  'an older payload rewrote the provider header');

// A newer payload wins.
S.setMetrics({ _snapshot_ts: 110,
  providers: { P: { counts: counts({ error: 1 }), total: 2 } },
  'P::a': { status: 'error', last_benchmark_epoch: 40 } });
assert.equal(S.state.metrics['P::a'].status, 'error', 'a newer payload was rejected');
assert.equal(S.state.metrics['P::b'].status, 'online', 'a model the body omitted was rewritten');
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ error: 1 }));

// A live event at 200 orders a poll built at 190: the model it names and the
// summaries it moves are older, but a model the event never touched may still
// take that payload's newer entry.
send({ type: 'testing', model: 'P::b', testing: true, test_type: 'benchmark', _ts_epoch: 200 });
S.setMetrics({ _snapshot_ts: 190,
  providers: { P: { counts: counts({ online: 1 }), total: 2 } },
  'P::a': { status: 'online', last_benchmark_epoch: 50 },
  'P::b': { status: 'online', testing: false, last_benchmark_epoch: 50 } });
assert.equal(S.state.metrics['P::a'].status, 'online',
  'an untouched model lost its newer entry because another model had a live event');
assert.equal(S.state.metrics['P::b'].testing, true,
  'a poll built before a test start cleared the running test');
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ error: 1, testing: 1 }),
  'a poll built before a live event rewrote the provider header');

// A body with no stamp (a cached first paint read from IndexedDB) cannot order
// itself against the stamped answers the page already displays: every model
// carrying a stamp is treated as stale for that body. It still installs a model
// with no displayed stamp, and it never moves the watermark.
S.setMetrics({ 'P::a': { status: 'degraded', last_benchmark_epoch: 1, archived: true, archived_by: 'auto' } });
assert.equal(S.state.metrics['P::a'].status, 'online', 'an unstamped payload rewrote a stamped entry');
assert.equal(S.state.metrics['P::a'].last_benchmark_epoch, 50,
  'an unstamped payload rewrote a stamped measurement');
assert.equal('archived' in S.state.metrics['P::a'], false,
  'an unstamped payload archived an entry a stamped answer had shown live');
assert.equal('archived' in S.state._modelMap['P::a'], false,
  'an unstamped payload rewrote the registry owner');
assert.equal(S.state._serverStamp['P::a'], 190, 'an unstamped payload moved the watermark');
console.log('server watermark ok');
""")


def test_a_cached_first_paint_cannot_rewrite_a_newer_live_answer(tmp_path):
    """The production page order: `connectWS()` runs before the Phase-1 await.

    A socket-driven HTTP refresh (`config_updated` -> refreshModelList /
    _refreshAllMetrics, or a reconnect's syncRegistry) can land a stamped
    `/api/metrics` body while the IndexedDB read is still pending. When that read
    resolves, `stripEphemeral(cached)` has no `_snapshot_ts`, so the old merge
    treated it as orderless and overwrote the newer status, TPS, fleet counts,
    provider summary, and archive projection on both owners. A body with no stamp
    now fills only models that have no displayed stamp, and it cannot replace a
    server-owned provider summary; a genuine first load still installs.
    """
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const S = await import('./state.mjs');
const U = await import('./stubs/utils.mjs');
const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });
const live = { id: 'P::live', provider: 'P', model_id: 'live', name: 'Live' };
const archived = { id: 'P::stale', provider: 'P', model_id: 'stale', name: 'Stale',
                   archived: true, archived_by: 'auto' };
const fresh = { id: 'P::new', provider: 'P', model_id: 'new', name: 'New' };
S.state.models = [live, archived, fresh];
S.state._modelMap = { 'P::live': live, 'P::stale': archived, 'P::new': fresh };
S.state.providerOrder = ['P'];
S.state.metrics = {};
S.state.providerSummaries = {};
S.state._serverProviderSummaries = new Set();
S.state._serverStamp = {};
S.state._serverStampAll = null;
S.recalcCounts();

// The live answer a socket-driven refresh installs while the cache read pends.
S.setMetrics({ _snapshot_ts: 500,
  providers: { P: { counts: counts({ online: 1 }), total: 2,
                    scores: { consistency: 88 }, trends: { consistency_score: { direction: 'stable', change: 1 } },
                    since_ts: 490 } },
  'P::live': { status: 'online', tps: 120.5, last_benchmark_epoch: 480,
               last_test: { tps: 120.5, success: true, available: true } },
  'P::stale': { status: 'unknown', archived: true, archived_by: 'auto', tps: 5, data_start_epoch: 100 } });
assert.equal(S.state.metrics['P::live'].status, 'online');
assert.equal(S.state.metrics['P::stale'].archived, true);
assert.equal(S.state._modelMap['P::stale'].archived, true);
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1 }));
const countsBefore = { ...S.state._counts };

// The Phase-1 body: exactly what `cacheSet('metrics_initial', stripEphemeral(...))`
// stored before those values moved. `stripEphemeral` removes `_snapshot_ts`.
S.setMetrics(U.stripEphemeral({
  _snapshot_ts: 400,
  providers: { P: { counts: counts({ error: 1 }), total: 1, scores: { consistency: 10 } } },
  'P::live': { status: 'error', tps: 10, last_benchmark_epoch: 100,
               last_test: { tps: 10, success: false } },
  'P::stale': { status: 'online', tps: 8, last_benchmark_epoch: 90 },
}));
const lm = S.state.metrics['P::live'];
assert.equal(lm.status, 'online', 'a cached first paint rewrote the newer live status');
assert.equal(lm.tps, 120.5, 'a cached first paint rewrote newer measurements');
assert.equal(lm.last_benchmark_epoch, 480, 'a cached first paint rewrote the newer epoch');
assert.equal(lm.last_test.tps, 120.5, 'a cached first paint rewrote the newer last_test');
const sm = S.state.metrics['P::stale'];
assert.equal(sm.status, 'unknown', 'a cached first paint resurrected a live status on an archived model');
assert.equal(sm.tps, 5, 'a cached first paint rewrote an archived measurement');
assert.equal(sm.archived, true, 'a cached first paint cleared the metrics archive flag');
assert.equal(S.state._modelMap['P::stale'].archived, true,
  'a cached first paint cleared the registry archive flag');
assert.equal(S.state._modelMap['P::stale'].archived_by, 'auto',
  'a cached first paint erased the archive source');
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1 }),
  'a cached first paint replaced the server-owned provider counts');
assert.equal(S.state.providerSummaries.P.total, 2,
  'a cached first paint replaced the server-owned provider total');
assert.deepEqual(S.state.providerSummaries.P.scores, { consistency: 88 },
  'a cached first paint replaced the server-owned score medians');
assert.deepEqual(S.state._counts, countsBefore,
  'a cached first paint moved the fleet counts');
assert.equal(S.state._serverStampAll, 500, 'a cached first paint moved the envelope watermark');
assert.equal(S.state._serverStamp['P::live'], 500, 'a cached first paint moved a model watermark');
assert.equal(S.state._serverStamp['P::stale'], 500, 'a cached first paint moved a model watermark');

// A model the stamped body never carried has no displayed stamp, so the cached
// first paint still fills it (the first-load path is not a casualty of the fix).
S.setMetrics(U.stripEphemeral({ 'P::new': { status: 'online', tps: 42 } }));
assert.equal(S.state.metrics['P::new'].status, 'online', 'a first-load model was rejected');
assert.equal(S.state.metrics['P::new'].tps, 42, 'a first-load model lost its measurements');
assert.equal(S.state._serverStamp['P::new'], undefined,
  'an unstamped first paint invented a server stamp');
assert.equal(S.state._serverStampAll, 500, 'a first load moved the envelope watermark');
assert.equal(S.state.metrics['P::live'].tps, 120.5, 'the first-load body rewrote a stamped entry');
console.log('cached first paint ordered ok');
""")


def test_a_cached_registry_apply_cannot_clear_a_stamped_archive(tmp_path):
    """Phase 1 also re-applies the cached `/api/providers` copy.

    When a socket-driven refresh has already displayed a stamped metrics body,
    the cached registry (from before the archive) must not project its older
    live flag onto either owner. A network registry answer keeps the documented
    behaviour: the registry owns the flag and an unarchive clears it immediately.
    """
    _write_archived_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
const b = { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' };
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [a, b] } });

// A stamped answer shows B archived and A live.
S.setMetrics({ _snapshot_ts: 500,
  providers: { P: { counts: counts({ online: 1 }), total: 1 } },
  'P::a': { status: 'online', last_benchmark_epoch: 480 },
  'P::b': { status: 'unknown', archived: true, archived_by: 'auto' } });
assert.equal(S.state._modelMap['P::b'].archived, true);
assert.equal(S.state.metrics['P::b'].archived, true);

// The cached registry predates the archive, so it says B is live and A archived.
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [
  { id: 'P::a', provider: 'P', model_id: 'a', name: 'A', archived: true, archived_by: 'manual' },
  { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' },
] } }, { source: 'cache' });
assert.equal(S.state._modelMap['P::b'].archived, true,
  'a cached registry apply cleared an archive a stamped answer displayed');
assert.equal(S.state._modelMap['P::b'].archived_by, 'auto',
  'a cached registry apply erased the archive source');
assert.equal(S.state.metrics['P::b'].archived, true,
  'a cached registry apply cleared the metrics owner');
assert.equal('archived' in S.state._modelMap['P::a'], false,
  'a cached registry apply archived a model the stamped answer showed live');
assert.equal('archived' in S.state.metrics['P::a'], false,
  'a cached registry apply archived a live metrics entry');

// The network registry still owns the flag: an unarchive clears both owners.
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [
  { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' },
  { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' },
] } });
assert.equal('archived' in S.state._modelMap['P::b'], false,
  'a live registry unarchive no longer clears the registry owner');
assert.equal('archived' in S.state.metrics['P::b'], false,
  'a live registry unarchive no longer clears the metrics owner');
console.log('cached registry archive ordered ok');
""")


def test_a_poll_before_a_test_start_cannot_clear_the_testing_pair(tmp_path):
    """F5: the server ships `testing:false` on every idle entry.

    `testing`/`testing_type` were carried as client-owned fields only when the
    key was absent, so a poll built before a test started cleared a live flag
    and left the incoherent pair `testing:false, testing_type:"benchmark"`.
    The watermark rejects that poll; an authoritative newer poll clears the
    pair together.
    """
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});
const send = (msg) => ws.onmessage({ data: JSON.stringify(msg) });
const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
S.state.models = [a];
S.state._modelMap = { 'P::a': a };
S.state.providerOrder = ['P'];
S.state.metrics = {};
S.state.providerSummaries = {};
S.state._serverProviderSummaries = new Set();
S.state._serverStamp = {};
S.state._serverStampAll = null;
S.recalcCounts();

S.setMetrics({ _snapshot_ts: 100,
  providers: { P: { counts: counts({ online: 1 }), total: 1 } },
  'P::a': { status: 'online', last_benchmark_epoch: 90 } });

send({ type: 'testing', model: 'P::a', testing: true, test_type: 'benchmark', _ts_epoch: 200 });
let m = S.state.metrics['P::a'];
assert.equal(m.testing, true);
assert.equal(m.testing_type, 'benchmark');
assert.equal(S.state._counts.testing, 1);
assert.equal(S.state.providerSummaries.P.counts.testing, 1);

// Built before the test started, delivered after it started.
S.setMetrics({ _snapshot_ts: 150,
  providers: { P: { counts: counts({ online: 1 }), total: 1 } },
  'P::a': { status: 'online', testing: false, last_benchmark_epoch: 100 } });
m = S.state.metrics['P::a'];
assert.equal(m.testing, true, 'a poll built before a test start cleared the running test');
assert.equal(m.testing_type, 'benchmark', 'the testing pair lost its type');
assert.equal(S.state._counts.testing, 1, 'the fleet lost the running test');
assert.equal(S.state.providerSummaries.P.counts.testing, 1,
  'the provider header lost the running test');

// The result lands, then an idle poll built after it: the pair clears together.
send({ type: 'result', model: 'P::a', status: 'online', uptime_pct: 99, _ts_epoch: 220,
  record: { test_type: 'benchmark', available: true, success: true,
            timestamp: '2026-01-01T00:00:00.000Z', tps: 5 } });
S.setMetrics({ _snapshot_ts: 250,
  providers: { P: { counts: counts({ online: 1 }), total: 1 } },
  'P::a': { status: 'online', testing: false, last_benchmark_epoch: 220 } });
m = S.state.metrics['P::a'];
assert.equal(m.testing, false, 'an idle poll built after the result did not clear the flag');
assert.equal(m.testing_type, null,
  'testing:false kept a stale testing_type ("benchmark")');
console.log('testing pair ordered by the watermark ok');
""")


def test_a_source_less_archived_result_leaves_the_counts_unchanged(tmp_path):
    """F6: the `result` branch applied its count delta before deciding archived.

    A late envelope for an archived model (no `archived` field of its own, but
    the registry already knows) bumped the model's status bucket in the fleet
    and in the server-owned provider summary, then projected the card back to
    Unknown — a header that counted a live status the card did not show.
    """
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});
const send = (msg) => ws.onmessage({ data: JSON.stringify(msg) });
const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A', archived: true, archived_by: 'auto' };
const b = { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' };
S.state.models = [a, b];
S.state._modelMap = { 'P::a': a, 'P::b': b };
S.state.providerOrder = ['P'];
S.state.metrics = {
  'P::a': { status: 'unknown', archived: true, archived_by: 'auto', last_test: { tps: 10 } },
  'P::b': { status: 'degraded' },
};
S.state.providerSummaries = { P: { counts: counts({ degraded: 1 }), total: 1 } };
S.state._serverProviderSummaries = new Set(['P']);
S.state._serverStamp = {};
S.state._serverStampAll = null;
S.recalcCounts();
assert.deepEqual(S.state._counts, counts({ degraded: 1 }));

send({ type: 'result', model: 'P::a', status: 'online', uptime_pct: 50,
  record: { test_type: 'benchmark', available: true, success: true,
            timestamp: '2026-01-01T00:00:00.000Z', tps: 99 } });

const m = S.state.metrics['P::a'];
assert.equal(m.status, 'unknown', 'an archived card reported the live status again');
assert.equal(m.archived, true);
assert.deepEqual(S.state._counts, counts({ degraded: 1 }),
  'the fleet counted a live status for an archived model');
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ degraded: 1 }),
  'the provider header counted a live status for an archived model');
assert.equal(S.state.providerSummaries.P.total, 1,
  'the provider total grew for a model the server already excludes');
console.log('archived result counts unchanged ok');
""")


def test_an_older_audit_cannot_replace_a_newer_one(tmp_path):
    """F7: the freshness guess ignored `last_audit_epoch`.

    A poll built before an audit shared the displayed benchmark epoch, so the
    guard saw a tie and merged the older audit over the newer one, dropping the
    full suites the modal had loaded. The watermark orders the whole payload.
    """
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
S.state.models = [a];
S.state._modelMap = { 'P::a': a };
S.state.providerOrder = ['P'];
S.state.metrics = {};
S.state.providerSummaries = {};
S.state._serverStamp = {};
S.state._serverStampAll = null;
S.recalcCounts();

S.setMetrics({ _snapshot_ts: 200, 'P::a': {
  status: 'online', last_benchmark_epoch: 150,
  last_audit_epoch: 500,
  last_audit_result: { ts_epoch: 500, passed: 1, total: 1, suites: [{ name: 'synbad', evals: [1] }] },
} });
assert.equal(S.state.metrics['P::a'].last_audit_epoch, 500);

S.setMetrics({ _snapshot_ts: 100, 'P::a': {
  status: 'online', last_benchmark_epoch: 150,
  last_audit_epoch: 400,
  last_audit_result: { ts_epoch: 400, passed: 0, total: 1 },
} });
const m = S.state.metrics['P::a'];
assert.equal(m.last_audit_epoch, 500, 'an older poll replaced the newer audit epoch');
assert.equal(m.last_audit_result.ts_epoch, 500, 'an older poll replaced the newer audit result');
assert.ok(m.last_audit_result.suites?.length,
  'the full audit suites were lost to an older stripped poll');
console.log('older audit rejected ok');
""")


def test_an_explicit_null_audit_clears_the_cached_full_result(tmp_path):
    """S4-2: retention can clear both audit slots; the poll then ships an
    explicit `last_audit_result: null`, which is authoritative, not a stripped
    same-run summary. The carry rule now treats null/undefined differently and
    compares the authoritative `last_audit_epoch` while carrying a stripped run.
    """
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const S = await import('./state.mjs');
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
S.state.models = [a];
S.state._modelMap = { 'P::a': a };
S.state.providerOrder = ['P'];
S.state.metrics = {};
S.state.providerSummaries = {};
S.state._serverStamp = {};
S.state._serverStampAll = null;

const full = { ts_epoch: 500, passed: 3, total: 3,
  suites: [{ name: 'synbad', evals: [{ name: 'tone', passed: true }] }] };
const summary = { ts_epoch: 500, passed: 3, total: 3, pass_rate: 1 };

// A full record then the server's explicit null: both fields clear.
S.setMetrics({ 'P::a': { last_audit_epoch: 500, last_audit_result: full } });
assert.equal(S.state.metrics['P::a'].last_audit_result.suites.length, 1);
S.setMetrics({ 'P::a': { last_audit_epoch: null, last_audit_result: null } });
let m = S.state.metrics['P::a'];
assert.equal(m.last_audit_result, null, 'an explicit null kept the purged full audit');
assert.equal(m.last_audit_epoch, null, 'an explicit null kept the purged audit epoch');

// The same run's stripped summary still carries the cached evals.
S.setMetrics({ 'P::a': { last_audit_epoch: 500, last_audit_result: full } });
S.setMetrics({ 'P::a': { last_audit_epoch: 500, last_audit_result: summary } });
m = S.state.metrics['P::a'];
assert.equal(m.last_audit_result.suites?.length, 1,
  'a same-run stripped summary lost the modal full audit');
assert.equal(m.last_audit_result.ts_epoch, 500);

// A newer run's stripped summary must not inherit the old suites, including
// when its `ts_epoch` still names the old run: the authoritative epoch wins.
S.setMetrics({ 'P::a': { last_audit_epoch: 600, last_audit_result: summary } });
m = S.state.metrics['P::a'];
assert.equal(m.last_audit_result.suites, undefined,
  'a newer stripped run inherited the previous evals');
assert.equal(m.last_audit_result.ts_epoch, 500,
  'the fixture no longer carries the stale summary timestamp');

// An empty/no-suites result with a newer epoch does not inherit either.
S.setMetrics({ 'P::a': { last_audit_epoch: 500, last_audit_result: full } });
S.setMetrics({ 'P::a': { last_audit_epoch: 700, last_audit_result: {} } });
m = S.state.metrics['P::a'];
assert.equal(m.last_audit_result.suites, undefined,
  'an empty newer result inherited the previous evals');
assert.deepEqual(m.last_audit_result, {});

// The authoritative epoch wins over a stale summary ts_epoch: same epoch from
// the server keeps the full record even when the summary omits ts_epoch.
S.setMetrics({ 'P::a': { last_audit_epoch: 500, last_audit_result: full } });
S.setMetrics({ 'P::a': { last_audit_epoch: 500, last_audit_result: { passed: 3, total: 3 } } });
m = S.state.metrics['P::a'];
assert.equal(m.last_audit_result.suites?.length, 1,
  'the authoritative epoch did not identify the same run');
console.log('explicit null audit ok');
""")


def test_a_stale_no_latest_audit_answer_cannot_clear_a_newer_live_audit(tmp_path):
    """ND-2: the no-latest clear must be ordered against the displayed audit.

    `_fetchAuditEvals` could only check its request sequence and the open model.
    If a live `audit_result`/metrics poll advanced the audit while `/api/audit`
    was in flight, the late `{latest:null}` wiped the newer result. The request
    now captures the result and epoch it was based on and clears only while both
    are still displayed.
    """
    _write_modal_audit_harness(tmp_path)
    (tmp_path / "stubs" / "api.mjs").write_text(
        "export const calls = [];\n"
        "export const api = (url) => { calls.push(url);\n"
        "  if (globalThis.__auditResponse) return Promise.resolve(globalThis.__auditResponse);\n"
        "  return new Promise((resolve) => { globalThis.__resolveAudit = resolve; }); };\n"
        "export const fetchModelInfoDetail = () => Promise.resolve(null);\n"
        "export const HISTORY_PAGE_SIZE = 50;\n"
        "export const fetchModelInfoCapabilities = () => Promise.resolve(null);\n"
        "export const fetchProviderMetrics = () => Promise.resolve(null);\n"
        "export const fetchProviders = () => Promise.resolve(null);\n"
        "export const REGISTRY_FAILED = Object.freeze({ ok: false, unchanged: false, providers: null });\n"
        "export const requestedMetricsScope = () => 'full';\n",
        encoding="utf-8",
    )
    # The real check-line owner needs the DOM's remaining leaf neighbours. The
    # audit harness itself uses a dom stub because modal.js only checks the
    # line's text; this module is imported by the test to assert the real age.
    chart = (tmp_path / "stubs" / "chart.mjs").read_text(encoding="utf-8")
    chart += """
export const CARD_VIEWS = [];
export const getCardView = () => 'speed';
export const switchCardView = () => {};
export const _fetchMetaClear = () => {};
export const releaseCardChart = () => {};
export const observeChart = () => {};
export const unobserveChartsInContainer = () => {};
export const initPendingChartsInContainer = () => {};
export const disconnectLazyChartObserver = () => {};
"""
    (tmp_path / "stubs" / "chart.mjs").write_text(chart, encoding="utf-8")
    tooltips = (tmp_path / "stubs" / "tooltips.mjs").read_text(encoding="utf-8")
    (tmp_path / "stubs" / "tooltips.mjs").write_text(
        tooltips + "\nexport const registerTip = () => {};\n", encoding="utf-8")
    (tmp_path / "help.mjs").write_text(
        "export const updateStatusLegend = () => {};\n", encoding="utf-8")
    (tmp_path / "filter.mjs").write_text(
        "export const applyFilter = (x) => x; export const invalidateFilterCache = () => {};\n",
        encoding="utf-8")
    dom = _read("dom.js")
    for target in ("format", "chart", "api", "tooltips"):
        dom = dom.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    dom = (dom.replace("'./state.js'", "'./state.mjs'")
              .replace("'./status.js'", "'./status.mjs'")
              .replace("'./help.js'", "'./help.mjs'")
              .replace("'./filter.js'", "'./filter.mjs'"))
    (tmp_path / "dom.mjs").write_text(dom, encoding="utf-8")
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.window = { innerWidth: 1280, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.document = {
  activeElement: null, addEventListener() {}, removeEventListener() {},
  getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
  createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, setAttribute() {} }),
  body: { appendChild() {} },
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.HTMLElement = class HTMLElement {};
globalThis.IntersectionObserver = class { observe() {} disconnect() {} unobserve() {} };
globalThis.requestAnimationFrame = (cb) => { cb(0); return 1; };
globalThis.cancelAnimationFrame = () => {};
const tick = () => new Promise((r) => setImmediate(r));

const S = await import('./state.mjs');
const M = await import('./modal.mjs');
const D = await import('./dom.mjs');
S.state.auditEnabled = true;
S.state.healthEnabled = false;
S.state.benchmarkInterval = 3600;
S.state.healthInterval = 300;
S.state.auditInterval = 3600;
const entry = { id: 'P::m', provider: 'P', name: 'M', model_id: 'm' };
S.state._modelMap['P::m'] = entry;
S.state.models = [entry];

// The modal starts with the full run at epoch 800.
S.setMetrics({ 'P::m': {
  last_audit_epoch: 800,
  last_audit_result: { ts_epoch: 800, suites: [{ suite: 'old', evals: [] }] },
} });
M.openModal('P::m');
await tick();
assert.ok(globalThis.__resolveAudit, 'the modal did not start the audit request');

// A live audit completes while /api/audit is still in flight.
S.setMetrics({ 'P::m': {
  last_audit_epoch: 900,
  last_audit_result: { ts_epoch: 900, suites: [{ suite: 'new', evals: [{ name: 'live/eval', passed: true }] }] },
} });
globalThis.__resolveAudit({ latest: null });
for (let i = 0; i < 8; i++) await tick();
let m = S.state.metrics['P::m'];
assert.equal(m.last_audit_epoch, 900, 'a stale no-latest answer replaced the newer audit epoch');
assert.equal(m.last_audit_result?.ts_epoch, 900, 'a stale no-latest answer cleared the newer audit result');
assert.equal(m.last_audit_result?.suites?.[0]?.suite, 'new');

// Control: with no newer answer, the same no-latest response still clears the
// record it was based on.
S.setMetrics({ 'P::m': {
  last_audit_epoch: 1000,
  last_audit_result: { ts_epoch: 1000, suites: [{ suite: 'current', evals: [] }] },
} });
M.openModal('P::m');
await tick();
assert.ok(globalThis.__resolveAudit);
globalThis.__resolveAudit({ latest: null });
for (let i = 0; i < 8; i++) await tick();
m = S.state.metrics['P::m'];
assert.equal(m.last_audit_epoch, null, 'a no-latest answer did not clear the displayed epoch');
assert.equal(m.last_audit_result, null, 'a no-latest answer did not clear the displayed result');

// Re-request after the clear: the full latest restores both the result and the
// epoch, so the real check line carries the audit age instead of `-`.
globalThis.__auditResponse = { latest: { ts_epoch: 1100,
  suites: [{ suite: 'fresh', evals: [{ name: 'fresh/eval', passed: true }] }] } };
M.openModal('P::m');
for (let i = 0; i < 10; i++) await tick();
m = S.state.metrics['P::m'];
assert.equal(m.last_audit_result?.ts_epoch, 1100,
  'the re-request after a clear did not install the latest audit result');
assert.equal(m.last_audit_result?.suites?.[0]?.suite, 'fresh');
assert.equal(m.last_audit_epoch, 1100,
  'the re-request restored the result but not the audit epoch');
const check = D.modalCheckLineHTML(m);
const auditAge = /Audit<\/span>[\s\S]*?font-medium">([^<]*)</.exec(check);
assert.ok(auditAge, 'the check line has no Audit age: ' + check);
assert.notEqual(auditAge[1], '-', 'the restored audit still shows a missing age: ' + check);
console.log('stale no-latest audit ordering ok');
""")


def test_an_all_null_stamp_poll_cannot_wipe_a_displayed_result(tmp_path):
    """F8: an entry with no benchmark/health/success epoch bypassed the guard.

    A poll built before a model's first result carries no measurement epochs at
    all, so the old freshness comparison had nothing to compare and let it merge
    over the just-arrived result: status back to Unknown, `last_test` null.
    """
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});
const send = (msg) => ws.onmessage({ data: JSON.stringify(msg) });
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
S.state.models = [a];
S.state._modelMap = { 'P::a': a };
S.state.providerOrder = ['P'];
S.state.metrics = { 'P::a': { status: 'unknown', health_ts_epoch: 1 } };
S.state.providerSummaries = {};
S.state._serverStamp = {};
S.state._serverStampAll = null;
S.recalcCounts();

send({ type: 'result', model: 'P::a', status: 'online', uptime_pct: 100, _ts_epoch: 200,
  record: { test_type: 'benchmark', available: true, success: true,
            timestamp: '2026-01-01T00:00:00.000Z', tps: 42 } });
assert.equal(S.state.metrics['P::a'].status, 'online');

S.setMetrics({ _snapshot_ts: 150, 'P::a': {
  status: 'unknown', last_test: null,
  last_benchmark_epoch: null, health_ts_epoch: null, last_success_epoch: null,
} });
const m = S.state.metrics['P::a'];
assert.equal(m.status, 'online', 'an all-null-stamp poll reset the displayed status');
assert.equal(m.last_test?.tps, 42, 'an all-null-stamp poll wiped the displayed result');
assert.equal(m.last_benchmark_epoch, Date.parse('2026-01-01T00:00:00.000Z') / 1000);
console.log('all-null-stamp poll rejected ok');
""")


def test_refresh_card_buckets_applies_the_body_it_fetched(tmp_path):
    """F2: the 5 min bucket refresh hand-copied two fields.

    It receives a full collection body carrying the server's current statuses,
    provider summaries and archive flags, but applied only `card_buckets` and
    `archived`: a server status learned there was discarded, and an archive
    learned only there left the header counting it. The body now goes through
    the one merge, under the same watermark.
    """
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});
const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
S.state.models = [a];
S.state._modelMap = { 'P::a': a };
S.state.providerOrder = ['P'];
S.state.metrics = { 'P::a': { status: 'error', last_benchmark_epoch: 10 } };
S.state.providerSummaries = {};
S.state._serverProviderSummaries = new Set();
S.state._serverStamp = {};
S.state._serverStampAll = null;
S.recalcCounts();

globalThis.__fetchProviderMetrics = async () => ({
  _snapshot_ts: 300,
  providers: { P: { counts: counts({ online: 1 }), total: 1 } },
  'P::a': { status: 'online', last_benchmark_epoch: 20,
            card_buckets: { speed: [{ ts: 1, tps: 5 }] } },
});
W.refreshCardBuckets(true);
await tick();
assert.equal(S.state.metrics['P::a'].status, 'online',
  'the bucket refresh discarded the body status it fetched');
assert.equal(S.state.metrics['P::a'].card_buckets.speed[0].tps, 5);
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1 }),
  'the bucket refresh discarded the server provider summary it fetched');
assert.equal(S.state.providerSummaries.P.total, 1);

// An older bucket body cannot undo the newer one either.
globalThis.__fetchProviderMetrics = async () => ({
  _snapshot_ts: 100,
  providers: { P: { counts: counts({ degraded: 1 }), total: 1 } },
  'P::a': { status: 'degraded', card_buckets: { speed: [] } },
});
W.refreshCardBuckets(true);
await tick();
assert.equal(S.state.metrics['P::a'].status, 'online', 'a stale bucket body rewrote the status');
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1 }),
  'a stale bucket body rewrote the provider header');
assert.equal(S.state.metrics['P::a'].card_buckets.speed[0].tps, 5,
  'a stale bucket body blanked the sparkline');
console.log('bucket refresh applies the body ok');
""")


def test_a_304_registry_sync_still_refetches_metrics(tmp_path):
    """F4: `syncRegistry` returned on a 304 before the metrics refetch.

    A result missed while the socket was down therefore survived the reconnect,
    because the registry being current said nothing about the measurements.
    """
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
S.state.models = [a];
S.state._modelMap = { 'P::a': a };
S.state.providerOrder = ['P'];
S.state.metrics = { 'P::a': { status: 'error' } };
S.state._serverStamp = {};
S.state._serverStampAll = null;
S.state.registryLoad = 'loading';
// The registry owner's 304 branch: the rendered copy is proven current, so no
// body applies and the load fact becomes 'ready'.
globalThis.__refreshModelList = async () => { S.state.registryLoad = 'ready'; return null; };
let fetched = 0;
globalThis.__fetchProviderMetrics = async () => {
  fetched++;
  return { _snapshot_ts: 50, 'P::a': { status: 'online', last_benchmark_epoch: 1 } };
};
const r = await W.syncRegistry();
assert.equal(r.status, 'unchanged', 'a 304 registry answer was reported as ' + JSON.stringify(r));
assert.equal(fetched, 1, 'a 304 registry sync skipped the metrics refetch');
assert.equal(S.state.metrics['P::a'].status, 'online',
  'the result missed during the disconnect was not healed');
assert.equal(S.state.registryLoad, 'ready');
console.log('304 still refetches metrics ok');
""")


def test_a_304_registry_retry_ends_ready_and_does_not_rearm(tmp_path):
    """F3: `syncRegistry` answered null for both a 304 and a failure.

    `_retryRegistryLoad` read null as failure and re-armed itself forever, so
    `registryLoad` never left "failed" and the page polled the registry every
    15 s even after a 304 proved it current.
    """
    _write_app_harness(tmp_path)
    _run_node(tmp_path, _APP_PRELUDE + r"""
await import('./app/app.mjs');
const S = await import('./app/stubs/state.mjs');
const DOM = await import('./app/stubs/dom.mjs');
const tick = () => new Promise(r => setImmediate(r));
const settle = async () => { for (let i = 0; i < 30; i++) await tick(); };
await settle();

// init() landed as 'failed' (the registry stub answers nothing); arm the retry.
S.state.registryLoad = 'failed';
const before = (globalThis.__syncRegistry || []).length;
// The pre-contract 304 answer: the registry owner records the proven-current
// copy as 'ready' and returns nothing. Treating that as a failure is the bug.
globalThis.__syncRegistryHandler = () => {
  DOM.setRegistryLoad('ready');
  return Promise.resolve(null);
};
const retry = globalThis.__intervals.find(i => i.ms === 15000);
retry.cb();
await settle();
assert.equal(S.state.registryLoad, 'ready',
  'a 304 registry retry was recorded as a failed load: ' + S.state.registryLoad);
assert.equal((globalThis.__syncRegistry || []).length, before + 1,
  'the retry did not run once');
retry.cb();
await settle();
assert.equal((globalThis.__syncRegistry || []).length, before + 1,
  'a registry proven current still re-armed the 15 s retry');
console.log('304 registry retry settles ready ok');
""")


def test_scores_and_trends_follow_one_null_rule(tmp_path):
    """One rule for poll and WS: the envelope owns `scores`/`trends`, null included.

    The poll replaced them unconditionally while the socket kept the old value
    on null, so the same server answer (an explicit "no score yet") produced two
    different cards depending on which transport delivered it.
    """
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});
const send = (msg) => ws.onmessage({ data: JSON.stringify(msg) });
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
S.state.models = [a];
S.state._modelMap = { 'P::a': a };
S.state.providerOrder = ['P'];
S.state.metrics = {};
S.state.providerSummaries = {};
S.state._serverStamp = {};
S.state._serverStampAll = null;
S.recalcCounts();

S.setMetrics({ _snapshot_ts: 100, 'P::a': {
  status: 'online', last_benchmark_epoch: 10,
  scores: { consistency: 9 }, trends: { consistency_score: { direction: 'up', change: 1 } },
} });
assert.equal(S.state.metrics['P::a'].scores.consistency, 9);

send({ type: 'result', model: 'P::a', status: 'online', uptime_pct: 99, scores: null, trends: null,
  _ts_epoch: 110,
  record: { test_type: 'benchmark', available: true, success: true,
            timestamp: '2026-01-01T00:00:00.000Z', tps: 5 } });
assert.equal(S.state.metrics['P::a'].scores, null,
  'a WS result with no score kept the previous scores');
assert.equal(S.state.metrics['P::a'].trends, null,
  'a WS result with no trends kept the previous trends');

S.setMetrics({ _snapshot_ts: 120, 'P::a': {
  status: 'online', last_benchmark_epoch: 20,
  scores: { consistency: 1 }, trends: {},
} });
assert.equal(S.state.metrics['P::a'].scores.consistency, 1);
S.setMetrics({ _snapshot_ts: 130, 'P::a': {
  status: 'online', last_benchmark_epoch: 30, scores: null, trends: null,
} });
assert.equal(S.state.metrics['P::a'].scores, null, 'a poll with no score kept the previous scores');
assert.equal(S.state.metrics['P::a'].trends, null);
console.log('scores/trends null rule ok');
""")


def test_a_cached_body_cannot_carry_a_server_stamp(tmp_path):
    """`stripEphemeral` is what app.js writes into IndexedDB.

    The envelope's `_snapshot_ts` orders the live page; a body cached from a
    previous session is only a first paint, so it must not install a watermark
    (a server clock that stepped backwards would then block the fresh polls).
    `_EPHEMERAL` carries the rest of the client-owned fields unchanged.
    """
    _run_node(tmp_path, f"""
import assert from 'node:assert/strict';
const U = await import('{(JS / "utils.js").as_uri()}');
const cached = U.stripEphemeral({{
  _snapshot_ts: 123,
  'P::a': {{ status: 'online', testing: true, testing_type: 'benchmark',
            retry_attempt: 2, card_buckets: {{ speed: [] }} }},
}});
assert.equal('_snapshot_ts' in cached, false,
  'the cached body carried the envelope build stamp');
assert.equal('testing' in cached['P::a'], false, 'the cached body kept a live testing flag');
assert.equal('testing_type' in cached['P::a'], false);
assert.equal('retry_attempt' in cached['P::a'], false);
assert.equal(cached['P::a'].status, 'online', 'the cached entry lost its server fields');
assert.deepEqual(cached['P::a'].card_buckets, {{ speed: [] }});
console.log('cached body stamp dropped ok');
""")


def test_archived_projection_never_carries_card_buckets_forward(tmp_path):
    """R2-2 amplifier: a filtered response could inject ``card_buckets`` into an
    archived entry, and the merge carried it into every later canonical poll
    that omits the key. The server withholds it for archived models on purpose,
    so the client projection drops it while a live entry that raced a rebuild
    still keeps its previously received series."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "utils.mjs").write_text("export const _EPHEMERAL = [];\n", encoding="utf-8")
    src = _read("state.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "state.mjs").write_text(src, encoding="utf-8")
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const S = await import('./state.mjs');
const archived = { id: 'P::archived', provider: 'P', model_id: 'archived', name: 'Archived' };
const live = { id: 'P::live', provider: 'P', model_id: 'live', name: 'Live' };
S.state.models = [archived, live];
S.state._modelMap = { 'P::archived': archived, 'P::live': live };
S.state.providerOrder = ['P'];
S.state.providerSummaries = {};
const injected = { shared: [{ ts: 1, count: 1 }], speed: [{ tps: 10 }], consistency: [], scores: [] };

// 1) A filtered body (the old server shape) arrives on a clean page with the
// archived entry already carrying the synthesized key.
S.setMetrics({ 'P::archived': {
  status: 'unknown', archived: true, archived_by: 'auto',
  last_test: { tps: 10 }, last_benchmark_epoch: 100, card_buckets: injected,
} });
assert.equal('card_buckets' in S.state.metrics['P::archived'], false,
  'the archived projection kept an injected sparkline');

// 2) An archived entry that already held the key from an earlier live state
// must not carry it into the incoming canonical snapshot that omits it.
S.state.metrics['P::archived'] = {
  status: 'online', last_test: { tps: 10 }, last_benchmark_epoch: 100,
  card_buckets: injected,
};
S.setMetrics({ 'P::archived': {
  status: 'unknown', archived: true, archived_by: 'auto',
  last_test: { tps: 11 }, last_benchmark_epoch: 200,
} });
assert.equal('card_buckets' in S.state.metrics['P::archived'], false,
  'the merge resurrected card_buckets onto an archived entry');
assert.equal(S.state.metrics['P::archived'].last_test.tps, 11,
  'the newer canonical measurements were not applied');

// 3) A live entry that raced a rebuild still keeps its series.
S.state.metrics['P::live'] = {
  status: 'online', last_test: { tps: 10 }, last_benchmark_epoch: 100,
  card_buckets: injected,
};
S.setMetrics({ 'P::live': {
  status: 'online', last_test: { tps: 11 }, last_benchmark_epoch: 200,
} });
assert.deepEqual(S.state.metrics['P::live'].card_buckets, injected,
  'a live entry lost the series its snapshot omitted');
assert.equal(S.state.metrics['P::live'].last_test.tps, 11);
console.log('archived card_buckets projection ok');
""")


# ── A superseded socket must never write the live connection state ───────────

# ws.js paints the socket dot from format.js's STATUS_DOT map, so a harness
# that copies the real module provides this one export instead of the whole
# formatter. The keys mirror the production map; the values are the token
# classes the CSS and design-token suites pin.
_STATUS_DOT_STUB = """
export const STATUS_DOT = {
  online: 'bg-status-online',
  degraded: 'bg-status-degraded',
  error: 'bg-status-error',
  testing: 'bg-status-testing',
  unknown: 'bg-text-faint',
};
"""

_WS_STUBS = {
    "format.mjs": _STATUS_DOT_STUB,
    "state.mjs": """
export const state = {
  ws: null, _wsConnected: false, _wsRestarting: false, _lastWsMsg: 0,
  _backendDown: false, _apiFailStreak: 0, charts: {}, metrics: {},
  models: [], _modelMap: {}, providerOrder: [], providerSummaries: {},
  fetchedProviders: new Set(), _providerDataAt: {},
};
export const setMetrics = () => {};
export const adjustCount = () => {};
export const applyConfig = () => {};
export const beginConfigRequest = () => 1;
export const configRequestInFlight = () => false;
export const settleConfigRequest = () => {};
export const carryFullAuditResult = (prev, next) => next ?? prev;
export const applyArchivedProjection = () => [];
export const reconcileArchivedSummaries = () => [];
export const noteServerEvent = () => true;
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
export const isOK = () => true;
export const logError = () => {};
export const logInfo = () => {};
export const logWarn = () => {};
export const logDebug = () => {};
export const cap = (s) => String(s ?? '');
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const stripEphemeral = (m) => m;
export const setWSStatusText = () => '';
export const initChromeMetrics = () => {};
export const addCamelCaseBreaks = () => {};
""",
    "api.mjs": """
export const events = [];
export const api = async () => null;
export const fetchProviderMetrics = async () => null;
export const fetchModelInfoCapabilities = async () => null;
export function recoverBackend() { events.push('recover'); }
export const probeBackend = async () => false;
export const probeLiveness = async () => false;
export function trackFail() { events.push('trackFail'); }
export const requestedMetricsScope = () => 'full';
export function setBackendUIHook() {}
""",
    "dom.mjs": "export const refreshModelList = async () => null;\nexport const renderSchedule = () => {};\nexport const buildProviderSections = () => {};\nexport const modelKeys = () => new Set();\nexport const mergeModelInfo = () => true;\nexport const setRegistryLoad = () => {};\nexport const beginCapsRefresh = () => 1;\n",
    "help.mjs": "export const renderHelpLegends = () => {};\n",
    "notifications.mjs": """
export const handleNotification = () => {};
export const refreshNotifHistory = () => {};
export const syncNotifSettingsUI = () => {};
""",
    "prefs.mjs": "export const syncWSPrefs = () => {};\n",
    "frame.mjs": "export const scheduleUI = () => {};\n",
    "chart.mjs": "export const clearModelChartCache = () => {};\nexport const getCardView = () => 'speed';\n",
    "filter.mjs": "export const refreshScoreRanges = () => {};\nexport const invalidateFilterCache = () => {};\n",
    "cache.mjs": "export const cacheSet = () => {};\n",
}


def test_superseded_socket_cannot_clear_the_live_connection(tmp_path):
    """Regression: `connectWS()` never closed the old socket, and its `onclose`
    cleared `_wsConnected` before the ownership check, so a late close from a
    superseded socket marked the live client disconnected (and reconnected)."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _WS_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("ws.js")
    for target in ("state", "utils", "format", "api", "dom", "help", "notifications", "prefs", "frame", "chart", "filter", "cache"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "ws.mjs").write_text(src, encoding="utf-8")

    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const timers = [];
globalThis.setTimeout = (cb, ms) => { timers.push({ cb, ms }); return timers.length; };
globalThis.clearTimeout = () => {};
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};
globalThis.location = { protocol: 'https:', host: 'stats.example' };
const sockets = [];
globalThis.WebSocket = class {
  constructor(url) { this.url = url; sockets.push(this); }
  close(code, reason) { this.closed = { code, reason }; }
};
globalThis.document = { addEventListener() {}, getElementById: () => null };

const W = await import('./ws.mjs');
const S = await import('./stubs/state.mjs');
const API = await import('./stubs/api.mjs');

W.connectWS();
const first = sockets[0];
assert.equal(S.state.ws, first, 'the first socket is not the live one');
const staleClose = first.onclose;      // a handler the browser could still invoke
first.onopen({});
assert.equal(S.state._wsConnected, true);

API.events.length = 0;
W.connectWS();                          // the recovery poll connects again
assert.equal(first.closed?.code, 4001, 'the superseded socket was not closed');
assert.equal(first.onclose, null, 'the superseded socket kept its close handler');
const second = sockets[1];
assert.equal(S.state.ws, second);

staleClose({ code: 1006 });             // late close from the old socket
assert.equal(S.state._wsConnected, true, 'a superseded close cleared the live connection flag');
assert.equal(S.state.ws, second, 'a superseded close detached the live socket');
assert.equal(sockets.length, 2, 'a superseded close opened another socket');
assert.equal(timers.length, 0, 'a superseded close armed a reconnect timer');
assert.equal(API.events.includes('trackFail'), false, 'a superseded close counted as a live failure');

// A close on the live socket still updates state and reconnects.
second.onclose({ code: 1006 });
assert.equal(S.state._wsConnected, false);
assert.equal(S.state.ws, null);
assert.equal(timers.length, 1, 'a live close must arm the reconnect');
console.log('ws ownership ok');
""")


# ── The success slot follows the server's available && success rule ─────────
# Regression: the benchmark branch advanced `last_success_test` /
# `last_success_epoch` on `isOK(record)`, which only says the endpoint answered.
# A reasoning-only 200 (available=true, success=false) overwrote the last real
# success and the card rendered "✗ Bench 0s · OK 0s".
#
# The rule has two owners that must agree: `db.record_result_async` /
# `db.load_all_last_successful_benchmarks` on the server and this WS predicate.
# A degraded benchmark that completed (available && success) advances BOTH the
# server epoch and the client slot; only `_wsLogTag` distinguishes it. The
# matrix below is driven through the real ws.js AND through the real SQLite
# loader, so a missing `available !== false` or an extra `!degraded` clause
# fails here.

_LAST_SUCCESS_MATRIX = (
    {
        "key": "P::degraded", "available": True, "success": True, "degraded": True,
        "advances": True, "tag": "Degraded", "timestamp": "2026-01-02T00:00:00.000Z",
    },
    {
        "key": "P::reachable-failure", "available": True, "success": False,
        "degraded": False, "advances": False, "tag": "Fail",
        "timestamp": "2026-01-03T00:00:00.000Z",
    },
    {
        "key": "P::unreachable-success", "available": False, "success": True,
        "degraded": False, "advances": False, "tag": "Fail",
        "timestamp": "2026-01-04T00:00:00.000Z",
    },
    {
        "key": "P::clean", "available": True, "success": True, "degraded": False,
        "advances": True, "tag": "OK", "timestamp": "2026-01-05T00:00:00.000Z",
    },
)

_WS_LAST_SUCCESS_STUBS = {
    **{name: body for name, body in _WS_STUBS.items() if name != "utils.mjs"},
    # The real utils.js is the `isOK`/logging owner, so the test drives the same
    # reachability predicate production uses instead of a stub that says true.
    "utils.mjs": (JS / "utils.js").read_text(encoding="utf-8"),
}

_WS_LAST_SUCCESS_PRELUDE = r"""
import assert from 'node:assert/strict';
const logs = [];
console.debug = (...args) => logs.push(args.map(String).join(' '));
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};
globalThis.location = { protocol: 'https:', host: 'stats.example' };
const sockets = [];
globalThis.WebSocket = class {
  constructor(url) { this.url = url; sockets.push(this); }
  close() {}
};
globalThis.document = { addEventListener() {}, getElementById: () => null };
globalThis.window = {
  innerWidth: 1280, __APP_NAME__: 'test', __LOG_LEVEL__: 0,
  addEventListener() {}, removeEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {} }),
};
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.__matrix = __MATRIX__;
"""

_WS_LAST_SUCCESS_BODY = r"""
const W = await import('./ws.mjs');
const S = await import('./stubs/state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});

const previous = { tps: 42, timestamp: '2026-01-01T00:00:00.000Z' };
const advanced = {};
const perPath = {};
const reg = (key) => {
  const entry = { id: key, provider: 'P', model_id: key, name: key };
  S.state._modelMap[key] = entry;
  if (!S.state.models.includes(entry)) S.state.models.push(entry);
};
for (const via of ['result', 'batch']) {
  for (const c of globalThis.__matrix) {
    const key = `${c.key}::${via}`;
    reg(key);
    S.state.metrics[key] = {
      status: 'online',
      last_test: previous,
      last_success_test: previous,
      last_success_epoch: 111,
      last_benchmark_epoch: 111,
    };
    logs.length = 0;
    const record = {
      available: c.available, success: c.success, degraded: c.degraded,
      timestamp: c.timestamp, test_type: 'benchmark',
    };
    if (!c.success) record.error = 'stopped without answering';
    const message = {
      type: 'result', model: key, test_type: 'benchmark',
      status: c.advances ? 'online' : 'error', record,
    };
    if (via === 'batch') {
      // Same record shipped through BroadcastBatcher: a stripped per-model
      // envelope, not the single-result shape.
      ws.onmessage({ data: JSON.stringify({
        type: 'result_batch',
        results: { [key]: {
          record: message.record, uptime_pct: 99, test_type: 'benchmark',
          status: message.status, degraded_source: null, scores: null, trends: null,
        } },
      }) });
    } else {
      ws.onmessage({ data: JSON.stringify(message) });
    }

    const m = S.state.metrics[key];
    const epoch = Date.parse(c.timestamp) / 1000;
    const advancedHere = m.last_success_epoch === epoch && m.last_success_test !== previous;
    (perPath[c.key] ||= {})[via] = advancedHere;
    assert.equal(advancedHere, c.advances,
      `${key}: the success slot ${c.advances ? 'did not advance' : 'advanced'} for ` +
      `available=${c.available} success=${c.success} degraded=${c.degraded}`);
    if (c.advances) {
      assert.equal(m.last_success_test.success, true, `${key}: a non-success record was stored as last_success_test`);
      assert.equal(m.last_success_test.degraded, c.degraded, `${key}: the stored record lost its degraded flag`);
      assert.equal(m.last_success_epoch, epoch, `${key}: wrong stored epoch`);
    } else {
      assert.equal(m.last_success_test, previous, `${key}: a non-success replaced last_success_test`);
      assert.equal(m.last_success_epoch, 111, `${key}: a non-success advanced last_success_epoch`);
    }
    // `last_test` always holds the newest benchmark, and reachability alone still
    // satisfies the Health slot.
    assert.deepEqual(m.last_test, record, `${key}: last_test is not the newest benchmark`);
    assert.equal(m.health_success, c.available, `${key}: the Health slot lost reachability`);

    // The receive log is written once per WebSocket frame, so a single result
    // owns its tag line while a batch frame logs the batch. The tag rules
    // themselves (`_wsLogTag`) are shared by both paths.
    if (via === 'batch') {
      assert.ok(logs.some(l => l.includes('Result_batch') && l.includes('1 models')),
        `${key}: the batch frame was not logged: ` + JSON.stringify(logs));
    } else {
      const line = logs.find(l => l.includes('Result') && l.includes(key));
      assert.ok(line, `${key}: no result log line: ` + JSON.stringify(logs));
      assert.ok(line.includes(c.tag), `${key}: log tag was not ${c.tag}: ` + line);
      if (c.tag !== 'OK') {
        assert.ok(!/\bOK\b/.test(line), `${key}: a non-success was logged as OK: ` + line);
      }
    }
  }
}

// A retry record is an intermediate attempt: `record_retry_async` never advances
// the server's success slot, so the WS retry branch must not either - even when
// the attempt happens to be available + successful (a degraded success is
// retried).
const retryKey = 'P::retry';
reg(retryKey);
S.state.metrics[retryKey] = {
  status: 'degraded', last_test: previous, last_success_test: previous,
  last_success_epoch: 111, last_benchmark_epoch: 111, testing: true, testing_type: 'benchmark',
};
logs.length = 0;
ws.onmessage({ data: JSON.stringify({
  type: 'result', model: retryKey, test_type: 'benchmark', status: 'degraded',
  record: {
    retry_attempt: 1, retry_total: 2, available: true, success: true, degraded: true,
    timestamp: '2026-01-06T00:00:00.000Z', test_type: 'benchmark',
  },
}) });
const retry = S.state.metrics[retryKey];
assert.equal(retry.last_success_epoch, 111, 'a retry advanced the success epoch');
assert.equal(retry.last_success_test, previous, 'a retry replaced last_success_test');
assert.equal(retry.retry_attempt, 1, 'the retry counters did not land');
const retryLine = logs.find(l => l.includes('Result') && l.includes(retryKey));
assert.ok(retryLine && retryLine.includes('Retry 1/2'), 'the retry log tag was lost: ' + JSON.stringify(logs));

// Both delivery shapes must agree before the matrix is reported.
for (const c of globalThis.__matrix) {
  assert.equal(perPath[c.key].result, perPath[c.key].batch,
    `${c.key}: single and batched delivery disagree`);
  advanced[c.key] = perPath[c.key].result;
}
console.log('MATRIX_RESULT ' + JSON.stringify(advanced));
console.log('ws last success ok');
"""


def _write_ws_last_success_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _WS_LAST_SUCCESS_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("ws.js")
    for target in ("state", "utils", "format", "api", "dom", "help", "notifications", "prefs", "frame", "chart", "filter", "cache"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "ws.mjs").write_text(src, encoding="utf-8")


def _run_ws_last_success_matrix(tmp_path: Path) -> dict[str, bool]:
    """Drive the real WS handler over the matrix; return {model_key: advanced}."""
    _write_ws_last_success_harness(tmp_path)
    prelude = _WS_LAST_SUCCESS_PRELUDE.replace("__MATRIX__", json.dumps(_LAST_SUCCESS_MATRIX))
    output = _run_node(tmp_path, prelude + _WS_LAST_SUCCESS_BODY)
    line = next((ln for ln in output.splitlines() if ln.startswith("MATRIX_RESULT ")), None)
    assert line, f"the WS harness did not report its matrix result:\n{output}"
    return json.loads(line[len("MATRIX_RESULT "):])


def test_last_success_slot_matches_the_server_success_rule(tmp_path):
    """available && success advances the slot - degraded or not; a reachable
    failure and an unreachable success both leave it alone."""
    advanced = _run_ws_last_success_matrix(tmp_path)
    expected = {c["key"]: c["advances"] for c in _LAST_SUCCESS_MATRIX}
    assert advanced == expected


def test_ws_success_slot_and_server_loader_agree(fresh_db, tmp_path):
    """Cross-check the two owners on the same record matrix.

    `db.load_all_last_successful_benchmarks` is the startup owner of the server
    epoch (`available = 1 AND success = 1`); the WS predicate must select the
    same rows. In particular a degraded benchmark that completed is a success
    for both, and `available:false` is a failure for both.
    """
    advanced = _run_ws_last_success_matrix(tmp_path)
    for c in _LAST_SUCCESS_MATRIX:
        fresh_db.insert_result(c["key"], {
            "test_type": "benchmark",
            "timestamp": c["timestamp"],
            "available": c["available"],
            "success": c["success"],
            "degraded": c["degraded"],
        })
    fresh_db.commit()
    server_winners = set(fresh_db.load_all_last_successful_benchmarks())
    ws_winners = {key for key, won in advanced.items() if won}
    assert ws_winners == server_winners, (
        "the WS success slot and the server loader disagree on the same records: "
        f"ws={sorted(ws_winners)} server={sorted(server_winners)}"
    )
    assert server_winners == {
        c["key"] for c in _LAST_SUCCESS_MATRIX if c["available"] and c["success"]
    }


# ── Escape on a fresh page must not evaluate the lazy modal module ──────────

def test_close_modal_with_nothing_open_does_not_import_the_modal_graph(tmp_path):
    """Regression: `modal-loader.closeModal()` always `_load()`ed, so the first
    Escape keypress downloaded and evaluated the whole modal module graph."""
    assert "const el = document.getElementById('modal');" in _read("modal-loader.js")
    (tmp_path / "modal.js").write_text(
        "globalThis.__modalEvaluated = true;\nexport function closeModal() { globalThis.__modalClosed = true; }\n",
        encoding="utf-8",
    )
    (tmp_path / "modal-loader.mjs").write_text(_read("modal-loader.js"), encoding="utf-8")
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const modal = { classList: { hidden: true, contains(c) { return c === 'hidden'; } } };
globalThis.document = { getElementById: (id) => (id === 'modal' ? modal : null) };
globalThis.__modalEvaluated = false;
const L = await import('./modal-loader.mjs');
await L.closeModal();
assert.equal(globalThis.__modalEvaluated, false, 'a hidden #modal still loaded the modal graph');
modal.classList.hidden = false;
modal.classList.contains = () => false;
await L.closeModal();
assert.equal(globalThis.__modalEvaluated, true, 'a visible #modal did not load the modal module');
assert.equal(globalThis.__modalClosed, true, 'the loaded closeModal was not called');
console.log('lazy close ok');
""")


# ── The deploy poll executes its reload decision ────────────────────────────
# Regression: the only guard on the 60 s poll matched source text, so deleting
# `location.reload()` kept the suite green and a deploy that changed the static
# version was adopted without reloading. The callback is now an exported
# function with injected collaborators and is driven here for real.

_APP_STUBS = {
    "state.mjs": """
export const state = {
  providerOrder: [], metrics: {}, fetchedProviders: new Set(), ws: null,
  _deployVersion: null, _backendDown: false, clientRTT: null, registryLoad: 'loading',
};
export const _etags = {};
export function setMetrics() {}
export function applyConfig() {}
export const beginConfigRequest = () => 1;
export const configRequestInFlight = () => false;
export const settleConfigRequest = () => {};
export const LS = { COLLAPSED: 'mw_collapsed', CLIENT_ID: 'mw_client_id' };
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
export const logError = () => {};
export const logWarn = () => {};
export const logInfo = () => {};
export const logDebug = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const reportClientError = () => {};
export const stripEphemeral = (x) => x;
export const setWSStatusText = () => '';
export const initChromeMetrics = () => {};
export const addCamelCaseBreaks = () => {};
""",
    "api.mjs": """
export { deployVersionAction } from '../../api/api.mjs';
// The application's api() applies a config body through the caller's acceptance
// hook before returning it; the harness must model that contract or the config
// owner is never called.
export const api = async (...args) => {
  const [url, opts = {}] = args;
  const body = await globalThis.__api(url, opts);
  if (body != null && typeof opts.accept === 'function' && opts.accept(body) === false) return null;
  return body;
};
export const probeBackend = (...a) => (globalThis.__probeBackend ? globalThis.__probeBackend(...a) : false);
export const probeLiveness = async () => false;
export const fetchProviderMetrics = async () => null;
export const fetchProviders = async () => ({ ok: false, unchanged: false, providers: null });
export const fetchModelInfoCapabilities = async () => null;
export const trackFail = () => { (globalThis.__trackFail ??= []).push(1); };
""",
    "tooltips.mjs": "export function initTooltips() {}\n",
    "chart.mjs": """
export function _resizeCharts() {}
export function invalidateBucketCache() {}
export function _fetchMetaClear() {}
""",
    "dom.mjs": """
import { state } from './state.mjs';
export function renderSchedule() {}
export function toggleProvider() {}
export function toggleAllProviders() {}
export function applyProvidersData() {}
export function modelKeys() { return new Set(); }
export function buildProviderSections() {}
export function setScheduleUI() {}
export function mergeModelInfo() { return true; }
export function beginRegistryRefresh() { return (state._registryRequestSeq = (state._registryRequestSeq || 0) + 1); }
export function beginCapsRefresh() { return (state._capsRequestSeq = (state._capsRequestSeq || 0) + 1); }
// The registry acceptance owner records the load fact into the shared state,
// exactly like production; a no-op stub hid the retry decision.
export function acceptRegistryAnswer(answer, seq) {
  if (seq != null && seq < (state._registryAppliedSeq || 0)) return false;
  if (seq != null) state._registryAppliedSeq = seq;
  if (answer.providers) { applyProvidersData(answer.providers); return true; }
  if (!answer.ok) { state.registryLoad = 'failed'; return true; }
  state.registryLoad = 'ready';
  return true;
}
// The load fact is written by the owner (dom.setRegistryLoad) into the shared
// state module, exactly like production; a no-op stub hid the retry decision.
export function setRegistryLoad(s) { state.registryLoad = s; }
export function updateFleetSummary() {}
""",
    "modal-loader.mjs": """
export function openModal() {}
export function closeModal() {}
""",
    "notifications.mjs": """
export function closeNotifPanel() {}
export function initNotifSystem() {}
export function initPush() { return Promise.resolve(); }
export function ensurePushInit() {
  (globalThis.__ensurePushInit ??= []).push(1);
  if (!globalThis.__pushInitPromise) globalThis.__pushInitPromise = Promise.resolve();
  return globalThis.__pushInitPromise;
}
export function setCloseHelpPanel(fn) { globalThis.__closeHelpWired = fn; }
export function syncNotifSettingsUI() {}
""",
    "prefs.mjs": "export function buildNotifPrefs() { return {}; }\n",
    "help.mjs": """
export function closeHelpPanel() { (globalThis.__closeHelpCalls ??= []).push(1); }
export function initHelpPanel() { (globalThis.__helpInit ??= []).push(1); }
export function isHelpPanelOpen() { return false; }
export function setCloseNotifPanel(fn) { globalThis.__closeNotifWired = fn; }
export function renderHelpLegends() {}
""",
    "ws.mjs": """
export function connectWS() { (globalThis.__connectWS ??= []).push(1); }
export function updateWSStatus() {}
export function refreshCardBuckets() {}
export function setConfigAcceptedHook(fn) { globalThis.__configAcceptedHook = fn; }
export function syncRegistry() {
  (globalThis.__syncRegistry ??= []).push(1);
  if (globalThis.__syncRegistryHandler) return globalThis.__syncRegistryHandler();
  return globalThis.__syncRegistryResult ?? Promise.resolve({ changed: false, metrics: {} });
}
""",
    "theme.mjs": "export function initTheme() {}\n",
    "frame.mjs": "export function scheduleUI() {}\n",
    "cache.mjs": """
export async function cacheGet() { return null; }
export async function cacheSet() {}
""",
    "filter.mjs": """
export function initFilter() {}
export function refreshScoreRanges() {}
""",
}

_APP_PRELUDE = r"""
import assert from 'node:assert/strict';
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.__intervals = [];
globalThis.setInterval = (cb, ms) => { globalThis.__intervals.push({ cb, ms }); return globalThis.__intervals.length; };
globalThis.clearInterval = () => {};
globalThis.location = { origin: 'https://stats.example', href: 'https://stats.example/', reloads: 0, reload() { this.reloads += 1; } };
globalThis.performance = { getEntriesByType: () => [], now: () => 0 };
globalThis.__api = async () => null;
globalThis.fetch = async () => ({ ok: false });
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.document = { addEventListener() {}, getElementById: () => null };
globalThis.window = {
  __STATIC_PREFIX__: '', __APP_NAME__: 'test', __LOG_LEVEL__: 0,
  addEventListener() {}, removeEventListener() {},
  requestIdleCallback() {},
};
Object.defineProperty(globalThis, 'navigator', {
  value: { userAgent: 'test', maxTouchPoints: 0 }, configurable: true,
});
"""


def _write_app_harness(tmp_path: Path) -> None:
    """The real app.js + api.js with their browser imports rewritten to stubs.

    app.js's stubbed api module re-exports the real ``deployVersionAction`` so
    the poll is driven through the production decision owner, not a copy.
    """
    api_dir = tmp_path / "api"
    api_dir.mkdir()
    _write_api_harness(api_dir)
    app_dir = tmp_path / "app"
    stubs = app_dir / "stubs"
    stubs.mkdir(parents=True)
    for name, body in _APP_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("app.js")
    for target in (
        "state", "utils", "api", "tooltips", "chart", "dom", "modal-loader",
        "notifications", "prefs", "help", "ws", "theme", "frame", "cache", "filter",
    ):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (app_dir / "app.mjs").write_text(src, encoding="utf-8")


def _write_storm_harness(tmp_path: Path) -> None:
    """The real app.js AND the real api.js sharing one state/utils stub.

    The recovery contract is about two independent failure domains, so the
    transport owner must be production code: a stubbed `trackFail`/`fetch` pair
    could hide the doubled accounting the defect was made of.
    """
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name in ("state", "utils", "tooltips", "chart", "dom", "modal-loader",
                 "notifications", "prefs", "help", "ws", "theme", "frame", "cache", "filter"):
        (stubs / f"{name}.mjs").write_text(_APP_STUBS[f"{name}.mjs"], encoding="utf-8")
    api = _read("api.js").replace("'./state.js'", "'./stubs/state.mjs'") \
                          .replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "api.mjs").write_text(api, encoding="utf-8")
    src = _read("app.js").replace("'./api.js'", "'./api.mjs'")
    for target in ("state", "utils", "tooltips", "chart", "dom", "modal-loader",
                   "notifications", "prefs", "help", "ws", "theme", "frame", "cache", "filter"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "app.mjs").write_text(src, encoding="utf-8")
    # `syncRegistry`'s registry half is the fetch + the load fact; the rest of
    # ws.js (sockets, message routing) is not part of this contract. The fetch is
    # the production one so its accounting is the real accounting.
    (stubs / "ws.mjs").write_text("""
import { fetchProviders } from '../api.mjs';
import { setRegistryLoad } from './dom.mjs';
export function connectWS() { (globalThis.__connectWS ??= []).push(1); }
export function updateWSStatus() {}
export function refreshCardBuckets() {}
export function setConfigAcceptedHook(fn) { globalThis.__configAcceptedHook = fn; }
export function syncRegistry() {
  (globalThis.__syncRegistry ??= []).push(1);
  return fetchProviders(null).then((r) => {
    if (!r.ok) { setRegistryLoad('failed'); return null; }
    return { changed: false, metrics: null };
  });
}
""", encoding="utf-8")


_STORM_PRELUDE = _APP_PRELUDE + r"""
// The banner and its live region are counted: the defect announced
// "Server unreachable" and then silence on alternating ticks, forever.
const mkCounter = () => {
  let value = '';
  let writes = 0;
  return {
    classList: { toggle() {}, add() {}, remove() {} },
    attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute() {},
    get textContent() { return value; },
    set textContent(v) { value = String(v); writes += 1; },
    get writes() { return writes; }, get value() { return value; },
  };
};
globalThis.__banner = mkCounter();
globalThis.__live = mkCounter();
globalThis.__wsDot = mkCounter();
globalThis.document = {
  addEventListener() {},
  getElementById: (id) => (id === 'backend-down-banner' ? globalThis.__banner
    : id === 'backend-status-live' ? globalThis.__live
    : id === 'ws-status' ? globalThis.__wsDot : null),
};
const ok = (body) => ({ ok: true, status: 200, headers: { get: () => null }, json: async () => body });
const status = (code) => ({ ok: false, status: code, headers: { get: () => null }, json: async () => ({}) });
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(r => setImmediate(r)); };
"""


def test_a_registry_only_failure_never_toggles_the_outage_ui(tmp_path):
    """R2-4-03: three failure writers for one fact.

    With /api/providers 500 and /livez 200, the 15 s tick cleared the down state
    via the liveness probe, the retry's own `trackFail()` re-armed it, and
    `connectWS()` replaced a healthy socket: the banner and its live region
    flipped every 15 s (reproduced: 4 reconnects and 7 alternating writes in 8
    ticks). The registry now owns its own load fact and touches neither the
    backend-wide accounting nor the transport; a genuine outage still raises and
    clears the banner through the data path.
    """
    _write_storm_harness(tmp_path)
    _run_node(tmp_path, _STORM_PRELUDE + r"""
// /api/providers fails; every other route (liveness, config, metrics, model
// info) answers. That is a route misconfiguration, not an unreachable server.
let providersCalls = 0;
globalThis.fetch = async (url) => {
  const u = String(url);
  if (u === '/livez') return ok({ status: 'alive' });
  if (u.startsWith('/api/providers')) { providersCalls++; return status(500); }
  if (u.startsWith('/api/metrics')) return ok({ providers: {} });
  return ok({});
};

await import('./app.mjs');
const S = await import('./stubs/state.mjs');
await settle();

assert.equal(S.state.registryLoad, 'failed', 'the failed registry load was not recorded');
assert.equal(S.state._backendDown, false, 'a registry-only failure armed the outage banner');
assert.equal(S.state._apiFailStreak, 0, 'a registry-only failure fed the backend-wide streak');
assert.equal(globalThis.__banner.writes, 0, 'a registry-only failure wrote the banner');
assert.equal(globalThis.__live.writes, 0, 'a registry-only failure wrote the live region');
const wsBefore = (globalThis.__connectWS || []).length;

const recovery = globalThis.__intervals.filter((i) => i.ms === 15000);
assert.equal(recovery.length, 1);
for (let i = 0; i < 8; i++) {
  recovery[0].cb();
  await settle();
  assert.equal(S.state._backendDown, false, `tick ${i}: the registry retry armed the outage banner`);
  assert.equal(S.state._apiFailStreak, 0, `tick ${i}: the registry retry fed the backend-wide streak`);
  assert.equal((globalThis.__connectWS || []).length, wsBefore,
    `tick ${i}: the registry retry rebuilt a healthy socket`);
  assert.equal(globalThis.__banner.writes, 0, `tick ${i}: the banner flipped`);
  assert.equal(globalThis.__live.writes, 0, `tick ${i}: the live region flipped`);
}
assert.equal((globalThis.__syncRegistry || []).length, 8,
  'the retry did not run once per tick');
assert.equal(providersCalls, 9, 'the registry was not retried once per tick');
assert.equal(S.state.registryLoad, 'failed', 'a failed registry pass closed the retry gate');

// A genuine outage still raises the banner from the data path, and recovery
// clears it once - through the liveness probe, not through the registry.
globalThis.fetch = async () => { throw new Error('unreachable'); };
S.state.providerOrder = ['P'];
const poll = globalThis.__intervals.filter((i) => i.ms === 30000);
for (let i = 0; i < 3; i++) { for (const t of poll) t.cb(); await settle(); }
assert.equal(S.state._backendDown, true, 'a real outage never raised the banner');
assert.equal(globalThis.__banner.value, 'Server unreachable - retrying automatically');
assert.equal(globalThis.__live.value, 'Server unreachable - retrying automatically');

// The outage is over: the next tick probes liveness, clears the down state and
// reopens the transport, which a real outage left closed.
S.state.ws = null;
globalThis.fetch = async (url) => (String(url) === '/livez' ? ok({ status: 'alive' }) : ok({}));
const bannerWritesBefore = globalThis.__banner.writes;
recovery[0].cb();
await settle();
await settle();
assert.equal(S.state._backendDown, false, 'recovery did not clear the outage state');
assert.equal(globalThis.__banner.value, '', 'recovery did not clear the banner');
assert.equal(globalThis.__live.value, '', 'recovery did not clear the live region');
assert.equal(globalThis.__banner.writes, bannerWritesBefore + 1,
  'recovery wrote the banner more than once');
assert.ok((globalThis.__connectWS || []).length > wsBefore,
  'recovery did not reopen a socket that the outage closed');
console.log('registry-only failure isolation ok');
""")


def test_deploy_poll_reloads_exactly_once_for_a_changed_version(tmp_path):
    """A changed version reloads exactly once; unchanged and empty responses
    never reload. Removing the production call fails this test."""
    _write_app_harness(tmp_path)
    _run_node(tmp_path, _APP_PRELUDE + r"""
const A = await import('./app/app.mjs');
const API = await import('./api/api.mjs');
const S = await import('./app/stubs/state.mjs');
const loc = { reloads: 0, reload() { this.reloads += 1; } };
const candidate = { _deployVersion: null };
let responses = [];
let polled = 0;
const api = (url) => {
  assert.equal(url, '/api/deploy-version');
  polled += 1;
  return Promise.resolve(responses.shift());
};
const poll = () => A.pollDeployVersion(api, candidate, loc, API.deployVersionAction);

// First observation (nothing remembered yet): adopt, no reload.
responses = [{ version: 'v1' }];
await poll();
assert.equal(candidate._deployVersion, 'v1', 'the first version was not remembered');
assert.equal(loc.reloads, 0, 'the first observation reloaded the page');

// Unchanged version: still no reload.
responses = [{ version: 'v1' }];
await poll();
assert.equal(candidate._deployVersion, 'v1');
assert.equal(loc.reloads, 0, 'an unchanged version reloaded the page');

// Changed version: exactly one reload, and the new version is remembered.
responses = [{ version: 'v2' }];
await poll();
assert.equal(loc.reloads, 1, 'a changed version did not reload exactly once');
assert.equal(candidate._deployVersion, 'v2');

// Missing/empty responses cannot reload or move the remembered version.
for (const body of [null, {}, { version: '' }]) {
  responses = [body];
  await poll();
  assert.equal(loc.reloads, 1, 'an empty poll response reloaded the page: ' + JSON.stringify(body));
  assert.equal(candidate._deployVersion, 'v2', 'an empty response changed the remembered version');
}

// A second change reloads again (one per change, not one per session).
responses = [{ version: 'v3' }];
await poll();
assert.equal(loc.reloads, 2, 'the second changed version did not reload');
assert.equal(polled, 7, 'the poll did not request the deploy version exactly once per pass');

// The production interval is a thin wrapper around that function: drive the
// 60 s callback app.js actually registered and observe the same reload.
await new Promise(r => setImmediate(r));
await new Promise(r => setImmediate(r));
const tick = globalThis.__intervals.filter(i => i.ms === 60000);
assert.equal(tick.length, 1, 'init() did not register exactly one 60 s deploy poll');
S.state._deployVersion = 'v3';
globalThis.location.reloads = 0;
globalThis.__api = async (url) => (url === '/api/deploy-version' ? { version: 'v3' } : null);
tick[0].cb();
await new Promise(r => setImmediate(r));
assert.equal(globalThis.location.reloads, 0, 'the production wrapper reloaded on an unchanged version');
globalThis.__api = async (url) => (url === '/api/deploy-version' ? { version: 'v4' } : null);
tick[0].cb();
await new Promise(r => setImmediate(r));
assert.equal(globalThis.location.reloads, 1, 'the production interval is not wired to the reload decision');
assert.equal(S.state._deployVersion, 'v4');
console.log('deploy poll executable ok');
""")


# ── A deploy during an outage must not be adopted silently ───────────────────
def test_deploy_version_poll_reloads_a_version_that_changed(tmp_path):
    """Regression: `recoverBackend()` set `_suppressDeployReload`, and the next
    poll adopted the new version without reloading, so a deploy that landed
    during the outage left an old bundle running against new lazy imports."""
    _write_api_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const A = await import('./api.mjs');

// Matrix: prev (remembered before the outage) × next (first poll after recovery).
assert.equal(A.deployVersionAction(null, 'v1'), 'adopt', 'the first observation must not reload');
assert.equal(A.deployVersionAction('v1', 'v1'), 'adopt', 'an unchanged version must not reload');
assert.equal(A.deployVersionAction('v1', 'v2'), 'reload', 'a deploy during the outage was adopted silently');
assert.equal(A.deployVersionAction('v1', null), 'ignore', 'a failed poll must not change the version');

// The outage scenario end to end: api() short-circuits while down, so the poll
// cannot observe v2; after recovery the remembered v1 must force a reload.
const S = await import('./stubs/state.mjs');
let fetches = 0;
globalThis.fetch = async () => { fetches++; return { ok: true, status: 200, headers: new Map(), json: async () => ({ version: 'v2' }) }; };
S.state._backendDown = true;
assert.equal(await A.api('/api/deploy-version'), null, 'the poll must short-circuit while down');
assert.equal(fetches, 0);
S.state._backendDown = false;
const d = await A.api('/api/deploy-version');
assert.equal(A.deployVersionAction('v1', d.version), 'reload', 'post-outage poll accepted the new version');
console.log('deploy poll ok');
""")


# ── Recovery re-runs the registry owner, not an empty provider list ────────
# Regression: the recovery poll fetched metrics for `state.providerOrder`, which
# is only filled by the initial provider fetch. A page that went down before that
# fetch resolved recovered with an empty list and stayed blank forever.

def test_backend_recovery_rebuilds_the_dashboard_from_the_registry(tmp_path):
    src = _read("app.js")
    assert "fetchProviderMetrics(state.providerOrder, { detailProviders" not in src, (
        "recovery still fetches metrics for a provider list that may be empty"
    )
    assert "syncRegistry()" in src, "recovery does not run the one registry owner"

    _write_app_harness(tmp_path)
    _run_node(tmp_path, _APP_PRELUDE + r"""
const A = await import('./app/app.mjs');
const S = await import('./app/stubs/state.mjs');
await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
const recovery = globalThis.__intervals.filter((i) => i.ms === 15000);
assert.equal(recovery.length, 1, 'init() did not register exactly one recovery poll');

globalThis.__probeBackend = async () => true;
globalThis.__syncRegistry = [];
globalThis.__trackFail = [];
globalThis.__connectWS = [];   // init() opened the first socket; count only later opens
S.state._backendDown = true;
S.state.ws = { readyState: 1 };   // a live socket that answered the probe
S.state.registryLoad = 'ready';   // refreshModelList (stubbed) owns the success fact
recovery[0].cb();
await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
assert.equal(globalThis.__syncRegistry.length, 1, 'recovery did not run the registry owner');
assert.equal(globalThis.__trackFail.length, 0, 'a successful recovery pass re-armed the down state');
assert.equal((globalThis.__connectWS || []).length, 0,
  'recovery rebuilt a socket that was open and answering the liveness probe');
assert.equal(S.state.registryLoad, 'ready', 'a successful registry pass recorded a failure');

// The transport is actually down (no socket object): recovery owns the reopen.
S.state._backendDown = true;
S.state.ws = null;
globalThis.__connectWS = [];
recovery[0].cb();
await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
assert.equal(globalThis.__connectWS.length, 1, 'recovery did not reopen a dead transport');

// A registry pass that still cannot reach the route re-arms the load fact so the
// next tick retries, and never touches the backend-wide accounting: a route-only
// failure says nothing about reachability.
globalThis.__syncRegistryResult = Promise.resolve(null);
S.state._backendDown = false;
S.state.registryLoad = 'failed';
recovery[0].cb();
await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
assert.equal(globalThis.__syncRegistry.length, 3);
assert.equal(S.state.registryLoad, 'failed', 'a failed registry pass cleared the retry gate');
assert.equal(globalThis.__trackFail.length, 0,
  'a failed registry pass fed the backend-wide failure accounting');
console.log('recovery registry ok');
""")


# ── Cold views: the loader replays every queued bucket list ─────────────────
# Regression: `openModal()` starts the chart loader and the range fetch
# concurrently. For the saved health view the buckets arrived while Chart was
# undefined, `initChart()` returned silently, and modal.js's loader-ready retry
# read only `_modalBuckets` (empty for health), so the placeholder stayed although
# the data existed. `initChart` now owns the queue and `_loadChartJS` owns the one
# replay, for every CHART_VIEWS entry.

_COLD_CHART_PRELUDE = r"""
import assert from 'node:assert/strict';
const canvases = {};
const placeholders = {};
const scripts = [];
const canvasFor = (id) => (canvases[id] ||= {
  id, width: 0, height: 0, style: {},
  getContext: () => ({ canvas: canvases[id], clearRect() {} }),
  classList: { add() {}, remove() {} },
});
const placeholderFor = (id) => (placeholders[id] ||= {
  dataset: {},
  classList: {
    hidden: false,
    add() { this.hidden = true; },
    remove() { this.hidden = false; },
    contains(c) { return c === 'hidden' ? this.hidden : false; },
  },
});
globalThis.document = {
  getElementById: (id) => (id.startsWith('ph-') ? placeholderFor(id) : canvasFor(id)),
  createElement: () => {
    const s = { tagName: 'SCRIPT', src: '', onload: null, onerror: null };
    return s;
  },
  head: { appendChild: (s) => { if (s.tagName === 'SCRIPT') scripts.push(s); } },
  querySelectorAll: () => [],
};
globalThis.window = { __STATIC_PREFIX__: '', addEventListener() {}, removeEventListener() {} };
globalThis.requestAnimationFrame = (cb) => cb();
globalThis.cancelAnimationFrame = () => {};
globalThis.__scripts = scripts;
globalThis.__canvases = canvases;
globalThis.__placeholders = placeholders;
const tick = () => new Promise(r => setImmediate(r));
"""

_COLD_CHART_BODY = r"""
const view = process.env.CHART_VIEW;
const C = await import('./chart.mjs');
const S = await import('./stubs/state.mjs');
assert.equal(typeof Chart, 'undefined', 'the harness must start without Chart');

let ctorCalls = 0;
class FakeChart {
  static registry = new Map();
  static LogarithmicScale = {};
  static defaults = { font: {}, color: '#666' };
  static register() {}
  static getChart(cv) { return FakeChart.registry.get(cv); }
  constructor(ctx, cfg) {
    ctorCalls++;
    this.canvas = ctx.canvas;
    this.data = cfg.data;
    this.options = cfg.options;
    this.destroyed = false;
    FakeChart.registry.set(this.canvas, this);
  }
  update() {}
  resize() {}
  destroy() { this.destroyed = true; FakeChart.registry.delete(this.canvas); }
}

// One bucket shape that carries every view's series.
const buckets = [
  { timestamp: '2026-01-01T00:00:00.000Z', count: 2, tps: 40, ttft_ms: 420,
    raw_p99_itl_ms: 30, chunk_token_ratio: 1.2, consistency_score: 80, speed_score: 70, reliability_score: 99 },
  { timestamp: '2026-01-01T00:01:00.000Z', count: 2, tps: 42, ttft_ms: 440,
    raw_p99_itl_ms: 31, chunk_token_ratio: 1.3, consistency_score: 81, speed_score: 71, reliability_score: 99 },
];
C.initChart('modal-chart', buckets, true, view, 'P::m');
assert.equal(ctorCalls, 0, `${view}: a chart was constructed before the bundle existed`);
assert.equal(S.state.charts['modal-chart'], undefined);
assert.equal(placeholders['ph-modal-chart'].classList.hidden, false,
  `${view}: the placeholder was hidden before a chart existed`);
assert.equal(scripts.length, 1, `${view}: initChart did not start the vendor loader`);

// A second request for the same canvas (a range change before ready) replaces
// the queued work instead of queueing two builds or starting a second loader.
C.initChart('modal-chart', buckets, true, view, 'P::m');
assert.equal(ctorCalls, 0, `${view}: a second queued request built before the bundle`);
assert.equal(scripts.length, 1, `${view}: a second request started a second vendor loader`);

// The real vendor-load chain: chart.umd -> date adapter. Iterate the live
// array: the first script's onload appends the adapter script.
globalThis.Chart = FakeChart;
for (const s of scripts) {
  if (typeof s.onload === 'function') s.onload();
  await tick();
}
await tick();
const chart = S.state.charts['modal-chart'];
assert.ok(chart, `${view}: the queued chart was never built after the loader became ready`);
assert.equal(ctorCalls, 1, `${view}: expected exactly one construction, got ${ctorCalls}`);
assert.equal(chart._view, view, `${view}: built the wrong view`);
assert.equal(chart._full, true);
assert.equal(placeholders['ph-modal-chart'].classList.hidden, true,
  `${view}: the placeholder stayed visible over a live chart`);
console.log('cold chart ok: ' + view);
"""


def test_every_view_builds_when_the_vendor_bundle_arrives_late(tmp_path):
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _CHART_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("chart.js")
    for target in ("state", "utils", "chart-plugins", "chart-helpers", "chart-scale", "theme", "format"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "chart.mjs").write_text(src, encoding="utf-8")

    for view in ("speed", "consistency", "scores", "health"):
        output = _run_node(
            tmp_path, _COLD_CHART_PRELUDE + _COLD_CHART_BODY,
            env={"CHART_VIEW": view},
        )
        assert f"cold chart ok: {view}" in output


# ── A5-3: the date adapter is part of vendor readiness ─────────────────────
# Regression: `initChart` queued only when `typeof Chart === 'undefined'`. The
# bundle's onload defines `Chart` and then appends the date-adapter script, so a
# chart built in that window constructed a time scale with no adapter and threw
# "This method is not implemented: Check that a complete date adapter is
# provided." All four views failed, nothing replayed, and the canvas kept an
# instance that `state.charts` never learned about.

_ADAPTER_PRELUDE = r"""
import assert from 'node:assert/strict';
const canvases = {};
const placeholders = {};
const scripts = [];
const canvasFor = (id) => (canvases[id] ||= {
  id, width: 0, height: 0, style: {},
  getContext: () => ({ canvas: canvases[id], clearRect() {} }),
  classList: { add() {}, remove() {} },
});
const placeholderFor = (id) => (placeholders[id] ||= {
  dataset: {},
  innerHTML: '',
  classList: {
    hidden: false,
    add() { this.hidden = true; },
    remove() { this.hidden = false; },
    contains(c) { return c === 'hidden' ? this.hidden : false; },
  },
});
globalThis.document = {
  getElementById: (id) => (id.startsWith('ph-') ? placeholderFor(id) : canvasFor(id)),
  createElement: () => ({ tagName: 'SCRIPT', src: '', onload: null, onerror: null }),
  head: { appendChild: (s) => { if (s.tagName === 'SCRIPT') scripts.push(s); } },
  querySelectorAll: () => [],
};
globalThis.window = { __STATIC_PREFIX__: '', addEventListener() {}, removeEventListener() {} };
globalThis.requestAnimationFrame = (cb) => cb();
globalThis.cancelAnimationFrame = () => {};
const tick = () => new Promise(r => setImmediate(r));
const constructions = [];
const makeChart = (label) => class FakeChart {
  static registry = new Map();
  static LogarithmicScale = {};
  static defaults = { font: {}, color: '#666' };
  static register() {}
  static getChart(cv) { return FakeChart.registry.get(cv); }
  constructor(ctx, cfg) {
    this.label = label;
    this.canvas = ctx.canvas;
    this.data = cfg.data;
    this.options = cfg.options;
    this.destroyed = false;
    constructions.push(this);
    FakeChart.registry.set(this.canvas, this);
  }
  update() {}
  resize() {}
  destroy() { this.destroyed = true; FakeChart.registry.delete(this.canvas); }
};
globalThis._scripts = scripts;
globalThis._constructions = constructions;
globalThis._canvases = canvases;
globalThis._placeholders = placeholders;
globalThis._makeChart = makeChart;
"""

_ADAPTER_VIEWS = ("speed", "consistency", "scores", "health")


def _write_adapter_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _CHART_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("chart.js")
    for target in ("state", "utils", "chart-plugins", "chart-helpers", "chart-scale", "theme", "format"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "chart.mjs").write_text(src, encoding="utf-8")


def test_every_view_waits_for_the_date_adapter_not_only_the_bundle(tmp_path):
    """Chart defined + adapter pending: queue, then build exactly once."""
    _write_adapter_harness(tmp_path)
    for view in _ADAPTER_VIEWS:
        out = _run_node(tmp_path, _ADAPTER_PRELUDE + rf"""
const view = {view!r};
const C = await import('./chart.mjs');
const S = await import('./stubs/state.mjs');
const buckets = [
  {{ timestamp: '2026-01-01T00:00:00.000Z', count: 2, tps: 40, ttft_ms: 420,
    raw_p99_itl_ms: 30, chunk_token_ratio: 1.2, consistency_score: 80, speed_score: 70, reliability_score: 99 }},
  {{ timestamp: '2026-01-01T00:01:00.000Z', count: 2, tps: 42, ttft_ms: 440,
    raw_p99_itl_ms: 31, chunk_token_ratio: 1.3, consistency_score: 81, speed_score: 71, reliability_score: 99 }},
];
C.initChart('modal-chart', buckets, true, view, 'P::m');
assert.equal(scripts.length, 1, 'the loader did not start');
assert.equal(_constructions.length, 0);

// The bundle executes: Chart exists, the adapter request is now in flight.
globalThis.Chart = _makeChart('vendor');
scripts[0].onload();
assert.equal(scripts.length, 2, 'the adapter script was not appended');
assert.equal(typeof globalThis.Chart, 'function');
assert.equal(_constructions.length, 0, 'a chart was built before the date adapter loaded');

// A second request in the window replaces the queued one; no second loader and
// no build.
C.initChart('modal-chart', buckets, true, view, 'P::m');
assert.equal(scripts.length, 2);
assert.equal(_constructions.length, 0);

// The adapter executes: both scripts are ready, so the queue replays once.
scripts[1].onload();
await tick();
await tick();
assert.equal(_constructions.length, 1, 'expected exactly one construction after both vendors');
const chart = S.state.charts['modal-chart'];
assert.ok(chart, 'the queued chart was never registered');
assert.equal(chart._view, view, 'built the wrong view');
assert.equal(chart._full, true);
assert.equal(_placeholders['ph-modal-chart'].classList.hidden, true,
  'the placeholder stayed visible over a live chart');
console.log('adapter window ok: ' + view);
""")
        assert f"adapter window ok: {view}" in out


def test_a_rejected_adapter_is_reported_and_a_later_init_retries(tmp_path):
    """A rejected vendor chain must clear the memoized readiness and the UI
    must say the library failed; the next initChart retries instead of awaiting
    a permanently rejected promise."""
    _write_adapter_harness(tmp_path)
    _run_node(tmp_path, _ADAPTER_PRELUDE + r"""
const C = await import('./chart.mjs');
const S = await import('./stubs/state.mjs');
const buckets = [
  { timestamp: '2026-01-01T00:00:00.000Z', count: 2, tps: 40, ttft_ms: 420,
    raw_p99_itl_ms: 30, chunk_token_ratio: 1.2 },
  { timestamp: '2026-01-01T00:01:00.000Z', count: 2, tps: 42, ttft_ms: 440,
    raw_p99_itl_ms: 31, chunk_token_ratio: 1.3 },
];
C.initChart('modal-chart', buckets, true, 'speed', 'P::m');
globalThis.Chart = _makeChart('rejected');
scripts[0].onload();
scripts[1].onerror(new Error('HTTP 404 adapter'));
await tick();
await tick();
assert.equal(_constructions.length, 0, 'a chart was built from a rejected vendor chain');
assert.equal(S._chartReady, null, 'the rejected loader promise stayed memoized');
assert.ok(_placeholders['ph-modal-chart'].innerHTML.includes('Chart library failed to load'),
  'the placeholder did not report the vendor failure: ' + _placeholders['ph-modal-chart'].innerHTML);

// The retry sees Chart already present, so it needs no script: it becomes ready
// and replays the queued build.
C.initChart('modal-chart', buckets, true, 'speed', 'P::m');
await tick();
assert.equal(_constructions.length, 1, 'the retry did not build the queued chart');
assert.ok(S.state.charts['modal-chart']);
assert.equal(S.state.charts['modal-chart']._view, 'speed');
assert.ok(S._chartReady, 'the successful retry did not memoize readiness');
console.log('adapter retry ok');
""")


# ── A5-8 / N1: a queued build belongs to one canvas owner ──────────────────

def test_cancelled_pending_build_never_paints_another_owners_canvas(tmp_path):
    """Regression: `_pendingBuilds` was keyed by canvas id only and the modal
    canvas id is constant, so a build queued for model A replayed into model B's
    canvas (and a build queued before closeModal built a chart in the hidden
    dialog). One fresh module per scenario: the loader memo is process-wide."""
    _write_adapter_harness(tmp_path)

    _run_node(tmp_path, _ADAPTER_PRELUDE + r"""
const C = await import('./chart.mjs');
const S = await import('./stubs/state.mjs');
const a = [
  { timestamp: '2026-01-01T00:00:00.000Z', count: 2, tps: 11 },
  { timestamp: '2026-01-01T00:01:00.000Z', count: 2, tps: 12 },
];
// A queued, then close: nothing may be constructed in the hidden dialog.
C.initChart('modal-chart', a, true, 'speed', 'P::a');
C.cancelPendingChart('modal-chart');       // closeModal
globalThis.Chart = _makeChart('vendor');
scripts[0].onload();
scripts[1].onload();
await tick();
await tick();
assert.equal(_constructions.length, 0, 'a closed modal still built its queued chart');
assert.equal(S.state.charts['modal-chart'], undefined);
console.log('close cancel ok');
""")

    _run_node(tmp_path, _ADAPTER_PRELUDE + r"""
const C = await import('./chart.mjs');
const S = await import('./stubs/state.mjs');
const a = [
  { timestamp: '2026-01-01T00:00:00.000Z', count: 2, tps: 11 },
  { timestamp: '2026-01-01T00:01:00.000Z', count: 2, tps: 12 },
];
const b = [
  { timestamp: '2026-01-01T00:02:00.000Z', count: 2, tps: 77 },
  { timestamp: '2026-01-01T00:03:00.000Z', count: 2, tps: 78 },
];
// A queued, then B opens and queues its own: only B may be painted.
C.initChart('modal-chart', a, true, 'speed', 'P::a');
assert.equal(_constructions.length, 0);
C.cancelPendingChart('modal-chart');       // openModal(B)
C.initChart('modal-chart', b, true, 'speed', 'P::b');
assert.equal(_constructions.length, 0, 'B must wait for the same vendor load');
globalThis.Chart = _makeChart('vendor');
scripts[0].onload();
scripts[1].onload();
await tick();
await tick();
const chart = S.state.charts['modal-chart'];
assert.ok(chart, 'the replacement build never ran');
assert.equal(_constructions.length, 1, 'exactly one chart may be constructed, not one per owner');
assert.equal(chart._modelId, 'P::b');
assert.equal(chart._buckets[0].tps, 77, 'model A data painted model B canvas');
console.log('pending ownership ok');
""")


def test_pending_build_is_dropped_when_the_loader_settles_after_a_cancel(tmp_path):
    """The cancel can land after the loader promise resolves but before its
    replay microtask runs; the generation rejects the stale entry."""
    _write_adapter_harness(tmp_path)
    _run_node(tmp_path, _ADAPTER_PRELUDE + r"""
const C = await import('./chart.mjs');
const S = await import('./stubs/state.mjs');
const buckets = [
  { timestamp: '2026-01-01T00:00:00.000Z', count: 2, tps: 11 },
  { timestamp: '2026-01-01T00:01:00.000Z', count: 2, tps: 12 },
];
C.initChart('modal-chart', buckets, true, 'speed', 'P::a');
globalThis.Chart = _makeChart('vendor');
scripts[0].onload();
scripts[1].onload();      // resolves; the replay is queued as a microtask
C.cancelPendingChart('modal-chart');
await tick();
await tick();
assert.equal(_constructions.length, 0, 'a build queued before the cancel replayed');
assert.equal(S.state.charts['modal-chart'], undefined);
console.log('late cancel ok');
""")


# ── A5-7 / N2 / N3: a cache failure is a miss, never a rejection or a hang ──
# Regression: `db.transaction()` was created inside the Promise executor, so its
# throw rejected the inner promise and the async function's outer `try/catch`
# never saw it. `init()`'s `Promise.all` then aborted Phase 2. The versionchange
# handler closed the connection but left the memoized `_openPromise` resolved
# with it, so every later cache call rejected for the tab's lifetime, and the
# expired-entry cleanup opened a second transaction with no catch, which could
# leave `cacheGet()` pending forever.

def _write_cache_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "utils.mjs").write_text(
        "export const logs = [];\n"
        "export const logError = (tag, err) => logs.push(['error', String(tag), String(err && err.message || err)]);\n"
        "export const logWarn = (tag, err) => logs.push(['warn', String(tag), String(err && err.message || err)]);\n"
        "export const logTag = (...a) => a.filter(Boolean).join(' ');\n",
        encoding="utf-8",
    )
    src = _read("cache.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "cache.mjs").write_text(src, encoding="utf-8")


_CACHE_PRELUDE = r"""
import assert from 'node:assert/strict';
const store = new Map();
const dbs = [];
let opens = 0;
globalThis.__failAllTx = false;
globalThis.__failWriteTx = false;
function makeDB() {
  const db = {
    closed: false, onversionchange: null,
    objectStoreNames: { contains: () => true },
    close() { db.closed = true; },
    transaction(name, mode) {
      if (globalThis.__failAllTx) throw new Error('The database connection is closing.');
      if (mode === 'readwrite' && globalThis.__failWriteTx) throw new Error('The database connection is closing.');
      const tx = {
        error: null, oncomplete: null, onerror: null, onabort: null,
        objectStore() {
          return {
            get(k) {
              const req = { result: undefined, error: null };
              setImmediate(() => { req.result = store.get(k); if (req.onsuccess) req.onsuccess(); });
              return req;
            },
            put(v) {
              store.set(v.key, v);
              setImmediate(() => { if (tx.oncomplete) tx.oncomplete(); });
            },
            delete(k) { store.delete(k); },
          };
        },
      };
      return tx;
    },
  };
  dbs.push(db);
  return db;
}
globalThis.indexedDB = {
  open() {
    opens++;
    const req = { result: null, error: null, onsuccess: null, onupgradeneeded: null, onerror: null, onblocked: null };
    setImmediate(() => { req.result = makeDB(); if (req.onsuccess) req.onsuccess({ target: req }); });
    return req;
  },
};
const withTimeout = (promise, ms, label) => Promise.race([
  promise,
  new Promise((_, reject) => setTimeout(() => reject(new Error(label + ' hung for ' + ms + 'ms')), ms)),
]);
"""


def test_cache_transaction_throws_resolves_as_a_miss(tmp_path):
    """The executor hole: a closing connection must become a logged miss."""
    _write_cache_harness(tmp_path)
    _run_node(tmp_path, _CACHE_PRELUDE + r"""
const C = await import('./cache.mjs');
const U = await import('./stubs/utils.mjs');
store.set('k', { key: 'k', data: { n: 1 }, expires: null });
assert.deepEqual(await withTimeout(C.cacheGet('k'), 1000, 'cacheGet'), { n: 1 });

globalThis.__failAllTx = true;
assert.equal(await withTimeout(C.cacheGet('k'), 1000, 'cacheGet(closed)'), null,
  'a throwing transaction rejected cacheGet');
await withTimeout(C.cacheSet('k2', { n: 2 }), 1000, 'cacheSet(closed)');
assert.ok(U.logs.some(l => l[0] === 'error' && l[1].includes('Get')),
  'the closed-connection get was not logged: ' + JSON.stringify(U.logs));
assert.ok(U.logs.some(l => l[0] === 'error' && l[1].includes('Set')),
  'the closed-connection set was not logged');

// The failed set wrote nothing.
globalThis.__failAllTx = false;
assert.equal(await withTimeout(C.cacheGet('k2'), 1000, 'cacheGet(k2)'), null,
  'a failed set stored data');
assert.equal(store.has('k2'), false);
console.log('cache miss ok');
""")


def test_cache_reopens_after_a_versionchange(tmp_path):
    """N2: the memoized promise resolved with the closed connection, so the
    tab's cache was dead until reload (`reopenAttempts: 0`)."""
    _write_cache_harness(tmp_path)
    _run_node(tmp_path, _CACHE_PRELUDE + r"""
const C = await import('./cache.mjs');
const U = await import('./stubs/utils.mjs');
store.set('k', { key: 'k', data: { n: 1 }, expires: null });
assert.deepEqual(await withTimeout(C.cacheGet('k'), 1000, 'first get'), { n: 1 });
assert.equal(opens, 1);

// A second tab bumps the version: this connection is released.
dbs[0].onversionchange();
assert.equal(dbs[0].closed, true, 'the versionchange connection was not closed');
const reopenedBefore = opens;
assert.deepEqual(await withTimeout(C.cacheGet('k'), 1000, 'post-versionchange get'), { n: 1 },
  'the cache never recovered after a versionchange');
assert.ok(opens > reopenedBefore, 'no reopen was attempted: the closed connection stayed memoized');
await withTimeout(C.cacheSet('k3', { n: 3 }), 1000, 'post-versionchange set');
assert.deepEqual(await withTimeout(C.cacheGet('k3'), 1000, 'post-versionchange get k3'), { n: 3 });
assert.ok(U.logs.some(l => l[0] === 'warn' && l[1].includes('VersionChange')),
  'the versionchange close was not logged');
console.log('cache reopen ok');
""")


def test_cache_expired_entry_cleanup_cannot_hang_the_read(tmp_path):
    """N3: the cleanup transaction inside `req.onsuccess` had no catch, so a
    closing connection left `cacheGet()` pending forever."""
    _write_cache_harness(tmp_path)
    _run_node(tmp_path, _CACHE_PRELUDE + r"""
const C = await import('./cache.mjs');
const U = await import('./stubs/utils.mjs');
store.set('expired', { key: 'expired', data: { n: 1 }, expires: Date.now() - 1000 });
globalThis.__failWriteTx = true;
const value = await withTimeout(C.cacheGet('expired'), 1000, 'expired read');
assert.equal(value, null, 'an expired entry must read as a miss');
assert.ok(U.logs.some(l => l[0] === 'warn' && l[1].includes('ExpiryDelete')),
  'the failed expiry cleanup was not logged: ' + JSON.stringify(U.logs));
console.log('cache expiry ok');
""")


# ── A5-2: a runtime auto-archive reaches a WS-connected page ───────────────
# Regression: `apply_auto_archive` persisted the flag and invalidated caches but
# broadcast nothing. With the socket connected the 30 s metrics poll returns
# early, and the 5 min bucket refresh copied only `card_buckets`, so the card
# stayed Offline, the fleet/provider counts kept the error, and the Archived
# filter stayed empty until a reload. Manual archives already reach clients
# through `config_updated`; the runtime one needs its own event.

_A5_2_STUBS = {
    "format.mjs": _STATUS_DOT_STUB,
    "api.mjs": """
export const api = async () => null;
export function fetchProviderMetrics(...a) { return globalThis.__fetchProviderMetrics(...a); }
export const fetchModelInfoCapabilities = async () => null;
export function recoverBackend() { globalThis.__recovered = true; }
export const probeBackend = async () => false;
export const probeLiveness = async () => false;
export function trackFail() { globalThis.__tracked = true; }
// Every collection fetch in these contracts asks for the whole provider list,
// so the request-shape owner answers 'full'; the real rule is exercised by
// test_a_partial_metrics_poll_never_recomputes_an_unasked_provider.
export const requestedMetricsScope = () => 'full';
export function setBackendUIHook() {}
""",
    "dom.mjs": """
import { state } from '../state.mjs';
export const refreshModelList = async () => globalThis.__refreshModelList ? globalThis.__refreshModelList() : null;
export const renderSchedule = () => {};
export const buildProviderSections = () => { globalThis.__buildCalls = (globalThis.__buildCalls || 0) + 1; };
export const modelKeys = () => new Set(state.models.map(m => m.id));
export const mergeModelInfo = () => true;
export const setRegistryLoad = () => {};
export const beginCapsRefresh = () => 1;
export const updateFleetSummary = () => {};
""",
    "help.mjs": "export const renderHelpLegends = () => {};\n",
    "notifications.mjs": """
export const handleNotification = () => {};
export const refreshNotifHistory = () => {};
export const syncNotifSettingsUI = () => {};
""",
    "prefs.mjs": "export const syncWSPrefs = () => {};\n",
    "frame.mjs": "export const scheduleUI = (d) => { (globalThis.__scheduled ||= []).push(d); };\n",
    "chart.mjs": "export const clearModelChartCache = () => {};\nexport const getCardView = () => 'speed';\n",
    "filter.mjs": """
export const refreshScoreRanges = () => {};
export const invalidateFilterCache = () => { globalThis.__filterInvalidations = (globalThis.__filterInvalidations || 0) + 1; };
""",
    "cache.mjs": "export const cacheSet = () => {};\n",
}


def _write_archive_ws_harness(tmp_path: Path) -> None:
    """Real state.js + real ws.js; only the transport-adjacent leaves are stubbed."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _A5_2_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    (stubs / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    state_src = _read("state.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "state.mjs").write_text(state_src, encoding="utf-8")
    src = _read("ws.js")
    src = src.replace("'./state.js'", "'./state.mjs'")
    for target in ("utils", "format", "api", "dom", "help", "notifications", "prefs", "frame", "chart", "filter", "cache"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "ws.mjs").write_text(src, encoding="utf-8")


_A5_2_PRELUDE = r"""
import assert from 'node:assert/strict';
const logs = [];
console.debug = (...a) => logs.push(a.map(String).join(' '));
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};
globalThis.location = { protocol: 'https:', host: 'stats.example' };
const sockets = [];
globalThis.WebSocket = class {
  constructor(url) { this.url = url; sockets.push(this); }
  close() {}
};
globalThis.document = { addEventListener() {}, getElementById: () => null };
globalThis.window = {
  innerWidth: 1280, __APP_NAME__: 'test', __LOG_LEVEL__: 0,
  addEventListener() {}, removeEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {} }),
};
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const tick = () => new Promise(r => setImmediate(r));
"""


def test_archive_event_projects_both_owners_and_the_provider_summary(tmp_path):
    """One projection: registry entry, metrics status/degradation, counts,
    Archived filter, and a truthful zero-live provider header."""
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});
const send = (msg) => ws.onmessage({ data: JSON.stringify(msg) });

const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
const b = { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' };
S.state.models = [a, b];
S.state._modelMap = { 'P::a': a, 'P::b': b };
S.state.metrics = {
  'P::a': { status: 'error', degraded_source: 'benchmark', degraded_since: 10,
            tps_degraded_since: 11, ttft_degraded_since: 12, testing: true, testing_type: 'benchmark',
            // A retained degraded benchmark and the off-card status surfaces.
            // The archive projection must strip the presentation group while
            // keeping the numeric measurements the modal reads.
            last_test: { tps: 120.6, success: true, available: true,
                         degraded: true, degraded_reason: 'critical_tier',
                         critical_metrics: ['tps'] },
            health_error: 'HTTP 429', retry_attempt: 1, retry_total: 2 },
  'P::b': { status: 'online' },
};
S.state.providerSummaries = { P: {
  counts: { online: 1, degraded: 0, error: 1, testing: 1 }, total: 2,
  scores: { consistency: 1 }, trends: {}, since_ts: 1,
} };
S.recalcCounts();
assert.deepEqual(S.state._counts, { online: 1, degraded: 0, error: 1, testing: 1 });
// A partial archive confirms its derived counts with the server; this harness
// owns no transport, so the stub answers nothing.
globalThis.__fetchProviderMetrics = async () => null;

send({ type: 'archive', models: { 'P::a': 'auto' } });
assert.equal(a.archived, true, 'the registry entry did not learn it was archived');
assert.equal(a.archived_by, 'auto');
const m = S.state.metrics['P::a'];
assert.equal(m.archived, true);
assert.equal(m.status, 'unknown', 'the metrics object still reported a live status');
assert.equal(m.testing, false, 'an archived model still reported a running test');
for (const f of ['degraded_source', 'degraded_since', 'tps_degraded_since', 'ttft_degraded_since']) {
  assert.equal(f in m, false, f + ' survived the archived projection');
}
// R4-1: an archived card has no degradation presentation, but the modal still
// owns every retained number.
assert.equal(m.last_test.tps, 120.6, 'the archived projection dropped a retained measurement');
for (const f of ['degraded', 'degraded_reason', 'critical_metrics']) {
  assert.equal(f in m.last_test, false, f + ' survived the archived last_test projection');
}
for (const f of ['health_error', 'retry_attempt', 'retry_total']) {
  assert.equal(f in m, false, f + ' survived the archived current-status projection');
}
assert.deepEqual(S.state._counts, { online: 1, degraded: 0, error: 0, testing: 0 },
  'the fleet counts still include the archived model');
assert.equal(S.state.providerSummaries.P.total, 1);
assert.ok(globalThis.__filterInvalidations >= 1, 'the Archived filter cache was not invalidated');
assert.ok(globalThis.__scheduled.some(d => (d.models || []).includes('P::a')),
  'no UI refresh was scheduled for the archived model');

// Archiving the last live model must zero the provider header, not keep its
// last live counts: the server omits such a provider entirely.
send({ type: 'archive', models: { 'P::b': 'auto' } });
assert.deepEqual(S.state.providerSummaries.P.counts, { online: 0, degraded: 0, error: 0, testing: 0 });
assert.equal(S.state.providerSummaries.P.total, 0, 'an all-archived provider kept a live total');
assert.equal('scores' in S.state.providerSummaries.P, false);
assert.equal('trends' in S.state.providerSummaries.P, false);

// Batched results carry the same fields as single results.
const c = { id: 'P::c', provider: 'P', model_id: 'c', name: 'C' };
S.state.models.push(c);
S.state._modelMap['P::c'] = c;
S.state.metrics['P::c'] = { status: 'online' };
send({ type: 'result_batch', results: { 'P::c': {
  record: { test_type: 'benchmark', available: true, success: true, timestamp: '2026-01-01T00:00:00.000Z',
            tps: 88.8, degraded: true, degraded_reason: 'critical_tier', critical_metrics: ['tps'] },
  uptime_pct: 99, test_type: 'benchmark', status: 'unknown', archived: true, archived_by: 'auto',
} } });
assert.equal(c.archived, true, 'the batch reconstruction dropped archived');
assert.equal(c.archived_by, 'auto');
assert.equal(S.state.metrics['P::c'].status, 'unknown');
assert.equal(S.state.metrics['P::c'].last_test.tps, 88.8,
  'the batch projection dropped a retained measurement');
for (const f of ['degraded', 'degraded_reason', 'critical_metrics']) {
  assert.equal(f in S.state.metrics['P::c'].last_test, false,
    'result_batch kept last_test.' + f + ' on an archived card');
}

// A single archived result does too.
delete c.archived; delete c.archived_by;
S.state.metrics['P::c'] = { status: 'online' };
send({ type: 'result', model: 'P::c', test_type: 'benchmark', status: 'unknown',
  archived: true, archived_by: 'manual',
  record: { test_type: 'benchmark', available: true, success: true, timestamp: '2026-01-01T00:00:01.000Z',
            tps: 77.7, degraded: true, degraded_reason: 'critical_tier', critical_metrics: ['tps'] } });
assert.equal(c.archived_by, 'manual');
assert.equal(S.state.metrics['P::c'].status, 'unknown');
assert.equal(S.state.metrics['P::c'].last_test.tps, 77.7,
  'the single-result projection dropped a retained measurement');
for (const f of ['degraded', 'degraded_reason', 'critical_metrics']) {
  assert.equal(f in S.state.metrics['P::c'].last_test, false,
    'an archived result kept last_test.' + f + ' on the card');
}
// The history payload is the raw record, never the card projection.
const archivedModal = globalThis.__scheduled
  .map(d => d.modal).filter(m => m && m.modelId === 'P::c').pop();
assert.ok(archivedModal, 'the archived result scheduled no modal payload');
assert.equal(archivedModal.record.degraded, true, 'the history record lost its degraded flag');

// A later envelope that omits archived/archived_by must keep the source and
// project the record anyway: the registry already knows the model is archived.
send({ type: 'result', model: 'P::c', test_type: 'benchmark', status: 'unknown',
  record: { test_type: 'benchmark', available: true, success: true, timestamp: '2026-01-01T00:00:02.000Z',
            tps: 66.6, degraded: true, degraded_reason: 'critical_tier', critical_metrics: ['tps'] } });
assert.equal(c.archived_by, 'manual', 'a source-less replay erased the archive source');
assert.equal('degraded' in S.state.metrics['P::c'].last_test, false,
  'an in-flight archived result re-armed the degraded card');

// A live model keeps its degraded presentation.
const e = { id: 'P::e', provider: 'P', model_id: 'e', name: 'E' };
S.state.models.push(e);
S.state._modelMap['P::e'] = e;
S.state.metrics['P::e'] = { status: 'online' };
send({ type: 'result', model: 'P::e', test_type: 'benchmark', status: 'degraded',
  record: { test_type: 'benchmark', available: true, success: true, timestamp: '2026-01-01T00:00:03.000Z',
            tps: 55.5, degraded: true, degraded_reason: 'critical_tier', critical_metrics: ['tps'] } });
assert.equal(S.state.metrics['P::e'].last_test.degraded, true,
  'the live degraded presentation was stripped');

// The 5 min bucket refresh is the only collection fetch a WS page makes: a
// bucket-only copy left the card archived-invisible, so it reconciles too.
const d = { id: 'P::d', provider: 'P', model_id: 'd', name: 'D' };
S.state.models.push(d);
S.state._modelMap['P::d'] = d;
S.state.providerOrder = ['P'];
S.state.metrics['P::d'] = { status: 'error', degraded_source: 'health', degraded_since: 5 };
globalThis.__fetchProviderMetrics = async () => ({
  'P::d': { archived: true, archived_by: 'auto', card_buckets: { speed: [] } },
});
W.refreshCardBuckets(true);
await tick();
assert.equal(d.archived, true, 'the bucket refresh did not reconcile archived state');
assert.equal(S.state.metrics['P::d'].status, 'unknown');
assert.equal('degraded_since' in S.state.metrics['P::d'], false);
console.log('archive ws projection ok');
""")


def test_a_partial_archive_reconciles_the_server_provider_summary(tmp_path):
    """R2-4-02: the server omits an archived model from its provider summary.

    A runtime auto-archive carries no replacement summary, and the 30 s metrics
    poll is skipped while the socket is live, so a server-sent header kept
    counting the archived model (reproduced: total stayed 2 after one of two
    models was archived) and kept its pre-archive score medians. The archive
    event now reconciles the exact counts locally and confirms the medians with
    one targeted, partial-scoped fetch for the affected providers.
    """
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});
const send = (msg) => ws.onmessage({ data: JSON.stringify(msg) });

const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });
const model = (p, n) => ({ id: `${p}::${n}`, provider: p, model_id: n, name: n });
const pa = model('P', 'a'), pb = model('P', 'b'), pe = model('P', 'e');
const qc = model('Q', 'c'), qd = model('Q', 'd');
S.state.models = [pa, pb, pe, qc, qd];
S.state._modelMap = Object.fromEntries(S.state.models.map(e => [e.id, e]));
S.state.providerOrder = ['P', 'Q'];

// The server's last full payload. `gone` lists the models whose canonical
// projection is archived: the server withholds their live status.
const poll = ({ p, pOnline, pDegraded, q, qOnline, qDegraded, gone = [] } = {}) => {
  const archived = Object.fromEntries(gone.map(k => [k, { archived: true, archived_by: 'auto', status: 'unknown' }]));
  return {
    providers: {
      P: { counts: counts({ online: pOnline, degraded: pDegraded }), total: p,
           scores: { consistency: 70, speed: 60 }, trends: { consistency_score: { direction: 'stable', change: 0.5 } }, since_ts: 100 },
      Q: { counts: counts({ online: qOnline, degraded: qDegraded }), total: q,
           scores: { consistency: 50 }, trends: {}, since_ts: 100 },
    },
    'P::a': { status: 'online' }, 'P::b': { status: 'degraded' }, 'P::e': { status: 'online' },
    'Q::c': { status: 'online' }, 'Q::d': { status: 'degraded' },
    ...archived,
  };
};
S.setMetrics(poll({ p: 3, pOnline: 2, pDegraded: 1, q: 2, qOnline: 1, qDegraded: 1 }));
assert.equal(S.state.providerSummaries.P.total, 3);
assert.ok(S.state.providerSummaries.P.scores);

const fetches = [];
const responses = [
  { providers: { P: { counts: counts({ online: 1, degraded: 1 }), total: 2, scores: { consistency: 75 } } } },
  { providers: { P: { counts: counts({ online: 1 }), total: 1, scores: { consistency: 76 } },
                 Q: { counts: counts({ degraded: 1 }), total: 1, scores: { consistency: 51 } } } },
];
globalThis.__fetchProviderMetrics = async (names, options) => {
  fetches.push({ names, options });
  return responses.shift();
};

// One archive in a three-model provider: the header must be truthful
// immediately, before the confirming fetch resolves.
send({ type: 'archive', models: { 'P::a': 'auto' } });
assert.equal(S.state.providerSummaries.P.total, 2,
  'the provider header still counted the archived model');
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1, degraded: 1 }),
  'the archived model kept its live status bucket');
assert.equal('scores' in S.state.providerSummaries.P, false,
  'the pre-archive score medians survived (the server excludes archived models)');
assert.equal('trends' in S.state.providerSummaries.P, false);
assert.equal(S.state.providerSummaries.Q.total, 2, 'an unaffected provider was rewritten');

await tick();
await tick();
assert.equal(fetches.length, 1, 'a partial archive did not confirm with exactly one fetch');
assert.deepEqual(fetches[0].names, ['P'], 'the confirming fetch asked for the wrong providers');
assert.equal(fetches[0].options.cardBuckets, true);
assert.deepEqual(S.state.providerSummaries.P.scores, { consistency: 75 },
  'the confirming fetch medians were not applied');
assert.ok(S.state._serverProviderSummaries.has('Q'),
  'the targeted, partial fetch withdrew another provider server ownership');

// A later full poll agrees with what the page derived.
S.setMetrics(poll({ p: 2, pOnline: 1, pDegraded: 1, q: 2, qOnline: 1, qDegraded: 1, gone: ['P::a'] }));
assert.equal(S.state.providerSummaries.P.total, 2);
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1, degraded: 1 }));

// A batch archive that leaves a live sibling in both providers reconciles both
// and confirms them with one fetch, never one per key.
fetches.length = 0;
send({ type: 'archive', models: { 'P::b': 'auto', 'Q::c': 'auto' } });
assert.equal(S.state.providerSummaries.P.total, 1, 'P still counted its archived second model');
assert.equal(S.state.providerSummaries.Q.total, 1, 'Q still counted its archived model');
assert.deepEqual(S.state.providerSummaries.Q.counts, counts({ degraded: 1 }));
await tick();
await tick();
assert.equal(fetches.length, 1, 'a batch archive fetched once per provider instead of once');
assert.deepEqual([...fetches[0].names].sort(), ['P', 'Q']);
assert.deepEqual(S.state.providerSummaries.Q.scores, { consistency: 51 });

// An all-archived provider keeps the zero-live projection and its fast path
// stays network-free: the server would omit it exactly as recalcCounts does.
fetches.length = 0;
send({ type: 'archive', models: { 'Q::d': 'auto' } });
assert.equal(S.state.providerSummaries.Q.total, 0);
assert.deepEqual(S.state.providerSummaries.Q.counts, counts({}));
assert.equal('scores' in S.state.providerSummaries.Q, false);
assert.equal(S.state._serverProviderSummaries.has('Q'), false,
  'an all-archived provider stayed server-owned');
await tick();
await tick();
assert.equal(fetches.length, 0, 'an all-archived batch still fetched metrics');
console.log('partial archive summary ok');
""")


def test_reconcile_archived_summaries_is_symmetric(tmp_path):
    """R2-4-02 follow-up: the reconcile only subtracted.

    `archived: false` in models.yaml reaches the page through /api/providers ->
    applyProvidersData -> adoptRegistryArchives, whose projection contains
    `false` — and `reconcileArchivedSummaries` skipped it, so the header kept
    the pre-unarchive total (reproduced: total stayed 1 while the provider had
    two live models) whenever the follow-up metrics fetch failed. An unarchive
    adds exactly `total` by one and moves no status bucket: the server's
    `compute_provider_summaries` sums online/degraded/error only, and a model
    that was archived has no live status. The transition guard keeps repeats
    from counting twice, so archive -> unarchive -> archive cannot drift.
    """
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    src = _read("state.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "state.mjs").write_text(src, encoding="utf-8")
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const S = await import('./state.mjs');
const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });

const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
const b = { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' };
S.state.models = [a, b];
S.state._modelMap = { 'P::a': a, 'P::b': b };
S.state.providerOrder = ['P'];
S.state.metrics = { 'P::a': { status: 'online' }, 'P::b': { status: 'degraded' } };
S.setMetrics({ providers: { P: { counts: counts({ online: 1, degraded: 1 }), total: 2,
  scores: { consistency: 70 }, trends: { consistency_score: { direction: 'stable', change: 1 } }, since_ts: 100 } } });

// The two owners in the order the socket uses them.
const apply = (projection) => {
  const providers = S.reconcileArchivedSummaries(projection);
  S.applyArchivedProjection(projection);
  return providers;
};
const ps = () => S.state.providerSummaries.P;

// Archive: the model's own bucket, its testing slot and the total go; the
// medians are dropped (the server excludes it, so they are no longer true).
assert.deepEqual(apply({ 'P::a': 'auto' }), ['P']);
assert.equal(ps().total, 1);
assert.deepEqual(ps().counts, counts({ degraded: 1 }));
assert.equal('scores' in ps(), false);
assert.equal('trends' in ps(), false);
assert.equal('since_ts' in ps(), false);

// A repeat of the same archive is a no-op, not a second subtraction.
apply({ 'P::a': 'auto' });
assert.equal(ps().total, 1, 'a repeated archive subtracted twice');
assert.deepEqual(ps().counts, counts({ degraded: 1 }));

// Unarchive: the total gains the model back, no status bucket moves (an
// archived model is in none of online/degraded/error until a poll says so).
apply({ 'P::a': false });
assert.equal(ps().total, 2, 'a manual unarchive left the header one model short');
assert.deepEqual(ps().counts, counts({ degraded: 1 }), 'an unarchive moved a status bucket');

// A repeat of the same unarchive is a no-op, not a second addition.
apply({ 'P::a': false });
assert.equal(ps().total, 2, 'a repeated unarchive added twice');

// Round trip: no drift.
apply({ 'P::a': 'auto' });
assert.equal(ps().total, 1, 'the archive after an unarchive did not subtract');
apply({ 'P::a': false });
assert.equal(ps().total, 2, 'the second unarchive did not add');
apply({ 'P::a': 'auto' });
assert.equal(ps().total, 1, 'archive -> unarchive -> archive drifted');

// A batch archives one model and unarchives the other in one pass: the total
// nets out, each model counted exactly once.
apply({ 'P::a': false, 'P::b': 'auto' });
assert.equal(ps().total, 1, 'a mixed batch did not net out');
assert.deepEqual(ps().counts, counts({}), 'a mixed batch moved the wrong bucket');

// All-archived zero projection, then an unarchive from it: one live model, not
// zero (the server would count it in total and in no status bucket).
apply({ 'P::a': 'auto' });
assert.equal(ps().total, 0, 'the all-archived provider kept a live total');
assert.deepEqual(ps().counts, counts({}));
apply({ 'P::b': false });
assert.equal(ps().total, 1, 'an unarchive from the zero projection kept the header at zero');
assert.deepEqual(ps().counts, counts({}));
console.log('symmetric archive reconcile ok');
""")


def test_archive_unarchive_refreshes_metrics_once_per_message(tmp_path):
    """An unarchive broadcast (`false`) must fetch the server's current status
    exactly once and gain the model back in the header immediately; a partial
    archive confirms its exact local counts once. One fetch per message, never
    per key."""
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});
const send = (msg) => ws.onmessage({ data: JSON.stringify(msg) });

const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A', archived: true, archived_by: 'auto' };
const b = { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' };
S.state.models = [a, b];
S.state._modelMap = { 'P::a': a, 'P::b': b };
S.state.providerOrder = ['P'];
S.state.metrics = {
  'P::a': { archived: true, archived_by: 'auto', status: 'unknown', data_start_epoch: 1 },
  'P::b': { status: 'online' },
};
// The server's last payload counted only the live model.
S.setMetrics({ providers: { P: { counts: counts({ online: 1 }), total: 1, scores: { consistency: 40 }, trends: {}, since_ts: 100 } } });
assert.equal(S.state.providerSummaries.P.total, 1);

const responses = [
  { providers: { P: { counts: counts({ online: 1 }), total: 2, scores: { consistency: 45 } } },
    'P::a': { status: 'online', data_start_epoch: 1, last_benchmark_epoch: 200,
              last_test: { tps: 42, success: true, available: true } } },
  { providers: { P: { counts: counts({ online: 1 }), total: 1, scores: { consistency: 50 } } } },
  { providers: { P: { counts: counts({ online: 1 }), total: 1 } } },
];
let fetches = 0;
globalThis.__fetchProviderMetrics = async () => {
  fetches++;
  return responses.shift();
};

const scheduled = () => globalThis.__scheduled || [];
let before = scheduled().length;
send({ type: 'archive', models: { 'P::a': false } });
// Immediately, before the fetch resolves: the header gains the model back (the
// server's total counts every live model) and no status bucket moves, because an
// archived model is in none of online/degraded/error. The medians cannot be
// recomputed locally, so they are gone until the fetch answers.
assert.equal(S.state.providerSummaries.P.total, 2,
  'a manual unarchive left the provider header one model short');
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1 }),
  'an unarchive moved a status bucket it cannot know');
assert.equal('scores' in S.state.providerSummaries.P, false,
  'the pre-unarchive medians survived');
await tick();
await tick();
assert.equal(fetches, 1, 'an unarchive did not fetch the server metrics exactly once');
assert.equal(S.state.providerSummaries.P.total, 2, 'the confirming fetch disagreed with the local total');
assert.deepEqual(S.state.providerSummaries.P.scores, { consistency: 45 },
  'the confirming fetch medians were not applied');
assert.equal(S.state.metrics['P::a'].status, 'online',
  'the card kept the archived "unknown" projection after the unarchive');
assert.equal(a.archived, undefined, 'the registry entry stayed archived');
assert.equal(scheduled().length, before + 1, 'the unarchive did not schedule UI');

// A partial archive (a live sibling remains) reconciles exactly, then confirms
// once: two renders (the exact one and the server's) for one message.
before = scheduled().length;
send({ type: 'archive', models: { 'P::b': 'auto' } });
assert.equal(S.state.providerSummaries.P.total, 1, 'the partial archive kept a stale total');
await tick();
await tick();
assert.equal(fetches, 2, 'a partial archive did not confirm exactly once');
assert.equal(S.state.providerSummaries.P.total, 1);
assert.deepEqual(S.state.providerSummaries.P.scores, { consistency: 50 });
assert.equal(scheduled().length, before + 2, 'a partial archive scheduled the wrong number of passes');

before = scheduled().length;
send({ type: 'archive', models: { 'P::a': false, 'P::b': 'auto' } });
await tick();
await tick();
assert.equal(fetches, 3, 'a mixed message must fetch once, not once per key');
assert.equal(scheduled().length, before + 1, 'a mixed message scheduled more than one UI pass');
assert.ok(scheduled().pop().models.includes('P::a'), 'the unarchived model was not in the UI payload');
console.log('unarchive refresh ok');
""")


def test_ws_drops_unregistered_models_and_syncs_the_registry(tmp_path):
    """The socket must not fabricate a metrics slot for a model the HTTP
    registry does not contain, and a reconnect (or unknown message) must heal a
    registry that changed while the socket was down."""
    _write_archive_ws_harness(tmp_path)
    _run_node(tmp_path, _A5_2_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});
const send = (msg) => ws.onmessage({ data: JSON.stringify(msg) });

const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
S.state.models = [a];
S.state._modelMap = { 'P::a': a };
S.state.providerOrder = ['P'];
S.state.metrics = { 'P::a': { status: 'online' } };
S.state.providerSummaries = { P: { counts: { online: 1, degraded: 0, error: 0, testing: 0 }, total: 1 } };
S.recalcCounts();

const timers = [];
globalThis.setTimeout = (fn) => { timers.push(fn); return timers.length; };
timers.length = 0;
const result = (key) => ({ type: 'result', model: key, status: 'online', uptime_pct: 99,
  record: { available: true, success: true, timestamp: '2026-01-01T00:00:00.000Z' } });

send(result('P::ghost'));
send({ type: 'testing', model: 'P::ghost', testing: true });
send({ type: 'audit_result', model: 'P::ghost', result: { ts_epoch: 1 } });
send({ type: 'probe_result', model: 'P::ghost', result: { ts_epoch: 1 } });
send({ type: 'result_batch', results: { 'P::ghost': result('P::ghost') } });
assert.equal('P::ghost' in S.state.metrics, false, 'an unknown model fabricated a metrics slot');
assert.deepEqual(S.state._counts, { online: 1, degraded: 0, error: 0, testing: 0 });
assert.equal(timers.length, 1, 'unknown models must schedule exactly one debounced registry sync');

// A registered model with no metrics yet still gets the result (gating is on
// membership, not on a previous poll).
delete S.state.metrics['P::a'];
send(result('P::a'));
assert.equal(S.state.metrics['P::a'].last_test.available, true);

// syncRegistry: unchanged membership rebuilds nothing, changed membership does.
globalThis.__fetchProviderMetrics = async () => ({});
globalThis.__refreshModelList = async () => ({});
let r = await W.syncRegistry();
assert.equal(r.changed, false);
assert.equal(globalThis.__buildCalls || 0, 0, 'unchanged membership rebuilt the sections');

globalThis.__refreshModelList = async () => {
  const b = { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' };
  S.state.models.push(b);
  S.state._modelMap['P::b'] = b;
  return {};
};
r = await W.syncRegistry();
assert.equal(r.changed, true);
assert.equal(globalThis.__buildCalls, 1, 'an added model did not rebuild the sections');

globalThis.__refreshModelList = async () => {
  S.state.models = S.state.models.filter(m => m.id !== 'P::a');
  delete S.state._modelMap['P::a'];
  return {};
};
r = await W.syncRegistry();
assert.equal(r.changed, true);
assert.equal(globalThis.__buildCalls, 2, 'a removed model did not rebuild the sections');
console.log('ws registry sync ok');
""")


def test_auto_archive_broadcasts_one_event_per_persisted_batch(monkeypatch):
    """One event carries every persisted key, not one event per key.

    A per-key broadcast would pass a single-model fixture, so the batch has
    three keys; the deferred case must still announce nothing.
    """
    import asyncio
    import time

    import backend.scheduler as sch
    import backend.state as st
    from backend.metrics import make_cache_entry

    keys = ["P::offline-a", "P::offline-b", "P::offline-c"]
    now = time.time()
    monkeypatch.setattr(st, "model_registry", [
        {"id": key, "provider": "P", "model_id": key.split("::")[1], "name": key}
        for key in keys
    ])
    monkeypatch.setattr(st, "model_cache", {
        key: make_cache_entry(status="error", degraded_since=now - 1000)
        for key in keys
    })
    monkeypatch.setattr(st, "_archived_model_keys", {})
    for name in ("running_tests", "running_health", "running_audit", "running_probe"):
        monkeypatch.setattr(st, name, set())
    monkeypatch.setattr(st.c, "auto_archive_enabled", True, raising=False)
    monkeypatch.setattr(st.c, "auto_archive_offline_duration", 60, raising=False)

    sent = []

    async def fake_broadcast(msg, *args, **kwargs):
        sent.append(msg)

    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_broadcast)

    async def archive_all(batch, source):
        assert source == "auto"
        return set(batch)

    monkeypatch.setattr(sch.db, "archive_models", archive_all)
    asyncio.run(sch.apply_auto_archive())
    events = [m for m in sent if m.get("type") == "archive"]
    assert len(events) == 1, f"expected exactly one archive event, got {events}"
    assert events[0]["models"] == dict.fromkeys(keys, "auto"), (
        "one batch must carry every key and its own source"
    )
    assert sent.count(events[0]) == 1

    # A deferred archive persists nothing, so it announces nothing.
    monkeypatch.setattr(st, "_archived_model_keys", {})
    sent.clear()

    async def archive_none(keys, source):
        return set()

    monkeypatch.setattr(sch.db, "archive_models", archive_none)
    asyncio.run(sch.apply_auto_archive())
    assert [m for m in sent if m.get("type") == "archive"] == []


# ── A7-06 (frontend half): displayValue never overflows a finite input ──────
# Regression: the rounding path computed `n * 10**dec`, so a finite 1e308 became
# `Infinity` and `displayValue` returned it. That value is not JSON, prints as
# "Infinity", and the backend mirror raises OverflowError for the same input
# (1.8e307 * 10 overflows a double). The guard returns the raw finite value.

_FORMAT_STUBS = {
    "state.mjs": "export const state = { colorThresholds: {} };\n"
        "export function storageGet(key) {\n  try {\n    const store = globalThis.localStorage;\n    return store ? store.getItem(key) : null;\n  } catch (e) { return null; }\n}\nexport function storageSet(key, value) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.setItem(key, String(value));\n    return true;\n  } catch (e) { return false; }\n}\nexport function storageRemove(key) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.removeItem(key);\n    return true;\n  } catch (e) { return false; }\n}\n",
    "utils.mjs": (
        "export const esc = (v) => String(v ?? '');\n"
        "export const plainText = (v) => String(v ?? '').replace(/<[^>]+>/g, ' ').replace(/\\s+/g, ' ').trim();\n"
        "export const fmtSeconds = (s) => String(s);\n"
    ),
}


def _write_format_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _FORMAT_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("format.js")
    for target in ("state", "utils"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "format.mjs").write_text(src, encoding="utf-8")


def test_display_value_returns_a_finite_value_for_finite_extremes(tmp_path):
    _write_format_harness(tmp_path)
    out = _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const F = await import('./format.mjs');

const extremes = [1e308, -1e308, 1.8e307, -1.8e307, 1.7e308, -1.7e308, Infinity, -Infinity, NaN];
const extremeMetrics = ['tps', 'uptime', 'ttft', 'raw_p99_itl_ms'];
const parity = [
  ['ttft', 999.96], ['ttft', 999.6], ['ttft', 4996.0], ['ttft', 2999.6],
  ['ttft', 0.0], ['ttft', -1.0],
  ['tps', 29.97], ['tps', 29.9], ['tps', 99.96], ['tps', 0.0], ['tps', -0.4],
  ['raw_p99_itl_ms', 0.02], ['raw_p99_itl_ms', 0.4], ['raw_p99_itl_ms', 0.999],
  ['raw_p99_itl_ms', 999.96], ['raw_p99_itl_ms', -0.5],
  ['stall_count', 2.5], ['stall_count', -0.4],
  ['chunk_token_ratio', 1.45], ['effective_itl_tail_ratio', 2.05],
];
const rows = [];
const run = (metric, value) => {
  let first;
  assert.doesNotThrow(() => { first = F.displayValue(metric, value); }, metric + ' ' + value + ' threw');
  const second = F.displayValue(metric, value);
  assert.equal(String(first), String(second), 'displayValue is not stable for ' + metric + ' ' + value);
  assert.notEqual(typeof first, 'undefined', 'displayValue returned undefined');
  // A finite input must stay finite: the old path returned +/-Infinity.
  if (Number.isFinite(value)) {
    assert.ok(Number.isFinite(first), 'finite ' + value + ' became ' + first);
  }
  const row = { metric, input: String(value), shown: String(first), type: typeof first };
  rows.push(row);
  return first;
};
for (const metric of extremeMetrics) for (const v of extremes) run(metric, v);
for (const [metric, value] of parity) run(metric, value);
for (const metric of extremeMetrics) {
  assert.equal(Number(run(metric, 1e308)), 1e308, metric + ' lost a finite 1e308');
  assert.equal(Number(run(metric, -1e308)), -1e308, metric + ' lost a finite -1e308');
  assert.equal(Number(run(metric, 1.8e307)), 1.8e307, metric + ' lost a finite 1.8e307');
  assert.equal(Number(run(metric, -1.8e307)), -1.8e307, metric + ' lost a finite -1.8e307');
  assert.equal(Number(run(metric, 1.7e308)), 1.7e308, metric + ' lost a finite 1.7e308');
  assert.equal(Number(run(metric, -1.7e308)), -1.7e308, metric + ' lost a finite -1.7e308');
}
console.log('DISPLAY_EXTREMES ' + JSON.stringify(rows));
""")
    marker = next(ln for ln in out.splitlines() if ln.startswith("DISPLAY_EXTREMES "))
    rows = json.loads(marker[len("DISPLAY_EXTREMES "):])
    # The recorded contract the backend mirror must agree with.
    by_input = {(r["metric"], r["input"]): r["shown"] for r in rows}
    for metric in ("tps", "uptime", "ttft", "raw_p99_itl_ms"):
        assert by_input[(metric, "1e+308")] == "1e+308"
        assert by_input[(metric, "-1e+308")] == "-1e+308"
        assert by_input[(metric, "1.8e+307")] == "1.8e+307"
        assert by_input[(metric, "1.7e+308")] == "1.7e+308"
    # Non-finite inputs keep the pre-existing pass-through, which stringifies.
    assert by_input[("tps", "Infinity")] == "Infinity"
    assert by_input[("tps", "-Infinity")] == "-Infinity"
    assert by_input[("tps", "NaN")] == "NaN"


# ── M2: the latency formatter is total, like its sibling printers ───────────
# Regression: `_fmtMs` tested `v < 1000` after `displayValue`, so a NaN fell
# into the seconds branch ("NaNs") and a negative value reached `_fmtMsNumber`
# ("--") with the unit still appended ("--ms"). The axis
# (`fmtMsCompactPlain`), the tooltip and `_fmtMsNumber` print a bare `--`.
# Server validation keeps these out of the JSON, so this is the formatter's own
# contract rather than a reachable payload.


def test_ms_formatter_is_total_for_unusable_input(tmp_path):
    _write_format_harness(tmp_path)
    out = _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const F = await import('./format.mjs');

for (const [fn, value] of [['fmtLatency', NaN], ['fmtLatency', -5], ['fmtLatency', 'oops'],
  ['fmtTTFT', NaN], ['fmtTTFT', -1]]) {
  const got = F[fn](value);
  assert.equal(got, '--', fn + '(' + String(value) + ') printed ' + JSON.stringify(got));
}

// The finite boundaries keep the established unit decision: displayValue's
// 0.1 ms clamp stays below 1000 ("999.9ms"), and 4996 keeps four decimals so
// the token cannot disagree with the tier colour read from 4996.
assert.equal(F.fmtLatency(999.96), '999.9ms');
assert.equal(F.fmtLatency(4996), '4.996s');
assert.equal(F.fmtLatency(0), '0ms');
assert.equal(F.fmtLatency(1000), '1.00s');

// S5-2: the compact accordion value must stay within five characters while
// the exact one-decimal value remains in the visually hidden label/detail.
for (const [value, expected] of [
  [null, '--'], [NaN, '--'], [-5, '--'], [0, '0ms'],
  [592.3, '592ms'], [999.4, '999ms'], [999.5, '1.00s'], [1000, '1.00s'],
  [4996, '5.00s'], [9994, '9.99s'], [9995, '10s'],
]) {
  assert.equal(F.fmtLatencyCompact(value), expected,
    'fmtLatencyCompact(' + String(value) + ')');
  assert.ok(F.fmtLatencyCompact(value).length <= 5,
    'compact latency exceeded five characters: ' + F.fmtLatencyCompact(value));
}

// The axis/tooltip printers follow the same rule for the same unusable input.
assert.equal(F.fmtMsCompactPlain(NaN), '--');
assert.equal(F.fmtMsCompact(NaN), '--');
assert.equal(F.fmtMsCompactPlain(-5), '--');
console.log('MS_TOTAL_OK');
""")
    assert "MS_TOTAL_OK" in out


# ── A7-05/08/09: exact populations on the chart payloads ────────────────────

def test_exact_marker_counts_beat_rounded_rates(tmp_path):
    """The published rates are rounded to 3 dp. In a 2,501-final cell one
    failure (1/2501 = 1.0 after rounding) vanished and two degraded finals
    reconstructed as three. The exact integer counts are the unrounded transport."""
    _write_helper_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const H = await import('./chart-helpers.mjs');
const S = await import('./chart-scale.mjs');

const [big] = S._transformModalBuckets([{
  ts: 1000, count: 2501, available_rate: 1.0, degraded_rate: 0.001,
  failure_count: 1, degraded_count: 2,
}]);
assert.equal(big.count, 2501);
assert.equal(big.failure_count, 1, 'the exact failure count was rounded away');
assert.equal(big.degraded_count, 2, 'the exact degraded count was reconstructed from a rate');

// Legacy payload: no integer counts, so the rate reconstruction still applies.
const [legacy] = S._transformModalBuckets([
  { ts: 1000, count: 2501, available_rate: 1.0, degraded_rate: 0.001 },
]);
assert.equal(legacy.failure_count, 0);
assert.equal(legacy.degraded_count, 3);

// Two failures round the published rate to 0.999; the integer is authoritative.
const [two] = S._transformModalBuckets([
  { ts: 1000, count: 2501, available_rate: 0.999, failure_count: 2 },
]);
assert.equal(two.failure_count, 2);

// The card transform shares the same boundary.
const [card] = S._transformCardBuckets([
  { ts: 1000, count: 2501, available_rate: 1.0, failure_count: 1, degraded_count: 2 },
], 'speed');
assert.equal(card.failure_count, 1);
assert.equal(card.degraded_count, 2);
console.log('exact marker counts ok');
""")


def test_scores_bucket_carries_both_populations(tmp_path):
    """The scores view plots C/S from benchmarks and R from every final check.
    `count` stays the benchmark series; the R population travels separately."""
    _write_helper_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const H = await import('./chart-helpers.mjs');
const S = await import('./chart-scale.mjs');

const shared = [{
  ts: 1000, count: 1, available_rate: 1.0, degraded_rate: 0.0,
  failure_count: 0, degraded_count: 0,
}];
const scores = [{
  consistency_score: 90, speed_score: 80, reliability_score: 8.3,
  check_count: 6, check_failure_count: 5, check_degraded_count: 0,
}];
const [card] = S._transformCardBuckets({ shared, scores }, 'scores');
assert.equal(card.count, 1, 'the benchmark series count was overwritten');
assert.equal(card.check_count, 6, 'the all-check population was lost');
assert.equal(card.check_failure_count, 5);
assert.equal(card.check_degraded_count, 0);
assert.equal(card.rs, 8.3);

const [modal] = S._transformModalBuckets([{
  ts: 1000, count: 1, consistency_score: 90, speed_score: 80, reliability_score: 8.3,
  check_count: 6, check_failure_count: 5, check_degraded_count: 0,
}]);
assert.equal(modal.count, 1);
assert.equal(modal.check_count, 6);
assert.equal(modal.check_failure_count, 5);

// The tooltip's population line follows the R population in the scores view.
const chart = {
  canvas: { getBoundingClientRect: () => ({ left: 0, top: 0, right: 0, bottom: 0 }) },
  chartArea: null, _buckets: [modal], _view: 'scores', _bucketed: true,
};
const dataPoint = { dataIndex: 0, chart, dataset: { label: 'Reliability', _metricKey: 'reliability', _bucketKey: 'rs' } };
globalThis.__tip = '';
H.externalTooltip({
  chart,
  tooltip: {
    opacity: 1, caretX: 1, caretY: 1, title: [],
    body: [{ lines: ['Reliability'] }], labelColors: [{ borderColor: '#0f0' }],
    dataPoints: [dataPoint],
  },
});
assert.ok(globalThis.__tip.includes('6 checks in period'),
  'the scores tooltip did not describe the check population: ' + globalThis.__tip);
assert.ok(!globalThis.__tip.includes('1 tests in period'),
  'the scores tooltip printed the benchmark count beside the all-check R: ' + globalThis.__tip);

// A non-scores view still counts its own plotted samples.
const [speed] = S._transformModalBuckets([{ ts: 1000, count: 3, tps: 10, ttft_ms: 200 }]);
chart._buckets = [speed];
chart._view = 'speed';
H.externalTooltip({
  chart,
  tooltip: {
    opacity: 1, caretX: 1, caretY: 1, title: [], body: [],
    dataPoints: [{ dataIndex: 0, chart, dataset: { label: 'TPS', _metricKey: 'tps', _bucketKey: 'tps' } }],
  },
});
assert.ok(globalThis.__tip.includes('3 tests in period'), globalThis.__tip);
console.log('scores populations ok');
""")


def test_health_view_can_show_a_degraded_check(tmp_path):
    """The health SQL bucket carried only failures, so a degraded health check
    was invisible while the badge's R counted it."""
    _write_helper_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const H = await import('./chart-helpers.mjs');
const S = await import('./chart-scale.mjs');

// 9 clean + 1 degraded health finals.
const [degraded] = S._transformModalBuckets([
  { ts: 1000, count: 10, available_rate: 1.0, degraded_rate: 0.1 },
]);
assert.equal(degraded.degraded_count, 1, 'the degraded health check was dropped');
assert.equal(degraded.failure_count, 0);

const datasets = H._buildDatasets([degraded], true, 'health');
const markers = datasets.find((d) => d.label === 'Degraded');
assert.ok(markers, 'the health degraded marker dataset is missing');
assert.equal(markers.data.filter((v) => v != null).length, 1,
  'the health view drew no degraded marker');
const failures = datasets.find((d) => d.label === 'Failure');
assert.equal(failures.data.filter((v) => v != null).length, 0);

// Exact integer counts are preferred when the server sends them.
const [exact] = S._transformModalBuckets([
  { ts: 1000, count: 10, available_rate: 1.0, degraded_rate: 0.1, degraded_count: 1, failure_count: 0 },
]);
assert.equal(exact.degraded_count, 1);

// A failed health final still reconstructs from the rate (legacy payload).
const [failed] = S._transformModalBuckets([
  { ts: 1000, count: 10, available_rate: 0.9 },
]);
assert.equal(failed.failure_count, 1);
console.log('health degraded markers ok');
""")


_PICKER_PRELUDE = r"""
import assert from 'node:assert/strict';
const mk = (name) => ({
  name, handlers: {}, classList: { contains: () => false },
  addEventListener(t, fn) { this.handlers[t] = fn; },
  focus() {}, contains() { return false; },
  setAttribute() {}, getAttribute() { return null; },
});
const applyBtn = mk('apply');
const clearBtn = mk('clear');
const prevBtn = mk('prev');
const grid = mk('grid');
const pop = {
  className: '', innerHTML: '', style: {}, offsetHeight: 0, isConnected: true,
  setAttribute() {}, remove() { this.isConnected = false; },
  contains() { return false; },
  appendChild() {},
  addEventListener() {},
  querySelector(sel) {
    if (sel === '.drp-apply' || sel === '.drp-apply:not([disabled])') return applyBtn;
    if (sel === '.drp-clear') return clearBtn;
    if (sel === '.cal-grid') return grid;
    if (sel === '[data-cal-dir="-1"]') return prevBtn;
    return null;
  },
  querySelectorAll() { return []; },
  getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0, bottom: 0 }; },
};
const trigger = {
  attributes: {}, focused: false, isConnected: true, offsetParent: {},
  setAttribute(k, v) { this.attributes[k] = String(v); },
  focus() { this.focused = true; }, contains() { return false; },
  getBoundingClientRect() { return { top: 0, left: 0, width: 20, height: 20, bottom: 20 }; },
};
globalThis.document = {
  createElement: () => pop, body: { appendChild() {} },
  addEventListener() {}, removeEventListener() {},
  getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
  activeElement: null,
};
globalThis.window = { innerWidth: 1280, innerHeight: 800 };
const D = await import('./datepicker.mjs');

function pick(sy, sm, sd, ey, em, ed) {
  let applied = null;
  D.openDatePicker({
    anchor: trigger,
    initial: {
      since: new Date(sy, sm - 1, sd).getTime() / 1000,
      until: new Date(ey, em - 1, ed).getTime() / 1000,
    },
    onApply: (s, u) => { applied = { s, u }; },
    onClear: () => {},
  });
  applyBtn.handlers.click({ stopPropagation() {} });
  assert.ok(applied, 'Apply never called onApply');
  return applied;
}
"""

def test_date_picker_reports_apply_and_clear_through_callbacks(tmp_path):
    """The split's boundary: the calendar hands back a window, not a range key.

    Apply must report local-day start and end-of-day, then close and restore
    focus; Clear must run the caller's default-range rule (the picker has none).
    """
    _write_range_harness(tmp_path)
    _run_node(tmp_path, _PICKER_PRELUDE + r"""
let applied = null;
D.openDatePicker({
  anchor: trigger,
  initial: {
    since: new Date(2026, 2, 10).getTime() / 1000,
    until: new Date(2026, 2, 20).getTime() / 1000,
  },
  onApply: (s, u) => { applied = { s, u }; },
  onClear: () => {},
});
applyBtn.handlers.click({ stopPropagation() {} });
assert.ok(applied, 'Apply never called onApply');
assert.equal(applied.s, new Date(2026, 2, 10).getTime() / 1000);
const nextMidnight = new Date(2026, 2, 21).getTime() / 1000;
assert.ok(applied.u >= nextMidnight - 1e-3 && applied.u < nextMidnight,
  `Apply must end at the last instant of the local day (got ${applied.u}, next midnight ${nextMidnight})`);
assert.equal(D.isDatePickerOpen(), false, 'Apply left the popover open');
assert.equal(trigger.focused, true, 'Apply did not restore focus to the trigger');

let cleared = 0;
D.openDatePicker({
  anchor: trigger, initial: {},
  onApply() {}, onClear: () => { cleared += 1; },
});
assert.equal(D.isDatePickerOpen(), true);
clearBtn.handlers.click({ stopPropagation() {} });
assert.equal(cleared, 1, 'Clear did not call onClear');
assert.equal(D.isDatePickerOpen(), false, 'Clear left the popover open');
console.log('picker callbacks ok');
""")


def test_detached_anchor_open_installs_no_orphan_listeners(tmp_path):
    """F1: an open whose trigger left the DOM closes before wiring its watchers.

    `_applyDatePopoverMode()` is the one owner of "a popover anchored to a
    control that left the DOM has nowhere to point" and closes it. The open
    path used to continue and arm the resize + matchMedia watchers for the
    closed panel, leaving one of each behind until the next open/close.
    """
    _write_range_harness(tmp_path)
    _run_node(tmp_path, _PICKER_PRELUDE + r"""
let resizeAdds = 0, resizeRemoves = 0, mqlAdds = 0, mqlRemoves = 0;
const mql = {
  matches: false,
  addEventListener() { mqlAdds += 1; },
  removeEventListener() { mqlRemoves += 1; },
};
window.addEventListener = (type) => { if (type === 'resize') resizeAdds += 1; };
window.removeEventListener = (type) => { if (type === 'resize') resizeRemoves += 1; };
window.matchMedia = () => mql;

const detached = { ...trigger, isConnected: false, offsetParent: null };
D.openDatePicker({ anchor: detached, initial: {}, onApply() {} });
assert.equal(D.isDatePickerOpen(), false, 'a detached anchor left an open popover');
assert.equal(resizeRemoves, resizeAdds,
  `detached open leaked a resize listener (${resizeAdds} added, ${resizeRemoves} removed)`);
assert.equal(mqlRemoves, mqlAdds,
  `detached open leaked a matchMedia listener (${mqlAdds} added, ${mqlRemoves} removed)`);
assert.equal(resizeAdds, 0, 'the detached open armed a resize watcher at all');
assert.equal(mqlAdds, 0, 'the detached open armed a matchMedia watcher at all');

// The normal path still arms one of each and releases them on close.
D.openDatePicker({ anchor: trigger, initial: {}, onApply() {} });
assert.equal(D.isDatePickerOpen(), true);
assert.equal(resizeAdds, 1, 'a normal open did not arm the resize watcher');
assert.equal(mqlAdds, 1, 'a normal open did not arm the breakpoint watcher');
D.closeDatePicker({ restoreFocus: false });
assert.equal(resizeRemoves, resizeAdds, 'close did not balance the resize listener');
assert.equal(mqlRemoves, mqlAdds, 'close did not balance the matchMedia listener');
console.log('picker listeners ok');
""")


@pytest.mark.parametrize(
    "tz, start, end, expected_hours",
    [
        # Spring forward: the local day is 23 hours long.
        ("America/New_York", (2026, 3, 8), (2026, 3, 8), 23),
        # Fall back: the local day is 25 hours long.
        ("Europe/Berlin", (2026, 10, 25), (2026, 10, 25), 25),
    ],
)
def test_custom_range_end_is_the_last_instant_of_the_local_day(
    tmp_path, tz, start, end, expected_hours,
):
    """The inclusive bound is next local midnight minus 1e-6, DST included.

    Pre-fix the picker sent 23:59:59.000, so a record with a fractional
    timestamp in the final second was excluded from the chart and the table
    while the range label claimed the whole day.
    """
    _write_range_harness(tmp_path)
    source = _PICKER_PRELUDE + r"""
const [sy, sm, sd] = __START__;
const [ey, em, ed] = __END__;
const applied = pick(sy, sm, sd, ey, em, ed);
const dayStart = new Date(sy, sm - 1, sd).getTime() / 1000;
const nextMidnight = new Date(ey, em - 1, ed + 1).getTime() / 1000;
assert.equal(applied.s, dayStart);
assert.ok(applied.u < nextMidnight, `until ${applied.u} reached next midnight`);
assert.equal(applied.u, nextMidnight - 1e-6);
console.log(JSON.stringify({
  since: applied.s, until: applied.u, nextMidnight,
  hours: Math.round((nextMidnight - dayStart) / 3600),
}));
"""
    source = source.replace("__START__", json.dumps(list(start)))
    source = source.replace("__END__", json.dumps(list(end)))
    row = json.loads(_run_node(tmp_path, source, env={"TZ": tz}))
    assert row["until"] == pytest.approx(row["nextMidnight"] - 1e-6, abs=1e-9)
    assert row["hours"] == expected_hours
    # The 1e-6 epsilon is reachable at a 2026 epoch (ULP ~2.4e-7): the bound is
    # a distinct representable instant, one microsecond below the day's end.
    assert row["nextMidnight"] - row["until"] >= 9e-7


def test_legacy_custom_range_bound_is_re_resolved(tmp_path):
    """A saved 23:59:59.000 bound must not survive as "unchanged".

    The picker now sends next local midnight - 1e-6, only 0.999999 s later than
    the legacy value, so the old 1 s tolerance returned early and kept the
    short bound in localStorage and in the next query.
    """
    _write_range_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
globalThis.window = { innerWidth: 1280 };
globalThis.document = {
  getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
};
const R = await import('./modal-ranges.mjs');
const since = new Date(2026, 2, 10).getTime() / 1000;
const legacy = new Date(2026, 2, 20, 23, 59, 59).getTime() / 1000;
R._applyCustomRange(since, legacy, 'chart');
assert.equal(store.get('mw_chart_until'), String(legacy));
const fixed = new Date(2026, 2, 21).getTime() / 1000 - 1e-6;
R._applyCustomRange(since, fixed, 'chart');
assert.equal(store.get('mw_chart_until'), String(fixed),
  'the legacy one-second-short bound was treated as unchanged');
console.log('legacy range re-resolved');
""")


def test_custom_range_end_includes_the_final_second_of_the_day(fresh_db, tmp_path):
    """A row at 23:59:59.500 or .9995 belongs to the selected day.

    End-to-end: the real picker's bound drives the real SQLite history query.
    Pre-fix the bound was 23:59:59.000 and neither row was returned.
    """
    db = fresh_db
    _write_range_harness(tmp_path)
    out = _run_node(tmp_path, _PICKER_PRELUDE + r"""
// pick() takes 1-based months; new Date() is 0-based (month 2 = March).
const applied = pick(2026, 3, 10, 2026, 3, 20);
const nextMidnight = new Date(2026, 2, 21).getTime() / 1000;
console.log(JSON.stringify({ until: applied.u, nextMidnight }));
""", env={"TZ": "America/New_York"})
    window = json.loads(out)
    until = window["until"]
    # Anchor on the true end of the selected local day, not on the bound the
    # picker happened to send: pre-fix `until` was one second short, so a row
    # at 23:59:59.5 was outside it.
    next_midnight = window["nextMidnight"]

    rows_at = {
        "23:59:59.500": next_midnight - 0.5,
        "23:59:59.9995": next_midnight - 0.0005,
        "next midnight": next_midnight,
    }
    key = "R9::custom-range"
    for ts in rows_at.values():
        db.insert_result(key, {
            "ts_epoch": ts,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
            "test_type": "benchmark", "available": True, "success": True,
            "degraded": False, "tps": 10.0, "ttft_ms": 100.0,
        })
    db.commit()

    got = db.get_model_history(key, limit=10, until=until)
    assert sorted(r["ts_epoch"] for r in got) == sorted(
        [rows_at["23:59:59.500"], rows_at["23:59:59.9995"]]
    ), "the selected local day lost its final second"


def test_date_popover_placement_is_one_rule_for_both_viewports(tmp_path):
    """Placement was inline math computed once at open. The pure rule is now
    re-applied on every breakpoint crossing; this locks its matrix (clamp,
    flip, narrow shrink, sheet) and the height cap each mode reports, because
    a top without a cap still let a taller panel lose an edge."""
    _write_range_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const D = await import('./datepicker.mjs');
const desktop = { width: 1280, height: 800 };
const anchor = (top, left) => ({ top, bottom: top + 20, left, width: 20 });

const atLeft = D._datePopoverPlacement(anchor(40, 0), desktop, false, 300);
assert.equal(atLeft.mode, 'popover');
assert.equal(atLeft.left, 8, 'a left-edge trigger pushed the panel off-screen');
assert.equal(atLeft.width, 268);
assert.equal(atLeft.maxHeight, 800 - 66 - 8, 'the desktop panel lost its room-below cap');

const atRight = D._datePopoverPlacement(anchor(40, 1260), desktop, false, 300);
assert.equal(atRight.left, 1280 - 268 - 8, 'a right-edge trigger pushed the panel off-screen');

const flipped = D._datePopoverPlacement(anchor(600, 600), { width: 1280, height: 700 }, false, 300);
assert.equal(flipped.top, 600 - 300 - 6, 'the panel did not flip above the trigger');
assert.equal(flipped.maxHeight, 700 - flipped.top - 8, 'a flipped panel cannot use the room above');

const clamped = D._datePopoverPlacement(anchor(10, 600), { width: 1280, height: 120 }, false, 400);
assert.equal(clamped.top, 8, 'a flipped panel above the viewport was not clamped');
assert.equal(clamped.maxHeight, 104, 'a clamped panel did not report the room that remains');

const narrow = D._datePopoverPlacement(anchor(10, 0), { width: 260, height: 700 }, false, 200);
assert.equal(narrow.width, 244, 'the panel did not shrink to a narrow viewport');
assert.equal(narrow.left, 8);

// 900x280: the measured panel is raised to the top margin and capped to the
// room below it, so the action row cannot end past the viewport.
const shortDesktop = D._datePopoverPlacement(anchor(10, 600), { width: 900, height: 280 }, false, 400);
assert.equal(shortDesktop.top, 8);
assert.equal(shortDesktop.maxHeight, 280 - 8 - 8, 'the short desktop panel kept its full height');

const sheet = D._datePopoverPlacement(anchor(10, 200), { width: 375, height: 700 }, true, 300);
assert.deepEqual(sheet, {
  mode: 'sheet', cssText: 'position:fixed;bottom:0;left:0;right:0;', maxHeight: 692,
}, 'the compact mode is not the CSS sheet with a top-margin cap');

const landscape = D._datePopoverPlacement(anchor(10, 200), { width: 568, height: 320 }, true, 300);
assert.equal(landscape.maxHeight, 312, 'the landscape sheet may not exceed the viewport minus its top margin');

const source = (await import('node:fs')).readFileSync('./datepicker.mjs', 'utf8');
assert.ok(source.includes('_watchUnwatch = watchBreakpoint(() => _scheduleDatePopoverApply())'),
  'the popover mode is not re-applied on a breakpoint crossing');
assert.ok(source.includes('if (_watchUnwatch) { _watchUnwatch(); _watchUnwatch = null; }'),
  'closing the popover leaves its breakpoint watcher registered');
assert.ok(source.includes("window.addEventListener('resize', _resizeHandler, { passive: true })"),
  'the open popover does not track viewport resizes');
assert.ok(source.includes("window.removeEventListener('resize', _resizeHandler)"),
  'closing the popover leaves its resize listener registered');
assert.ok(source.includes('_unwatchViewport();'),
  'the close path does not release the viewport listener');
assert.ok(source.includes("content.className = 'drp-content'"),
  'the popover content box has no column class');
assert.ok(source.includes('if (pop.offsetHeight > provisional.maxHeight) pop.style.maxHeight ='),
  'the sheet branch never caps its measured height');
assert.ok(source.includes('if (pop.offsetHeight > placed.maxHeight) pop.style.maxHeight ='),
  'the desktop branch never caps its measured height');
console.log('popover placement ok');
""")


def test_date_popover_caps_height_and_keeps_header_and_actions_visible(tmp_path):
    """A top without a height cap loses an edge: at 568x320 the sheet measured
    347.5 px tall and its month header sat at y=-10.5, and at 900x280 the
    Clear/Apply row ended at 286.5 with no way to scroll.

    The Node harness has no layout engine, so this models the box the shipped
    CSS produces (the applier measures the natural height, caps it to the room
    the pure rule reports, and the sheet is pinned to the bottom edge) and
    asserts the viewport intersections the user actually sees. It also drives a
    same-mode resize and the listener's registration/cancellation."""
    _write_range_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';

const NAV_H = 28;
const ACTIONS_H = 30;
let naturalHeight = 0;
const style = {};
Object.defineProperty(style, 'cssText', {
  get() { return ''; },
  // A browser clears the inline declarations on a cssText assignment; the
  // stale cap from the previous mode must not survive the re-measure.
  set(_v) { for (const k of Object.keys(style)) delete style[k]; },
});
const pop = {
  className: '', innerHTML: '', style, isConnected: true,
  setAttribute() {}, remove() { this.isConnected = false; },
  contains() { return false; }, appendChild() {},
  addEventListener() {}, querySelector() { return null; }, querySelectorAll() { return []; },
  getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0, bottom: 0 }; },
  get offsetHeight() {
    const cap = parseFloat(this.style.maxHeight);
    return Number.isFinite(cap) ? Math.min(naturalHeight, cap) : naturalHeight;
  },
};
const trigger = {
  attributes: {}, isConnected: true, offsetParent: {},
  setAttribute(k, v) { this.attributes[k] = String(v); },
  focus() {}, contains() { return false; },
  getBoundingClientRect() { return { top: 0, left: 0, width: 20, height: 20, bottom: 20 }; },
};
globalThis.document = {
  createElement: () => pop, body: { appendChild() {} },
  addEventListener() {}, removeEventListener() {},
  getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
  activeElement: null,
};
// The resize listener is registered only while the popover is open and removed
// on close; the frame queue is stubbed so coalescing and cancellation are
// observable without a layout engine (rAF in a real browser is the same shape).
let resizeHandler = null;
let resizeAdds = 0;
let resizeRemoves = 0;
let queuedFrame = null;
let frameId = 0;
globalThis.window = {
  innerWidth: 900, innerHeight: 280,
  addEventListener(type, fn) {
    if (type === 'resize') { resizeHandler = fn; resizeAdds += 1; }
  },
  removeEventListener(type, fn) {
    if (type === 'resize' && resizeHandler === fn) { resizeHandler = null; resizeRemoves += 1; }
  },
};
globalThis.requestAnimationFrame = (cb) => { queuedFrame = cb; return ++frameId; };
globalThis.cancelAnimationFrame = (id) => { if (id === frameId) queuedFrame = null; };
const flushFrame = () => { const cb = queuedFrame; queuedFrame = null; if (cb) cb(); };
const D = await import('./datepicker.mjs');

function openAt(w, h, natural) {
  globalThis.window.innerWidth = w;
  globalThis.window.innerHeight = h;
  naturalHeight = natural;
  D.openDatePicker({ anchor: trigger, initial: {}, onApply() {}, onClear() {} });
}

// The painted box: desktop has an inline top, the sheet is pinned to the
// bottom edge (height already capped), and padding is the mode's own.
function box(vh, pad) {
  const height = pop.offsetHeight;
  const top = pop.style.top ? parseFloat(pop.style.top) : vh - height;
  return { top, height, bottom: top + height, vh, pad };
}

function assertFullyVisible(label, b) {
  assert.ok(b.top >= 0, `${label}: popover top ${b.top} is above the viewport`);
  assert.ok(b.bottom <= b.vh + 1e-9, `${label}: popover bottom ${b.bottom} is past ${b.vh}`);
  const headerTop = b.top + b.pad;
  const headerBottom = headerTop + NAV_H;
  assert.ok(headerTop >= 0 && headerBottom <= b.vh, `${label}: the month header is not fully visible`);
  const actionsBottom = b.bottom - b.pad;
  const actionsTop = actionsBottom - ACTIONS_H;
  assert.ok(actionsTop >= b.top && actionsBottom <= b.vh, `${label}: the action row is not fully visible`);
  const navVisible = Math.min(headerBottom, b.vh) - Math.max(headerTop, 0);
  assert.ok(navVisible >= 24, `${label}: the month-nav buttons keep only ${navVisible}px`);
}

// Landscape phone: the observed natural sheet was 347.5 px in a 320 px viewport.
openAt(568, 320, 347.5);
assert.equal(pop.style.maxHeight, '312px', 'the sheet was not capped to viewport - 8');
assertFullyVisible('568x320', box(320, 16));

// A sheet that fits keeps no inline cap: the applier caps only what overflows.
openAt(375, 700, 347.5);
assert.equal(pop.style.maxHeight, undefined, 'a fitting sheet was capped anyway');
assertFullyVisible('375x700', box(700, 16));

// Same-mode resize (portrait 375x700 -> landscape 568x320): the sheet fitted
// with no cap, and the open popover must re-read the new viewport. One frame
// per burst: the handler only arms the frame, and a second resize event while
// it is pending must not schedule another.
assert.equal(typeof resizeHandler, 'function', 'the open popover did not register a resize listener');
assert.equal(resizeAdds, 2, 'the listener was not re-armed on the second open');
globalThis.window.innerWidth = 568;
globalThis.window.innerHeight = 320;
const framesBefore = frameId;
resizeHandler();
assert.equal(pop.style.maxHeight, undefined, 'the resize applied synchronously instead of on the frame');
resizeHandler();
assert.equal(frameId, framesBefore + 1, 'a resize burst queued more than one frame');
flushFrame();
assert.equal(pop.style.maxHeight, '312px', 'the resized sheet did not receive the 312px cap');
assertFullyVisible('resize 375x700 -> 568x320', box(320, 16));

// The close path releases the listener and cancels a pending frame.
resizeHandler();
assert.equal(typeof queuedFrame, 'function', 'the resize handler did not arm a frame');
D.closeDatePicker({ restoreFocus: false });
assert.equal(resizeHandler, null, 'closing the popover left its resize listener registered');
assert.equal(queuedFrame, null, 'closing the popover left a frame queued');
assert.equal(resizeRemoves, resizeAdds, 'the resize listener registration is unbalanced');

// Short desktop: the observed panel was 291.5 px in a 280 px viewport.
openAt(900, 280, 291.5);
assert.equal(pop.style.top, '8px', 'the short desktop panel was not raised to the top margin');
assert.equal(pop.style.maxHeight, '264px', 'the short desktop panel was not capped to the room below');
assert.equal(pop.style.bottom, undefined, 'the sheet inline bottom survived the desktop mode');
assertFullyVisible('900x280', box(280, 12));

// A tall desktop panel that fits keeps its measured placement and no cap.
openAt(1280, 800, 291.5);
assert.equal(pop.style.maxHeight, undefined, 'a fitting desktop panel was capped anyway');
assertFullyVisible('1280x800', box(800, 12));

D.closeDatePicker({ restoreFocus: false });
assert.equal(resizeHandler, null, 'a closed popover holds a resize listener');
assert.equal(resizeRemoves, resizeAdds, 'every open must be matched by one close removal');
console.log('popover height cap ok');
""")


# ── Measurement surfaces print the latency rule, not a local ms→s copy ──────
# M3 (tier picker) and M4 (modal raw rows) both reimplemented ms→s locally, so
# a configurable 1500 ms threshold rendered "<2s" and a 4996 ms raw row printed
# "5.00s" beside a 4.996s tile. Both now go through format.js's one latency
# rule; these harnesses run the shipped modules (with only their browser
# neighbours stubbed) and assert the printed strings.

_MEASURE_STUBS = {
    "state.mjs": """
export const state = {
  colorThresholds: {
    tiers: [
      { label: 'Excellent', color: 'accent-400' },
      { label: 'Good', color: 'success-400' },
      { label: 'OK', color: 'warn-400' },
      { label: 'Bad', color: 'danger-400' },
      { label: 'Critical', color: 'danger-700' },
    ],
    tps: { higher_is_better: true, thresholds: [100, 50, 30, 15, 0] },
    ttft: { higher_is_better: false, thresholds: [1500, 3000, 5000, 10000, 0] },
  },
  _notifSettings: {},
  _modelMap: {},
  metrics: {},
  statusLabels: { online: 'Online', degraded: 'Degraded', error: 'Offline', unknown: 'Not tested yet' },
};
export const _NOTIF_OPTS = [];
export const LS = { ACC_COLLAPSED: 'mw_acc_collapsed' };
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
export const api = async () => null;
export const fetchModelInfoDetail = async () => null;
export const HISTORY_PAGE_SIZE = 20;
export const pushValidateAction = () => 'keep';
export const validatePushSubscription = async () => null;
""",
    "cache.mjs": """
export const cacheGet = async () => null;
export const cacheSet = async () => {};
""",
    "modal-loader.mjs": "export const openModal = () => {};\n",
    # Overwritten with the real modules by _write_measure_harness; present so
    # the import-rewrite loop covers `./utils.js` and `./format.js`.
    "utils.mjs": "",
    "format.mjs": "",
    "status.mjs": "",
    "prefs.mjs": """
export const buildNotifPrefs = () => ({});
export const syncWSPrefs = () => {};
""",
    "chart.mjs": """
export const _loadChartJS = async () => {};
export const initChart = () => false;
export const updateChartView = () => false;
export const CHART_VIEWS = {};
export const clearModelChartCache = () => {};
export const chartPhHTML = () => '';
export const reportChartLoadFailure = () => {};
export const cancelPendingChart = () => {};
""",
    "dom.mjs": """
export const cardBadges = () => '';
export const reliableIndicator = () => '';
export const modalCheckLineHTML = () => '';
export const providerName = () => '';
export const _statusMessage = () => '';
export const _eventTimestamp = () => null;
export const _healthErrorIfNewer = () => null;
export const statusDecorState = () => ({});
export const applyStatusDecor = () => {};
""",
    "tooltips.mjs": """
export const registerTextTip = () => {};
export const clearTips = () => {};
""",
    "modal-ranges.mjs": """
export const _sinceForRange = () => null;
export const _rangeLabel = () => '';
export const _updateRangeUI = () => {};
export const _rangePillsHTML = () => '';
export const _applyChartRange = () => {};
export const _applyHistRange = () => {};
export const _applyCustomRange = () => {};
export const _fetchForRange = () => {};
export const _fetchHealthForRange = () => {};
export const _updateChartViewUI = () => {};
export const _isRangeEligible = () => false;
export const _isHistoryRangeEligible = () => false;
export const setHistFetchFn = () => {};
export const setModalBucketsFn = () => {};
export const setModalInfoRepaintFn = () => {};
export const setOpenModelKey = () => {};
export const setHealthBuckets = () => {};
export const getHealthBuckets = () => [];
export const getHistSince = () => null;
export const getHistUntil = () => null;
export const getChartSince = () => null;
export const getChartUntil = () => null;
export const getTimeRange = () => null;
export const resetRangeState = () => {};
export const initRangeStateForOpen = () => {};
export const defaultRangeKeys = () => ({});
export const resolveRangeKey = () => null;
export const _updateHistRangeLabel = () => {};
export function setHistFocusHandoffFn() {}
export function modalChartFocusFallback() { return null; }
""",
    "datepicker.mjs": """
export const toggleDatePicker = () => {};
export const isDatePickerOpen = () => false;
export const getDatePickerElement = () => null;
""",
    "modal-history.mjs": """
export const _historyRowsHTML = () => '';
export const _renderSortedData = () => {};
export const _bindSortHeaders = () => {};
export const _updateSortHeaders = () => {};
export const _fetchInitialHistory = () => {};
export const _bindAccordionToggles = () => {};
export const _bindDaySepClicks = () => {};
export const _measureTheadHeight = () => {};
export const _showTier2 = () => false;
export const _headerHTML = () => '';
export const _accordionItems = () => '';
export const _activeHistory = () => [];
export const BENCH_COLS = [];
export const setOpenModelKey = () => {};
export const prependHistoryRecord = () => {};
export const paintTableColsControl = () => {};
export const setTier2Session = () => {};
export const clearTier2Session = () => {};
export const resetHistoryState = () => {};
export const resetHistoryForOpen = () => {};
export const _syncHistoryOrder = () => {};
export const getHistoryTab = () => 'benchmark';
export const _setHistoryTab = () => {};
export const getBenchmarkHistory = () => [];
export const getHealthTableRows = () => [];
""",
}


def _write_measure_harness(tmp_path: Path, module: str, exports: str) -> None:
    """The shipped module with its browser neighbours stubbed, format.js real.

    `format.js` and `utils.js` are the production files (the rule under test is
    `_fmtMs`/`fmtLatency`), so a stub cannot keep a rounded copy looking right.
    """
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _MEASURE_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    utils = _read("utils.js")
    (stubs / "utils.mjs").write_text(utils, encoding="utf-8")
    write_real_module("format", stubs / "format.mjs", redirects={
        "./state.js": "./state.mjs", "./utils.js": "./utils.mjs",
    })
    write_real_module("status", stubs / "status.mjs", redirects={
        "./state.js": "./state.mjs", "./format.js": "./format.mjs",
    })
    src = _read(module)
    for target in _MEASURE_STUBS:
        src = src.replace(f"'./{target[:-4]}.js'", f"'./stubs/{target}'")
    src += f"\nexport {{ {exports} }};\n"
    (tmp_path / f"{module[:-3]}.mjs").write_text(src, encoding="utf-8")


def test_notification_tier_picker_prints_config_thresholds_as_latency(tmp_path):
    """M3: `_tierLabel` rebuilt ms→s with `toFixed(0)`, so the legal 1500 ms
    TTFT threshold rendered "<2s" while `fmtLatency(1500)` is "1.50s" and the
    help legend prints "<1.00s". A configurable threshold is a measurement."""
    _write_measure_harness(tmp_path, "notifications.js", "_tierLabel, _renderTierPicker")
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const container = {
  innerHTML: '', offsetLeft: 0, clientWidth: 300, scrollLeft: 0,
  querySelector: (sel) => (sel === '[aria-checked="true"]'
    ? { offsetLeft: 10, offsetWidth: 40, focus() {} } : null),
  querySelectorAll: () => [],
};
globalThis.document = {
  addEventListener() {}, removeEventListener() {},
  getElementById: (id) => ((id === 'tier-ttft' || id === 'tier-tps') ? container : null),
  querySelector: () => null, querySelectorAll: () => [],
  documentElement: { classList: { toggle() {} }, style: { setProperty() {} } },
  body: { appendChild() {} }, head: { appendChild() {} },
};
globalThis.window = { innerWidth: 1280, addEventListener() {}, removeEventListener() {} };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const N = await import('./notifications.mjs');

const chips = (html) => [...html.matchAll(/data-idx="\d+"[^>]*>(.*?)<\/button>/gs)].map((m) => m[1]);

N._renderTierPicker('tier-ttft', 2, 'degraded_ttft_tier', 'ttft');
assert.deepEqual(chips(container.innerHTML), [
  'Excellent (<1.50s)',
  'Good (<3.00s)',
  'OK (<5.00s)',
  'Bad (<10.00s)',
  'Critical (\u226510.00s)',
], container.innerHTML);

// The TPS branch is a plain count, not a duration: it stays numeric.
N._renderTierPicker('tier-tps', 0, 'degraded_tps_tier', 'tps');
assert.deepEqual(chips(container.innerHTML), [
  'Excellent (\u2265100)',
  'Good (\u226550)',
  'OK (\u226530)',
  'Bad (\u226515)',
  'Critical (<15)',
], container.innerHTML);
console.log('tier picker thresholds ok');
""")


def test_modal_raw_rows_print_milliseconds_through_the_latency_rule(tmp_path):
    """M4: `_rawRow` rebuilt ms→s with `toFixed(2)` and printed sub-1000 ms
    with `fmtNum`, so 4996 read "5.00s" (while the tile reads 4.996s) and
    `thinking_duration_ms: 1234.5` lost 4.5 ms. The whole ms case now uses
    `_fmtMs`; unspecced non-ms values still use `fmtNum`."""
    _write_measure_harness(tmp_path, "modal.js", "_rawRow, _rawSectionHTML")
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.document = {
  addEventListener() {}, removeEventListener() {},
  getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
  documentElement: { classList: { toggle() {} }, style: { setProperty() {} } },
  body: { appendChild() {} }, head: { appendChild() {} },
};
globalThis.window = { innerWidth: 1280, addEventListener() {}, removeEventListener() {} };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const M = await import('./modal.mjs');

const html = M._rawSectionHTML({
  success: true,
  tpot_ms: 999.96,
  total_latency_ms: 4996,
  thinking_duration_ms: 1234.5,
  chunk_token_max: 42,
  hiccup_count: 3,
});
assert.ok(html.includes('999.9<span class="kv-unit">ms</span>'), html);
assert.ok(html.includes('4.996<span class="kv-unit">s</span>'), html);
assert.ok(html.includes('1.2345<span class="kv-unit">s</span>'), html);
assert.ok(!html.includes('5.00<span class="kv-unit">s'), '4996 printed the axis-rounded string');
assert.ok(!html.includes('1.23<span class="kv-unit">s'), '1234.5 lost its 4.5 ms');

// Non-ms values keep the shared number rule and their own unit.
assert.ok(html.includes('42<span class="kv-unit">tok</span>'), html);
assert.ok(html.includes('kv-label">hiccup_count:'), html);

// The row builder itself is the same rule, with the caller's label.
assert.equal(M._rawRow('total_latency_ms', 4996, 'ms'),
  '<span class="kv-label">total_latency_ms:</span><span class="kv-value kv-mono">4.996<span class="kv-unit">s</span></span>');
console.log('modal raw ms rows ok');
""")


# ── Interactive wiring must not wait for an idle callback ────────────────────
# Regression: `init()` put `initHelpPanel()`, both close-panel cross-wirings and
# the push-init promise inside `requestIdleCallback`. During the whole startup
# fetch window (and forever under rIC starvation) Help had no listener and the
# raw `window._pushInitPromise` was undefined; the master toggle read it at
# `.then` AFTER saving prefs, so the catch rolled the switch back but left
# storage and the WS sync claiming enabled:true.

def test_help_and_close_wiring_is_synchronous_and_only_push_init_is_deferred(tmp_path):
    app = _read("app.js")
    init_body = app[app.index("async function init()"):app.index("logInfo(logTag('App', '→', 'Init', 'Complete'")]
    deferred = init_body.index("_ric(")
    for wired in ("initHelpPanel();", "setCloseHelpPanel(closeHelpPanel);", "setCloseNotifPanel(closeNotifPanel);"):
        assert wired in init_body, f"init() no longer wires {wired}"
        assert init_body.index(wired) < deferred, (
            f"{wired} moved back inside the idle callback, so Help is dead until it fires"
        )
    assert "ensurePushInit()" in init_body[deferred:], "the deferred block no longer starts push once"
    assert "_ric(() => {" in init_body and "}, { timeout: 2000 });" in init_body, (
        "the idle callback has no timeout, so rIC starvation can postpone push forever"
    )
    assert "window._pushInitPromise =" not in init_body, (
        "app.js assigns the raw push promise again instead of using the ensurePushInit owner"
    )

    _write_app_harness(tmp_path)
    _run_node(tmp_path, _APP_PRELUDE + r"""
await import('./app/app.mjs');
const tick = () => new Promise(r => setImmediate(r));
for (let i = 0; i < 30; i++) await tick();

// The prelude's requestIdleCallback never invokes its callback. Help and both
// cross-wirings must already be live; only push init may still be pending.
assert.equal((globalThis.__helpInit || []).length, 1,
  'Help is still waiting for the idle callback');
assert.equal(typeof globalThis.__closeHelpWired, 'function',
  'the notification panel cannot close Help before the idle callback');
assert.equal(typeof globalThis.__closeNotifWired, 'function',
  'the help panel cannot close notifications before the idle callback');
assert.equal(globalThis.__ensurePushInit, undefined,
  'push init ran synchronously; the finding keeps it deferred');
console.log('shell wiring synchronous ok');
""")
    print("shell wiring ok")


def test_master_toggle_survives_a_missing_push_init_and_rolls_storage_back(tmp_path):
    """Executable: the ON path no longer throws on an undefined promise, and a
    rollback rewrites the prefs it had already persisted."""
    _write_notif_harness(tmp_path)
    _run_node(tmp_path, _NOTIF_PRELUDE + r"""
// `_HAS_NOTIFICATION` is decided at module load. Without a Notification global
// `_notifPermission()` is 'denied', the auto-enable branch is skipped, and the
// pre-fix throw would be unreachable: the harness must model a browser that can
// ask for permission.
globalThis.Notification = class {
  static permission = 'default';
  static async requestPermission() { return 'default'; }
  constructor() {}
};

const N = await import('./notifications.mjs');
const S = await import('./state.js');
assert.equal(typeof N.ensurePushInit, 'function',
  'notifications.js has no owner for the push-init promise');
document.documentElement = { classList: makeClassList(), style: { setProperty() {} } };
N.initNotifSystem();
const master = document.getElementById('toggle-enabled');
const tick = () => new Promise(r => setImmediate(r));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };
const stored = () => JSON.parse(localStorage.getItem('mw_notif_settings') || '{}');

assert.equal(stored().enabled, undefined);
master.handlers.click[0]({ preventDefault() {}, stopPropagation() {} });
await settle();

assert.equal(S.state._notifSettings.enabled, true,
  'the master toggle rolled back on a missing push-init promise');
assert.equal(stored().enabled, true, 'the enabled state was never persisted');
assert.ok(window._pushInitPromise, 'the toggle did not own/start the push init promise');

// A forced push-init failure on the OFF path: the catch must restore the switch
// AND persist the rollback. Pre-fix storage kept `enabled:false` from the
// attempted write while the switch and state read enabled:true.
window._pushInitPromise = Promise.reject(new Error('forced push init failure'));
master.handlers.click[0]({ preventDefault() {}, stopPropagation() {} });
await settle();

assert.equal(S.state._notifSettings.enabled, true,
  'a failed push teardown did not roll the master setting back');
assert.equal(master.getAttribute('aria-checked'), 'true',
  'the switch did not roll back to on');
assert.equal(stored().enabled, true,
  'localStorage kept the failed off value after the visible rollback');

// The production failure shape: init resolved, but the teardown call throws.
window._pushInitPromise = Promise.resolve();
window._disablePush = async () => { throw new Error('forced push teardown failure'); };
master.handlers.click[0]({ preventDefault() {}, stopPropagation() {} });
await settle();
assert.equal(S.state._notifSettings.enabled, true,
  'a failed push teardown did not roll the master setting back');
assert.equal(stored().enabled, true,
  'localStorage kept the failed off value after a real teardown failure');
console.log('toggle push-init rollback ok');
""")
    print("toggle rollback ok")


def test_master_off_tears_down_a_subscription_when_push_init_never_installed(
        tmp_path):
    """A failed init must not leave a live subscription delivering.

    ``ensurePushInit()`` resolves after logging a failure, which keeps the
    master switch usable - but a failure before ``initPush`` installs
    ``window._disablePush`` used to mean turning notifications off skipped the
    DELETE and the browser subscription stayed live while localStorage and the
    switch said off. The fallback looks the subscription up through the
    existing service-worker registration and deletes it by endpoint.
    """
    _write_notif_harness(tmp_path)
    _run_node(tmp_path, _NOTIF_PRELUDE + r"""
globalThis.Notification = class {
  static permission = 'default';
  static async requestPermission() { return 'default'; }
  constructor() {}
};
const sub = {
  endpoint: 'https://push.example/device-1',
  unsubscribe: async () => { globalThis.__unsubscribed = true; },
};
const reg = { pushManager: { getSubscription: async () => sub } };
Object.defineProperty(globalThis, 'navigator', {
  value: { maxTouchPoints: 0, serviceWorker: {
    getRegistrations: async () => [reg],
  } },
  configurable: true,
});
globalThis.window.PushManager = function () {};

const N = await import('./notifications.mjs');
const S = await import('./state.js');
document.documentElement = { classList: makeClassList(), style: { setProperty() {} } };
N.initNotifSystem();
const master = document.getElementById('toggle-enabled');
const tick = () => new Promise(r => setImmediate(r));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

// The resolved-but-failed init shape: the promise exists, the teardown the
// successful path installs does not.
window._pushInitPromise = Promise.resolve();
window._disablePush = undefined;

master.handlers.click[0]({ preventDefault() {}, stopPropagation() {} });
await settle();
master.handlers.click[0]({ preventDefault() {}, stopPropagation() {} });
await settle();

const calls = globalThis.__apiCalls || [];
const del = calls.find((c) => c.path === '/api/push/subscribe'
  && c.method === 'DELETE');
assert.ok(del, 'turning off did not delete the subscription after a failed init');
assert.deepEqual(JSON.parse(del.body), { endpoint: sub.endpoint },
  'the teardown did not use the endpoint the browser subscription carries');
assert.equal(globalThis.__unsubscribed, true,
  'the browser subscription stayed live while the UI said off');
assert.equal(window._pushSub, null, 'the cached subscription survived the teardown');
assert.equal(localStorage.getItem('mw_push_opt_out'), '1',
  'the opt-out was not recorded, so auto-enable could recreate the subscription');
assert.equal(S.state._notifSettings.enabled, false,
  'the master toggle did not remain off');
console.log('failed-init teardown ok');
""")
    print("failed-init teardown ok")


# ── A config 500 at cold start is retried, not permanent ─────────────────────
# Regression: one `/api/config` failure (with no IndexedDB config cache) only
# rendered the em-dash schedule. The 15 s tick acted on `_backendDown` or a
# failed registry, so config was never fetched again for the session and the
# chips kept raw status keys. `benchmarkInterval` is already the null-until-
# config fact; no new storage flag is needed.

def test_a_failed_config_is_retried_on_the_recovery_tick_and_repaints(tmp_path):
    _write_app_harness(tmp_path)
    (tmp_path / "app" / "stubs" / "state.mjs").write_text("""
export const state = {
  providerOrder: ['P'], metrics: { 'P::a': { status: 'online' } },
  fetchedProviders: new Set(), ws: null, _deployVersion: null,
  _backendDown: false, clientRTT: null, registryLoad: 'ready',
  healthInterval: null, benchmarkInterval: null, auditInterval: null, probeInterval: null,
  configConfirmed: false,
};
export const _etags = {};
export function setMetrics() {}
export const beginConfigRequest = () => 1;
export const configRequestInFlight = () => false;
export const settleConfigRequest = () => {};
export function applyConfig(cfg, { confirmed = false } = {}) {
  (globalThis.__applied ??= []).push(cfg);
  if (confirmed) state.configConfirmed = true;
  if (cfg.benchmark_interval_seconds != null) state.benchmarkInterval = cfg.benchmark_interval_seconds;
}
export const LS = { COLLAPSED: 'mw_collapsed', CLIENT_ID: 'mw_client_id' };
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
""", encoding="utf-8")
    (tmp_path / "app" / "stubs" / "dom.mjs").write_text("""
export function renderSchedule() { (globalThis.__scheduleRender ??= []).push(1); }
export function toggleProvider() {}
export function toggleAllProviders() {}
export function applyProvidersData() {}
export function modelKeys() { return new Set(['P::a']); }
export function buildProviderSections() {}
export function setScheduleUI() {}
export function mergeModelInfo() { return true; }
export function beginRegistryRefresh() { return 1; }
export function beginCapsRefresh() { return 1; }
export function acceptRegistryAnswer(answer) { return true; }
export function setRegistryLoad() {}
export function updateFleetSummary() {}
""", encoding="utf-8")
    (tmp_path / "app" / "stubs" / "frame.mjs").write_text("""
export function scheduleUI(payload) { (globalThis.__scheduleUI ??= []).push(payload); }
""", encoding="utf-8")
    _run_node(tmp_path, _APP_PRELUDE + r"""
const cfg = {
  benchmark_interval_seconds: 3600,
  color_thresholds: { metrics: { tps: { thresholds: [1] } } },
  status_labels: { online: 'Online', error: 'Offline' },
};
let configCalls = 0;
globalThis.__api = async (url) => {
  if (url === '/api/config') {
    configCalls += 1;
    return configCalls === 1 ? null : cfg;
  }
  return null;
};
await import('./app/app.mjs');
const S = await import('./app/stubs/state.mjs');
const tick = () => new Promise(r => setImmediate(r));
const settle = async () => { for (let i = 0; i < 30; i++) await tick(); };
await settle();

assert.equal(S.state.benchmarkInterval, null, 'the failed config invented a cadence');
assert.equal(S.state.configConfirmed, false,
  'a failed network answer claimed the config was confirmed');
assert.equal(globalThis.__applied, undefined, 'applyConfig ran without a config body');
const retry = globalThis.__intervals.filter(i => i.ms === 15000);
assert.equal(retry.length, 1, 'the page owns more than one recovery tick');

// One tick must retry the config route and repaint the fleet once it lands.
retry[0].cb();
await settle();
assert.equal(configCalls, 2, 'the recovery tick did not ask for /api/config again');
assert.equal(S.state.benchmarkInterval, 3600, 'the retried config did not apply');
assert.equal(S.state.configConfirmed, true,
  'a network body did not confirm the config');
assert.deepEqual(globalThis.__applied, [cfg], 'applyConfig did not receive the retried body');
assert.ok(globalThis.__scheduleUI.some(p => p && p.summary && p.providers
  && Array.isArray(p.models) && p.models.includes('P::a')),
  'the repaint after config arrival did not name the visible models: '
  + JSON.stringify(globalThis.__scheduleUI || []));

// Once confirmed, the tick stops polling: the fact is the network answer, not
// the interval value.
retry[0].cb();
await settle();
assert.equal(configCalls, 2, 'the tick kept fetching config after it was confirmed');
console.log('config retry ok');
""")


# ── A cached config is not proof the network answered ───────────────────────
# A4-3: the 15 s retry was gated on `benchmarkInterval === null`, but the
# IndexedDB first paint writes that field too. A warm cache plus one failed
# Phase-2 `/api/config` therefore closed the gate for the session and the page
# kept hour-old status words, tier thresholds and intervals until a reload.
# `state.configConfirmed` is the missing fact; only a network body sets it.

def test_a_cached_config_does_not_close_the_recovery_gate(tmp_path):
    _write_app_harness(tmp_path)
    stubs = tmp_path / "app" / "stubs"
    (stubs / "state.mjs").write_text("""
export const state = {
  providerOrder: ['P'], metrics: { 'P::a': { status: 'online' } },
  fetchedProviders: new Set(), ws: null, _deployVersion: null,
  _backendDown: false, clientRTT: null, registryLoad: 'ready',
  healthInterval: null, benchmarkInterval: null, auditInterval: null, probeInterval: null,
  configConfirmed: false,
};
export const _etags = {};
export function setMetrics() {}
export const beginConfigRequest = () => 1;
export const configRequestInFlight = () => false;
export const settleConfigRequest = () => {};
export function applyConfig(cfg, { confirmed = false } = {}) {
  (globalThis.__applied ??= []).push({ cfg, confirmed });
  if (confirmed) state.configConfirmed = true;
  if (cfg.benchmark_interval_seconds != null) state.benchmarkInterval = cfg.benchmark_interval_seconds;
}
export const LS = { COLLAPSED: 'mw_collapsed', CLIENT_ID: 'mw_client_id' };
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
""", encoding="utf-8")
    (stubs / "dom.mjs").write_text("""
export function renderSchedule() {}
export function toggleProvider() {}
export function toggleAllProviders() {}
export function applyProvidersData() {}
export function modelKeys() { return new Set(['P::a']); }
export function buildProviderSections() {}
export function setScheduleUI() {}
export function mergeModelInfo() { return true; }
export function beginRegistryRefresh() { return 1; }
export function beginCapsRefresh() { return 1; }
export function acceptRegistryAnswer(answer) { return true; }
export function setRegistryLoad() {}
export function updateFleetSummary() {}
""", encoding="utf-8")
    (stubs / "frame.mjs").write_text("""
export function scheduleUI(payload) { (globalThis.__scheduleUI ??= []).push(payload); }
""", encoding="utf-8")
    (stubs / "cache.mjs").write_text("""
export async function cacheGet(key) {
  if (key === 'config') return {
    benchmark_interval_seconds: 3600,
    status_labels: { online: 'Online (cached)', error: 'Offline (cached)' },
  };
  return null;
}
export async function cacheSet() {}
""", encoding="utf-8")
    _run_node(tmp_path, _APP_PRELUDE + r"""
const cfg = {
  benchmark_interval_seconds: 7200,
  color_thresholds: { metrics: { tps: { thresholds: [1] } } },
  status_labels: { online: 'Online', error: 'Offline' },
};
let configCalls = 0;
let serve = false;
globalThis.__api = async (url) => {
  if (url === '/api/config') { configCalls += 1; return serve ? cfg : null; }
  return null;
};
await import('./app/app.mjs');
const S = await import('./app/stubs/state.mjs');
const tick = () => new Promise(r => setImmediate(r));
const settle = async () => { for (let i = 0; i < 30; i++) await tick(); };
await settle();

// Phase 1 applied the cached document: the cadence/labels are visible, but the
// network has not answered and nothing may claim it has.
assert.equal(configCalls, 1, 'init() did not ask for /api/config exactly once');
assert.equal(S.state.benchmarkInterval, 3600, 'the cache did not seed the first paint');
assert.equal(S.state.configConfirmed, false,
  'the cached first paint claimed a network confirmation');
assert.equal(globalThis.__applied.length, 1);
assert.equal(globalThis.__applied[0].confirmed, false,
  'the cached apply was recorded as a network answer');

const retry = globalThis.__intervals.filter(i => i.ms === 15000);
assert.equal(retry.length, 1, 'the page owns more than one recovery tick');

// A failed Phase 2 must not close the gate: two ticks must both ask again.
retry[0].cb();
await settle();
assert.equal(configCalls, 2, 'the tick did not retry while the config was unconfirmed');
assert.equal(S.state.configConfirmed, false, 'a failed answer confirmed the config');
assert.equal(S.state.benchmarkInterval, 3600,
  'a failed answer replaced the cached cadence');
retry[0].cb();
await settle();
assert.equal(configCalls, 3, 'the second tick stopped retrying');
assert.equal(S.state.configConfirmed, false);

// A real network body confirms it, replaces the stale cache and paints the fleet.
serve = true;
retry[0].cb();
await settle();
assert.equal(configCalls, 4, 'the retry did not reach the network');
assert.equal(S.state.configConfirmed, true, 'a network body did not confirm the config');
assert.equal(S.state.benchmarkInterval, 7200,
  'the network body did not replace the cached cadence');
assert.ok(globalThis.__applied.some(a => a.confirmed && a.cfg === cfg),
  'the network apply was not recorded as confirmed');
assert.ok(globalThis.__scheduleUI.some(p => p && p.summary && p.providers
  && Array.isArray(p.models) && p.models.includes('P::a')),
  'the config arrival did not repaint the fleet: '
  + JSON.stringify(globalThis.__scheduleUI || []));

// Once confirmed, the tick stops polling.
retry[0].cb();
await settle();
assert.equal(configCalls, 4, 'the tick kept polling after the config was confirmed');
console.log('cached config retry ok');
""")


# ── A retry result must repaint the card it just moved ──────────────────────
# A4-4: the retry branch wrote status/degraded_source/uptime and adjusted the
# counts but never called `scheduleUI`, so a toast/fleet that said Degraded could
# sit above a card still painting Online for the retry delay, and an open modal
# missed the persisted retry row. The branch now schedules the same shape as the
# final one (without touching `last_test`).

def test_a_retry_result_schedules_the_same_repaint_as_a_final_result(tmp_path):
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _WS_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    (stubs / "frame.mjs").write_text(
        "export const scheduleUI = (payload) => { (globalThis.__scheduled ??= []).push(payload); };\n",
        encoding="utf-8")
    src = _read("ws.js")
    for target in ("state", "utils", "format", "api", "dom", "help", "notifications", "prefs",
                   "frame", "chart", "filter", "cache"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "ws.mjs").write_text(src, encoding="utf-8")

    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};
globalThis.location = { protocol: 'https:', host: 'stats.example' };
const sockets = [];
globalThis.WebSocket = class {
  constructor(url) { this.url = url; sockets.push(this); }
  close() {}
};
globalThis.document = { addEventListener() {}, getElementById: () => null };

const W = await import('./ws.mjs');
const S = await import('./stubs/state.mjs');
W.connectWS();
const ws = sockets[0];
ws.onopen({});

const key = 'P::a';
const entry = { id: key, provider: 'P', model_id: 'a', name: 'Alpha' };
S.state._modelMap[key] = entry;
S.state.models.push(entry);
const previous = {
  tps: 42.5, available: true, success: true, degraded: false,
  timestamp: '2026-01-01T00:00:00.000Z', test_type: 'benchmark',
};
S.state.metrics[key] = {
  status: 'online', testing: true, testing_type: 'benchmark',
  last_test: previous, last_success_test: previous,
  last_success_epoch: 1, last_benchmark_epoch: 1,
};
globalThis.__scheduled = [];

// The retry envelope the server sends between attempts on an Online model.
ws.onmessage({ data: JSON.stringify({
  type: 'result', model: key, test_type: 'benchmark', status: 'degraded',
  record: {
    retry_attempt: 1, retry_total: 2, available: true, success: true, degraded: true,
    timestamp: '2026-01-02T00:00:00.000Z', test_type: 'benchmark',
  },
}) });

const m = S.state.metrics[key];
assert.equal(m.status, 'degraded', 'the retry status did not land');
assert.equal(m.degraded_source ?? null, null);
assert.equal(m.retry_attempt, 1, 'the retry counters did not land');
assert.equal(m.last_test, previous, 'a retry replaced the last real benchmark');
assert.equal(m.last_success_test, previous, 'a retry replaced the last success');
assert.equal(globalThis.__scheduled.length, 1,
  'a retry moved status/counts but scheduled no repaint: '
  + JSON.stringify(globalThis.__scheduled || []));

const retry = globalThis.__scheduled[0];
assert.deepEqual(retry.models, [key], 'the retry repaint did not name the model');
assert.equal(retry.summary, true, 'the retry repaint did not refresh the fleet summary');
assert.equal(retry.providers, true, 'the retry repaint did not refresh the provider header');
assert.ok(retry.modal, 'the retry repaint did not pass the open-modal record');
assert.equal(retry.modal.modelId, key);
assert.equal(retry.modal.testType, 'benchmark');
assert.equal(retry.modal.record.retry_attempt, 1,
  'the modal record is not the retry row that was just persisted');

// A final result still replaces `last_test` and schedules the same shape.
const finalRecord = {
  available: true, success: true, degraded: false, tps: 55,
  timestamp: '2026-01-03T00:00:00.000Z', test_type: 'benchmark',
};
ws.onmessage({ data: JSON.stringify({
  type: 'result', model: key, test_type: 'benchmark', status: 'online',
  record: finalRecord,
}) });
assert.deepEqual(S.state.metrics[key].last_test, finalRecord,
  'a final result did not replace last_test');
assert.equal(S.state.metrics[key].retry_attempt, null,
  'a final result did not clear the retry marker');
assert.equal(globalThis.__scheduled.length, 2,
  'a final result stopped scheduling its repaint');
assert.deepEqual(globalThis.__scheduled[1].models, [key]);
assert.equal(globalThis.__scheduled[1].summary, true);
assert.equal(globalThis.__scheduled[1].providers, true);
assert.deepEqual(globalThis.__scheduled[1].modal.record, finalRecord);
console.log('retry repaint ok');
""")
