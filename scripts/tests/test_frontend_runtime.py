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
const tip = (label, bucket) => H.formatTooltipItem({
  dataset: { label }, dataIndex: 0,
  chart: { _buckets: [bucket], _bucketed: false },
});
const score = tip('Consistency', { cs: 72, count: 1 });
assert.ok(score.includes('pts'), 'score tooltip lost its unit: ' + score);
assert.ok(score.includes('72'), score);
for (const label of ['Speed', 'Reliability']) {
  assert.ok(tip(label, { ss: 60, rs: 60, count: 1 }).includes('pts'), label + ' tooltip lost its unit');
}
const tps = tip('TPS', { tps: 42.5, count: 1 });
assert.ok(!tps.includes('pts'), 'a TPS tooltip gained a score unit: ' + tps);
assert.ok(tps.includes('42.5'), tps);
const ms = tip('TTFT', { ttft: 1234, count: 1 });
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
    assert "_rangePillsHTML(ranges, rangeKey, availableRanges, 'range')" in modal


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
