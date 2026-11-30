// Custom Chart.js plugins: evenTimeTicks (overrides native tick generation),
// dayBoundary (midnight separators), threshold (dashed TPS tier lines),
// cardZones (colored tier backgrounds), gradientFill, and glow.
import { state } from './state.js';
import { fmtMsCompactPlain, scoreTiers, metricLabel } from './format.js';
import { chartColors as _chartColors } from './theme.js';


export function _hexToRgba(hex, a) {
  const r = parseInt(hex.slice(1, 3), 16);
  const g = parseInt(hex.slice(3, 5), 16);
  const b = parseInt(hex.slice(5, 7), 16);
  return `rgba(${r},${g},${b},${Math.min(1, Math.max(0, a))})`;
}

function _zoneGradient(ctx, hex, baseAlpha, yTop, yBot) {
  if (yBot - yTop < 4) return _hexToRgba(hex, baseAlpha);
  const grad = ctx.createLinearGradient(0, yTop, 0, yBot);
  grad.addColorStop(0, _hexToRgba(hex, baseAlpha * 1.25));
  grad.addColorStop(1, _hexToRgba(hex, baseAlpha * 0.75));
  return grad;
}

function _fillZoneRect(ctx, x, y, w, h, radii) {
  const maxR = Math.min(w / 2, h / 2);
  const clamped = radii.map(r => Math.min(r, maxR));
  if (clamped.some(r => r > 0) && typeof ctx.roundRect === 'function') {
    ctx.beginPath();
    ctx.roundRect(x, y, w, h, clamped);
    ctx.fill();
  } else {
    ctx.fillRect(x, y, w, h);
  }
}

// Card charts normalize each series into 0.08..0.92 of the axis. Datasets and
// the tier-zone bands must use this same mapping, or a point can be drawn inside
// the wrong tier band.
export const CARD_NORM_PAD = 0.08;
export const CARD_NORM_SPAN = 0.84;

// The direction comes from the metric's own color-threshold config; there is no
// default because a guessed direction silently paints every point in the wrong
// half of the axis (TTFT would read "slow = better").
export function normalizeCardValue(value, min, max, higherIsBetter) {
  if (typeof higherIsBetter !== 'boolean') {
    throw new TypeError('normalizeCardValue requires an explicit higherIsBetter boolean');
  }
  if (value == null) return null;
  if (min === max) return 0.5;
  const qualityMin = higherIsBetter ? min : max;
  const qualitySpan = higherIsBetter ? max - min : min - max;
  return CARD_NORM_PAD + ((value - qualityMin) / qualitySpan) * CARD_NORM_SPAN;
}

// Scores are absolute 0..100 on a 0..1 card axis, so they need no range
// padding. Kept here so the dataset builder and the zone painter share one
// mapping.
export function normalizeCardScore(value) {
  return Number.isFinite(value) ? value / 100 : null;
}

export function metricHigherIsBetter(cfgKey) {
  if (cfgKey === '__scores') return _SCORE_THRESHOLDS.higher_is_better;
  return state.colorThresholds?.[cfgKey]?.higher_is_better;
}

export const _ZONE_TIERS = {
  'accent-400': { base: 'zoneBaseAccent',     fill: 0.14, border: 0.30 },
  'success-400': { base: 'zoneBaseSuccess',   fill: 0.12, border: 0.30 },
  'warn-400':    { base: 'zoneBaseWarn',      fill: 0.16, border: 0.35 },
  'danger-400':  { base: 'zoneBaseDanger',    fill: 0.20, border: 0.35 },
  'danger-700':  { base: 'zoneBaseDangerDark', fill: 0.26, border: 0.45 },
  'teal-400':    { base: 'zoneBaseTeal',      fill: 0.12, border: 0.30 },
};

// The zone label names the plotted metric through the shared label owner
// (format.js -> state.metricLabels), so the canvas says "P99 ITL (raw)" exactly
// where the tile and history column do. Scores are not a metric, so they keep
// their own word.
export const _ZONE_METRIC_MAP = {
  speed: { cfg: 'tps', bucket: 'tps', metric: 'tps' },
  consistency: { cfg: 'raw_p99_itl_ms', bucket: 'p99', metric: 'raw_p99_itl_ms' },
  health: { cfg: 'ttft', bucket: 'ttft', metric: 'ttft' },
  scores: { cfg: '__scores', bucket: 'cs', normFn: normalizeCardScore, label: 'Scores' },
};

// The score bands' thresholds have one owner: state.colorThresholds.tiers via
// scoreTiers() in format.js. The getter re-derives them on every render, so the
// band a point sits in, its colour, and its painted zone all follow a config
// change to a different tier count instead of a five-entry literal.
export const _SCORE_THRESHOLDS = {
  higher_is_better: true,
  get thresholds() { return scoreTiers().map(t => t.min); },
};

// A card paints tier bands for one metric, but the speed view plots TPS and
// TTFT on independent axes. Naming the owning metric on the canvas stops a
// point from looking like it sits in its own series' band.
export const ZONE_BANDS_FALLBACK_LABEL = 'Tier bands';

export function cardZoneLabel(view) {
  const mapping = _ZONE_METRIC_MAP[view];
  const label = mapping?.metric ? metricLabel(mapping.metric) : mapping?.label;
  return label ? `${label} tier bands` : ZONE_BANDS_FALLBACK_LABEL;
}

// Tier intervals in the metric's own units. Direction decides which side of a
// threshold is the better tier; both the raw (modal) and normalized (card) zone
// painters derive their rectangles from this one function.
function _tierIntervals(cfg) {
  const ts = cfg.thresholds;
  const ge = cfg.higher_is_better;
  const out = [];
  for (let i = 0; i < ts.length; i++) {
    if (ge) {
      out.push({
        lower: i === ts.length - 1 ? -Infinity : ts[i],
        upper: i === 0 ? Infinity : ts[i - 1],
      });
    } else {
      out.push({
        lower: i === 0 ? -Infinity : ts[i - 1],
        upper: i === ts.length - 1 ? Infinity : ts[i],
      });
    }
  }
  return out;
}

// Card tier zones in normalized axis space. The plotted point and the band
// boundary for the same threshold therefore go through the same helper with the
// same direction flag. The infinite sentinels need the direction swap too: the
// quality axis is always "up = better", so a lower-is-better metric's best end
// (-Infinity) is the top of the axis, not the bottom.
export function cardZoneBounds(cfg, min, max) {
  const ge = cfg?.higher_is_better;
  if (typeof ge !== 'boolean' || !Array.isArray(cfg?.thresholds)) {
    throw new TypeError('cardZoneBounds requires color-threshold config with higher_is_better');
  }
  const mapBound = (b) => {
    if (b === -Infinity) return ge ? -Infinity : Infinity;
    if (b === Infinity) return ge ? Infinity : -Infinity;
    return normalizeCardValue(b, min, max, ge);
  };
  return _tierIntervals(cfg).map(z => ({
    lower: mapBound(z.lower),
    upper: mapBound(z.upper),
  }));
}

export function evenTimeTicks(scale) {
  const maxTicks = scale.options.ticks.maxTicksLimit || 11;
  if (maxTicks < 2) return;
  const min = scale.min;
  const max = scale.max;
  if (!isFinite(min) || !isFinite(max) || max <= min) return;
  const spanMs = max - min;
  const step = spanMs / (maxTicks - 1);
  const ticks = [];
  const startDate = new Date(min);
  const endDate = new Date(max);
  const crossesMidnight = startDate.getDate() !== endDate.getDate() ||
    startDate.getMonth() !== endDate.getMonth() ||
    startDate.getFullYear() !== endDate.getFullYear();
  if (!crossesMidnight) {
    for (let i = 0; i < maxTicks; i++) {
      const ms = min + step * i;
      const d = new Date(ms);
      ticks.push({ value: ms, label: String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0') });
    }
  } else {
    let prevDay = '';
    for (let i = 0; i < maxTicks; i++) {
      const ms = min + step * i;
      const d = new Date(ms);
      const day = d.getFullYear() + '-' + d.getMonth() + '-' + d.getDate();
      const hh = String(d.getHours()).padStart(2, '0');
      const mi = String(d.getMinutes()).padStart(2, '0');
      if (day !== prevDay) {
        ticks.push({ value: ms, label: [(d.getMonth() + 1) + '/' + d.getDate(), hh + ':' + mi] });
        prevDay = day;
      } else {
        ticks.push({ value: ms, label: ['', hh + ':' + mi] });
      }
    }
  }
  scale.ticks = ticks;
}

export const dayBoundaryPlugin = {
  id: 'dayBoundary',
  beforeDatasetsDraw(chart) {
    if (!chart._full) return;
    const xScale = chart.scales.x;
    if (!xScale || xScale.type !== 'time') return;
    const min = xScale.min;
    const max = xScale.max;
    if (!isFinite(min) || !isFinite(max)) return;
    const start = new Date(min);
    // Each separator is the next *local* midnight, constructed from the previous
    // boundary's calendar date. Adding 86_400_000ms drifts an hour after a DST
    // change (and would skip or repeat a day), so the clock fields stay at 00:00.
    let boundary = new Date(start.getFullYear(), start.getMonth(), start.getDate() + 1, 0, 0, 0);
    if (boundary.getTime() >= max) return;
    const ctx = chart.ctx;
    const { left, right, top, bottom } = chart.chartArea;
    const isFull = chart._full;
    ctx.save();
    const cc = _chartColors();
    ctx.strokeStyle = isFull ? cc.dayBoundary : cc.dayBoundarySubtle;
    ctx.lineWidth = 1;
    ctx.setLineDash(isFull ? [8, 4] : [4, 4]);
    for (; boundary.getTime() < max;
      boundary = new Date(boundary.getFullYear(), boundary.getMonth(), boundary.getDate() + 1)) {
      const x = xScale.getPixelForValue(boundary.getTime());
      if (x >= left && x <= right) {
        ctx.beginPath();
        ctx.moveTo(x, top);
        ctx.lineTo(x, bottom);
        ctx.stroke();
      }
    }
    ctx.restore();
  },
};

export const evenTimeTicksPlugin = {
  id: 'evenTimeTicks',
  afterBuildTicks(chart) {
    const xScale = chart.scales.x;
    if (xScale && xScale.type === 'time') evenTimeTicks(xScale);
  },
};

export const thresholdPlugin = {
  id: 'threshold',
  beforeDatasetsDraw(chart) {
    if (!chart._full) return;
    const view = chart._view;
    if (view !== 'speed') return;
    const metric = 'tps';
    const cfg = state.colorThresholds?.[metric];
    const tiers = state.colorThresholds?.tiers;
    if (!cfg?.thresholds || !tiers) return;
    const scale = chart.scales['y-left'];
    if (!scale) return;
    const ctx = chart.ctx;
    const { left, right, top, bottom } = chart.chartArea;
    const ts = cfg.thresholds;
    const ge = cfg.higher_is_better;
    const cc = _chartColors();
    const borders = {};
    for (const [tier, cfg] of Object.entries(_ZONE_TIERS)) {
      const hex = (cc[cfg.base] || '').trim();
      borders[tier] = /^#[0-9a-fA-F]{6}$/.test(hex) ? _hexToRgba(hex, cfg.border) : 'rgba(100,100,100,0.30)';
    }
    const labels = [];

    for (let i = 0; i < ts.length && i < tiers.length; i++) {
      if (ge && i === 0) continue;
      const boundary = ts[i];
      if (!isFinite(boundary)) continue;
      const yVal = scale.getPixelForValue(boundary);
      if (yVal < top || yVal > bottom) continue;
      const color = borders[tiers[i].color] || cc.zoneLabel;
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = 1;
      ctx.setLineDash([6, 4]);
      ctx.beginPath();
      ctx.moveTo(left, yVal);
      ctx.lineTo(right, yVal);
      ctx.stroke();
      ctx.restore();
      const labelText = metric === 'tps' ? String(boundary) : fmtMsCompactPlain(boundary, 1);
      labels.push({ y: yVal, text: labelText, color });
    }

    if (labels.length === 0) return;
    ctx.save();
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    ctx.font = '10px ui-monospace, monospace';
    for (const lbl of labels) {
      ctx.fillStyle = lbl.color;
      ctx.fillText(lbl.text, right - 4, lbl.y - 6);
    }
    ctx.restore();
  },
};

export const gradientPlugin = {
  id: 'gradientFill',
  beforeDatasetsDraw(chart) {
    const ctx = chart.ctx;
    const area = chart.chartArea;
    if (!area) return;
    chart.data.datasets.forEach((ds, i) => {
      if (!ds._gradientColor || ds.showLine === false) return;
      const meta = chart.getDatasetMeta(i);
      const scale = chart.scales[ds.yAxisID] || chart.scales['y-left'];
      let topY = area.top;
      if (scale && meta.data) {
        let minPix = Infinity;
        for (const pt of meta.data) {
          if (pt && isFinite(pt.y) && pt.y < minPix) minPix = pt.y;
        }
        if (isFinite(minPix)) topY = Math.max(area.top, minPix);
      }
      const g = ctx.createLinearGradient(0, topY, 0, area.bottom);
      g.addColorStop(0, ds._gradientColor);
      g.addColorStop(1, 'rgba(0,0,0,0)');
      ds.backgroundColor = g;
      if (meta.dataset) meta.dataset.options.backgroundColor = g;
    });
  },
};

export const glowPlugin = {
  id: 'glow',
  beforeDatasetDraw(chart, args) {
    const ds = chart.data.datasets[args.index];
    if (!ds._glow) return;
    const ctx = chart.ctx;
    ctx.save();
    ctx.shadowColor = ds.borderColor;
    ctx.shadowBlur = chart._full ? 6 : 4;
    ctx.shadowOffsetX = 0;
    ctx.shadowOffsetY = 0;
  },
  afterDatasetDraw(chart, args) {
    const ds = chart.data.datasets[args.index];
    if (!ds._glow) return;
    chart.ctx.restore();
  },
};

export const cardZonesPlugin = {
  id: 'cardZones',
  beforeDatasetsDraw(chart) {
    const view = chart._view;
    const mapping = _ZONE_METRIC_MAP[view];
    const zoneLabel = cardZoneLabel(view);
    const canvas = chart.canvas;
    if (canvas?.setAttribute) {
      canvas.setAttribute('aria-label', zoneLabel);
      canvas.setAttribute('title', zoneLabel);
    }
    if (!mapping) return;
    const isScores = mapping.cfg === '__scores';
    const cfg = isScores ? _SCORE_THRESHOLDS : state.colorThresholds?.[mapping.cfg];
    const tiers = state.colorThresholds?.tiers;
    if (!cfg?.thresholds || !tiers) return;
    const buckets = chart._buckets;
    if (!buckets || buckets.length === 0) return;
    const full = chart._full;
    const scale = full ? chart.scales['y-left'] : chart.scales.y;
    if (!scale) return;
    const { left, right, top, bottom } = chart.chartArea;
    const ctx = chart.ctx;
    const pixelFor = (v) => scale.getPixelForValue(v);
    let zones;
    if (full) {
      zones = _tierIntervals(cfg).slice(0, tiers.length).map((z, i) => ({ ...z, color: tiers[i].color }));
    } else {
      let dMin = Infinity, dMax = -Infinity;
      for (const b of buckets) {
        const v = b[mapping.bucket];
        if (Number.isFinite(v)) {
          if (v < dMin) dMin = v;
          if (v > dMax) dMax = v;
        }
      }
      if (dMin === Infinity) return;
      if (dMin === dMax) { dMin -= 1; dMax += 1; }
      if (mapping.normFn) {
        zones = _tierIntervals(cfg).slice(0, tiers.length).map((z, i) => ({
          lower: z.lower === -Infinity ? -Infinity : mapping.normFn(z.lower),
          upper: z.upper === Infinity ? Infinity : mapping.normFn(z.upper),
          color: tiers[i].color,
        }));
      } else {
        zones = cardZoneBounds(cfg, dMin, dMax).slice(0, tiers.length).map((z, i) => ({ ...z, color: tiers[i].color }));
      }
    }
    ctx.save();
    ctx.beginPath();
    ctx.rect(left, top, right - left, bottom - top);
    ctx.clip();
    const zx = left;
    const zw = right - left;
    const radius = Math.min(6, zw / 2);
    const rects = [];
    const cc = _chartColors();
    for (const z of zones) {
      const yUpper = z.upper === Infinity ? top : (z.upper === -Infinity ? bottom : pixelFor(z.upper));
      const yLower = z.lower === -Infinity ? bottom : (z.lower === Infinity ? top : pixelFor(z.lower));
      const yt = Math.max(Math.min(yUpper, yLower), top);
      const yb = Math.min(Math.max(yUpper, yLower), bottom);
      if (yt >= yb) continue;
      const tierCfg = _ZONE_TIERS[z.color];
      const hex = tierCfg ? (cc[tierCfg.base] || '').trim() : '';
      const alpha = tierCfg?.fill || 0.07;
      const fill = /^#[0-9a-fA-F]{6}$/.test(hex) ? _zoneGradient(ctx, hex, alpha, yt, yb) : 'rgba(100,100,100,0.07)';
      rects.push({ y: yt, h: yb - yt, fill });
    }
    for (let i = 0; i < rects.length; i++) {
      const r = rects[i];
      const isFirst = i === 0;
      const isLast = i === rects.length - 1;
      const tl = isFirst ? radius : 0;
      const tr = isFirst ? radius : 0;
      const br = isLast ? radius : 0;
      const bl = isLast ? radius : 0;
      ctx.fillStyle = r.fill;
      _fillZoneRect(ctx, zx, r.y, zw, r.h, [tl, tr, br, bl]);
    }
    ctx.restore();
  },
};
