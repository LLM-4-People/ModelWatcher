// Chart series palette resolution and theme repaint. Colors are read from the
// active theme tokens at build time (never a module-load snapshot of `CC`, which
// ran before `initTheme()` populated it and left a light page with the dark seed
// palette). A theme switch rewrites existing datasets, their gradient source,
// endpoint dots, and series-colored axes through the hook registered with theme.js.
// Palette resolution and repaint are one cohesive responsibility, kept out of the
// dataset/axis/transform builders in chart-helpers.js.
import { state } from './state.js';
import { chartColors, setDatasetRecolor } from './theme.js';
import { _hexToRgba, _ZONE_TIERS, _SCORE_THRESHOLDS } from './chart-plugins.js';

// A view series id maps to the palette role it draws.
const _SERIES_ROLE = {
  tps: 'tps', ttft: 'ttft', p99: 'tails', batch: 'batching', health: 'batching',
  cs: 'scoreC', ss: 'scoreS', rs: 'scoreR',
};

// Each full-chart axis is titled and ticked in its series' color, so a theme
// switch must repaint those too or the line and its axis would describe
// different palettes.
const _VIEW_AXIS_ROLE = {
  speed: { 'y-left': 'tps', 'y-right': 'ttft' },
  consistency: { 'y-left': 'tails', 'y-right': 'batching' },
  scores: { 'y-left': 'scoreS' },
  health: { 'y-left': 'batching' },
};

export function _lineColor(key) {
  const cc = chartColors();
  return cc[_SERIES_ROLE[key] || 'tps'] || cc.tps;
}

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
  const hex = (chartColors()[tierCfg.base] || '').trim();
  return /^#[0-9a-fA-F]{6}$/.test(hex) ? hex : null;
}

export function _endpointDotColor(key, cfgKey, buckets) {
  const mKey = key === 'health' ? 'ttft' : key;
  const last = buckets.length - 1;
  if (last < 0) return _lineColor(key);
  return _tierHexForValue(cfgKey, buckets[last][mKey]) || _lineColor(key);
}

export function recolorChartDatasets(chart) {
  const datasets = chart?.data?.datasets;
  if (!Array.isArray(datasets)) return;
  const cc = chartColors();
  const axisRoles = _VIEW_AXIS_ROLE[chart?._view];
  if (axisRoles) {
    for (const [axisKey, role] of Object.entries(axisRoles)) {
      const scale = chart.options?.scales?.[axisKey];
      if (!scale) continue;
      if (scale.ticks) scale.ticks.color = cc[role];
      if (scale.title) scale.title.color = cc[role];
    }
  }
  for (const ds of datasets) {
    if (ds._isMarker) {
      const color = ds._markerKind === 'degraded' ? cc.degraded : cc.failure;
      ds.borderColor = color;
      ds.backgroundColor = color;
      continue;
    }
    if (!ds._seriesKey) continue;
    const color = _lineColor(ds._seriesKey);
    ds.borderColor = color;
    ds.pointHoverBackgroundColor = color;
    if (Array.isArray(ds.pointBackgroundColor)) {
      const dotColor = _endpointDotColor(ds._seriesKey, ds._cfgKey, chart._buckets || []);
      const last = ds.pointBackgroundColor.length - 1;
      ds.pointBackgroundColor = ds.pointBackgroundColor.map((c, i) => (i === last ? dotColor : c));
    } else {
      ds.pointBackgroundColor = color;
    }
    if (ds._gradientColor) {
      ds._gradientColor = _hexToRgba(color, ds._gradientAlpha ?? 0.35);
    }
  }
}

// chart-helpers.js already imports theme.js, so the helper registers itself
// through setDatasetRecolor() instead of theme importing chart-palette back
// (which would close a cycle).
setDatasetRecolor(recolorChartDatasets);
