// Node regression tests for card-chart normalization, modal bucket hardening,
// bucket-cache validation, and trend-delta formatting.
//
// The frontend modules are browser ES modules, so the few globals they touch at
// import time are stubbed before the dynamic imports below. `state` is the real
// singleton, mutated by the tests exactly as /api/config would populate it.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';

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
  _SCORE_THRESHOLDS, dayBoundaryPlugin,
} = await import('../../frontend/js/chart-plugins.js');
const {
  normalizeCardSeries, _buildDatasets, formatTooltipItem, chartOptions, chartAriaLabel,
} = await import('../../frontend/js/chart-helpers.js');
const {
  _transformModalBuckets, _calculateBuckets,
} = await import('../../frontend/js/chart-scale.js');
const { recolorChartDatasets } = await import('../../frontend/js/chart-palette.js');
const {
  trendDelta, fmtScore, fmtScoreValue, fmtMsCompact, fmtMsCompactPlain, fmtLatency, fmtTTFT,
  scoreTiers, tierCount, scoreColor, displayValue, displayScore,
  fmtTps, fmtUptime, fmtBatching, fmtTail, fmtCritical,
  tpsColor, ttftColor, uptimeColor, p99ItlColor, tailColor, batchingColor, stallColor,
  metricLabel, metricTitle, TIER_TEXT,
} = await import('../../frontend/js/format.js');
const {
  filter, scoreDefs, invalidateScoreDefs, scoreBucketFor, refreshScoreRanges,
} = await import('../../frontend/js/filter.js');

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
  effective_itl_tail_ratio: { higher_is_better: false, thresholds: [2.0, 4.0, 10, 25, 0] },
  uptime: { higher_is_better: true, thresholds: [99, 95, 85, 50, 0] },
  stall_count: { higher_is_better: false, thresholds: [1, 2, 3, 15, 0] },
};
// /api/config ships this label map (backend/state.py METRIC_LABELS). Charts
// resolve legend/axis/tooltip names through it.
state.metricLabels = {
  tps: 'TPS', ttft: 'TTFT', stall_count: 'Stalls',
  raw_p99_itl_ms: 'P99 ITL (raw)', chunk_token_ratio: 'Batching',
  consistency_score: 'Consistency', speed_score: 'Speed', reliability: 'Reliability',
};

const SHIPPED_CONFIG = state.colorThresholds;
const SHIPPED_TIERS = SHIPPED_CONFIG.tiers;

// Swap only the tier schema; metric configs are irrelevant to score bands.
function withTiers(tiers) {
  state.colorThresholds = { ...SHIPPED_CONFIG, tiers };
}

function restoreShippedTiers() {
  state.colorThresholds = SHIPPED_CONFIG;
}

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
    { tps: 100, ttft: 200, failure_count: 0, degraded_count: 0, count: 1 },
    { tps: 50, ttft: 1000, failure_count: 0, degraded_count: 0, count: 1 },
    { tps: 10, ttft: 5000, failure_count: 0, degraded_count: 0, count: 1 },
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
    chunk_token_ratio: { avg: 5, band_low: 4, band_high: 6 },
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
    tps: { avg: 42.5, band_low: 40, band_high: 45 },
    ttft_ms: { avg: 800, band_low: 700, band_high: 900 },
  }]);
  const tpsCtx = { dataset: { label: 'TPS', _metricKey: 'tps', _bucketKey: 'tps' }, dataIndex: 0, chart: { _buckets: [bucket], _bucketed: false } };
  assert.equal(formatTooltipItem(tpsCtx), 'TPS: 42.5 t/s');
  const ttftCtx = { dataset: { label: 'TTFT', _metricKey: 'ttft', _bucketKey: 'ttft' }, dataIndex: 0, chart: { _buckets: [bucket], _bucketed: false } };
  assert.equal(formatTooltipItem(ttftCtx), 'TTFT: 800ms (Min\u2013max: 700ms\u2013900ms)');
});

// Regression: the tooltip mean and band went through fmtMsCompactPlain, the
// two-decimal axis cap. A 4996 ms point is coloured from 4996 (OK) but read
// "5.00s" (the 5000 ms Bad string), and 999.96 read "1000ms" below the unit
// boundary. A tooltip is a measurement surface; the axis keeps its own cap.
test('tooltip and aria print the latency family at the measured resolution', () => {
  const ttftCtx = (bucket) => ({
    dataset: { label: 'TTFT', _metricKey: 'ttft', _bucketKey: 'ttft' },
    dataIndex: 0,
    chart: { _buckets: [bucket], _bucketed: false },
  });

  const [slow] = _transformModalBuckets([{
    ts: 1000,
    count: 1,
    ttft_ms: { avg: 4996, band_low: 4800, band_high: 5100 },
  }]);
  assert.equal(
    formatTooltipItem(ttftCtx(slow)),
    'TTFT: 4.996s (Min\u2013max: 4.80s\u20135.10s)',
  );

  // The canvas name reuses fmtTTFT's number and unit, so it already round-trips
  // 4996; this pins that the tooltip change did not touch the aria path.
  const aria = chartAriaLabel([slow], 'speed', true);
  assert.ok(aria.includes('TTFT median 4.996 s'), aria);

  const [boundary] = _transformModalBuckets([{
    ts: 1000,
    count: 1,
    ttft_ms: { avg: 999.96 },
  }]);
  assert.equal(formatTooltipItem(ttftCtx(boundary)), 'TTFT: 999.9ms');

  // The axis is a scale mark, not a measurement: its two-decimal cap is the
  // documented contract and must stay unchanged.
  assert.equal(fmtMsCompactPlain(4094.9, 1), '4.09s');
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
  // Same spelling rule for a bare value (the filter's chip boundaries use it).
  assert.equal(fmtScoreValue(79.6), '79.6');
  assert.equal(fmtScoreValue(80), '80');
  assert.equal(fmtScoreValue(null), '--');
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

// Regression: the seconds branch printed `toFixed(2)`, so 4996ms became "5.00"
// while the colour had classified 4996 (OK) and the printed seconds read 5000
// (Bad). Print enough precision to round-trip displayValue() at every boundary.
test('TTFT seconds print enough precision to round-trip the classified value', () => {
  const cfg = state.colorThresholds.ttft;
  const printedMs = (html) => {
    const text = String(html).replace(/<[^>]+>/g, '').trim();
    const n = parseFloat(text);
    return /^-?[\d.]+s$/.test(text) ? n * 1000 : n;
  };
  for (const threshold of cfg.thresholds.slice(0, -1)) {
    for (const delta of [-4, -4.5]) {
      const raw = threshold + delta;
      const printed = printedMs(fmtTTFT(raw));
      assert.equal(
        tierIndex(cfg, printed),
        tierIndex(cfg, displayValue('ttft', raw)),
        `raw ${raw}ms printed ${printed}ms, a different tier than its colour`,
      );
    }
  }
  assert.equal(fmtTTFT(1000), '1.00<span class="text-xs font-normal text-text-faint">s</span>');
  assert.equal(fmtTTFT(4996), '4.996<span class="text-xs font-normal text-text-faint">s</span>');
  assert.equal(fmtTTFT(9999.6), '9.9996<span class="text-xs font-normal text-text-faint">s</span>');
  assert.equal(fmtTTFT(10000), '10.00<span class="text-xs font-normal text-text-faint">s</span>');
  assert.equal(fmtLatency(4996), '4.996s');
  // The plain compact formatter feeds chart axes and tooltips: a scale mark,
  // capped at two decimals. The measurement surfaces (fmtTTFT/fmtLatency and
  // the HTML fmtMsCompact) keep the four-decimal round trip asserted above.
  assert.equal(fmtMsCompactPlain(4996, 1), '5.00s');
  assert.equal(fmtMsCompact(4996, 1),
    '4.996<span class="text-xs font-normal text-text-faint">s</span>');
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

test('shipped five-tier score bands are byte-identical to the legacy output', () => {
  // The literal below is the old fixed array: boundaries, colours, and labels.
  // The derived bands must not change one byte of the shipped output.
  const bands = scoreTiers();
  assert.deepEqual(bands, [
    { min: 80, key: 'accent-400', label: 'Excellent' },
    { min: 60, key: 'success-400', label: 'Good' },
    { min: 40, key: 'warn-400', label: 'OK' },
    { min: 20, key: 'danger-400', label: 'Bad' },
    { min: 0, key: 'danger-700', label: 'Critical' },
  ]);
  assert.equal(tierCount(), 5);
  assert.deepEqual(_SCORE_THRESHOLDS.thresholds, [80, 60, 40, 20, 0]);
  assert.equal(_SCORE_THRESHOLDS.higher_is_better, true);
  const colors = [
    'text-tier-accent', 'text-tier-success', 'text-tier-warn',
    'text-tier-danger', 'text-tier-danger-dark',
  ];
  bands.forEach((band, i) => {
    assert.equal(scoreColor(band.min), colors[i], `tier ${i} starts with its own colour`);
    assert.equal(scoreColor(band.min + 0.01), colors[i], `tier ${i} keeps its colour above the boundary`);
    if (i < bands.length - 1) {
      // One display step below the boundary: 79.9 prints "79.9" and is Good.
      // 79.99 prints "80" and must stay in the band its printed value names.
      assert.equal(scoreColor(band.min - 0.1), colors[i + 1],
        `tier ${i + 1} starts one display step below the ${band.min} boundary`);
      assert.equal(scoreColor(band.min - 0.01), colors[i],
        `a shadow value that prints ${band.min} keeps the ${band.min} band`);
    }
  });
  assert.equal(scoreColor(80), 'text-tier-accent');
  assert.equal(scoreColor(79.9), 'text-tier-success');
  assert.equal(scoreColor(0), 'text-tier-danger-dark');
  const bounds = cardZoneBounds(_SCORE_THRESHOLDS, 0, 100);
  assert.equal(bounds.length, 5);
  assert.equal(bounds[0].lower, normalizeCardValue(80, 0, 100, true));
});

test('four configured tiers move every score band, colour, and zone boundary', () => {
  withTiers([
    { label: 'Best', color: 'accent-400' },
    { label: 'Fine', color: 'success-400' },
    { label: 'Meh', color: 'warn-400' },
    { label: 'Awful', color: 'danger-700' },
  ]);
  try {
    // 76 was Good under the fixed five-tier 80 cutoff. With four tiers the best
    // band starts at 75, so it must be Excellent and its painted zone too.
    assert.equal(_SCORE_THRESHOLDS.thresholds.length, 4);
    assert.equal(scoreColor(76), 'text-tier-accent');
    assert.equal(tierCount(), 4);
    assert.deepEqual(scoreTiers(), [
      { min: 75, key: 'accent-400', label: 'Best' },
      { min: 50, key: 'success-400', label: 'Fine' },
      { min: 25, key: 'warn-400', label: 'Meh' },
      { min: 0, key: 'danger-700', label: 'Awful' },
    ]);
    assert.deepEqual(_SCORE_THRESHOLDS.thresholds, [75, 50, 25, 0]);
    assert.equal(cardZoneBounds(_SCORE_THRESHOLDS, 0, 100).length, 4);
    assert.equal(scoreColor(75), 'text-tier-accent');
    assert.equal(scoreColor(74.9), 'text-tier-success');
    assert.equal(scoreColor(0), 'text-tier-danger-dark');
  } finally {
    restoreShippedTiers();
  }
});

test('six configured tiers move every score band, colour, and zone boundary', () => {
  withTiers([
    { label: 'A', color: 'accent-400' },
    { label: 'B', color: 'success-400' },
    { label: 'C', color: 'warn-400' },
    { label: 'D', color: 'danger-400' },
    { label: 'E', color: 'danger-700' },
    { label: 'F', color: 'teal-400' },
  ]);
  try {
    // 81 was Excellent under the fixed five-tier 80 cutoff; six tiers put it in B.
    assert.equal(_SCORE_THRESHOLDS.thresholds.length, 6);
    assert.equal(scoreColor(81), 'text-tier-success');
    assert.equal(tierCount(), 6);
    const bands = scoreTiers();
    assert.deepEqual(bands.map(b => b.label), ['A', 'B', 'C', 'D', 'E', 'F']);
    assert.deepEqual(bands.map(b => b.key),
      ['accent-400', 'success-400', 'warn-400', 'danger-400', 'danger-700', 'teal-400']);
    for (let i = 0; i < 6; i++) closeTo(bands[i].min, Math.round((100 - ((i + 1) * 100) / 6) * 10) / 10);
    for (let i = 1; i < 6; i++) assert.ok(bands[i].min < bands[i - 1].min, 'bands must stay ordered');
    assert.deepEqual(_SCORE_THRESHOLDS.thresholds, bands.map(b => b.min));
    assert.equal(cardZoneBounds(_SCORE_THRESHOLDS, 0, 100).length, 6);
    assert.equal(scoreColor(83.4), 'text-tier-accent');
    assert.equal(scoreColor(17), 'text-tier-danger-dark');
    assert.equal(scoreColor(16), 'text-tier-teal');
  } finally {
    restoreShippedTiers();
  }
});

test('a score displayed at a band edge is inside that band', () => {
  withTiers([
    { label: 'A', color: 'accent-400' },
    { label: 'B', color: 'success-400' },
    { label: 'C', color: 'warn-400' },
    { label: 'D', color: 'danger-400' },
    { label: 'E', color: 'danger-700' },
    { label: 'F', color: 'teal-400' },
  ]);
  try {
    invalidateScoreDefs();
    const defs = scoreDefs().filter(d => d.min != null);
    for (const def of defs) {
      assert.equal(scoreBucketFor(def.min), def,
        `the displayed boundary ${def.label} must satisfy its own predicate`);
      assert.equal(scoreBucketFor(Number(fmtScoreValue(def.min))), def,
        `the rendered label ${fmtScoreValue(def.min)} must satisfy its own predicate`);
    }
  } finally {
    restoreShippedTiers();
    invalidateScoreDefs();
  }
});

test('filter score ranges: shipped five bands are byte-identical', () => {
  restoreShippedTiers();
  invalidateScoreDefs();
  const defs = scoreDefs();
  assert.deepEqual(defs.map(d => d.label), [
    'All',
    '\u226580 pts',
    '60\u2013<80 pts',
    '40\u2013<60 pts',
    '20\u2013<40 pts',
    '<20 pts',
  ]);
  assert.deepEqual(defs.map(d => d.key), ['all', '80', '60', '40', '20', '0']);
  assert.deepEqual(defs.map(d => d.tierKey),
    [null, 'accent-400', 'success-400', 'warn-400', 'danger-400', 'danger-700']);
  // Half-open buckets: the 79.6 regression plus every exact boundary.
  assert.equal(scoreBucketFor(79.6).label, '60\u2013<80 pts');
  assert.equal(scoreBucketFor(80).label, '\u226580 pts');
  assert.equal(scoreBucketFor(60).label, '60\u2013<80 pts');
  assert.equal(scoreBucketFor(20).label, '20\u2013<40 pts');
  assert.equal(scoreBucketFor(19.999).label, '20\u2013<40 pts');
  assert.equal(scoreBucketFor(0).label, '<20 pts');
  assert.equal(scoreBucketFor(100).label, '\u226580 pts');
  assert.equal(scoreBucketFor(-0.1), null, 'values below the 0-100 contract never match');
  assert.equal(scoreBucketFor(null), null);
  assert.equal(scoreBucketFor(Number.NaN), null);
  assert.equal(scoreBucketFor('80'), null);
});

test('filter score ranges follow a four-tier schema after invalidation', () => {
  withTiers([
    { label: 'Best', color: 'accent-400' },
    { label: 'Fine', color: 'success-400' },
    { label: 'Meh', color: 'warn-400' },
    { label: 'Awful', color: 'danger-700' },
  ]);
  try {
    invalidateScoreDefs();
    const defs = scoreDefs();
    assert.deepEqual(defs.map(d => d.label), [
      'All', '\u226575 pts', '50\u2013<75 pts', '25\u2013<50 pts', '<25 pts',
    ]);
    assert.deepEqual(defs.map(d => d.key), ['all', '75', '50', '25', '0']);
    assert.deepEqual(defs.map(d => d.tierKey),
      [null, 'accent-400', 'success-400', 'warn-400', 'danger-700']);
    // [value, band index] pairs: one representative inside each band and at each
    // exact boundary. Band 0 is the best, so defs[band + 1] owns it.
    const cases = [
      [100, 0], [90, 0], [75, 0], [74.9, 1], [50, 1], [49.9, 2],
      [25, 2], [24.9, 3], [0, 3],
    ];
    for (const [value, band] of cases) {
      assert.equal(scoreBucketFor(value), defs[band + 1], `score ${value}`);
    }
    assert.equal(scoreBucketFor(-0.1), null);
  } finally {
    restoreShippedTiers();
    invalidateScoreDefs();
  }
});

test('filter score ranges follow a six-tier schema after invalidation', () => {
  withTiers([
    { label: 'A', color: 'accent-400' },
    { label: 'B', color: 'success-400' },
    { label: 'C', color: 'warn-400' },
    { label: 'D', color: 'danger-400' },
    { label: 'E', color: 'danger-700' },
    { label: 'F', color: 'teal-400' },
  ]);
  try {
    invalidateScoreDefs();
    const defs = scoreDefs();
    const bands = scoreTiers();
    assert.equal(defs.length, 7, 'All + one chip per configured tier');
    // Labels print at fmtScore precision (1 decimal, trailing .0 trimmed); the
    // buckets themselves use the exact derived boundaries below.
    assert.deepEqual(defs.map(d => d.label), [
      'All',
      '\u226583.3 pts',
      '66.7\u2013<83.3 pts',
      '50\u2013<66.7 pts',
      '33.3\u2013<50 pts',
      '16.7\u2013<33.3 pts',
      '<16.7 pts',
    ]);
    assert.deepEqual(defs.slice(1).map(d => d.key), bands.map(b => String(b.min)));
    assert.deepEqual(defs.slice(1).map(d => d.tierKey), bands.map(b => b.key));
    const cases = [[100, 0], [90, 0], [75, 1], [60, 2], [40, 3], [25, 4], [10, 5], [0, 5]];
    for (const [value, band] of cases) {
      assert.equal(scoreBucketFor(value), defs[band + 1], `score ${value}`);
    }
    // Exact half-open edges come from scoreTiers(), not from the rounded label.
    for (let i = 0; i < bands.length; i++) {
      assert.equal(scoreBucketFor(bands[i].min), defs[i + 1], `lower edge ${bands[i].min}`);
      // One display step below the printed boundary: 83.299 prints "83.3",
      // so it belongs to the 83.3 band; 83.2 prints "83.2" and is the next one.
      if (i < bands.length - 1) assert.equal(scoreBucketFor(bands[i].min - 0.1), defs[i + 2],
        `one display step below ${bands[i].min} belongs to the next band`);
    }
    assert.equal(scoreBucketFor(-0.001), null, 'the lowest band still starts at 0');  } finally {
    restoreShippedTiers();
    invalidateScoreDefs();
  }
});

test('a cached score-range set is replaced only by invalidation', () => {
  restoreShippedTiers();
  invalidateScoreDefs();
  const shipped = scoreDefs();
  assert.equal(shipped[1].label, '\u226580 pts');
  withTiers([
    { label: 'Best', color: 'accent-400' },
    { label: 'Fine', color: 'success-400' },
    { label: 'Meh', color: 'warn-400' },
    { label: 'Awful', color: 'danger-700' },
  ]);
  try {
    // The cache is the whole point: state changes alone must not rebuild, or a
    // module-load snapshot would silently disagree with the tier schema again.
    assert.equal(scoreDefs(), shipped, 'reads reuse the cached definitions');
    assert.equal(scoreDefs()[1].label, '\u226580 pts');
    invalidateScoreDefs();
    const rebuilt = scoreDefs();
    assert.notEqual(rebuilt, shipped, 'invalidation must replace the cached array');
    assert.equal(rebuilt.length, 5);
    assert.equal(rebuilt[1].label, '\u226575 pts');
    assert.equal(scoreBucketFor(74.9).label, '50\u2013<75 pts');
  } finally {
    restoreShippedTiers();
    invalidateScoreDefs();
  }
});

test('refreshScoreRanges re-renders the range chips for the new tier count', () => {
  const panel = { innerHTML: '' };
  const prevGet = document.getElementById;
  document.getElementById = (id) => (id === 'filter-score-panel' ? panel : null);
  try {
    withTiers([
      { label: 'A', color: 'accent-400' },
      { label: 'B', color: 'success-400' },
      { label: 'C', color: 'warn-400' },
      { label: 'D', color: 'danger-400' },
      { label: 'E', color: 'danger-700' },
      { label: 'F', color: 'teal-400' },
    ]);
    refreshScoreRanges();
    const rendered = [...panel.innerHTML.matchAll(/data-score="([^"]+)"[^>]*>([\s\S]*?)<\/button>/g)]
      .map(m => [m[1], m[2].replace(/<[^>]+>/g, '')]);
    assert.deepEqual(rendered.map(m => m[0]),
      ['all', ...scoreTiers().map(b => String(b.min))]);
    assert.deepEqual(rendered.map(m => m[1]), [
      'All', '\u226583.3 pts', '66.7\u2013<83.3 pts', '50\u2013<66.7 pts',
      '33.3\u2013<50 pts', '16.7\u2013<33.3 pts', '<16.7 pts',
    ]);
  } finally {
    document.getElementById = prevGet;
    restoreShippedTiers();
    invalidateScoreDefs();
  }
});

test('no production module references the removed SCORE_TIERS export', () => {
  const dir = fileURLToPath(new URL('../../frontend/js/', import.meta.url));
  const offenders = readdirSync(dir)
    .filter(name => name.endsWith('.js'))
    .filter(name => /\bSCORE_TIERS\b/.test(readFileSync(join(dir, name), 'utf8')));
  assert.deepEqual(offenders, [], 'score bands must be read through scoreTiers()/scoreDefs()');
});

test('score bands are derived from the tier schema at read time', () => {
  withTiers([
    { label: 'Best', color: 'accent-400' },
    { label: 'Good', color: 'success-400' },
    { label: 'Bad', color: 'danger-700' },
  ]);
  try {
    assert.equal(scoreTiers().length, 3);
    assert.deepEqual(scoreTiers().map(t => Math.round(t.min)), [67, 33, 0]);
  } finally {
    restoreShippedTiers();
  }
});

test('no tier schema means no score bands and no fallback colours', () => {
  state.colorThresholds = {};
  try {
    assert.equal(tierCount(), 0);
    assert.deepEqual(scoreTiers(), []);
    assert.equal(scoreColor(100), 'text-text-muted');
    invalidateScoreDefs();
    assert.deepEqual(scoreDefs(), [{ key: 'all', label: 'All', min: null, max: null, tierKey: null }]);
    assert.equal(scoreBucketFor(50), null);
    // Before /api/config lands there is no schema to validate against, so a
    // saved range must survive init instead of being pruned against nothing.
    filter.speedRange = '80';
    refreshScoreRanges();
    assert.equal(filter.speedRange, '80');
    filter.speedRange = 'all';
  } finally {
    restoreShippedTiers();
    invalidateScoreDefs();
  }
});

test('card zone plugin never names the canvas', () => {
  // The canvas name is chart.js's job: a data-bearing summary of every plotted
  // series. This plugin draws card-only background bands, so it must not name
  // the canvas — it used to label every modal chart "TPS tier bands", including
  // the speed view that plots TPS and TTFT.
  const { chart } = paintCardBands('speed', 'tps', [60, 45]);
  assert.equal(chart.canvas.attrs['aria-label'], undefined);
  assert.equal(chart.canvas.attrs.title, undefined);
});

test('chartAriaLabel names every plotted series from transformed buckets', () => {
  const buckets = _transformModalBuckets([
    { ts: 1000, count: 2, tps: 100, ttft_ms: 200 },
    { ts: 2000, count: 3, tps: 120, ttft_ms: 180 },
  ]);
  const speed = chartAriaLabel(buckets, 'speed', true);
  assert.match(speed, /Speed chart/);
  assert.match(speed, /2 buckets, .*?, 5 tests\./);
  assert.match(speed, /TPS median 110(\.0)? t\/s/);
  assert.match(speed, /TTFT median 190(\.0)? ms/);
  assert.doesNotMatch(speed, /undefined|null|NaN/);
  // Transformed rows carry `_ts`, not `ts`; the name must still find the rows.
  assert.match(speed, /2 buckets/);
  assert.equal(chartAriaLabel([], 'speed', true), '');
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


// ── Printed value vs tier colour (one number) ──────────────────────────────

test('every configured metric prints the value its tier colour used', () => {
  const cases = [
    { metric: 'tps', fmt: fmtTps, color: tpsColor },
    { metric: 'uptime', fmt: fmtUptime, color: uptimeColor },
    { metric: 'raw_p99_itl_ms', fmt: (v) => fmtMsCompactPlain(v, 1), color: p99ItlColor },
    { metric: 'ttft', fmt: fmtTTFT, color: ttftColor },
    { metric: 'chunk_token_ratio', fmt: fmtBatching, color: batchingColor },
    { metric: 'effective_itl_tail_ratio', fmt: fmtTail, color: tailColor },
    { metric: 'stall_count', fmt: (v) => String(displayValue('stall_count', v)), color: stallColor },
  ];
  const classToColor = new Map(Object.entries(TIER_TEXT).map(([color, cls]) => [cls, color]));
  const tierOfColour = (cls) => {
    const color = classToColor.get(cls);
    return SHIPPED_TIERS.findIndex(t => t.color === color);
  };
  // Parse the printed text back to the metric's canonical unit (ms for the
  // latencies, whose formatter switches to seconds at 1000ms).
  const printedNumber = (html) => {
    const text = String(html).replace(/<[^>]+>/g, '').trim();
    const n = parseFloat(text);
    if (/^-?[\d.]+s$/.test(text)) return n * 1000;
    return n;
  };

  for (const { metric, fmt, color } of cases) {
    const cfg = state.colorThresholds[metric];
    assert.ok(cfg, `${metric} is not in the shipped test config`);
    for (const threshold of cfg.thresholds) {
      if (threshold === 0) continue; // sentinel bound, not a printed boundary
      for (const delta of [-1e-3, 1e-3, -0.05, 0.05]) {
        const raw = threshold + delta;
        if (raw < 0) continue;
        const printed = printedNumber(fmt(raw));
        assert.ok(Number.isFinite(printed), `${metric}: ${raw} printed no number (${fmt(raw)})`);
        const printedTier = tierIndex(cfg, printed);
        const colourTier = tierOfColour(color(raw));
        assert.equal(printedTier, colourTier,
          `${metric}: raw ${raw} printed ${printed} (tier ${printedTier}) in tier-${colourTier} colour`);
        // The Critical underline must mean the printed value's own tier.
        const underlined = String(fmtCritical(metric, raw, 'x')).includes('underline');
        assert.equal(underlined, printedTier === cfg.thresholds.length - 1,
          `${metric}: raw ${raw} printed ${printed}; critical marker disagrees`);
      }
    }
  }
});

// ── Printed score vs band (one rounding) ───────────────────────────────────

function assertPrintedScoreMatchesBand(score) {
  const printed = Number(fmtScoreValue(score));
  const def = scoreBucketFor(score);
  assert.ok(def, `score ${score} matched no filter band (printed ${printed})`);
  assert.ok(printed >= def.min, `printed ${printed} is below its band ${def.label}`);
  if (def.max !== Infinity) {
    assert.ok(printed < def.max, `printed ${printed} is above its band ${def.label}`);
  }
  const classToColor = new Map(Object.entries(TIER_TEXT).map(([color, cls]) => [cls, color]));
  assert.equal(def.tierKey, classToColor.get(scoreColor(score)),
    `score ${score} printed ${printed}: colour and filter band disagree`);
}

test('printed score and filter band use one rounded number (5 tiers)', () => {
  restoreShippedTiers();
  invalidateScoreDefs();
  for (const band of scoreTiers()) {
    if (band.min === 0) continue;
    for (const delta of [-0.6, -0.1, -1e-6, 0, 1e-6, 0.1, 0.6]) {
      const score = band.min + delta;
      if (score < 0 || score > 100) continue;
      assertPrintedScoreMatchesBand(score);
    }
  }
  // The provider-level regression: median(79.9, 80.0) = 79.95 prints "80".
  assert.equal(displayScore(79.95), 80);
  assert.ok(fmtScore(79.95).startsWith('80<'), fmtScore(79.95));
  assert.equal(scoreBucketFor(79.95).label, '\u226580 pts');
  assert.equal(scoreColor(79.95), 'text-tier-accent');
});

test('printed score and filter band use one rounded number (6 tiers)', () => {
  withTiers([
    { label: 'A', color: 'accent-400' },
    { label: 'B', color: 'success-400' },
    { label: 'C', color: 'warn-400' },
    { label: 'D', color: 'danger-400' },
    { label: 'E', color: 'danger-700' },
    { label: 'F', color: 'teal-400' },
  ]);
  try {
    invalidateScoreDefs();
    for (const band of scoreTiers()) {
      if (band.min === 0) continue;
      for (const delta of [-0.6, -0.1, -1e-6, 0, 1e-6, 0.1, 0.6]) {
        const score = band.min + delta;
        if (score < 0 || score > 100) continue;
        assertPrintedScoreMatchesBand(score);
      }
    }
    // 83.299 prints 83.3 and must satisfy the \u226583.3 band.
    assert.equal(Number(fmtScoreValue(83.299)), 83.3);
    assert.equal(scoreBucketFor(83.299).label, '\u226583.3 pts');
    assert.equal(Number(fmtScoreValue(66.66)), 66.7);
    assert.equal(scoreBucketFor(66.66).label, '66.7\u2013<83.3 pts');
  } finally {
    restoreShippedTiers();
    invalidateScoreDefs();
  }
});

// ── Chart vocabulary and units (one label owner) ────────────────────────────

test('chart legends, axis titles, and TPS tooltips resolve through the label owner', () => {
  const buckets = [{
    tps: 42.5, ttft: 800, p99: 20, batch: 1.5,
    cs: 70, ss: 80, rs: 90, count: 1,
    tps_lo: 40, tps_hi: 45, ttft_lo: 700, ttft_hi: 900,
    p99_lo: 18, p99_hi: 22, batch_lo: 1.4, batch_hi: 1.6,
    failure_count: 0, degraded_count: 0,
  }];

  for (const view of ['speed', 'consistency', 'health']) {
    for (const ds of _buildDatasets(buckets, true, view)) {
      if (ds._metricKey) {
        assert.equal(ds.label, metricLabel(ds._metricKey),
          `${view}: dataset label bypasses metricLabel`);
      }
    }
  }
  const consistency = _buildDatasets(buckets, true, 'consistency');
  assert.equal(consistency[0].label, 'P99 ITL (raw)');
  assert.notEqual(consistency[0].label, 'Tails');

  const speedOpts = chartOptions(true, 'speed', {}, false, 900, 300);
  assert.equal(speedOpts.scales['y-left'].title.text, 'TPS (t/s)');
  assert.equal(speedOpts.scales['y-right'].title.text, metricTitle('ttft'));
  const consistencyOpts = chartOptions(true, 'consistency', {}, false, 900, 300);
  assert.equal(consistencyOpts.scales['y-left'].title.text, metricTitle('raw_p99_itl_ms'));
  assert.equal(consistencyOpts.scales['y-right'].title.text, metricTitle('chunk_token_ratio'));

  const ctx = (metricKey, bucketKey, bucket) => ({
    dataset: { label: metricLabel(metricKey), _metricKey: metricKey, _bucketKey: bucketKey },
    dataIndex: 0,
    chart: { _buckets: [bucket], _bucketed: true },
  });
  const tpsTip = formatTooltipItem(ctx('tps', 'tps', buckets[0]));
  assert.ok(tpsTip.includes('TPS'), tpsTip);
  assert.ok(tpsTip.includes('42.5 t/s'), `TPS tooltip lost its unit: ${tpsTip}`);
  assert.ok(tpsTip.includes('Min\u2013max'), tpsTip);
  const itlTip = formatTooltipItem(ctx('raw_p99_itl_ms', 'p99', buckets[0]));
  assert.ok(itlTip.includes('P99 ITL (raw)'), itlTip);
  assert.ok(itlTip.includes('20ms'), itlTip);
});

// ── Health tooltip reads the field the transform actually wrote ─────────────
// Regression: `_buildDatasets(..., 'health')` passed `bucketKey: 'health'` while
// the health transform stores TTFT under `ttft`, so every health tooltip read
// `b['health']` (undefined) and printed `TTFT: --`.

test('health dataset tooltip reads the ttft bucket field', () => {
  const buckets = _transformModalBuckets([{
    ts: 1000,
    count: 1,
    ttft_ms: { avg: 812, band_low: 800, band_high: 820 },
  }]);
  const datasets = _buildDatasets(buckets, true, 'health');
  const ttft = datasets.find(d => d.label === 'TTFT');
  assert.ok(ttft, 'the health dataset list has no TTFT series');
  assert.equal(ttft._bucketKey, 'ttft', 'the dataset points at a field the transform never wrote');

  const tip = formatTooltipItem({
    dataset: ttft,
    dataIndex: 0,
    chart: { _buckets: buckets, _bucketed: false },
  });
  assert.ok(tip.includes('TTFT'), tip);
  assert.ok(tip.includes('812ms'), `health tooltip lost the TTFT value: ${tip}`);
  assert.ok(!tip.includes('--'), `health tooltip still prints a placeholder: ${tip}`);
});

// ── The bucket bound and the metric-shape comment name no dead symbol ──────

test('bucket helpers describe the shipped shape, not a deleted server limit', () => {
  const src = readFileSync(join(fileURLToPath(new URL('../../frontend/js/', import.meta.url)), 'chart-scale.js'), 'utf8');
  assert.ok(!/_MAX_BUCKETS/.test(src), 'chart-scale still cites the deleted routes._MAX_BUCKETS');
  assert.ok(!/routes\.py/.test(src), 'chart-scale names a backend module it cannot see');
  assert.ok(!/\bp10\b|\bp90\b/.test(src), 'the bucket-shape comment still says p10/p90');
  assert.ok(/band_low/.test(src) && /band_high/.test(src), 'the shipped band fields are not documented');
});

// ── Series colors come from the active theme, at build and after a switch ───
// Regression: `_LINE_COLORS` snapshotted `CC` at module load, before
// `initTheme()` read the CSS tokens. A light page therefore drew the dark seed
// palette while ticks/grid/legend were light, and toggling the theme updated the
// axes but never the datasets (or the gradient source they captured).

test('chart series colors follow the active palette and repaint on a theme switch', async () => {
  const light = {
    '--chart-cc-tps': '#0891b2',
    '--chart-cc-ttft': '#9379f7',
    '--chart-cc-tails': '#ec4899',
    '--chart-cc-batching': '#14b8a6',
    '--chart-cc-scoreC': '#14b8a6',
    '--chart-cc-scoreS': '#3b82f6',
    '--chart-cc-scoreR': '#22c55e',
    '--chart-cc-uptime': '#f97316',
    '--color-notif-offline': '#ef4444',
    '--color-notif-degraded': '#f59e0b',
    '--chart-zone-base-success': '#22c55e',
  };
  const dark = {
    ...light,
    '--chart-cc-tps': '#06b6d4',
    '--chart-cc-ttft': '#8b5cf6',
    '--color-notif-offline': '#fca5a5',
    '--color-notif-degraded': '#fde68a',
    '--chart-zone-base-success': '#86efac',
  };
  let palette = light;
  globalThis.getComputedStyle = () => ({ getPropertyValue: (name) => palette[name] || '#123456' });
  state._chartColorsDirty = true;

  const buckets = _transformModalBuckets([
    { ts: 1000, count: 1, tps: 40, ttft_ms: 20, failure_count: 0, degraded_count: 0 },
    { ts: 2000, count: 1, tps: 50, ttft_ms: 18, failure_count: 0, degraded_count: 1 },
  ]);
  const datasets = _buildDatasets(buckets, true, 'speed');
  const [tps, ttft] = datasets;
  assert.equal(tps.borderColor, '#0891b2', 'a light chart kept the dark seed TPS color');
  assert.equal(ttft.borderColor, '#9379f7', 'a light chart kept the dark seed TTFT color');
  assert.equal(tps._gradientColor, 'rgba(8,145,178,0.35)', 'the gradient captured a stale palette');
  const lightLabelColor = chartOptions(true, 'speed', {}, false, 900, 300)
    .plugins.tooltip.callbacks.labelColor({ dataset: tps });
  assert.equal(lightLabelColor.borderColor, tps.borderColor, 'the tooltip dot disagrees with the line');

  palette = dark;
  state._chartColorsDirty = true;
  const chart = { _view: 'speed', _buckets: buckets, data: { datasets }, options: {} };
  recolorChartDatasets(chart);
  assert.equal(tps.borderColor, '#06b6d4', 'the series did not follow the theme switch');
  assert.equal(ttft.borderColor, '#8b5cf6', 'the second series did not follow the theme switch');
  assert.equal(tps.pointHoverBackgroundColor, '#06b6d4');
  assert.equal(tps._gradientColor, 'rgba(6,182,212,0.35)', 'the gradient kept the previous palette');
  assert.equal(tps.pointBackgroundColor[tps.pointBackgroundColor.length - 1], '#86efac',
    'the endpoint dot kept the previous tier palette');
  const darkLabelColor = chartOptions(true, 'speed', {}, false, 900, 300)
    .plugins.tooltip.callbacks.labelColor({ dataset: tps });
  assert.equal(darkLabelColor.borderColor, tps.borderColor, 'the tooltip dot kept the previous palette');

  const health = _buildDatasets(buckets, true, 'health');
  const degraded = health.find(d => d._markerKind === 'degraded');
  assert.equal(degraded.borderColor, '#fde68a', 'the health marker kept the previous semantic color');

  palette = light;
  state._chartColorsDirty = true;
});
