// Chart dataset builders, axis configuration, tooltip rendering, and bucket
// transforms. Card charts normalize 0-1; modal charts use raw values with dual
// Y-axes. Bucket transforms handle both dedup (shared) and legacy array formats.
import { state, CC, LS } from './state.js';
import { esc, isTouchDevice, isMobileViewport, logWarn } from './utils.js';
import { fmtMsCompactPlain, fmtScore, metricLabel, metricTitle, metricUnit, displayValue } from './format.js';
import { showTip, hideTip } from './tooltips.js';
import { chartColors as _chartColors } from './theme.js';
import {
  _hexToRgba, _ZONE_TIERS, _SCORE_THRESHOLDS,
  normalizeCardValue, normalizeCardScore, metricHigherIsBetter,
} from './chart-plugins.js';


export const _TIME_SCALE = {
  displayFormats: { minute: 'HH:mm', hour: 'HH:mm', day: 'M/d' },
  tooltipFormat: 'M/d HH:mm',
};

const _GRADIENT_ALPHA = 0.35;
const _CARD_GRADIENT_ALPHA = 0.15;

export const _LINE_COLORS = {
  tps: CC.tps, ttft: CC.ttft, p99: CC.tails, batch: CC.batching, health: CC.batching,
  cs: CC.scoreC, ss: CC.scoreS, rs: CC.scoreR,
};

export const _KEY_CFG_METRIC = {
  tps: 'tps', ttft: 'ttft', p99: 'raw_p99_itl_ms', batch: 'chunk_token_ratio',
  health: 'ttft', cs: '__scores', ss: '__scores', rs: '__scores',
};

function _tierHexForValue(cfgKey, value) {
  if (value == null) return null;
  const isScores = cfgKey === '__scores';
  const cfg = isScores ? _SCORE_THRESHOLDS : state.colorThresholds?.[cfgKey];
  const tiers = state.colorThresholds?.tiers;
  if (!cfg?.thresholds || !tiers) return null;
  const ts = cfg.thresholds;
  const ge = cfg.higher_is_better;
  let idx = -1;
  for (let i = 0; i < ts.length; i++) {
    if (ge ? value >= ts[i] : value < ts[i]) { idx = i; break; }
  }
  if (idx < 0) idx = ts.length - 1;
  if (idx >= tiers.length) return null;
  const tierCfg = _ZONE_TIERS[tiers[idx].color];
  if (!tierCfg) return null;
  const cc = _chartColors();
  const hex = (cc[tierCfg.base] || '').trim();
  return /^#[0-9a-fA-F]{6}$/.test(hex) ? hex : null;
}

function _endpointDotColor(view, key, buckets) {
  const mKey = key === 'health' ? 'ttft' : key;
  const last = buckets.length - 1;
  if (last < 0) return _LINE_COLORS[key] || CC.tps;
  const value = buckets[last][mKey];
  const cfgKey = _KEY_CFG_METRIC[key] || key;
  return _tierHexForValue(cfgKey, value) || _LINE_COLORS[key] || CC.tps;
}

function _endpointArrays(data, dotColor) {
  const last = data.length - 1;
  return {
    pointRadius: data.map((_, i) => i === last ? 2.5 : 0),
    pointBackgroundColor: data.map((_, i) => i === last ? dotColor : 'transparent'),
  };
}

// Direction-aware normalization for one card series. The metric's own
// higher_is_better flag decides which end of the observed range is "good", so
// every plotted series reads the same way: up = better. When the config has not
// arrived yet there is no direction to apply, so the series plots nothing rather
// than guessing a direction.
export function normalizeCardSeries(values, cfgKey) {
  const higherIsBetter = metricHigherIsBetter(cfgKey);
  if (typeof higherIsBetter !== 'boolean') return values.map(() => null);
  let min = Infinity, max = -Infinity;
  for (const v of values) {
    if (Number.isFinite(v)) { if (v < min) min = v; if (v > max) max = v; }
  }
  if (min === Infinity) return values.map(() => null);
  return values.map(v => Number.isFinite(v) ? normalizeCardValue(v, min, max, higherIsBetter) : null);
}

function _lineDS(key, buckets, opts) {
  const { normalized, yAxisID, dash, tension, pointRadius, borderWidth, pointHoverRadius, spanGaps, gradient, view, full, dataOverride } = opts;
  // `key` is the view-series id ('health', 'p99', ...), not a bucket field name.
  // The dataset must carry the field the transform actually wrote, or the
  // tooltip reads `b['health']` (undefined) and prints a placeholder.
  const mKey = key === 'health' ? 'ttft' : key;
  const cfgKey = _KEY_CFG_METRIC[key] || key;
  const rawValues = buckets.map(b => b[mKey]);
  const data = dataOverride || (normalized ? normalizeCardSeries(rawValues, cfgKey) : rawValues);
  const color = _LINE_COLORS[key] || CC.tps;
  const prScalar = typeof pointRadius === 'number' ? pointRadius : 0;
  const dotColor = _endpointDotColor(view, key, buckets);
  const ep = _endpointArrays(data, dotColor);
  const wantGradient = gradient ?? true;
  const gradAlpha = full ? _GRADIENT_ALPHA : _CARD_GRADIENT_ALPHA;
  return {
    label: opts.label,
    _metricKey: opts.metricKey,
    _bucketKey: mKey,
    data,
    borderColor: color,
    backgroundColor: 'transparent',
    pointBackgroundColor: ep.pointBackgroundColor,
    pointHoverBackgroundColor: color,
    pointHoverRadius: pointHoverRadius ?? (prScalar ? prScalar + 2 : 4),
    borderDash: dash || [],
    tension: tension ?? 0.3,
    cubicInterpolationMode: 'monotone',
    borderCapStyle: 'round',
    borderJoinStyle: 'round',
    pointRadius: ep.pointRadius,
    borderWidth: borderWidth ?? 2,
    fill: wantGradient ? 'origin' : false,
    yAxisID,
    ...(spanGaps != null ? { spanGaps } : {}),
    ...(wantGradient ? { _gradientColor: _hexToRgba(color, gradAlpha), _glow: true } : {}),
  };
}

function _markerDS(buckets, type, yID, full) {
  const countKey = type === 'failure' ? 'failure_count' : 'degraded_count';
  const label = type === 'failure' ? 'Failure' : 'Degraded';
  const maxMarkers = full ? 20 : 8;
  const markerIdx = [];
  for (let i = 0; i < buckets.length; i++) {
    if (buckets[i][countKey] > 0) markerIdx.push(i);
  }
  let minGap = full ? 2 : 1;
  if (markerIdx.length > maxMarkers) {
    minGap = Math.max(minGap, Math.floor(buckets.length / maxMarkers));
  }
  const keep = new Set();
  let last = -minGap - 1;
  for (const i of markerIdx) {
    if (i - last >= minGap) { keep.add(i); last = i; }
  }
  const yVal = type === 'degraded' ? 0.82 : 0.95;
  const data = buckets.map((b, i) => keep.has(i) && b[countKey] > 0 ? yVal : null);
  const radius = buckets.map((b, i) => keep.has(i) && b[countKey] > 0 ? Math.min(2 + Math.log2(1 + b[countKey]), 6) : 0);
  const cc = _chartColors();
  const color = type === 'degraded' ? cc.degraded : cc.failure;
  const pointStyle = type === 'degraded' ? 'rectRot' : undefined;
  return {
    label,
    data, borderColor: color, backgroundColor: color,
    pointRadius: radius, pointHoverRadius: 5, showLine: false, yAxisID: yID,
    _isMarker: true,
    ...(pointStyle ? { pointStyle } : {}),
  };
}

export function _buildDatasets(buckets, full, view) {
  const normalized = !full;
  const isConsistency = view === 'consistency';
  const isHealth = view === 'health';
  const isScores = view === 'scores';
  const yLeft = full ? 'y-left' : 'y';
  const yRight = full ? (isHealth || isScores ? 'y-left' : 'y-right') : 'y';
  const yMarkers = full ? 'y-markers' : 'y';
  const pr = 0;
  const phr = 5;
  const bw = 2;
  const tens = 0.3;

  if (isScores) {
    const scoreCfg = [
      { key: 'cs', metricKey: 'consistency_score', dash: [] },
      { key: 'ss', metricKey: 'speed_score', dash: [6, 3] },
      { key: 'rs', metricKey: 'reliability', dash: [2, 4] },
    ];
    const datasets = [];
    for (const sc of scoreCfg) {
      const rawScores = buckets.map(b => b[sc.key]);
      const dataOverride = normalized ? rawScores.map(normalizeCardScore) : null;
      datasets.push(_lineDS(sc.key, buckets, {
        normalized, yAxisID: yLeft, label: metricLabel(sc.metricKey),
        metricKey: sc.metricKey, view, full,
        dash: sc.dash, tension: tens, pointRadius: pr, pointHoverRadius: phr,
        borderWidth: bw, spanGaps: true, dataOverride,
      }));
    }
    return datasets;
  }

  const datasets = [];

  const leftKey = isHealth ? 'health' : (isConsistency ? 'p99' : 'tps');
  // The legend name comes from the same label owner the tiles and history use
  // (the Consistency series used to be named "Tails", a word used nowhere else).
  const leftMetric = isHealth ? 'ttft' : (isConsistency ? 'raw_p99_itl_ms' : 'tps');
  datasets.push(_lineDS(leftKey, buckets, {
    normalized, yAxisID: yLeft, label: metricLabel(leftMetric),
    metricKey: leftMetric, view, full,
    tension: tens, pointRadius: pr, pointHoverRadius: phr, borderWidth: bw,
  }));

  if (!isHealth) {
    const rightKey = isConsistency ? 'batch' : 'ttft';
    const rightMetric = isConsistency ? 'chunk_token_ratio' : 'ttft';
    datasets.push(_lineDS(rightKey, buckets, {
      normalized, yAxisID: yRight, label: metricLabel(rightMetric),
      metricKey: rightMetric, view, full,
      dash: [], tension: tens, pointRadius: pr, pointHoverRadius: phr, borderWidth: bw,
    }));
  }

  if (isHealth) {
    datasets.push(_markerDS(buckets, 'failure', yMarkers, full));
    datasets.push(_markerDS(buckets, 'degraded', yMarkers, full));
  }

  return datasets;
}

const _MARKER_CFG = {
  'Failure': { key: 'failure_count', icon: '\u2717', colorVar: '--color-notif-offline', noun: 'failure', nounPlural: 'failures' },
  'Degraded': { key: 'degraded_count', icon: '\u26a0', colorVar: '--color-notif-degraded', noun: 'degraded', nounPlural: 'degraded' },
};

// One line of tooltip text for a bucket metric. Both the per-series path and
// the pair fallback go through it, so the band label and the unit cannot drift
// between them: every band is an observed min-max range (one aggregation
// policy on the backend), and TPS always carries its t/s unit.
function _tooltipText(mk, label, val, lo, hi, est, bucketed) {
  const hasRange = Number.isFinite(lo) && Number.isFinite(hi) && lo !== hi;
  const ePfx = est ? '~' : '';
  if (mk === 'cs' || mk === 'ss' || mk === 'rs') {
    return `${esc(label)}: ${fmtScore(val)}`;
  }
  if (mk === 'batch') {
    if (bucketed && hasRange) {
      return `${esc(label)}: ${ePfx}${displayValue('chunk_token_ratio', val).toFixed(1)}\u00d7 (Min\u2013max: ${ePfx}${displayValue('chunk_token_ratio', lo).toFixed(1)}\u2013${ePfx}${displayValue('chunk_token_ratio', hi).toFixed(1)}\u00d7)`;
    }
    return `${esc(label)}: ${ePfx}${displayValue('chunk_token_ratio', val).toFixed(1)}\u00d7`;
  }
  if (mk === 'tps') {
    const shown = displayValue('tps', val).toFixed(1);
    const unit = metricUnit('tps');
    const suffix = unit ? ` ${unit}` : '';
    if (bucketed && hasRange) {
      return `${esc(label)}: ${shown}${suffix} (Min\u2013max: ${displayValue('tps', lo).toFixed(1)}\u2013${displayValue('tps', hi).toFixed(1)}${suffix})`;
    }
    return `${esc(label)}: ${shown}${suffix}`;
  }
  const showRange = mk === 'ttft' ? hasRange : (bucketed && hasRange);
  if (showRange) {
    return `${esc(label)}: ${ePfx}${fmtMsCompactPlain(val, 2)} (Min\u2013max: ${ePfx}${fmtMsCompactPlain(lo, 1)}\u2013${ePfx}${fmtMsCompactPlain(hi, 1)})`;
  }
  return `${esc(label)}: ${ePfx}${fmtMsCompactPlain(val, 2)}`;
}

export function formatTooltipItem(ctx) {
  const dsLabel = ctx.dataset.label;
  const idx = ctx.dataIndex;
  const chart = ctx.chart;
  const buckets = chart._buckets;
  const bucketed = chart._bucketed;
  const b = buckets?.[idx];

  const mc = _MARKER_CFG[dsLabel];
  if (mc) {
    if (!b) return `<b style="color:var(${mc.colorVar})">${mc.icon}</b> ${dsLabel}`;
    const cnt = b[mc.key] ?? 0;
    const prefix = `<b style="color:var(${mc.colorVar})">${mc.icon}</b>`;
    if (cnt <= 0) return `${prefix} ${dsLabel}`;
    return `${prefix} ${cnt} ${cnt === 1 ? mc.noun : mc.nounPlural}`;
  }

  if (dsLabel.startsWith('_')) return null;

  // The dataset carries its metric key (set by _buildDatasets); the printed
  // name is resolved through the same label owner the tiles use. No second
  // label->key table.
  const metricKey = ctx.dataset._metricKey;
  const mk = ctx.dataset._bucketKey;
  const label = metricKey ? metricLabel(metricKey) : dsLabel;
  if (!mk || !b) return `${esc(label)}: --`;

  const val = b[mk];
  if (!Number.isFinite(val)) return `${esc(label)}: --`;

  const est = mk === 'batch' ? b.batch_estimated
    : mk === 'ttft' ? b.ttft_estimated
      : mk === 'p99' ? b.p99_estimated : false;
  return _tooltipText(mk, label, val, b[mk + '_lo'], b[mk + '_hi'], est, bucketed);
}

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

export function externalTooltip(context) {
  const { chart, tooltip } = context;
  if (tooltip.opacity === 0) { hideTip(); return; }

  const canvasRect = chart.canvas.getBoundingClientRect();
  const area = chart.chartArea;
  let caretY = tooltip.caretY;
  if (area) {
    if (caretY < area.top) caretY = area.top;
    if (caretY > area.bottom) caretY = area.bottom;
  }
  const x = canvasRect.left + tooltip.caretX;
  const y = canvasRect.top + caretY;
  const anchorRect = { left: x, right: x, top: y, bottom: y, width: 0, height: 0 };

  const titleLines = tooltip.title || [];
  const items = tooltip.body ? tooltip.body.map((b, i) => {
    const ctx = tooltip.dataPoints?.[i];
    const label = ctx ? formatTooltipItem(ctx) : esc(b.lines?.[0] || '');
    if (label == null) return null;
    const dsLabel = ctx?.dataset?.label || '';
    const isMarker = ctx?.dataset?._isMarker === true;
    const color = tooltip.labelColors?.[i];
    const dot = (!isMarker && color) ? `<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${color.borderColor};margin-right:6px;vertical-align:middle"></span>` : '';
    return { key: dsLabel, html: `${dot}${label}` };
  }).filter(Boolean) : [];

  const chart_ = chart;
  const idx = tooltip.dataPoints?.[0]?.dataIndex;
  const bucket = chart_._buckets?.[idx];
  let bucketInfo = '';
  // The scores view plots two populations: C/S from benchmark samples and R
  // from every final check in the cell. `count` stays the plotted series count
  // (the bucket identity); the population line must describe the R population,
  // or "1 tests in period" sits beside an R derived from six checks.
  const population = chart_._view === 'scores'
    ? (Number.isFinite(bucket?.check_count) ? bucket.check_count : bucket?.count)
    : bucket?.count;
  if (chart_._bucketed && bucket && population > 1) {
    const noun = chart_._view === 'scores' ? 'checks' : 'tests';
    bucketInfo = `<div style="color:var(--color-chart-tooltip-info);font-size:10px;margin-bottom:2px">${population} ${noun} in period</div>`;
  }

  const view = chart_._view;
  const cc = _chartColors();
  const metricPairs = {
    speed: [
      { metricKey: 'tps', mk: 'tps', color: cc.tps },
      { metricKey: 'ttft', mk: 'ttft', color: cc.ttft },
    ],
    consistency: [
      { metricKey: 'raw_p99_itl_ms', mk: 'p99', color: cc.tails },
      { metricKey: 'chunk_token_ratio', mk: 'batch', color: cc.batching },
    ],
    health: [
      { metricKey: 'ttft', mk: 'ttft', color: cc.ttft },
    ],
  };
  const pairMetrics = metricPairs[view] || [];
  const seenKeys = new Set(items.map(it => it.key));
  for (const m of pairMetrics) {
    const label = metricLabel(m.metricKey);
    if (seenKeys.has(label)) continue;
    if (!bucket) continue;
    const val = bucket[m.mk];
    const lo = bucket[m.mk + '_lo'];
    const hi = bucket[m.mk + '_hi'];
    const est = !!bucket[m.mk + '_estimated'];
    const text = Number.isFinite(val)
      ? _tooltipText(m.mk, label, val, lo, hi, est, true)
      : `${esc(label)}: --`;
    const dot = `<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${m.color};margin-right:6px;vertical-align:middle"></span>`;
    items.push({ key: label, html: `${dot}${text}` });
  }

  const html = (titleLines.length ? `<div style="color:var(--color-chart-tooltip-title);font-weight:600;margin-bottom:4px">${esc(titleLines[0])}</div>` : '') +
    bucketInfo +
    items.map(i => `<div style="padding:1px 0;color:var(--color-chart-tooltip-item)">${i.html}</div>`).join('');

  showTip(html, anchorRect);
}

export const _TOOLTIP_FILTER = (item) => {
  if (item.dataset.showLine === false) return item.raw != null;
  return true;
};

export function chartOptions(full, view, axisRanges, expanded, chartW, chartH) {
  const isMobile = isMobileViewport();
  const ranges = axisRanges || {};
  const baseH = 300, baseW = 900;
  const h = chartH || (full ? 300 : 100);
  const w = chartW || (full ? 900 : 100);
  const yTicks = expanded
    ? Math.max(8, Math.round(12 + (h - baseH) / 80))
    : (isMobile ? 4 : 8);
  const xTicks = expanded
    ? Math.max(8, Math.round(12 + (w - baseW) / 150))
    : (isMobile ? 5 : 12);
  const logTicks = Math.max(11, Math.round(11 + (h - baseH) / 50));
  function _dedupCb(format) {
    return (v, i, ticks) => {
      const s = format(v);
      if (i > 0 && ticks[i - 1] != null && format(ticks[i - 1].value) === s) return '';
      return s;
    };
  }

  function tickOpts(range) {
    if (range.stepSize && range.max != null && range.min != null) {
      const rangeSpan = range.max - range.min;
      const count = Math.ceil(rangeSpan / range.stepSize) + 1;
      return { stepSize: range.stepSize, maxTicksLimit: Math.max(count, 2) };
    }
    return { maxTicksLimit: yTicks };
  }

  if (!full) {
    return {
      responsive: false, maintainAspectRatio: false, devicePixelRatio: 1,
      layout: { padding: { left: 0, right: 4, top: 0, bottom: 0 } },
      events: isTouchDevice ? [] : undefined,
      interaction: { mode: 'index', intersect: false },
      spanGaps: true,
      plugins: {
        legend: { display: false },
        tooltip: {
          enabled: false,
          external: isTouchDevice ? null : externalTooltip,
          callbacks: { label: (ctx) => formatTooltipItem(ctx), labelColor: (ctx) => ({ borderColor: ctx.dataset.borderColor, backgroundColor: ctx.dataset.borderColor }) },
          filter: _TOOLTIP_FILTER,
        },
        decimation: { enabled: false },
      },
      scales: {
        x: { type: 'time', bounds: 'data', time: _TIME_SCALE, ticks: { color: _chartColors().tick, font: { size: 9 }, maxTicksLimit: 5, maxRotation: 0, padding: 0 }, grid: { display: false }, afterFit(scale) { if (scale.height < 28) scale.height = 28; scale.paddingLeft = Math.max(scale.paddingLeft, 8); scale.paddingRight = Math.max(scale.paddingRight, 8); } },
        y: { display: false, min: 0, max: 1 },
      },
      animation: false,
      elements: { point: { radius: 0 } },
    };
  }

  const isConsistency = view === 'consistency';
  const isHealth = view === 'health';
  const isScores = view === 'scores';
  const leftIsLog = isConsistency || isHealth;
  const rightIsLog = !isConsistency && !isHealth && !isScores;
  const cc = _chartColors();
  const leftColor = isScores ? CC.scoreS : (isConsistency ? CC.tails : (isHealth ? CC.batching : CC.tps));
  const rightColor = isConsistency ? CC.batching : CC.ttft;
  const leftRange = ranges.left || {};
  const rightRange = ranges.right || {};

  const _logAfterBuildTicks = (scale) => {
    const aMin = scale.min, aMax = scale.max;
    if (!isFinite(aMin) || !isFinite(aMax) || aMin <= 0 || aMax <= aMin) return;
    const n = Math.max(2, scale.options.ticks.maxTicksLimit || 11);
    const logMin = Math.log10(aMin), logMax = Math.log10(aMax);
    const ticks = [];
    for (let i = 0; i < n; i++) {
      ticks.push({ value: Math.pow(10, logMin + (logMax - logMin) * i / (n - 1)) });
    }
    scale.ticks = ticks;
  };

  return {
    responsive: false, maintainAspectRatio: false, devicePixelRatio: 1,
    layout: { padding: { left: 0, right: 0, top: 0, bottom: 0 } },
    interaction: { mode: 'index', intersect: false },
    spanGaps: true,
    plugins: {
      legend: {
        display: true,
        labels: {
          color: cc.legend, font: { size: isMobile ? 9 : 11 }, boxWidth: isMobile ? 8 : 12, padding: isMobile ? 4 : 8,
          usePointStyle: true,
          generateLabels(chart) {
            return chart.data.datasets
              .map((ds, i) => ({ text: ds.label, datasetIndex: i, fillStyle: ds.borderColor, strokeStyle: ds.borderColor, lineWidth: ds.showLine === false ? 0 : (ds.borderWidth || 2), lineDash: ds.borderDash || [], hidden: !chart.isDatasetVisible(i), fontColor: cc.legend, pointStyle: ds.showLine === false ? (ds.pointStyle || 'circle') : 'line' }));
          },
        },
      },
      tooltip: {
        enabled: false,
        external: externalTooltip,
        callbacks: { label: (ctx) => formatTooltipItem(ctx), labelColor: (ctx) => ({ borderColor: ctx.dataset.borderColor, backgroundColor: ctx.dataset.borderColor }) },
        filter: _TOOLTIP_FILTER,
      },
      decimation: { enabled: false },
    },
    scales: {
      x: { type: 'time', bounds: 'data', time: _TIME_SCALE, ticks: { color: cc.tick, font: { size: isMobile ? 9 : 10 }, maxTicksLimit: xTicks, maxRotation: 0 }, grid: { color: cc.grid }, afterFit(scale) { if (scale.height < (isMobile ? 32 : 44)) scale.height = isMobile ? 32 : 44; scale.paddingLeft = Math.min(scale.paddingLeft, 10); scale.paddingRight = Math.min(scale.paddingRight, 10); } },
      'y-left': {
        type: leftIsLog ? 'logarithmic' : 'linear', position: 'left',
        ...(leftIsLog ? { afterBuildTicks: _logAfterBuildTicks } : {}),
        ...(leftIsLog ? { min: leftRange.min, max: leftRange.max } : { min: isScores ? 0 : leftRange.min, max: isScores ? 100 : leftRange.max }),
        ticks: { color: leftColor, font: { size: isMobile ? 9 : 10 }, callback: _dedupCb(v => isScores ? Math.round(v) : ((isConsistency || isHealth) ? fmtMsCompactPlain(v, 1) : Math.round(v))), ...(isScores ? { stepSize: 25, maxTicksLimit: 5 } : (leftIsLog ? { maxTicksLimit: logTicks, autoSkip: false } : tickOpts(leftRange))) },
        grid: { color: cc.gridSubtle, drawOnChartArea: true },
        title: { display: !isMobile, text: isScores ? 'Score' : metricTitle(isConsistency ? 'raw_p99_itl_ms' : (isHealth ? 'ttft' : 'tps')), color: leftColor, font: { size: 11 } },
      },
      'y-right': {
        type: rightIsLog ? 'logarithmic' : 'linear', position: 'right',
        display: !(isHealth || isScores),
        ...(rightIsLog ? { afterBuildTicks: _logAfterBuildTicks } : {}),
        ...(rightIsLog ? { min: rightRange.min, max: rightRange.max } : { min: rightRange.min, max: rightRange.max }),
        ticks: { color: rightColor, font: { size: isMobile ? 9 : 10 }, callback: _dedupCb(v => isConsistency ? (v != null ? Math.round(v * 10) / 10 + '\u00d7' : '') : fmtMsCompactPlain(v, 1)), ...(rightIsLog ? { maxTicksLimit: logTicks, autoSkip: false } : tickOpts(rightRange)) },
        grid: { drawOnChartArea: false },
        title: { display: !isMobile, text: metricTitle(isConsistency ? 'chunk_token_ratio' : 'ttft'), color: rightColor, font: { size: 11 } },
      },
      'y-markers': {
        type: 'linear', position: 'right', display: false,
        min: 0, max: 1,
        grid: { drawOnChartArea: false },
      },
    },
    animation: false,
    elements: { point: { radius: 0 } },
  };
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
function _bucketTs(b) {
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
    const raw = localStorage.getItem(LS.BUCKET_CACHE);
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
    localStorage.setItem(LS.BUCKET_CACHE, JSON.stringify({ w: width, n: count }));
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

export function _phId(canvasId) {
  return 'chart-ph-' + canvasId.replace(/^chart-/, '');
}

export function chartPhHTML(canvasId, text = 'No data') {
  return `<div id="${_phId(canvasId)}" class="absolute inset-0 flex items-center justify-center text-text-faint text-xs select-none pointer-events-none">${text}</div>`;
}
