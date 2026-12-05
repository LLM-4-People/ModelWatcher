// Scale, axis, and bucket math: tick-step selection, axis ranges, and the
// server-bucket -> chart-row transforms. chart-helpers.js owns the dataset
// builders, tooltips, and Chart.js option assembly; this module is a leaf so
// one numeric definition serves the option builder and the chart lifecycle.
import { LS, storageGet, storageSet } from './state.js';
import { logWarn } from './utils.js';
import { fmtMsCompactPlain } from './format.js';

export const _SQRT2 = Math.sqrt(2);
export const _SQRT10 = Math.sqrt(10);
export const _SQRT50 = Math.sqrt(50);

export function _niceStep(range, maxTicks) {
  if (range <= 0 || maxTicks <= 0) return 0;
  const raw = range / maxTicks;
  if (raw <= 0) return 0;
  const power = Math.floor(Math.log10(raw));
  const frac = raw / Math.pow(10, power);
  const nice = frac >= _SQRT50 ? 10 : frac >= _SQRT10 ? 5 : frac >= _SQRT2 ? 2 : 1;
  return nice * Math.pow(10, power);
}

export function _ensureDistinctStep(step, min, max, formatFn) {
  if (!formatFn || !step || min == null) return step;
  for (let tries = 0; tries < 8; tries++) {
    let ok = true;
    for (let v = min; v + step <= max; v += step) {
      if (formatFn(v) === formatFn(v + step)) { ok = false; break; }
    }
    if (ok) return step;
    step *= 2;
  }
  return step;
}

export function _snapToStep(range, step) {
  if (step <= 0) return range;
  return { ...range, min: Math.max(0, Math.floor(range.min / step) * step), max: Math.ceil(range.max / step) * step, stepSize: step };
}

export function _logAxisRange(buckets, mKey, includeSpread) {
  const vals = [];
  for (const b of buckets) {
    const v = b[mKey];
    if (v != null && v > 0) {
      vals.push(v);
      if (includeSpread) {
        const lo = b[mKey + '_lo'];
        const hi = b[mKey + '_hi'];
        if (lo != null && lo > 0) vals.push(lo);
        if (hi != null && hi > 0) vals.push(hi);
      }
    }
  }
  if (vals.length === 0) return {};
  vals.sort((a, b) => a - b);
  let lo = vals[0], hi = vals[vals.length - 1];
  if (lo === hi) { lo /= 1.5; hi *= 1.5; }
  const logRange = Math.log10(hi / lo) || 1;
  const pad = Math.pow(10, Math.max(0.03, logRange * 0.05));
  return { min: lo / pad, max: hi * pad };
}

export function _axisRange(buckets, mKey, includeSpread, formatFn) {
  const vals = [];
  for (const b of buckets) {
    const v = b[mKey];
    if (v != null && v >= 0) {
      vals.push(v);
      if (includeSpread) {
        const lo = b[mKey + '_lo'];
        const hi = b[mKey + '_hi'];
        if (lo != null && lo >= 0) vals.push(lo);
        if (hi != null && hi >= 0) vals.push(hi);
      }
    }
  }
  if (vals.length === 0) return {};
  vals.sort((a, b) => a - b);
  let lo = vals[0], hi = vals[vals.length - 1];
  if (lo === hi) {
    const pad = Math.max(Math.abs(lo) * 0.1, 1);
    lo -= pad;
    hi += pad;
  }
  let rangeLo = lo, rangeHi = hi;
  const range = rangeHi - rangeLo || 1;
  rangeLo -= range * 0.05;
  rangeHi += range * 0.05;
  let step = _niceStep(rangeHi - rangeLo, 12);
  if (step <= 0) return { min: Math.max(0, rangeLo), max: rangeHi };
  step = _ensureDistinctStep(step, rangeLo, rangeHi, formatFn);
  const min = Math.max(0, Math.floor(rangeLo / step) * step);
  const max = Math.ceil(rangeHi / step) * step;
  return { min, max, stepSize: step };
}

export function _dataRange(buckets, view = 'speed') {
  let min = Infinity, max = -Infinity;
  // Domain membership is "this bucket carries data", not "this series has a
  // value". The backend retains failure-only buckets (count > 0, null primary
  // metric, markers attached), so keying the domain off the series value put
  // the last failure marker outside the plotted range. The per-series points
  // may stay null; only the x-domain widens. `view` is kept for callers.
  for (const b of buckets) {
    if (!b || !(b.count > 0)) continue;
    const t = Number.isFinite(b._ts) ? b._ts * 1000
      : (b.timestamp ? new Date(b.timestamp).getTime() : NaN);
    if (Number.isFinite(t)) { if (t < min) min = t; if (t > max) max = t; }
  }
  if (!isFinite(min) || !isFinite(max)) return {};
  if (max - min < 1000) {
    const center = (min + max) / 2;
    min = center - 500;
    max = center + 500;
  }
  return { min, max };
}

export function _axisConfig(buckets, full, view, expanded) {
  const isHealth = view === 'health';
  const isConsistency = view === 'consistency';
  const isScores = view === 'scores';
  const leftMKey = isScores ? 'cs' : (isHealth ? 'ttft' : (isConsistency ? 'p99' : 'tps'));
  const rightMKey = isScores ? null : (isHealth ? null : (isConsistency ? 'batch' : 'ttft'));
  const leftIsLog = isConsistency || isHealth;
  const rightIsLog = !isConsistency && !isHealth && !isScores && rightMKey != null;
  const _FMT = {
    tps: v => v,
    ttft: v => fmtMsCompactPlain(v, 1),
    p99: v => fmtMsCompactPlain(v, 1),
    batch: v => v != null ? v.toFixed(1) + '\u00d7' : '',
    cs: v => v != null ? Math.round(v) : '',
    ss: v => v != null ? Math.round(v) : '',
    rs: v => v != null ? Math.round(v) : '',
  };
  const axisRanges = isScores
    ? { left: { min: 0, max: 100, stepSize: 25 }, right: {} }
    : (full ? { left: leftIsLog ? _logAxisRange(buckets, leftMKey, expanded) : _axisRange(buckets, leftMKey, expanded, _FMT[leftMKey]), right: rightMKey ? (rightIsLog ? _logAxisRange(buckets, rightMKey, expanded) : _axisRange(buckets, rightMKey, expanded, _FMT[rightMKey])) : {} } : {});

  if (expanded && axisRanges.left) {
    for (const side of ['left', 'right']) {
      const r = axisRanges[side];
      if (r && r.max != null && r.stepSize) {
        const fmtFn = side === 'left' ? _FMT[leftMKey] : (rightMKey ? _FMT[rightMKey] : null);
        let step = _niceStep(r.max - r.min, 14);
        step = _ensureDistinctStep(step, r.min, r.max, fmtFn);
        if (step > 0) {
          Object.assign(r, _snapToStep(r, step));
        }
      }
    }
  }
  return axisRanges;
}

// Bucket metrics arrive as a plain number (card) or as an {avg,band_low,band_high}
// object (modal). Only a finite number may reach the chart/tooltip code; any
// other shape becomes null instead of leaking through to `toFixed`.
function _finiteMetric(raw, key = 'avg') {
  if (typeof raw === 'number') return Number.isFinite(raw) ? raw : null;
  if (!raw || typeof raw !== 'object') return null;
  const v = raw[key] ?? raw.avg;
  return Number.isFinite(v) ? v : null;
}

// A bucket row is equally untrusted at this boundary. One null entry used to
// throw "Cannot read properties of null", and a non-numeric ts reached
// `new Date(ts * 1000).toISOString()` and threw "Invalid time value", blanking
// the pane with no placeholder. Numeric strings are accepted because the
// server has shipped them.
export function _bucketTs(b) {
  if (!b || typeof b !== 'object') return null;
  const ts = typeof b.ts === 'string' ? Number(b.ts.trim() || NaN) : b.ts;
  return Number.isFinite(ts) ? ts : null;
}

function _bucketRows(rows) {
  return (Array.isArray(rows) ? rows : []).filter(b => _bucketTs(b) != null);
}

// Exact marker counts. The server publishes `failure_count`/`degraded_count`
// from the same counts that own the rates; the 3-dp rates are a lossy transport
// (1/2501 rounds to 1.0, so a failure vanishes above 2000 finals). Prefer the
// integer and keep the rate reconstruction as the fallback for older payloads.
function _exactCount(bucket, key) {
  const v = bucket?.[key];
  return typeof v === 'number' && Number.isFinite(v) && v >= 0 ? Math.round(v) : null;
}

function _failureCount(bucket, hasData) {
  if (!hasData) return 0;
  const exact = _exactCount(bucket, 'failure_count');
  if (exact != null) return exact;
  if (bucket.available_rate != null) return Math.round((1 - bucket.available_rate) * bucket.count);
  return bucket.available === false ? 1 : 0;
}

function _degradedCount(bucket, hasData) {
  if (!hasData) return 0;
  const exact = _exactCount(bucket, 'degraded_count');
  if (exact != null) return exact;
  return bucket.degraded_rate != null ? Math.round(bucket.degraded_rate * bucket.count) : 0;
}

// The scores view's second population (every final check in the cell). `count`
// must stay the benchmark series count: it is the bucket identity and feeds the
// marker reconstruction; overwriting it broke RAM/SQL parity.
function _checkPopulation(target, src) {
  const count = _exactCount(src, 'check_count');
  const failures = _exactCount(src, 'check_failure_count');
  const degraded = _exactCount(src, 'check_degraded_count');
  if (count == null && failures == null && degraded == null) return;
  target.check_count = count;
  target.check_failure_count = failures;
  target.check_degraded_count = degraded;
}

export function _transformCardBuckets(serverBuckets, view = 'speed') {
  const isDedup = serverBuckets && !Array.isArray(serverBuckets) && serverBuckets.shared;
  if (isDedup) {
    const shared = serverBuckets.shared;
    const viewData = serverBuckets[view] || [];
    const rows = [];
    shared.forEach((s, i) => {
      if (_bucketTs(s) == null) return;
      const v = viewData[i] || {};
      const hasData = s.count > 0;
      const ts = _bucketTs(s);
      const base = {
        _ts: ts,
        timestamp: new Date(ts * 1000).toISOString(),
        ttft_estimated: !!v.ttft_ms_estimated,
        p99_estimated: !!v.raw_p99_itl_ms_estimated,
        batch_estimated: !!v.chunk_token_ratio_estimated,
        failure_count: _failureCount(s, hasData),
        degraded_count: _degradedCount(s, hasData),
        count: s.count,
      };
      if (view === 'speed') {
        base.tps = _finiteMetric(v.tps); base.tps_lo = _finiteMetric(v.tps_band_low ?? v.tps); base.tps_hi = _finiteMetric(v.tps_band_high ?? v.tps);
        base.ttft = _finiteMetric(v.ttft_ms); base.ttft_lo = _finiteMetric(v.ttft_ms_band_low ?? v.ttft_ms); base.ttft_hi = _finiteMetric(v.ttft_ms_band_high ?? v.ttft_ms);
      } else if (view === 'consistency') {
        base.p99 = _finiteMetric(v.raw_p99_itl_ms); base.p99_lo = _finiteMetric(v.raw_p99_itl_ms_band_low ?? v.raw_p99_itl_ms); base.p99_hi = _finiteMetric(v.raw_p99_itl_ms_band_high ?? v.raw_p99_itl_ms);
        base.batch = _finiteMetric(v.chunk_token_ratio); base.batch_lo = _finiteMetric(v.chunk_token_ratio_band_low ?? v.chunk_token_ratio); base.batch_hi = _finiteMetric(v.chunk_token_ratio_band_high ?? v.chunk_token_ratio);
      } else if (view === 'scores') {
        base.cs = _finiteMetric(v.consistency_score);
        base.ss = _finiteMetric(v.speed_score);
        base.rs = _finiteMetric(v.reliability_score);
        _checkPopulation(base, v);
      } else if (view === 'health') {
        base.ttft = _finiteMetric(v.ttft_ms); base.ttft_lo = _finiteMetric(v.ttft_ms_band_low ?? v.ttft_ms); base.ttft_hi = _finiteMetric(v.ttft_ms_band_high ?? v.ttft_ms);
      }
      rows.push(base);
    });
    return rows;
  }
  return _bucketRows(serverBuckets).map(b => {
    const hasData = b.count > 0;
    const ts = _bucketTs(b);
    const base = {
      _ts: ts,
      timestamp: new Date(ts * 1000).toISOString(),
      ttft_estimated: !!b.ttft_ms_estimated,
      p99_estimated: !!b.raw_p99_itl_ms_estimated,
      batch_estimated: !!b.chunk_token_ratio_estimated,
      failure_count: _failureCount(b, hasData),
      degraded_count: _degradedCount(b, hasData),
      count: b.count,
    };
    if (view === 'speed') {
      base.tps = _finiteMetric(b.tps); base.tps_lo = _finiteMetric(b.tps_band_low ?? b.tps); base.tps_hi = _finiteMetric(b.tps_band_high ?? b.tps);
      base.ttft = _finiteMetric(b.ttft_ms); base.ttft_lo = _finiteMetric(b.ttft_ms_band_low ?? b.ttft_ms); base.ttft_hi = _finiteMetric(b.ttft_ms_band_high ?? b.ttft_ms);
    } else if (view === 'consistency') {
      base.p99 = _finiteMetric(b.raw_p99_itl_ms); base.p99_lo = _finiteMetric(b.raw_p99_itl_ms_band_low ?? b.raw_p99_itl_ms); base.p99_hi = _finiteMetric(b.raw_p99_itl_ms_band_high ?? b.raw_p99_itl_ms);
      base.batch = _finiteMetric(b.chunk_token_ratio); base.batch_lo = _finiteMetric(b.chunk_token_ratio_band_low ?? b.chunk_token_ratio); base.batch_hi = _finiteMetric(b.chunk_token_ratio_band_high ?? b.chunk_token_ratio);
    } else if (view === 'scores') {
      base.cs = _finiteMetric(b.consistency_score);
      base.ss = _finiteMetric(b.speed_score);
      base.rs = _finiteMetric(b.reliability_score);
      _checkPopulation(base, b);
    } else if (view === 'health') {
      base.ttft = _finiteMetric(b.ttft_ms); base.ttft_lo = _finiteMetric(b.ttft_ms_band_low ?? b.ttft_ms); base.ttft_hi = _finiteMetric(b.ttft_ms_band_high ?? b.ttft_ms);
    }
    return base;
  });
}

export function _transformModalBuckets(serverBuckets) {
  return _bucketRows(serverBuckets).map(b => {
    const tps = _finiteMetric(b.tps);
    const ttft = _finiteMetric(b.ttft_ms);
    const p99 = _finiteMetric(b.raw_p99_itl_ms);
    const batch = _finiteMetric(b.chunk_token_ratio);
    const ts = _bucketTs(b);
    const hasData = b.count > 0;
    const row = {
      _ts: ts,
      timestamp: new Date(ts * 1000).toISOString(),
      tps, tps_lo: _finiteMetric(b.tps, 'band_low'), tps_hi: _finiteMetric(b.tps, 'band_high'),
      ttft, ttft_lo: _finiteMetric(b.ttft_ms, 'band_low'), ttft_hi: _finiteMetric(b.ttft_ms, 'band_high'),
      p99, p99_lo: _finiteMetric(b.raw_p99_itl_ms, 'band_low'), p99_hi: _finiteMetric(b.raw_p99_itl_ms, 'band_high'),
      batch, batch_lo: _finiteMetric(b.chunk_token_ratio, 'band_low'), batch_hi: _finiteMetric(b.chunk_token_ratio, 'band_high'),
      cs: _finiteMetric(b.consistency_score),
      ss: _finiteMetric(b.speed_score),
      rs: _finiteMetric(b.reliability_score),
      ttft_estimated: !!b.ttft_ms_estimated,
      p99_estimated: !!b.raw_p99_itl_ms_estimated,
      batch_estimated: !!b.chunk_token_ratio_estimated,
      failure_count: _failureCount(b, hasData),
      degraded_count: _degradedCount(b, hasData),
      count: b.count,
    };
    _checkPopulation(row, b);
    return row;
  });
}

// Modal bucket cache: this is the one owner of the stored shape ({w, n}) and
// the bounds. Card charts are served pre-computed `card_buckets`, so the legacy
// 'card' density branch and its mw_buckets2_card/mw_buckets_card keys are gone.
// The first parameter stays for existing call sites (modal-ranges.js passes
// 'modal'); there is only one cache entry now, keyed by LS.BUCKET_CACHE.
const _BUCKET_MIN = 10;
// Local sanity bound for a persisted cache entry, not a server limit: the modal
// requests at most a few dozen buckets for the viewport, so anything this large
// can only be corrupt storage. No backend symbol owns this number.
const _BUCKET_MAX = 500;
const _BUCKET_WIDTH_RATIO = 0.8;
const _BUCKET_WIDTH_MAX = 800;
const _BUCKET_PX_PER_POINT = 12;

function _readBucketCache() {
  try {
    const raw = storageGet(LS.BUCKET_CACHE);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    const n = parsed?.n;
    const w = parsed?.w;
    if (!Number.isInteger(n) || n < _BUCKET_MIN || n > _BUCKET_MAX) return null;
    if (!Number.isFinite(w) || w <= 0) return null;
    return { w, n };
  } catch (e) {
    logWarn('Chart: ignoring corrupt bucket cache: %s', e?.message || e);
    return null;
  }
}

function _writeBucketCache(width, count) {
  try {
    storageSet(LS.BUCKET_CACHE, JSON.stringify({ w: width, n: count }));
  } catch (e) {
    logWarn('Chart: bucket cache write failed: %s', e?.message || e);
  }
}

export function _calculateBuckets(force = false) {
  const viewportWidth = window.innerWidth;
  if (!force) {
    const cached = _readBucketCache();
    if (cached && cached.w === viewportWidth) return cached.n;
  }
  const chartWidth = Math.min(viewportWidth * _BUCKET_WIDTH_RATIO, _BUCKET_WIDTH_MAX);
  const buckets = Math.max(_BUCKET_MIN, Math.floor(chartWidth / _BUCKET_PX_PER_POINT));
  _writeBucketCache(viewportWidth, buckets);
  return buckets;
}

export function _hasCardViewData(cb, view) {
  if (!cb) return false;
  if (Array.isArray(cb)) return view === 'speed' && cb.length > 0;
  if (!cb.shared?.length) return false;
  const vd = cb[view];
  if (!vd) return false;
  return vd.length > 0;
}

export function _readParentSize(canvas) {
  const parent = canvas?.parentElement;
  if (!parent) return { w: 0, h: 0 };
  return { w: parent.clientWidth, h: parent.clientHeight };
}
