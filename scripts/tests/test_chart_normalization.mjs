// Node regression tests for card-chart normalization, modal bucket hardening,
// bucket-cache validation, and trend-delta formatting.
//
// The frontend modules are browser ES modules, so the few globals they touch at
// import time are stubbed before the dynamic imports below. `state` is the real
// singleton, mutated by the tests exactly as /api/config would populate it.
import { test } from 'node:test';
import assert from 'node:assert/strict';

const _storage = new Map();
globalThis.localStorage = {
  getItem: (k) => (_storage.has(k) ? _storage.get(k) : null),
  setItem: (k, v) => { _storage.set(k, String(v)); },
  removeItem: (k) => { _storage.delete(k); },
  clear: () => { _storage.clear(); },
};
globalThis.document = {
  addEventListener() {},
  removeEventListener() {},
  getElementById() { return null; },
  querySelectorAll() { return []; },
  documentElement: { classList: { toggle() {} } },
};
globalThis.window = {
  innerWidth: 1000,
  __APP_NAME__: 'test',
  __LOG_LEVEL__: 3,
  matchMedia: () => ({
    matches: false,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
  }),
  addEventListener() {},
  removeEventListener() {},
};
globalThis.requestAnimationFrame = (cb) => setTimeout(cb, 0);
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '#123456' });

const { state } = await import('../../frontend/js/state.js');
const {
  normalizeCardValue, cardZoneBounds, CARD_NORM_PAD, CARD_NORM_SPAN,
} = await import('../../frontend/js/chart-plugins.js');
const {
  normalizeCardSeries, _buildDatasets, _transformModalBuckets, formatTooltipItem, _calculateBuckets,
} = await import('../../frontend/js/chart-helpers.js');
const { trendDelta } = await import('../../frontend/js/format.js');

// Mirrors config/app.yaml color_thresholds (the shape /api/config ships).
state.colorThresholds = {
  tiers: [
    { label: 'Excellent', color: 'accent-400' },
    { label: 'Good', color: 'success-400' },
    { label: 'OK', color: 'warn-400' },
    { label: 'Bad', color: 'danger-400' },
    { label: 'Critical', color: 'danger-700' },
  ],
  tps: { higher_is_better: true, thresholds: [100, 50, 30, 15, 0] },
  ttft: { higher_is_better: false, thresholds: [1000, 3000, 5000, 10000, 0] },
  raw_p99_itl_ms: { higher_is_better: false, thresholds: [30, 80, 200, 500, 0] },
  chunk_token_ratio: { higher_is_better: false, thresholds: [1.5, 3.0, 5.0, 8.0, 0] },
};

function tierIndex(cfg, value) {
  for (let i = 0; i < cfg.thresholds.length; i++) {
    if (cfg.higher_is_better ? value >= cfg.thresholds[i] : value < cfg.thresholds[i]) return i;
  }
  return cfg.thresholds.length - 1;
}

function closeTo(actual, expected, eps = 1e-9) {
  assert.ok(Math.abs(actual - expected) <= eps, `${actual} != ${expected}`);
}

test('normalizeCardValue: higher-is-better keeps higher values higher', () => {
  const cfg = state.colorThresholds.tps;
  const values = [5, 15, 30, 50, 100];
  const norms = values.map(v => normalizeCardValue(v, 5, 100, cfg.higher_is_better));
  for (let i = 1; i < norms.length; i++) {
    assert.ok(norms[i] > norms[i - 1], `TPS ${values[i]} must plot above ${values[i - 1]}`);
    assert.ok(tierIndex(cfg, values[i]) < tierIndex(cfg, values[i - 1]), 'quality rank must match plot rank');
  }
  closeTo(norms[0], CARD_NORM_PAD);
  closeTo(norms[norms.length - 1], CARD_NORM_PAD + CARD_NORM_SPAN);
});

test('normalizeCardValue: lower-is-better inverts the axis (TTFT)', () => {
  const cfg = state.colorThresholds.ttft;
  const values = [12000, 6000, 4000, 2000, 500];
  const norms = values.map(v => normalizeCardValue(v, 500, 12000, cfg.higher_is_better));
  for (let i = 1; i < norms.length; i++) {
    assert.ok(norms[i] > norms[i - 1], `TTFT ${values[i]}ms must plot above ${values[i - 1]}ms`);
    assert.ok(tierIndex(cfg, values[i]) < tierIndex(cfg, values[i - 1]), 'quality rank must match plot rank');
  }
  // The verified defect: a critical 5000ms TTFT used to plot at the top.
  assert.ok(normalizeCardValue(5000, 500, 12000, false) < normalizeCardValue(200, 500, 12000, false));
});

test('normalizeCardValue: degenerate and null cases', () => {
  for (const hib of [true, false]) {
    assert.equal(normalizeCardValue(42, 42, 42, hib), 0.5);
    assert.equal(normalizeCardValue(null, 0, 100, hib), null);
  }
  assert.throws(() => normalizeCardValue(1, 0, 10), TypeError);
  assert.throws(() => normalizeCardValue(1, 0, 10, undefined), TypeError);
});

test('normalizeCardSeries: builder reads the direction from state config', () => {
  const tps = normalizeCardSeries([10, 50, 100], 'tps');
  assert.ok(tps[2] > tps[1] && tps[1] > tps[0]);
  const ttft = normalizeCardSeries([200, 1000, 5000], 'ttft');
  assert.ok(ttft[0] > ttft[1] && ttft[1] > ttft[2], 'fast TTFT must plot above slow TTFT');
  assert.equal(normalizeCardSeries([null, 100], 'tps')[0], null);
  assert.deepEqual(normalizeCardSeries([1, 2], 'not_configured'), [null, null]);
});

test('_buildDatasets: both speed series read "up = better"', () => {
  const buckets = [
    { tps: 100, ttft: 200, failure_count: 0, degraded_count: 0, count: 1, band_kind: 'p10p90' },
    { tps: 50, ttft: 1000, failure_count: 0, degraded_count: 0, count: 1, band_kind: 'p10p90' },
    { tps: 10, ttft: 5000, failure_count: 0, degraded_count: 0, count: 1, band_kind: 'p10p90' },
  ];
  const [tpsDS, ttftDS] = _buildDatasets(buckets, false, 'speed');
  assert.ok(tpsDS.data[0] > tpsDS.data[1] && tpsDS.data[1] > tpsDS.data[2], 'TPS must fall with TPS');
  assert.ok(ttftDS.data[0] > ttftDS.data[1] && ttftDS.data[1] > ttftDS.data[2],
    'TTFT must fall as TTFT rises (200ms plots above 5000ms)');
});

test('cardZoneBounds: bands and points share one helper and one direction', () => {
  const tpsCfg = state.colorThresholds.tps;
  const ttftCfg = state.colorThresholds.ttft;

  const tpsZones = cardZoneBounds(tpsCfg, 10, 200);
  assert.equal(tpsZones.length, 5);
  assert.equal(tpsZones[0].upper, Infinity);
  closeTo(tpsZones[1].lower, normalizeCardValue(50, 10, 200, true));
  closeTo(tpsZones[1].upper, normalizeCardValue(100, 10, 200, true));

  const ttftZones = cardZoneBounds(ttftCfg, 500, 12000);
  assert.equal(ttftZones[0].lower, -Infinity);
  closeTo(ttftZones[2].lower, normalizeCardValue(3000, 500, 12000, false));
  closeTo(ttftZones[2].upper, normalizeCardValue(5000, 500, 12000, false));

  // A value one step better than the threshold plots above the band boundary,
  // and one step worse plots below it, for both directions.
  const tpsBoundary = tpsZones[1].lower;
  assert.ok(normalizeCardValue(51, 10, 200, true) > tpsBoundary);
  assert.ok(normalizeCardValue(49, 10, 200, true) < tpsBoundary);

  const ttftBoundary = ttftZones[2].lower;
  assert.ok(normalizeCardValue(2999, 500, 12000, false) > ttftBoundary);
  assert.ok(normalizeCardValue(3001, 500, 12000, false) < ttftBoundary);

  assert.throws(() => cardZoneBounds({ thresholds: [1, 0] }, 0, 10), TypeError);
});

test('_transformModalBuckets: non-numeric metric shapes become null', () => {
  const [bucket] = _transformModalBuckets([{
    ts: 1,
    count: 1,
    tps: {},
    ttft_ms: { avg: null },
    raw_p99_itl_ms: '42',
    chunk_token_ratio: { avg: 5, p10: 4, p90: 6 },
    consistency_score: { avg: 70 },
    speed_score: null,
    reliability_score: { avg: NaN },
  }]);
  assert.equal(bucket.tps, null);
  assert.equal(bucket.tps_lo, null);
  assert.equal(bucket.ttft, null);
  assert.equal(bucket.p99, null);
  assert.equal(bucket.batch, 5);
  assert.equal(bucket.batch_lo, 4);
  assert.equal(bucket.batch_hi, 6);
  assert.equal(bucket.cs, 70);
  assert.equal(bucket.ss, null);
  assert.equal(bucket.rs, null);

  const ctx = {
    dataset: { label: 'TPS' },
    dataIndex: 0,
    chart: { _buckets: [{ tps: {} }], _bucketed: false },
  };
  assert.equal(formatTooltipItem(ctx), 'TPS: --');
});

test('formatTooltipItem: valid transformed bucket still formats', () => {
  const [bucket] = _transformModalBuckets([{
    ts: 1,
    count: 1,
    tps: { avg: 42.5, p10: 40, p90: 45 },
    ttft_ms: { avg: 800, p10: 700, p90: 900 },
  }]);
  const tpsCtx = { dataset: { label: 'TPS' }, dataIndex: 0, chart: { _buckets: [bucket], _bucketed: false } };
  assert.equal(formatTooltipItem(tpsCtx), 'TPS: 42.5');
  const ttftCtx = { dataset: { label: 'TTFT' }, dataIndex: 0, chart: { _buckets: [bucket], _bucketed: false } };
  assert.equal(formatTooltipItem(ttftCtx), 'TTFT: 800ms (P10\u2013P90: 700ms\u2013900ms)');
});

test('_calculateBuckets: corrupt cache is replaced, width change recomputes', () => {
  const KEY = 'mw_buckets2_modal';
  localStorage.clear();
  window.innerWidth = 1000;

  localStorage.setItem(KEY, 'abc');
  assert.equal(_calculateBuckets('modal'), 66);
  assert.deepEqual(JSON.parse(localStorage.getItem(KEY)), { w: 1000, n: 66 });

  localStorage.setItem(KEY, JSON.stringify({ w: 1000, n: 33 }));
  assert.equal(_calculateBuckets('modal'), 33, 'valid cache must be reused');

  window.innerWidth = 400;
  assert.equal(_calculateBuckets('modal'), 26, 'viewport change must recompute');
  assert.deepEqual(JSON.parse(localStorage.getItem(KEY)), { w: 400, n: 26 });

  localStorage.setItem(KEY, JSON.stringify({ w: 400, n: 9999 }));
  assert.equal(_calculateBuckets('modal'), 26, 'out-of-bounds count must be replaced');

  localStorage.setItem(KEY, JSON.stringify({ w: 400, n: 33 }));
  assert.equal(_calculateBuckets('modal'), 33);
  assert.equal(_calculateBuckets('modal', true), 26, 'force must bypass the cache');
});

test('trendDelta: every unit keeps a real nonzero change visible', () => {
  const stableCases = [
    { unit: 'pts', change: 0.3 },
    { unit: 'pp', change: 0.3 },
    { unit: 'ms', change: 0.3 },
    { unit: 't/s', change: 0.3 },
    { unit: '\u00d7', change: 0.3 },
    { unit: 's', change: 0.3 },
    { unit: '', change: 0.5 },
  ];
  for (const { unit, change } of stableCases) {
    const out = trendDelta({ direction: 'stable', change, unit });
    assert.notEqual(out, `\u00b10 ${unit}`.trim(), `${unit || '(unitless)'} printed zero for ${change}`);
    assert.ok(!out.startsWith('\u00b10 '), `${unit || '(unitless)'} printed zero: ${out}`);
    assert.match(out, /0\.\d/, `${unit || '(unitless)'} lost the nonzero fraction: ${out}`);
  }

  assert.equal(trendDelta({ direction: 'stable', change: 0.3, unit: 'pts' }), '\u00b10.3 pts');
  assert.equal(trendDelta({ direction: 'improving', change: 4.9, unit: 'pts' }), '+4.9 pts');
  assert.equal(trendDelta({ direction: 'degrading', change: 4.9, unit: 'pts' }), '-4.9 pts');
  assert.equal(trendDelta({ direction: 'improving', change: 0.04, unit: 't/s' }), '+0.04 t/s');
  assert.equal(trendDelta({ direction: 'degrading', change: 0.3, unit: 'pp' }), '-0.3 pp');
  assert.equal(trendDelta({ direction: 'stable', change: 0.3, unit: 'ms' }), '\u00b10.30 ms');
  assert.equal(trendDelta({ direction: 'stable', change: 0.3, unit: '\u00d7' }), '\u00b10.30 \u00d7');
  assert.equal(trendDelta(null), '');
  assert.equal(trendDelta({ change: 1 }), '');
});
