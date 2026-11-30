"""Executable guards for chart and service-worker runtime failures.

Each test reproduces the defect it protects: a canvas poisoned by an aborted
Chart.js construction, malformed server bucket rows that blanked the pane, a
score tooltip without its unit, a swallowed service-worker resubscribe, and any
catch block that neither logs nor re-throws.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / "frontend" / "js"
SW = ROOT / "frontend" / "sw.js"

_NODE = shutil.which("node")


def _read(name: str) -> str:
    return (JS / name).read_text(encoding="utf-8")


def _run_node(tmp_path: Path, source: str) -> None:
    if not _NODE:
        pytest.skip("node is required for the executable frontend contracts")
    (tmp_path / "run.mjs").write_text(source, encoding="utf-8")
    proc = subprocess.run(
        [_NODE, str(tmp_path / "run.mjs")],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}\n{proc.stdout}"


# ── D2: a failed construction must not poison the canvas for the session ─────

_CHART_STUBS = {
    "state.mjs": """
export const state = { charts: {}, metrics: {}, _modelMap: {}, colorThresholds: null };
export const _chartReady = null;
export const LS = { CARD_VIEW: 'mw_card_view' };
export function setChartReady() {}
""",
    "utils.mjs": """
export const slug = (s) => String(s).replace(/[^a-zA-Z0-9]/g, '_');
export const logError = () => {};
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
export function showTip() {}
export function hideTip() {}
""",
    "theme.mjs": "export const chartColors = () => ({ failure: '#ef4444', degraded: '#f59e0b', tick: '#999' });\n",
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
    for target in ("state", "utils", "format", "tooltips", "theme", "chart-plugins"):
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
export const BP_SM = 640;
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
    (tmp_path / "modal-ranges.mjs").write_text(src, encoding="utf-8")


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


# ── A superseded socket must never write the live connection state ───────────

_WS_STUBS = {
    "state.mjs": """
export const state = {
  ws: null, _wsConnected: false, _wsRestarting: false, _lastWsMsg: 0,
  _backendDown: false, _apiFailStreak: 0, charts: {}, metrics: {},
  fetchedProviders: new Set(), _providerDataAt: {},
};
export const setMetrics = () => {};
export const adjustCount = () => {};
export const applyConfig = () => {};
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
    "dom.mjs": "export const refreshModelList = async () => null;\nexport const renderSchedule = () => {};\n",
    "help.mjs": "export const renderHelpLegends = () => {};\n",
    "notifications.mjs": """
export const handleNotification = () => {};
export const refreshNotifHistory = () => {};
export const syncNotifSettingsUI = () => {};
""",
    "prefs.mjs": "export const syncWSPrefs = () => {};\n",
    "frame.mjs": "export const scheduleUI = () => {};\n",
    "chart.mjs": "export const clearModelChartCache = () => {};\nexport const getCardView = () => 'speed';\n",
    "filter.mjs": "export const refreshScoreRanges = () => {};\n",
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


# ── Reachability is not success: a reasoning-only 200 is still a failure ────
# Regression: the benchmark branch advanced `last_success_test` /
# `last_success_epoch` on `isOK(record)`, which only says the endpoint answered.
# A reasoning-only 200 (available=true, success=false) overwrote the last real
# success, and the card rendered "✗ Bench 0s · OK 0s". `_wsLogTag` reported OK.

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
"""


def test_reachable_but_failed_benchmark_never_becomes_last_success(tmp_path):
    """`last_success_*` gates on success && !degraded, while the Health slot
    keeps reachability and the log tag reports Fail."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _WS_LAST_SUCCESS_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("ws.js")
    for target in ("state", "utils", "api", "dom", "help", "notifications", "prefs", "frame", "chart", "filter", "cache"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "ws.mjs").write_text(src, encoding="utf-8")

    _run_node(tmp_path, _WS_LAST_SUCCESS_PRELUDE + r"""
const W = await import('./ws.mjs');
const S = await import('./stubs/state.mjs');

const previous = { tps: 42, timestamp: '2026-01-01T00:00:00.000Z' };
S.state.metrics['P::m'] = {
  status: 'online',
  last_test: previous,
  last_success_test: previous,
  last_success_epoch: 111,
  last_benchmark_epoch: 111,
};
W.connectWS();
const ws = sockets[0];
ws.onopen({});

ws.onmessage({ data: JSON.stringify({
  type: 'result', model: 'P::m', test_type: 'benchmark', status: 'error',
  record: {
    available: true, success: false, degraded: false,
    timestamp: '2026-01-02T00:00:00.000Z', test_type: 'benchmark',
    error: 'stopped without answering',
  },
}) });

const m = S.state.metrics['P::m'];
assert.equal(m.last_success_test, previous, 'a reachable failure replaced the last success record');
assert.equal(m.last_success_epoch, 111, 'a reachable failure advanced last_success_epoch');
assert.equal(m.last_test.success, false, 'the failed benchmark was not recorded as last_test');
assert.equal(m.health_success, true, 'reachability must still satisfy the Health slot');
assert.ok(logs.some((line) => line.includes('Result') && line.includes('P::m') && line.includes('Fail')),
  'the result log line did not report Fail: ' + JSON.stringify(logs));
assert.ok(!logs.some((line) => line.includes('P::m') && /\bOK\b/.test(line)),
  'a reachable failure was logged as OK: ' + JSON.stringify(logs));

// A real success still advances both fields.
ws.onmessage({ data: JSON.stringify({
  type: 'result', model: 'P::m', test_type: 'benchmark', status: 'online',
  record: {
    available: true, success: true, degraded: false,
    timestamp: '2026-01-03T00:00:00.000Z', test_type: 'benchmark', tps: 50,
  },
}) });
assert.equal(m.last_success_test.success, true, 'a genuine success did not advance last_success_test');
assert.equal(m.last_success_test.tps, 50);
assert.equal(m.last_success_epoch, Date.parse('2026-01-03T00:00:00.000Z') / 1000);
console.log('ws last success ok');
""")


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


# ── The deploy poll stores the version once ─────────────────────────────────

def test_deploy_poll_assigns_the_version_exactly_once():
    """The poll wrote `state._deployVersion` before and after the reload branch;
    one owner per fact means the duplicate assignment must stay gone."""
    app = _read("app.js")
    block = re.search(
        r"api\('/api/deploy-version'\)\.then\(d => \{\s*\n\s*if \(!d \|\| !d\.version\) return;(.*?)\n    \}\)\.catch",
        app,
        re.S,
    )
    assert block, "the 60s deploy poll callback was not found"
    body = block.group(1)
    assert body.count("state._deployVersion = d.version;") == 1, (
        "the deploy poll stores the same version more than once"
    )
    assert "deployVersionAction(state._deployVersion, d.version)" in body
    assert "if (action === 'reload')" in body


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
