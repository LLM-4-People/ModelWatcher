"""Executable guards for chart and service-worker runtime failures.

Each test reproduces the defect it protects: a canvas poisoned by an aborted
Chart.js construction, malformed server bucket rows that blanked the pane, a
score tooltip without its unit, a swallowed service-worker resubscribe, and any
catch block that neither logs nor re-throws.
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from _node_fixtures import node_fixture_module_type  # noqa: F401 - autouse fixture

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / "frontend" / "js"
SW = ROOT / "frontend" / "sw.js"

_NODE = shutil.which("node")


def _read(name: str) -> str:
    return (JS / name).read_text(encoding="utf-8")


def _run_node(tmp_path: Path, source: str) -> str:
    if not _NODE:
        pytest.skip("node is required for the executable frontend contracts")
    (tmp_path / "run.mjs").write_text(source, encoding="utf-8")
    proc = subprocess.run(
        [_NODE, str(tmp_path / "run.mjs")],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}\n{proc.stdout}"
    return proc.stdout


# ── D2: a failed construction must not poison the canvas for the session ─────

_CHART_STUBS = {
    "state.mjs": """
export const state = { charts: {}, metrics: {}, _modelMap: {}, colorThresholds: null };
// Live binding, like the real state.js: the loader memo must survive a second
// call or every caller starts another vendor load.
export let _chartReady = null;
export const LS = { CARD_VIEW: 'mw_card_view' };
export function setChartReady(promise) { _chartReady = promise; }
""",
    "utils.mjs": """
export const slug = (s) => String(s).replace(/[^a-zA-Z0-9]/g, '_');
export const logError = () => {};
export const logWarn = () => {};
export const logDebug = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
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
export const _axisConfig = () => ({});
export const chartOptions = () => ({ scales: { x: {} } });
export const _dataRange = () => ({ min: null, max: null });
export const _transformCardBuckets = () => [];
export const _transformModalBuckets = () => [];
export const _calculateBuckets = () => 10;
export const _hasCardViewData = () => false;
export const _readParentSize = () => ({ w: 300, h: 150 });
export const _phId = (id) => 'ph-' + id;
export const chartPhHTML = () => '';
""",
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
  classList: {
    hidden: false,
    add() { this.hidden = true; },
    remove() { this.hidden = false; },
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
    src = _read("chart.js")
    for target in ("state", "utils", "chart-plugins", "chart-helpers"):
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


# ── D2b: a rebuilt canvas must not inherit the previous modal's chart ────────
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


# ── D4: one malformed bucket row must not abort the transform ────────────────
_HELPER_STUBS = {
    "state.mjs": """
export const state = { colorThresholds: null, metrics: {}, _modelMap: {} };
export const LS = { BUCKET_CACHE: 'mw_buckets2_modal' };
export const CC = {
  tps: '#0ff', ttft: '#a0f', uptime: '#fa0', tails: '#f0a',
  batching: '#0aa', scoreC: '#1', scoreS: '#2', scoreR: '#3',
};
""",
    "utils.mjs": """
export const esc = (v) => String(v ?? '');
export const BP_SM = 640;
export const isMobileViewport = () => false;
export const isTouchDevice = () => false;
export const logWarn = () => {};
""",
    "format.mjs": """
// Mirrors frontend/js/format.js: chart-helpers imports the display-precision
// helper and the one metric label/unit owner, so the stub must expose the real
// behaviour rather than only the names this harness happens to assert on.
const METRIC_LABELS = {
  tps: 'TPS', ttft: 'TTFT', raw_p99_itl_ms: 'P99 ITL (raw)',
  chunk_token_ratio: 'Batching', consistency_score: 'Consistency',
  speed_score: 'Speed', reliability: 'Reliability',
};
const METRIC_UNITS = { tps: 't/s' };
const DISPLAY_SPEC = {
  tps: { dec: 1 }, uptime: { dec: 1 },
  raw_p99_itl_ms: { dec: 1, subMs: true, unitAt: 1000 },
  ttft: { dec: 1, subMs: true, unitAt: 1000 },
  chunk_token_ratio: { dec: 1 },
  effective_itl_tail_ratio: { dec: 1 },
  stall_count: { dec: 0 },
};
export function metricLabel(metric) { return METRIC_LABELS[metric] || metric; }
export function metricUnit(metric) { return METRIC_UNITS[metric] || ''; }
export function metricTitle(metric) {
  const unit = metricUnit(metric);
  return unit ? metricLabel(metric) + ' (' + unit + ')' : metricLabel(metric);
}
export function displayValue(metric, raw, dec = null) {
  if (raw == null) return raw;
  const n = Number(raw);
  if (!Number.isFinite(n)) return raw;
  const spec = DISPLAY_SPEC[metric] || {};
  const d = dec ?? spec.dec;
  if (d == null) return n;
  if (d === 0) return Math.round(n);
  if (spec.subMs && n !== 0 && Math.abs(n) < 1) return n;
  const scale = 10 ** d;
  let rounded = Math.round(n * scale) / scale;
  if (spec.unitAt && rounded >= spec.unitAt && n < spec.unitAt) rounded = spec.unitAt - 1 / scale;
  return rounded;
}
export const fmtMsCompactPlain = (v) => String(v);
export const fmtScore = (score) => (score == null
  ? '--'
  : Math.round(score) + '<span class="text-xs">pts</span>');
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
    src = _read("chart-helpers.js")
    for target in ("state", "utils", "format", "tooltips", "theme", "chart-plugins", "chart-palette"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "chart-helpers.mjs").write_text(src, encoding="utf-8")


def test_malformed_bucket_rows_are_dropped_not_thrown(tmp_path):
    """Regression: `_transformModalBuckets` guarded values with `_finiteMetric`
    but not the row or `ts`, so `[null, {ts:'oops'}]` threw inside `new Date()`
    and blanked the whole pane with no placeholder."""
    _write_helper_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const H = await import('./chart-helpers.mjs');
const rows = H._transformModalBuckets([null, { ts: 'oops' }, { ts: 1000, tps: 5 }]);
assert.equal(rows.length, 1, 'malformed rows were not dropped');
assert.equal(rows[0]._ts, 1000);
assert.equal(rows[0].tps, 5);
assert.equal(rows[0].timestamp, new Date(1000 * 1000).toISOString());

// Numeric strings are accepted, because the server has sent them.
const numeric = H._transformModalBuckets([{ ts: '2000', tps: 3 }]);
assert.equal(numeric.length, 1);
assert.equal(numeric[0]._ts, 2000);

// An all-malformed payload is an empty result, not an exception: the caller's
// bucket-count guard then shows the placeholder state.
assert.deepEqual(H._transformModalBuckets([null, { ts: 'oops' }]), []);
assert.deepEqual(H._transformModalBuckets(null), []);
assert.deepEqual(H._transformModalBuckets([undefined, 42, {}, { ts: NaN }]), []);

// The flat card transform shares the boundary.
assert.deepEqual(H._transformCardBuckets([null, { ts: 'x' }, { ts: 1000, tps: 5 }], 'speed').length, 1);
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

// Health: a failed check at t=1000 (no TTFT) and a success at t=1200.
const health = H._transformModalBuckets([
  { ts: 1000, count: 2, available_rate: 0, ttft_ms: null },
  { ts: 1200, count: 2, available_rate: 1, ttft_ms: 30 },
]);
assert.equal(health[0].failure_count, 2);
const domain = H._dataRange(health, 'health');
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
const speed = H._transformModalBuckets([
  { ts: 5000, count: 1, available_rate: 0, tps: null, ttft_ms: null },
  { ts: 9000, count: 1, available_rate: 1, tps: 40, ttft_ms: 20 },
]);
const sDomain = H._dataRange(speed, 'speed');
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


def _brace_body(src: str, open_brace: int) -> str:
    depth = 0
    for i in range(open_brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[open_brace + 1:i]
    return src[open_brace + 1:]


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


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    return text.strip()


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
            body = _strip_comments(_brace_body(src, match.end() - 1))
            if not _LOG_CALL.search(body):
                offenders.append((path.name, src[:match.start()].count("\n") + 1,
                                  "catch {" + " ".join(body.split())[:80] + "}"))
        for match in re.finditer(r"\.catch\(", src):
            handler = _strip_comments(_paren_body(src, match.end() - 1))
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
""",
    "utils.mjs": """
export const logError = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const esc = (v) => String(v ?? '');
export const isMobileViewport = () => window.innerWidth < 640;
export const watchBreakpoint = () => () => {};
export const _localDateISO = (val) => {
  const d = typeof val === 'number' ? new Date(val * 1000) : new Date(val);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
};
""",
    "api.mjs": """
export const fetchChartData = async () => null;
""",
    "chart.mjs": """
export const _transformModalBuckets = () => [];
export const _calculateBuckets = () => 10;
export const initChart = () => {};
export const updateChartView = () => false;
""",
}


def _write_range_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _RANGE_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("modal-ranges.js")
    for target in ("state", "utils", "api", "chart"):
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
""",
    "utils.mjs": """
export const logError = () => {};
export const logDebug = () => {};
export const logWarn = () => {};
export const logInfo = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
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
    assert notes.count("pushValidateAction(await validatePushSubscription(_getClientId()))") == 2, \
        "both push call sites must share the validate decision"
    assert "if (!v || !v.valid)" not in notes, "the 'falsy means dead' branch came back"
    assert "/api/push/validate" not in notes, "the validate URL belongs to api.js"


# ── A 304 config must be a no-op, not a TypeError in the recovery path ───────

_STATE_STUBS = {"utils.mjs": "export const _EPHEMERAL = [];\n"}


def test_apply_config_tolerates_a_missing_config(tmp_path):
    """Regression: `_applyCfg(await api('/api/config'))` dereferenced cfg on a
    304 (`api()` returns null by contract) and threw from the recovery timer."""
    app = _read("app.js")
    assert "function _applyCfg(cfg) {\n  // `api()` returns null for 304 as well as for transport/backend-down, so every\n  // caller (init, recovery poll) can pass a missing config. One guard here.\n  if (!cfg) return;\n" in app
    assert "_applyCfg(c)" in app, "the recovery path must keep calling the guarded owner"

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
S.applyConfig({ benchmark_interval_seconds: 1234 });
assert.equal(S.state.benchmarkInterval, 1234);
console.log('cfg guard ok');
""")


# ── An older poll must never overwrite a newer WS result ────────────────────

def test_phase_two_compares_the_cache_rendered_registry():
    """S1: `prevKeys` was captured after `applyProvidersData(providersData)`, so
    the Phase-2 comparison saw the network set twice and a stale cached card
    could survive the whole session."""
    app = _read("app.js")
    cache_capture = app.index("cachedKeys = modelKeys();")
    network_apply = app.index("applyProvidersData(providersData);")
    assert cache_capture < network_apply, (
        "the cache-rendered key set must be captured before the network providers replace it"
    )
    assert "const prevKeys = renderedFromCache ? cachedKeys : null;" in app
    assert "prevKeys = renderedFromCache ? modelKeys()" not in app


def test_metrics_merge_keeps_the_newer_snapshot(tmp_path):
    """`setMetrics` field-merged every incoming entry, so a Phase-2/reconnect
    poll that started before a WS result could leave `last_test` older than
    `last_success_test` while scores and uptime came from the poll."""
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
S.setMetrics({ 'P::a': {
  status: 'online', last_test: { tps: 111.1 }, last_success_test: { tps: 111.1 },
  scores: { consistency: 99, speed: 99, reliability: 99 }, uptime_pct: 99.9,
  last_benchmark_epoch: 200, last_success_epoch: 200, health_ts_epoch: 150,
} });

// Older (all three epochs behind the displayed entry): measurements survive.
S.setMetrics({ 'P::a': {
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

// Equal epoch: a merge is allowed.
S.setMetrics({ 'P::a': {
  status: 'online', last_test: { tps: 333.3 }, scores: { consistency: 88, speed: 88, reliability: 88 },
  uptime_pct: 88, last_benchmark_epoch: 200, last_success_epoch: 200, health_ts_epoch: 150,
} });
assert.equal(S.state.metrics['P::a'].last_test.tps, 333.3, 'an equal snapshot must merge');

// Newer: the incoming snapshot wins.
S.setMetrics({ 'P::a': {
  status: 'online', last_test: { tps: 444.4 }, scores: { consistency: 77, speed: 77, reliability: 77 },
  uptime_pct: 77, last_benchmark_epoch: 300, last_success_epoch: 300, health_ts_epoch: 320,
} });
assert.equal(S.state.metrics['P::a'].last_test.tps, 444.4, 'a newer snapshot was rejected');

// First load: no current entry means the payload installs unconditionally.
S.state.metrics = {};
S.setMetrics({ 'P::a': { status: 'online', last_test: { tps: 555.5 }, last_benchmark_epoch: 400 } });
assert.equal(S.state.metrics['P::a'].last_test.tps, 555.5);

// recalcCounts owns membership: a metrics key with no registry entry is dropped.
S.state.metrics['P::ghost'] = { status: 'online' };
S.recalcCounts();
assert.equal('P::ghost' in S.state.metrics, false, 'an unregistered metrics key survived recalcCounts');
assert.deepEqual(S.state._counts, { online: 1, degraded: 0, error: 0, testing: 0 });
console.log('metrics freshness ok');
""")


# ── A superseded socket must never write the live connection state ───────────

_WS_STUBS = {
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
export const carryFullAuditResult = (prev, next) => next ?? prev;
export const applyArchivedProjection = () => [];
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
""",
    "api.mjs": """
export const events = [];
export const api = async () => null;
export const fetchProviderMetrics = async () => null;
export function recoverBackend() { events.push('recover'); }
export const probeBackend = async () => false;
export function trackFail() { events.push('trackFail'); }
""",
    "dom.mjs": "export const refreshModelList = async () => null;\nexport const renderSchedule = () => {};\nexport const buildProviderSections = () => {};\nexport const modelKeys = () => new Set();\n",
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
    for target in ("state", "utils", "api", "dom", "help", "notifications", "prefs", "frame", "chart", "filter", "cache"):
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
    for target in ("state", "utils", "api", "dom", "help", "notifications", "prefs", "frame", "chart", "filter", "cache"):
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
  providerOrder: [], metrics: {}, fetchedProviders: new Set(),
  _deployVersion: null, _backendDown: false, clientRTT: null,
};
export function setMetrics() {}
export function applyConfig() {}
export const LS = { COLLAPSED: 'mw_collapsed', CLIENT_ID: 'mw_client_id' };
""",
    "utils.mjs": """
export const logError = () => {};
export const logWarn = () => {};
export const logInfo = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const reportClientError = () => {};
export const stripEphemeral = (x) => x;
""",
    "api.mjs": """
export { deployVersionAction } from '../../api/api.mjs';
export const api = (...args) => globalThis.__api(...args);
export const probeBackend = async () => false;
export const fetchProviderMetrics = async () => null;
export const fetchProviders = async () => null;
export const fetchModelInfoCapabilities = async () => null;
""",
    "tooltips.mjs": "export function initTooltips() {}\n",
    "chart.mjs": """
export function _resizeCharts() {}
export function invalidateBucketCache() {}
export function _fetchMetaClear() {}
""",
    "dom.mjs": """
export function renderSchedule() {}
export function toggleProvider() {}
export function toggleAllProviders() {}
export function applyProvidersData() {}
export function modelKeys() { return new Set(); }
export function buildProviderSections() {}
export function setScheduleUI() {}
export function mergeModelInfo() {}
""",
    "modal-loader.mjs": """
export function openModal() {}
export function closeModal() {}
""",
    "notifications.mjs": """
export function closeNotifPanel() {}
export function initNotifSystem() {}
export function initPush() { return Promise.resolve(); }
export function setCloseHelpPanel() {}
export function syncNotifSettingsUI() {}
""",
    "prefs.mjs": "export function buildNotifPrefs() { return {}; }\n",
    "help.mjs": """
export function closeHelpPanel() {}
export function initHelpPanel() {}
export function isHelpPanelOpen() { return false; }
export function setCloseNotifPanel() {}
export function renderHelpLegends() {}
""",
    "ws.mjs": """
export function connectWS() {}
export function updateWSStatus() {}
export function refreshCardBuckets() {}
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
    for target in ("state", "utils", "chart-plugins", "chart-helpers"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "chart.mjs").write_text(src, encoding="utf-8")

    for view in ("speed", "consistency", "scores", "health"):
        if not _NODE:
            pytest.skip("node is required for the executable frontend contracts")
        (tmp_path / "run.mjs").write_text(_COLD_CHART_PRELUDE + _COLD_CHART_BODY, encoding="utf-8")
        proc = subprocess.run(
            [_NODE, str(tmp_path / "run.mjs")],
            cwd=tmp_path, capture_output=True, text=True, timeout=120,
            env={**os.environ, "CHART_VIEW": view},
        )
        assert proc.returncode == 0, (
            f"{view}: cold-view harness failed:\n{proc.stderr}\n{proc.stdout}"
        )
        assert f"cold chart ok: {view}" in proc.stdout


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
    for target in ("state", "utils", "chart-plugins", "chart-helpers"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "chart.mjs").write_text(src, encoding="utf-8")


def test_every_view_waits_for_the_date_adapter_not_only_the_bundle(tmp_path):
    """Chart defined + adapter pending: queue, then build exactly once."""
    _write_adapter_harness(tmp_path)
    for view in _ADAPTER_VIEWS:
        if not _NODE:
            pytest.skip("node is required for the executable frontend contracts")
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
    "api.mjs": """
export const api = async () => null;
export function fetchProviderMetrics(...a) { return globalThis.__fetchProviderMetrics(...a); }
export function recoverBackend() { globalThis.__recovered = true; }
export const probeBackend = async () => false;
export function trackFail() { globalThis.__tracked = true; }
""",
    "dom.mjs": """
import { state } from '../state.mjs';
export const refreshModelList = async () => globalThis.__refreshModelList ? globalThis.__refreshModelList() : null;
export const renderSchedule = () => {};
export const buildProviderSections = () => { globalThis.__buildCalls = (globalThis.__buildCalls || 0) + 1; };
export const modelKeys = () => new Set(state.models.map(m => m.id));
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
    for target in ("utils", "api", "dom", "help", "notifications", "prefs", "frame", "chart", "filter", "cache"):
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
            tps_degraded_since: 11, ttft_degraded_since: 12, testing: true, testing_type: 'benchmark' },
  'P::b': { status: 'online' },
};
S.state.providerSummaries = { P: {
  counts: { online: 1, degraded: 0, error: 1, testing: 1 }, total: 2,
  scores: { consistency: 1 }, trends: {}, since_ts: 1,
} };
S.recalcCounts();
assert.deepEqual(S.state._counts, { online: 1, degraded: 0, error: 1, testing: 1 });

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
  record: { test_type: 'benchmark', available: true, success: true, timestamp: '2026-01-01T00:00:00.000Z' },
  uptime_pct: 99, test_type: 'benchmark', status: 'unknown', archived: true, archived_by: 'auto',
} } });
assert.equal(c.archived, true, 'the batch reconstruction dropped archived');
assert.equal(c.archived_by, 'auto');
assert.equal(S.state.metrics['P::c'].status, 'unknown');

// A single archived result does too.
delete c.archived; delete c.archived_by;
S.state.metrics['P::c'] = { status: 'online' };
send({ type: 'result', model: 'P::c', test_type: 'benchmark', status: 'unknown',
  archived: true, archived_by: 'manual',
  record: { test_type: 'benchmark', available: true, success: true, timestamp: '2026-01-01T00:00:01.000Z' } });
assert.equal(c.archived_by, 'manual');
assert.equal(S.state.metrics['P::c'].status, 'unknown');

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
    """The server half: one event carrying the keys actually archived, and
    nothing when `archive_models` defers (flush/prune failure or busy model)."""
    import asyncio
    import time

    import backend.scheduler as sch
    import backend.state as st
    from backend.metrics import make_cache_entry

    key = "P::offline"
    now = time.time()
    monkeypatch.setattr(st, "model_registry", [
        {"id": key, "provider": "P", "model_id": "offline", "name": "offline"},
    ])
    monkeypatch.setattr(st, "model_cache", {
        key: make_cache_entry(status="error", degraded_since=now - 1000),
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

    async def archive_all(keys, source):
        assert source == "auto"
        return set(keys)

    monkeypatch.setattr(sch.db, "archive_models", archive_all)
    asyncio.run(sch.apply_auto_archive())
    events = [m for m in sent if m.get("type") == "archive"]
    assert len(events) == 1, f"expected exactly one archive event, got {events}"
    assert events[0]["models"] == {key: "auto"}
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
    "state.mjs": "export const state = { colorThresholds: {} };\n",
    "utils.mjs": "export const esc = (v) => String(v ?? '');\n",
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


# ── A7-05/08/09: exact populations on the chart payloads ────────────────────

def test_exact_marker_counts_beat_rounded_rates(tmp_path):
    """The published rates are rounded to 3 dp. In a 2,501-final cell one
    failure (1/2501 = 1.0 after rounding) vanished and two degraded finals
    reconstructed as three. The exact integer counts are the unrounded transport."""
    _write_helper_harness(tmp_path)
    _run_node(tmp_path, r"""
import assert from 'node:assert/strict';
const H = await import('./chart-helpers.mjs');

const [big] = H._transformModalBuckets([{
  ts: 1000, count: 2501, available_rate: 1.0, degraded_rate: 0.001,
  failure_count: 1, degraded_count: 2,
}]);
assert.equal(big.count, 2501);
assert.equal(big.failure_count, 1, 'the exact failure count was rounded away');
assert.equal(big.degraded_count, 2, 'the exact degraded count was reconstructed from a rate');

// Legacy payload: no integer counts, so the rate reconstruction still applies.
const [legacy] = H._transformModalBuckets([
  { ts: 1000, count: 2501, available_rate: 1.0, degraded_rate: 0.001 },
]);
assert.equal(legacy.failure_count, 0);
assert.equal(legacy.degraded_count, 3);

// Two failures round the published rate to 0.999; the integer is authoritative.
const [two] = H._transformModalBuckets([
  { ts: 1000, count: 2501, available_rate: 0.999, failure_count: 2 },
]);
assert.equal(two.failure_count, 2);

// The card transform shares the same boundary.
const [card] = H._transformCardBuckets([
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

const shared = [{
  ts: 1000, count: 1, available_rate: 1.0, degraded_rate: 0.0,
  failure_count: 0, degraded_count: 0,
}];
const scores = [{
  consistency_score: 90, speed_score: 80, reliability_score: 8.3,
  check_count: 6, check_failure_count: 5, check_degraded_count: 0,
}];
const [card] = H._transformCardBuckets({ shared, scores }, 'scores');
assert.equal(card.count, 1, 'the benchmark series count was overwritten');
assert.equal(card.check_count, 6, 'the all-check population was lost');
assert.equal(card.check_failure_count, 5);
assert.equal(card.check_degraded_count, 0);
assert.equal(card.rs, 8.3);

const [modal] = H._transformModalBuckets([{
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
const [speed] = H._transformModalBuckets([{ ts: 1000, count: 3, tps: 10, ttft_ms: 200 }]);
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

// 9 clean + 1 degraded health finals.
const [degraded] = H._transformModalBuckets([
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
const [exact] = H._transformModalBuckets([
  { ts: 1000, count: 10, available_rate: 1.0, degraded_rate: 0.1, degraded_count: 1, failure_count: 0 },
]);
assert.equal(exact.degraded_count, 1);

// A failed health final still reconstructs from the rate (legacy payload).
const [failed] = H._transformModalBuckets([
  { ts: 1000, count: 10, available_rate: 0.9 },
]);
assert.equal(failed.failure_count, 1);
console.log('health degraded markers ok');
""")


def test_date_picker_reports_apply_and_clear_through_callbacks(tmp_path):
    """The split's boundary: the calendar hands back a window, not a range key.

    Apply must report local-day start and end-of-day, then close and restore
    focus; Clear must run the caller's default-range rule (the picker has none).
    """
    _write_range_harness(tmp_path)
    _run_node(tmp_path, r"""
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
assert.equal(applied.u, new Date(2026, 2, 20, 23, 59, 59).getTime() / 1000);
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


def test_date_popover_placement_is_one_rule_for_both_viewports(tmp_path):
    """Placement was inline math computed once at open. The pure rule is now
    re-applied on every breakpoint crossing; this locks its matrix (clamp,
    flip, narrow shrink, sheet)."""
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

const atRight = D._datePopoverPlacement(anchor(40, 1260), desktop, false, 300);
assert.equal(atRight.left, 1280 - 268 - 8, 'a right-edge trigger pushed the panel off-screen');

const flipped = D._datePopoverPlacement(anchor(600, 600), { width: 1280, height: 700 }, false, 300);
assert.equal(flipped.top, 600 - 300 - 6, 'the panel did not flip above the trigger');

const clamped = D._datePopoverPlacement(anchor(10, 600), { width: 1280, height: 120 }, false, 400);
assert.equal(clamped.top, 8, 'a flipped panel above the viewport was not clamped');

const narrow = D._datePopoverPlacement(anchor(10, 0), { width: 260, height: 700 }, false, 200);
assert.equal(narrow.width, 244, 'the panel did not shrink to a narrow viewport');
assert.equal(narrow.left, 8);

const sheet = D._datePopoverPlacement(anchor(10, 200), { width: 375, height: 700 }, true, 300);
assert.deepEqual(sheet, { mode: 'sheet', cssText: 'position:fixed;bottom:0;left:0;right:0;' },
  'the compact mode is not the CSS sheet');

const source = (await import('node:fs')).readFileSync('./datepicker.mjs', 'utf8');
assert.ok(source.includes('watchBreakpoint(() => _applyDatePopoverMode())'),
  'the popover mode is not re-applied on a breakpoint crossing');
assert.ok(source.includes('if (_watchUnwatch) { _watchUnwatch(); _watchUnwatch = null; }'),
  'closing the popover leaves its breakpoint watcher registered');
console.log('popover placement ok');
""")
