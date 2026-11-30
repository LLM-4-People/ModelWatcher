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
  normalizeCardValue, cardZoneBounds, cardZonesPlugin, CARD_NORM_PAD, CARD_NORM_SPAN,
  _SCORE_THRESHOLDS, cardZoneLabel, ZONE_BANDS_FALLBACK_LABEL, dayBoundaryPlugin,
} = await import('../../frontend/js/chart-plugins.js');
const {
  normalizeCardSeries, _buildDatasets, _transformModalBuckets, formatTooltipItem, _calculateBuckets,
} = await import('../../frontend/js/chart-helpers.js');
const {
  trendDelta, fmtScore, fmtMsCompact, fmtMsCompactPlain, fmtLatency, fmtTTFT, SCORE_TIERS,
} = await import('../../frontend/js/format.js');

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

// Drive the real painter with a fake chart. Bands are filled in tier order, so
// calls[i] is the painted rectangle for tier i and its `y` is the top pixel.
function paintCardBands(view, bucketKey, values) {
  const calls = [];
  const ctx = {
    save() {}, restore() {}, beginPath() {}, rect() {}, clip() {},
    createLinearGradient() { return { addColorStop() {} }; },
    fillRect(x, y, w, h) { calls.push({ x, y, w, h }); },
  };
  const top = 0, bottom = 100;
  const pixelFor = (v) => bottom - v * (bottom - top);
  const chart = {
    _view: view,
    _full: false,
    _buckets: values.map(v => ({ [bucketKey]: v })),
    chartArea: { left: 0, right: 100, top, bottom },
    scales: { y: { getPixelForValue: pixelFor } },
    canvas: { attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } },
    ctx,
  };
  cardZonesPlugin.beforeDatasetsDraw(chart);
  return { calls, pixelFor, chart };
}

test('card tier bands agree with the plotted direction (pixel order)', () => {
  // One representative value per tier, best first. The domain is their min/max.
  const cases = [
    { view: 'speed', bucket: 'tps', cfgKey: 'tps', values: [150, 70, 40, 20, 5] },
    { view: 'health', bucket: 'ttft', cfgKey: 'ttft', values: [500, 2000, 4000, 7000, 11000] },
    { view: 'consistency', bucket: 'p99', cfgKey: 'raw_p99_itl_ms', values: [10, 50, 100, 300, 800] },
  ];

  for (const { view, bucket, cfgKey, values } of cases) {
    const cfg = state.colorThresholds[cfgKey];
    const hib = cfg.higher_is_better;
    const min = Math.min(...values);
    const max = Math.max(...values);
    const { calls, pixelFor } = paintCardBands(view, bucket, values);
    const yFor = (v) => pixelFor(normalizeCardValue(v, min, max, hib));

    assert.equal(calls.length, 5, `${view}: expected 5 painted bands`);
    for (let i = 1; i < calls.length; i++) {
      assert.ok(calls[i].y > calls[i - 1].y,
        `${view}: band ${i} must sit below band ${i - 1} (${calls[i - 1].y} -> ${calls[i].y})`);
    }

    // Each representative point must fall inside its own tier's painted band.
    for (let i = 0; i < values.length; i++) {
      const y = yFor(values[i]);
      const band = calls[i];
      assert.ok(y >= band.y - 1e-6 && y <= band.y + band.h + 1e-6,
        `${view}: ${values[i]} (y=${y}) must land in band ${i} [${band.y}, ${band.y + band.h}]`);
    }

    // One step better than a threshold plots above its band boundary; one step
    // worse plots below it.
    for (let i = 0; i < cfg.thresholds.length - 1; i++) {
      const t = cfg.thresholds[i];
      const boundaryY = calls[i + 1].y;
      const better = hib ? t + 1 : t - 1;
      const worse = hib ? t - 1 : t + 1;
      assert.ok(yFor(better) < boundaryY,
        `${view}: ${better} (better than ${t}) must plot above boundary ${boundaryY}`);
      assert.ok(yFor(worse) > boundaryY,
        `${view}: ${worse} (worse than ${t}) must plot below boundary ${boundaryY}`);
    }

    assert.ok(yFor(values[0]) < yFor(values[4]),
      `${view}: the best tier must plot above the worst tier`);
  }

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
  assert.equal(_calculateBuckets(), 66);
  assert.deepEqual(JSON.parse(localStorage.getItem(KEY)), { w: 1000, n: 66 });

  localStorage.setItem(KEY, JSON.stringify({ w: 1000, n: 33 }));
  assert.equal(_calculateBuckets(), 33, 'valid cache must be reused');

  window.innerWidth = 400;
  assert.equal(_calculateBuckets(), 26, 'viewport change must recompute');
  assert.deepEqual(JSON.parse(localStorage.getItem(KEY)), { w: 400, n: 26 });

  localStorage.setItem(KEY, JSON.stringify({ w: 400, n: 9999 }));
  assert.equal(_calculateBuckets(), 26, 'out-of-bounds count must be replaced');

  localStorage.setItem(KEY, JSON.stringify({ w: 400, n: 33 }));
  assert.equal(_calculateBuckets(), 33);
  assert.equal(_calculateBuckets(true), 26, 'force must bypass the cache');
});

test('fmtScore: composite scores keep the decimal their tier was read from', () => {
  const html = fmtScore(71.5);
  assert.ok(html.startsWith('71.5'), `expected 71.5 points, got ${html}`);
  assert.ok(html.includes('>pts</span>'), `expected pts unit, got ${html}`);
  assert.ok(!html.includes('%'), `score must not render a percent sign: ${html}`);
  // 79.6 is Good by colour and by the 60-<80 filter bucket; printing 80 put the
  // badge in the next tier while its colour and bucket stayed on 79.6.
  assert.ok(fmtScore(79.6).startsWith('79.6'), fmtScore(79.6));
  assert.ok(fmtScore(80).startsWith('80<'), `whole scores trim the .0: ${fmtScore(80)}`);
  assert.ok(fmtScore(71).startsWith('71<'), fmtScore(71));
  assert.ok(fmtScore(0).startsWith('0<'), fmtScore(0));
  assert.equal(fmtScore(null), '--');
});

test('sub-millisecond formatting keeps nonzero precision', () => {
  const cases = [
    [0.005, '0.005'],
    [0.02, '0.02'],
    [0.5, '0.50'],
    [1, '1'],
    [1.04, '1'],
    [1.4, '1.4'],
    [2.5, '2.5'],
    [10, '10'],
    [120, '120'],
    [999.6, '999.6'],
    [999.96, '999.9'],
  ];
  for (const [value, expected] of cases) {
    assert.equal(fmtMsCompactPlain(value, 1), `${expected}ms`, `plain ${value}ms`);
    assert.equal(
      fmtMsCompact(value, 1),
      `${expected}<span class="text-xs font-normal text-text-faint">ms</span>`,
      `compact ${value}ms`,
    );
  }
  assert.equal(fmtLatency(0.02), '0.02ms');
  assert.equal(fmtMsCompactPlain(0, 1), '0ms');
  assert.equal(fmtMsCompactPlain(0.0004, 1), '<0.001ms');
});

test('fmtTTFT prints the value its colour tier was read from', () => {
  // 999.6ms is Excellent (<1000ms) and must print 999.6ms, not 1000ms with the
  // ms unit, which reads as a second yet keeps the Excellent colour.
  const near = fmtTTFT(999.6);
  assert.ok(near.startsWith('999.6<'), near);
  assert.ok(near.includes('>ms</span>'), near);
  assert.equal(fmtTTFT(2.5), '2.5<span class="text-xs font-normal text-text-faint">ms</span>');
  assert.equal(fmtTTFT(1000), '1.00<span class="text-xs font-normal text-text-faint">s</span>');
  assert.equal(fmtLatency(2.5), '2.5ms');
  assert.equal(fmtLatency(999.6), '999.6ms');
});

test('dayBoundary separators stay on local midnight across a DST change', () => {
  const prevTZ = process.env.TZ;
  process.env.TZ = 'America/New_York';
  try {
    const start = new Date(2026, 2, 6, 12, 0, 0).getTime();
    const end = new Date(2026, 2, 10, 12, 0, 0).getTime();
    const drawn = [];
    const ctx = {
      save() {}, restore() {}, beginPath() {}, lineTo() {}, stroke() {}, setLineDash() {},
      moveTo(x) { drawn.push(x); },
    };
    const chart = {
      _full: true,
      chartArea: { left: 0, right: end + 1, top: 0, bottom: 100 },
      scales: { x: { type: 'time', min: start, max: end, getPixelForValue: (v) => v } },
      ctx,
    };
    dayBoundaryPlugin.beforeDatasetsDraw(chart);

    assert.equal(drawn.length, 4, `expected Mar 7-10 separators, got ${drawn.length}`);
    for (const t of drawn) {
      const d = new Date(t);
      assert.equal(d.getHours(), 0, `${d.toString()} is not local midnight`);
      assert.equal(d.getMinutes(), 0);
      assert.equal(d.getSeconds(), 0);
      assert.equal(d.getMilliseconds(), 0);
    }
    const span = drawn[2] - drawn[1];
    assert.equal(span, 23 * 3600 * 1000, 'spring-forward day is 23h, not 24h');
  } finally {
    if (prevTZ === undefined) delete process.env.TZ;
    else process.env.TZ = prevTZ;
  }
});

test('score tier bands read their thresholds from SCORE_TIERS', () => {
  assert.deepEqual(_SCORE_THRESHOLDS.thresholds, SCORE_TIERS.map(t => t.min));
  assert.equal(_SCORE_THRESHOLDS.higher_is_better, true);
  // A band change must come from the one owner: the first boundary is the
  // normalized SCORE_TIERS[0].min, not a second hardcoded list.
  const bounds = cardZoneBounds(_SCORE_THRESHOLDS, 0, 100);
  assert.equal(bounds.length, SCORE_TIERS.length);
  assert.equal(bounds[0].lower, normalizeCardValue(SCORE_TIERS[0].min, 0, 100, true));
});

test('card bands name the primary metric on the canvas', () => {
  assert.equal(cardZoneLabel('speed'), 'TPS tier bands');
  assert.equal(cardZoneLabel('consistency'), 'P99 ITL tier bands');
  assert.equal(cardZoneLabel('health'), 'TTFT tier bands');
  assert.equal(cardZoneLabel('scores'), 'Scores tier bands');
  assert.equal(cardZoneLabel('unknown'), ZONE_BANDS_FALLBACK_LABEL);
  assert.equal(ZONE_BANDS_FALLBACK_LABEL, 'Tier bands');

  const { chart } = paintCardBands('speed', 'tps', [60, 45]);
  assert.equal(chart.canvas.attrs['aria-label'], 'TPS tier bands');
  assert.equal(chart.canvas.attrs.title, 'TPS tier bands');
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
  // stats.py's sliding-median metrics already carry the sign. All four
  // direction/unit outcomes must render one sign, never a double minus.
  assert.equal(trendDelta({ direction: 'improving', change: 4.9, unit: 't/s' }), '+4.90 t/s',
    'higher-is-better rising is positive');
  assert.equal(trendDelta({ direction: 'degrading', change: -4.9, unit: 't/s' }), '-4.90 t/s',
    'higher-is-better falling is negative, not "--4.90"');
  assert.equal(trendDelta({ direction: 'improving', change: 900, unit: 'ms' }), '+900.00 ms',
    'lower-is-better falling (faster) is positive');
  assert.equal(trendDelta({ direction: 'degrading', change: -900, unit: 'ms' }), '-900.00 ms',
    'lower-is-better rising (slower) is negative');
  assert.equal(trendDelta(null), '');
  assert.equal(trendDelta({ change: 1 }), '');
});
