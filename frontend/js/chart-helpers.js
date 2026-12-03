// Chart dataset builders, tooltip rendering, and Chart.js option assembly.
// Card charts normalize 0-1; modal charts use raw values with dual Y-axes.
// Axis/scale and bucket math live in chart-scale.js.
import { esc, plainText, isTouchDevice, isMobileViewport } from './utils.js';
import { fmtTps, fmtTTFT, fmtMsCompact, fmtMsCompactPlain, fmtLatency, fmtBatching, fmtScore, fmtDateTime, metricLabel, metricTitle, metricUnit, displayValue, emptyChartText } from './format.js';
import { statusLabel, statusSentence } from './status.js';
import { showTip, hideTip } from './tooltips.js';
import { chartColors as _chartColors } from './theme.js';
import {
  _hexToRgba,
  normalizeCardValue, normalizeCardScore, metricHigherIsBetter,
} from './chart-plugins.js';
import { _lineColor, _endpointDotColor } from './chart-palette.js';
import { _bucketTs } from './chart-scale.js';

export const _TIME_SCALE = {
  displayFormats: { minute: 'HH:mm', hour: 'HH:mm', day: 'M/d' },
  tooltipFormat: 'M/d HH:mm',
};

const _GRADIENT_ALPHA = 0.35;
const _CARD_GRADIENT_ALPHA = 0.15;

export const _KEY_CFG_METRIC = {
  tps: 'tps', ttft: 'ttft', p99: 'raw_p99_itl_ms', batch: 'chunk_token_ratio',
  health: 'ttft', cs: '__scores', ss: '__scores', rs: '__scores',
};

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
  const color = _lineColor(key);
  const prScalar = typeof pointRadius === 'number' ? pointRadius : 0;
  const dotColor = _endpointDotColor(key, cfgKey, buckets);
  const ep = _endpointArrays(data, dotColor);
  const wantGradient = gradient ?? true;
  const gradAlpha = full ? _GRADIENT_ALPHA : _CARD_GRADIENT_ALPHA;
  return {
    label: opts.label,
    _metricKey: opts.metricKey,
    _bucketKey: mKey,
    _seriesKey: key,
    _cfgKey: cfgKey,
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
    ...(wantGradient
      ? { _gradientColor: _hexToRgba(color, gradAlpha), _gradientAlpha: gradAlpha, _glow: true }
      : {}),
  };
}

function _markerDS(buckets, type, yID, full) {
  const countKey = type === 'failure' ? 'failure_count' : 'degraded_count';
  // The degraded marker names the same state the card badge and the legend do:
  // its legend entry is the server vocabulary's word for that status, resolved
  // here the way every other surface resolves it. `_markerKind` stays the
  // stable id the config and tooltip lookups use, so a configured vocabulary
  // cannot break them.
  const label = type === 'failure' ? 'Failure' : statusLabel('degraded');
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
    _markerKind: type,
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
  failure: { key: 'failure_count', icon: '\u2717', colorVar: '--color-notif-offline', noun: 'failure', nounPlural: 'failures' },
  // The degraded marker's noun is the server vocabulary's word, resolved at
  // render time by `statusSentence` (the same owner the card badge and legend
  // print). `_markerKind` stays the stable id the config and tooltip lookups
  // use, so a renamed vocabulary cannot break them.
  degraded: { key: 'degraded_count', icon: '\u26a0', colorVar: '--color-notif-degraded', statusKey: 'degraded' },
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
  // A tooltip is a measurement surface: it prints the latency family's value
  // at the 0.1ms resolution the tile, aria label and tier colour read
  // (`fmtLatency`), not the two-decimal axis cap (`fmtMsCompactPlain`). 4996
  // is "4.996s" here, so a point coloured by 4996 cannot show the 5000ms
  // string while its colour says OK.
  if (showRange) {
    return `${esc(label)}: ${ePfx}${fmtLatency(val)} (Min\u2013max: ${ePfx}${fmtLatency(lo)}\u2013${ePfx}${fmtLatency(hi)})`;
  }
  return `${esc(label)}: ${ePfx}${fmtLatency(val)}`;
}

export function formatTooltipItem(ctx) {
  const dsLabel = ctx.dataset.label;
  const idx = ctx.dataIndex;
  const chart = ctx.chart;
  const buckets = chart._buckets;
  const bucketed = chart._bucketed;
  const b = buckets?.[idx];

  // The dataset carries its stable marker kind (`_markerKind`, set by
  // `_markerDS`) rather than being looked up by its display label, because the
  // degraded label is a server word that /api/config can change.
  const mc = _MARKER_CFG[ctx.dataset._markerKind];
  if (mc) {
    if (!b) return `<b style="color:var(${mc.colorVar})">${mc.icon}</b> ${dsLabel}`;
    const cnt = b[mc.key] ?? 0;
    const prefix = `<b style="color:var(${mc.colorVar})">${mc.icon}</b>`;
    if (cnt <= 0) return `${prefix} ${dsLabel}`;
    const noun = mc.statusKey ? statusSentence(mc.statusKey) : (cnt === 1 ? mc.noun : mc.nounPlural);
    return `${prefix} ${cnt} ${noun}`;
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

// ── Canvas text alternative ────────────────────────────────────────────────
// A <canvas> exposes nothing to assistive technology by itself. chart.js owns
// the role/label write; this function owns the sentence, built from the same
// transformed buckets the chart plots, so the two cannot disagree about which
// series or time span is on screen. It replaces the old zone-plugin label
// ("TPS tier bands"), which named a card-only background on every chart.
const _ARIA_SERIES = {
  speed: [
    { mk: 'tps', metric: 'tps' },
    { mk: 'ttft', metric: 'ttft' },
  ],
  consistency: [
    { mk: 'p99', metric: 'raw_p99_itl_ms' },
    { mk: 'batch', metric: 'chunk_token_ratio' },
  ],
  scores: [
    { mk: 'cs', metric: 'consistency_score' },
    { mk: 'ss', metric: 'speed_score' },
    { mk: 'rs', metric: 'reliability' },
  ],
  health: [{ mk: 'ttft', metric: 'ttft' }],
};

const _ARIA_VIEW_NAME = { speed: 'Speed', consistency: 'Consistency', scores: 'Scores', health: 'Health' };

// Reuse the printed formatter for each plotted metric, so the spoken value
// carries the same unit and precision as the tile and the tooltip. A second
// unit table here would be able to disagree with the one users see.
const _ARIA_FORMATTER = {
  tps: fmtTps,
  ttft: fmtTTFT,
  raw_p99_itl_ms: fmtMsCompact,
  chunk_token_ratio: fmtBatching,
  consistency_score: fmtScore,
  speed_score: fmtScore,
  reliability: fmtScore,
};

function _ariaValue(metric, v) {
  const format = _ARIA_FORMATTER[metric];
  return plainText(format ? format(v) : displayValue(metric, v));
}

function _median(values) {
  const mid = Math.floor(values.length / 2);
  return values.length % 2 ? values[mid] : (values[mid - 1] + values[mid]) / 2;
}

function _chartBucketTs(b) {
  // Transformed rows carry `_ts` (the chart's own field); the server's raw
  // buckets carry `ts`. Accept both so the name is never built from no rows.
  if (b && Number.isFinite(b._ts)) return b._ts;
  return _bucketTs(b);
}

export function chartAriaLabel(buckets, view, full) {
  const rows = (buckets || []).filter(b => b && _chartBucketTs(b) != null);
  if (!rows.length) return '';
  const series = _ARIA_SERIES[view] || _ARIA_SERIES.speed;
  const parts = [];
  for (const s of series) {
    const vals = rows.map(b => b[s.mk]).filter(v => Number.isFinite(v)).sort((a, b) => a - b);
    if (!vals.length) continue;
    const med = _median(vals);
    const lo = vals[0], hi = vals[vals.length - 1];
    const range = lo === hi ? `range ${_ariaValue(s.metric, lo)}` : `range ${_ariaValue(s.metric, lo)} to ${_ariaValue(s.metric, hi)}`;
    parts.push(`${metricLabel(s.metric)} median ${_ariaValue(s.metric, med)}, ${range}`);
  }
  if (!parts.length) return '';
  const first = _chartBucketTs(rows[0]), last = _chartBucketTs(rows[rows.length - 1]);
  const span = first === last ? fmtDateTime(first * 1000) : `${fmtDateTime(first * 1000)} to ${fmtDateTime(last * 1000)}`;
  const count = rows.reduce((n, b) => n + (Number.isFinite(b.count) ? b.count : 0), 0);
  const noun = full ? 'chart' : 'sparkline';
  return `${_ARIA_VIEW_NAME[view] || 'Chart'} ${noun}. ${rows.length} buckets, ${span}, ${count} tests. ${parts.join('. ')}.`;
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

  const html = (titleLines.length ? `<div style="color:var(--color-chart-tooltip-title);font-weight:600;margin-bottom:4px">${esc(bucket?._ts ? fmtDateTime(bucket._ts * 1000) : titleLines[0])}</div>` : '') +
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
      responsive: false, maintainAspectRatio: false,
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
  // Axis labels are text: resolve them through the text-safe `--chart-label-cc-*`
  // palette, never the series hue (which only has to clear 3:1 as a line). The
  // datasets keep the series color, so the line and its axis stay one hue family.
  const leftColor = isScores ? cc.scoreS : (isConsistency ? cc.labelTails : (isHealth ? cc.labelBatching : cc.labelTps));
  const rightColor = isConsistency ? cc.labelBatching : cc.labelTtft;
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
    responsive: false, maintainAspectRatio: false,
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

export function _phId(canvasId) {
  return 'chart-ph-' + canvasId.replace(/^chart-/, '');
}

export function chartPhHTML(canvasId, text = emptyChartText({}), phState = 'auto') {
  return `<div id="${_phId(canvasId)}" data-state="${phState}" class="absolute inset-0 flex items-center justify-center text-text-faint text-xs select-none pointer-events-none">${text}</div>`;
}
