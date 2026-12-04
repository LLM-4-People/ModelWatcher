// Tier system + formatting helpers. All metric value rendering flows through
// here: tier colors (explicit class maps for Tailwind v4 scanning), formatted
// HTML with styled unit spans, freshness tiers, and score/trend display.
import { state } from './state.js';
import { esc, plainText, fmtSeconds } from './utils.js';

const TIER_KEYS = ['accent-400', 'success-400', 'warn-400', 'danger-400', 'danger-700', 'teal-400'];

const _TIER_CLASSES = {
  'accent-400':  { text: 'text-tier-accent',        bg: 'bg-tier-accent-bg',        border: 'border-tier-accent-border',        dot: 'bg-tier-accent' },
  'success-400': { text: 'text-tier-success',       bg: 'bg-tier-success-bg',       border: 'border-tier-success-border',       dot: 'bg-tier-success' },
  'warn-400':    { text: 'text-tier-warn',          bg: 'bg-tier-warn-bg',         border: 'border-tier-warn-border',          dot: 'bg-tier-warn' },
  'danger-400':  { text: 'text-tier-danger',        bg: 'bg-tier-danger-bg',        border: 'border-tier-danger-border',        dot: 'bg-tier-danger' },
  'danger-700':  { text: 'text-tier-danger-dark',   bg: 'bg-tier-danger-dark-bg',   border: 'border-tier-danger-dark-border',   dot: 'bg-tier-danger-dark' },
  'teal-400':    { text: 'text-tier-teal',           bg: 'bg-tier-teal-bg',         border: 'border-tier-teal-border',          dot: 'bg-tier-teal' },
};

function _tierMap(prop) {
  const m = {};
  for (const k of TIER_KEYS) m[k] = _TIER_CLASSES[k][prop];
  return m;
}

export const TIER_TEXT    = _tierMap('text');
export const TIER_BG     = _tierMap('bg');
export const TIER_DOT_BG = _tierMap('dot');

// Status CSS classes. The words are server-owned (status.js); these maps are the
// class vocabulary every status surface paints. Their key set is exactly the
// server status keys plus the transient `testing` state.
export const STATUS_TEXT = {
  online: 'text-status-online',
  degraded: 'text-status-degraded',
  error: 'text-status-error',
  testing: 'text-status-testing',
  unknown: 'text-text-faint',
};

export const STATUS_DOT = {
  online: 'bg-status-online',
  degraded: 'bg-status-degraded',
  error: 'bg-status-error',
  testing: 'bg-status-testing',
  unknown: 'bg-text-faint',
};

// ── Metric labels and units (one owner for tiles and charts) ───────────────
//
// The label vocabulary is shipped by the backend (`/api/config` ->
// `metric_labels`, owned by backend/state.py METRIC_LABELS). Charts read it
// through these accessors instead of spelling their own legend/axis names:
// the Consistency series used to say "Tails" while the tile and history table
// called the same metric "P99 ITL (raw)".
//
// `metricUnit` owns the unit suffix a chart must append to a plain number.
// Other formatters embed their own unit (ms/s, %, ×) in the printed text, so
// only metrics with a bare-number chart render are listed here.
const METRIC_UNITS = {
  tps: 't/s',
};

export function metricLabel(metric) {
  return state.metricLabels?.[metric] || metric;
}

export function metricUnit(metric) {
  return METRIC_UNITS[metric] || '';
}

export function metricTitle(metric) {
  const unit = metricUnit(metric);
  return unit ? `${metricLabel(metric)} (${unit})` : metricLabel(metric);
}

// ── Freshness (how recent is data relative to expected interval) ────────────

export const FRESHNESS_TIERS = [
  { label: 'Fresh', dot: 'bg-text-muted', text: 'text-text-secondary' },
  { label: 'Aging', dot: 'bg-warn-400', text: 'text-tier-warn' },
  { label: 'Stale', dot: 'bg-danger-400', text: 'text-tier-danger' },
];

const FRESHNESS_TEXT = FRESHNESS_TIERS.map(t => t.text);

function freshnessTier(ageSeconds, intervalSeconds) {
  if (ageSeconds == null || !intervalSeconds || intervalSeconds <= 0) return -1;
  if (ageSeconds < 0) return 0;
  const ratio = ageSeconds / intervalSeconds;
  if (ratio <= 1.5) return 0;
  if (ratio <= 3.0) return 1;
  return 2;
}

export function freshnessTextCls(ageSeconds, intervalSeconds) {
  const t = freshnessTier(ageSeconds, intervalSeconds);
  return t < 0 ? 'text-text-muted' : FRESHNESS_TEXT[t];
}

// ── Display precision (what is printed is what is classified) ──────────────
//
// Every metric is printed at a fixed precision, and the tier predicate must
// read that same number: a raw 29.97 printed "30.0" while `_tierIdx` read
// 29.97, so the tile showed the OK boundary in the Bad colour. `displayValue`
// is the one owner of "the number the console shows". Formatters print it and
// `_tierIdx` classifies it, so the printed token and its colour cannot differ.
//
// `unitAt` is the existing TTFT rule generalised: 999.96 ms must not print as
// "1000.0ms" (the ms->s boundary) because the reader sees a value the config
// classifies one tier lower. It is pinned to 999.9 instead.
const _DISPLAY_SPEC = {
  tps: { dec: 1 },
  uptime: { dec: 1 },
  // The latency family prints through one spec (milliseconds at 0.1, real
  // sub-millisecond signal, 999.96 pinned below the 1000 ms unit boundary),
  // read by _fmtMs for every latency metric.
  raw_p99_itl_ms: { dec: 1, subMs: true, unitAt: 1000 },
  raw_median_itl_ms: { dec: 1, subMs: true, unitAt: 1000 },
  raw_max_itl_ms: { dec: 1, subMs: true, unitAt: 1000 },
  ttft: { dec: 1, subMs: true, unitAt: 1000 },
  chunk_token_ratio: { dec: 1 },
  effective_itl_tail_ratio: { dec: 1 },
  stall_count: { dec: 0 },
  // Stored at 1 dp: rounding it to 0 would print 49.9 as "50" and reclassify
  // a Bad result as Critical at the 50 threshold.
  burst_arrival_pct: { dec: 1 },
  chunk_token_cv: { dec: 2 },
};

export function displayValue(metric, raw, dec = null) {
  if (raw == null) return raw;
  const n = Number(raw);
  if (!Number.isFinite(n)) return raw;
  const spec = _DISPLAY_SPEC[metric] || {};
  const d = dec ?? spec.dec;
  if (d == null) return n;
  if (d === 0) return Math.round(n);
  // Sub-millisecond ITL/TTFT keep their 2-3 decimal signal (0.02ms is real).
  if (spec.subMs && n !== 0 && Math.abs(n) < 1) return n;
  const scale = 10 ** d;
  const scaled = n * scale;
  // A finite input can still overflow the scaling (1e308 x 10 = Infinity), and
  // the old return was +/-Infinity: not finite, not JSON, and `toFixed` on it
  // printed "Infinity". Keep the raw finite value instead, which is what the
  // backend mirror (stats.display_value) returns for the same input.
  if (!Number.isFinite(scaled)) return n;
  let rounded = Math.round(scaled) / scale;
  if (spec.unitAt && rounded >= spec.unitAt && n < spec.unitAt) {
    rounded = spec.unitAt - 1 / scale;
  }
  return rounded;
}

function _tierIdx(metric, value) {
  if (value == null) return -1;
  const cfg = state.colorThresholds[metric];
  if (!cfg || !cfg.thresholds) return -1;
  value = displayValue(metric, value);
  const ts = cfg.thresholds;
  const ge = cfg.higher_is_better;
  const count = tierCount();

  for (let i = 0; i < ts.length; i++) {
    const hit = ge ? (value >= ts[i]) : (value < ts[i]);
    if (hit) return i;
  }
  return count > 0 ? count - 1 : -1;
}

export function _tierColor(metric, value) {
  const idx = _tierIdx(metric, value);
  const tiers = state.colorThresholds.tiers;
  if (idx < 0 || !tiers || !tiers[idx]) return 'text-text-secondary';
  return TIER_TEXT[tiers[idx].color] || 'text-text-secondary';
}

// The displayed severity word for a value. Every tier surface (meter tooltip,
// cell accessible name, card description) resolves it here so a value cannot be
// "Good" in the tooltip and "OK" in the screen reader.
export function tierWord(metric, value) {
  const idx = _tierIdx(metric, value);
  const tiers = state.colorThresholds?.tiers;
  if (idx < 0 || !tiers || !tiers[idx]) return '';
  return tiers[idx].label || '';
}

// One non-color severity cue: filled steps count up with the tier index, so the
// scale survives grayscale and protanopia, where five hues collapse to two or
// three. Critical keeps its underline as the second redundant cue.
function _tierMeterHTML(metric, value) {
  const steps = tierCount();
  const idx = _tierIdx(metric, value);
  if (idx < 0 || steps < 2) return '';
  const bars = Array.from({ length: steps }, (_, i) => `<i${i <= idx ? ' class="on"' : ''}></i>`).join('');
  return `<span class="tier-meter" aria-hidden="true">${bars}</span>`;
}

// Targeted card updates replace only the value div's innerHTML, which used to
// discard the meter and leave the cell's accessible name describing the old
// reading. This is the one re-sync for both: render the meter beside the value
// and rebuild the name from the label, the new value, and the tier word.
export function syncMetricCell(valueEl, metric, rawValue) {
  if (!valueEl) return;
  const meterHTML = _tierMeterHTML(metric, rawValue);
  const meter = valueEl.querySelector('.tier-meter');
  if (meterHTML) {
    if (meter) meter.outerHTML = meterHTML;
    else valueEl.insertAdjacentHTML('beforeend', meterHTML);
  } else if (meter) {
    meter.remove();
  }
  const cell = valueEl.closest?.('[data-tip]');
  if (!cell) return;
  const tier = tierWord(metric, rawValue);
  const label = plainText(cell.querySelector('.tip-label')?.textContent || '');
  const value = plainText(valueEl.innerHTML);
  cell.setAttribute('aria-label', `${label} ${value}${tier ? `, ${tier}` : ''}`.trim());
}

const _TIP_TO_METRIC = {
  ttft: 'ttft', tps: 'tps', uptime: 'uptime',
  stall: 'stall_count', consistency: 'effective_itl_tail_ratio',
  p99Itl: 'raw_p99_itl_ms', medianItl: 'raw_median_itl_ms', maxItl: 'raw_max_itl_ms',
  itlTailRatio: 'effective_itl_tail_ratio', batching: 'chunk_token_ratio',
  burstArrival: 'burst_arrival_pct', chunkCv: 'chunk_token_cv',
};

export function tierScaleHTML(tipKey) {
  const metric = _TIP_TO_METRIC[tipKey];
  if (!metric) return '';
  const cfg = state.colorThresholds[metric];
  if (!cfg || !cfg.thresholds) return '';
  const tiers = state.colorThresholds.tiers;
  const ts = cfg.thresholds;
  const ge = cfg.higher_is_better;
  const parts = [];
  const _fmt = (v) => {
    if (metric === 'stall_count') return String(v);
    if (metric === 'uptime') return `${v}%`;
    if (metric === 'tps') return String(v);
    if (metric === 'effective_itl_tail_ratio') return `${v}×`;
    if (metric === 'chunk_token_ratio') return `${v}×`;
    if (metric === 'burst_arrival_pct') return `${v}%`;
    // Thresholds print through the latency formatter, never a raw v / 1000:
    // the legend and the tile must spell "1.00s" the same way.
    if (metric === 'total_latency_ms' || metric === 'ttft') return fmtLatency(v);
    return `${v}ms`;
  };
  for (let i = 0; i < tiers.length && i < ts.length; i++) {
    const colorCls = TIER_TEXT[tiers[i].color] || 'text-text-secondary';
    const boundary = ts[i];
    const prefix = ge ? '≥' : '<';
    const label = i < ts.length - 1 ? `${prefix}${_fmt(boundary)}` : (i > 0 ? `${ge ? '<' : '≥'}${_fmt(ts[i - 1])}` : '');
    parts.push(`<span class="${colorCls}">●</span> ${label}`);
  }
  return '<br>' + parts.join(' ');
}

export function tpsColor(t) { return _tierColor('tps', t); }
export function ttftColor(ms) { return _tierColor('ttft', ms); }
export function uptimeColor(pct) { return _tierColor('uptime', pct); }

export function p99ItlColor(ms) { return _tierColor('raw_p99_itl_ms', ms); }
export function tailColor(r) { return _tierColor('effective_itl_tail_ratio', r); }
export function batchingColor(r) { return _tierColor('chunk_token_ratio', r); }
export function stallColor(n) { return _tierColor('stall_count', n); }

// ── Score bands (derived from the configured tier schema) ──────────────────
//
// state.colorThresholds.tiers is the sole owner of the tier count, labels, and
// colours (/api/config ships it). A composite score is 0-100, so its bands are
// the same ordered tier list projected evenly onto that scale: tier i starts at
// 100 - (i + 1) * (100 / count). The shipped five tiers therefore still produce
// exactly 80/60/40/20/0, while a four- or six-tier schema moves every boundary
// with it. Score colours, chart bands, and the filter's score-range chips all
// derive from this list; no fixed tier array exists anywhere.
export function tierCount() {
  return state.colorThresholds?.tiers?.length ?? 0;
}

// One decimal is the score's display precision. Both the band minimum and the
// value compared against it come from this owner, so a score printed "80" can
// never be coloured (or filtered) into a band whose minimum is above 80.
export function displayScore(score, dec = 1) {
  if (score == null) return null;
  const n = Number(score);
  // Composite scores are defined on 0-100. A value outside that contract is
  // not a score (and must not round into the lowest band).
  if (!Number.isFinite(n) || n < 0 || n > 100) return null;
  const scale = 10 ** dec;
  return Math.round(n * scale) / scale;
}

export function scoreTiers() {
  const tiers = state.colorThresholds?.tiers;
  if (!tiers?.length) return [];
  const step = 100 / tiers.length;
  return tiers.map((t, i) => ({
    min: displayScore(100 - step * (i + 1)),
    key: t.color,
    label: t.label,
  }));
}

function scoreTierKey(score) {
  const shown = displayScore(score);
  if (shown == null) return null;
  const bands = scoreTiers();
  for (const t of bands) if (shown >= t.min) return t.key;
  return bands.length ? bands[bands.length - 1].key : null;
}

export function scoreColor(score) {
  const k = scoreTierKey(score);
  return k ? TIER_TEXT[k] : 'text-text-muted';
}

export function trendArrow(trend) {
  if (!trend?.direction) return '';
  if (trend.direction === 'improving') return '\u2191';
  if (trend.direction === 'degrading') return '\u2193';
  return '\u00b1';
}

export function trendColor(trend) {
  if (!trend?.direction) return '';
  if (trend.direction === 'improving') return 'text-tier-success';
  if (trend.direction === 'degrading') return 'text-tier-danger';
  return 'text-text-muted';
}

// Decimals per trend unit (backend/stats.py _TREND_UNITS). A coarser display
// would print a real change as zero: score deltas arrive rounded to 1 decimal,
// native-unit deltas to 2. Unknown units use the native precision rather than
// hiding a nonzero change.
const _TREND_UNIT_DECIMALS = {
  pts: 1,
  pp: 1,
  ms: 2,
  't/s': 2,
  '\u00d7': 2,
  s: 2,
};
const _TREND_DEFAULT_DECIMALS = 2;

export function trendDelta(trend) {
  if (!trend?.direction) return '';
  const unit = trend.unit || '';
  const val = trend.change || 0;
  const dec = _TREND_UNIT_DECIMALS[unit] ?? _TREND_DEFAULT_DECIMALS;
  // stats.py's sliding-median metrics ship a sign-aware change (negative =
  // degrading, whatever the metric's unit), while availability and reliability
  // still ship a magnitude. Taking the sign from the direction as well
  // double-prefixed a degrading -5.0 into "--5.0"; render |change| and keep the
  // direction as the fallback for the magnitude-only paths.
  const sign = val < 0 || trend.direction === 'degrading'
    ? '-'
    : trend.direction === 'improving' ? '+' : '\u00b1';
  return `${sign}${fmtNum(Math.abs(val), dec)} ${unit}`.trim();
}

export function fmtCritical(metric, value, formattedText) {
  if (value == null || formattedText == null) return formattedText;
  const tiers = state.colorThresholds?.tiers;
  if (!tiers || _tierIdx(metric, value) !== tiers.length - 1) return formattedText;
  return `<span class="underline">${formattedText}</span>`;
}

export function fmtNum(n, dec = 1) { return n != null ? Number(n).toFixed(dec) : '--'; }

// A percentage metric prints at the same precision `displayValue` classifies
// (1 dp for burst arrival), so the raw-benchmark row, the tooltip and the
// notification cannot print one value two ways. The caller supplies the unit
// markup; this returns the number only.
export function fmtMetricPercent(metric, raw) {
  if (raw == null) return null;
  const shown = Number(displayValue(metric, raw));
  if (!Number.isFinite(shown)) return null;
  return shown.toFixed(_DISPLAY_SPEC[metric]?.dec ?? 1);
}

export function moeDetail(e) {
  if (!e || !e.num_experts) return '';
  const parts = [e.num_experts + ' routed'];
  if (e.num_shared_experts) parts.push(e.num_shared_experts + ' shared');
  if (e.num_experts_per_tok) parts.push(e.num_experts_per_tok + '/tok');
  return parts.join(' · ');
}

export function fmtContext(n) {
  if (n == null) return '--';
  if (n >= 999_500) return (n / 1_000_000).toFixed(1).replace(/\.0$/, '') + 'M';
  if (n >= 1000) return (n / 1000).toFixed(0) + 'k';
  return String(n);
}

// Prices arrive as USD per 1M tokens and may be any finite value >= 0, so the
// formatter must stay monotonic: a sub-$1 price never prints as "$1", and a
// nonzero price never prints as zero. Values at or above $1 keep the familiar
// two-decimal/integer shape; below $1 four significant digits are shown (at
// least two decimal places), and a value that would round up to the next unit
// is pinned just below it, mirroring displayValue's unit-boundary rule.
function _trimPriceFraction(text) {
  const [whole, fraction = ''] = text.split('.');
  if (!fraction) return whole;
  const trimmed = fraction.replace(/0+$/, '');
  return `${whole}.${trimmed.length >= 2 ? trimmed : trimmed.padEnd(2, '0')}`;
}

export function fmtPrice(dollars) {
  if (dollars == null) return '--';
  const n = Number(dollars);
  if (!Number.isFinite(n) || n < 0) return '--';
  if (n === 0) return '$0';
  if (n >= 100) return '$' + Math.round(n);
  if (n >= 1) return '$' + n.toFixed(2);
  const decimals = 3 - Math.floor(Math.log10(n));
  let text;
  if (decimals > 100) {
    // toFixed caps at 100 decimals. Assemble the same four significant digits
    // in plain decimal so a tiny real price still never becomes "$0".
    const [mantissa, power] = n.toExponential(3).split('e');
    text = '0.' + '0'.repeat(-Number(power) - 1) + mantissa.replace('.', '');
  } else {
    text = n.toFixed(decimals);
    if (Number(text) >= 1) text = (1 - 10 ** -decimals).toFixed(decimals);
  }
  return '$' + _trimPriceFraction(text);
}

export function fmtPricePair(inputPrice, outputPrice) {
  const i = fmtPrice(inputPrice);
  const o = fmtPrice(outputPrice);
  if (i === '--' && o === '--') return '';
  return `${i}/${o}`;
}

export function fmtTps(val) {
  if (val == null) return '--';
  return `${Number(displayValue('tps', val)).toFixed(1)}<span class="text-xs font-normal text-text-faint">t/s</span>`;
}

// Composite scores are 0-100 points, not percentages (backend stats.py emits
// "pts" as the trend unit). One formatter owned here so every consumer agrees.
export const SCORE_UNIT = 'pts';

// Scores arrive with 1 decimal. Printing an integer rounded 79.6 up to "80"
// while the colour and the filter bucket both classified 79.6 as Good, so the
// badge disagreed with its own colour and bucket. Keep one decimal, trim a
// trailing ".0" so a whole score still reads "80pts". The filter's derived
// range boundaries print through the same rule, so a chip edge and a badge
// never spell the same score differently.
export function fmtScoreValue(score, dec = 1) {
  const shown = displayScore(score, dec);
  if (shown == null) return '--';
  return fmtNum(shown, dec).replace(/\.0$/, '');
}

export function fmtScore(score, dec = 1) {
  if (score == null) return '--';
  return `${fmtScoreValue(score, dec)}<span class="text-xs font-normal text-text-faint">${SCORE_UNIT}</span>`;
}

// The plain token must be the tile's number. The tile, the notification and
// the filter all print displayValue('tps', ...); a raw toFixed(1) disagreed at
// half steps (50.05 printed "50.0" here and "50.1" on the tile) because the two
// rounding rules read the binary value differently.
function fmtTpsPlain(val) {
  if (val == null) return '--';
  return `${Number(displayValue('tps', val)).toFixed(1)} t/s`;
}

// Sub-millisecond values are real (ITL can be 0.02ms), so only a true zero is
// "0". Three decimals keep the backend's sub-ms precision; values with fewer
// than two decimals are padded, and a positive value below display resolution
// never collapses to zero.
//
// The ms display rule (one decimal at or above 1 ms, three below it) is applied
// by displayValue, which also owns the 999.96 -> 999.9 unit-boundary clamp.
// From 1ms up, the printed text and the tier colour therefore read one number.
export function _fmtMsNumber(v) {
  if (!Number.isFinite(v) || v < 0) return '--';
  if (v === 0) return '0';
  if (v >= 1) {
    const scaled = v * 10;
    // A finite value can still overflow the one-decimal scaling; print the
    // same placeholder as a non-finite input instead of "Infinity".
    if (!Number.isFinite(scaled)) return '--';
    const rounded = Math.round(scaled) / 10;
    return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
  }
  if (v < 0.001) return '<0.001';
  const trimmed = v.toFixed(3).replace(/0+$/, '').replace(/\.$/, '');
  const decimals = trimmed.includes('.') ? trimmed.split('.')[1].length : 0;
  return decimals >= 2 ? trimmed : v.toFixed(2);
}

// Seconds are printed at the classified value's own resolution. The old
// `toFixed(2)` rounded 4996 ms to "5.00" while the tier was read from 4996
// (OK), so the reader saw a 5000 ms (Bad) number in the OK colour. Four
// decimals round-trip displayValue's 0.1 ms resolution; trailing zeros are
// trimmed but at least two decimals stay, so whole seconds still read "5.00".
// `maxDecimals` lets a compact surface (chart axes) cap the printed
// resolution: an axis tick is a scale mark, not a measurement, and 4-decimal
// ticks ("1.0598s") read as noise beside a two-decimal tile.
export function _fmtSeconds(seconds, maxDecimals = 4) {
  const fixed = seconds.toFixed(maxDecimals);
  const trimmed = fixed.replace(/0+$/, '').replace(/\.$/, '');
  const decimals = trimmed.includes('.') ? trimmed.split('.')[1].length : 0;
  return decimals >= 2 ? trimmed : seconds.toFixed(2);
}

export function _fmtMs(ms) {
  if (ms == null) return { n: '--', unit: '' };
  const v = displayValue('ttft', ms);
  // Total like `_fmtMsNumber`, the axis and the tooltip: an unusable value
  // prints one bare placeholder, never "NaNs" (NaN fell into the seconds
  // branch) or "--ms" (a negative reached `_fmtMsNumber` with the unit
  // appended). Server validation keeps these out of the JSON; the formatter
  // still must not invent a unit for a value it cannot print.
  if (!Number.isFinite(v) || v < 0) return { n: '--', unit: '' };
  if (v < 1000) return { n: _fmtMsNumber(v), unit: 'ms' };
  return { n: _fmtSeconds(v / 1000), unit: 's' };
}

export function fmtTTFT(ms) {
  const { n, unit } = _fmtMs(ms);
  if (unit === '') return n;
  return `${n}<span class="text-xs font-normal text-text-faint">${unit}</span>`;
}

export function fmtLatency(ms) {
  const { n, unit } = _fmtMs(ms);
  if (unit === '') return n;
  return `${n}${unit}`;
}

// The compact accordion summary has a five-character budget: at 200 % text the
// narrow TTFT track is 75-80 px and the one-decimal "592.3ms" is 101 px. The
// summary prints the rounded millisecond value and switches to seconds at the
// 999.5 ms boundary, so every form is at most five characters ("1.00s"). The
// exact one-decimal value stays in the row's accessible label and detail panel.
export function fmtLatencyCompact(ms) {
  if (ms == null) return '--';
  const v = displayValue('ttft', ms);
  if (!Number.isFinite(v) || v < 0) return '--';
  const rounded = Math.round(v);
  if (rounded < 1000) return `${rounded}ms`;
  const seconds = rounded / 1000;
  // Stop at the last value whose two-decimal form is five characters: 9.999 s
  // would otherwise print "10.00s" and overflow the compact track again.
  if (seconds < 9.995) return `${seconds.toFixed(2)}s`;
  return `${Math.round(seconds)}s`;
}

export function fmtMsCompact(v, dec = 1) {
  if (v == null) return '--';
  const shown = displayValue('raw_p99_itl_ms', v, dec);
  // The same totality rule as `_fmtMs`: a value that cannot be printed takes
  // the bare placeholder, never a placeholder with a unit after it.
  if (!Number.isFinite(shown) || shown < 0) return '--';
  const unit = shown >= 1000 ? 's' : 'ms';
  const n = shown >= 1000 ? _fmtSeconds(shown / 1000) : _fmtMsNumber(shown);
  return `${n}<span class="text-xs font-normal text-text-faint">${unit}</span>`;
}

export function fmtMsCompactPlain(v, dec = 1) {
  if (v == null) return '--';
  const shown = displayValue('raw_p99_itl_ms', v, dec);
  if (!Number.isFinite(shown) || shown < 0) return '--';
  return shown >= 1000
    ? _fmtSeconds(shown / 1000, Math.max(2, dec)) + 's'
    : _fmtMsNumber(shown) + 'ms';
}

export function fmtUptime(pct) {
  if (pct == null) return '--<span class="text-xs font-normal text-text-faint">%</span>';
  return `${displayValue('uptime', pct).toFixed(1)}<span class="text-xs font-normal text-text-faint">%</span>`;
}

export function fmtBatching(val) {
  if (val == null) return '--';
  return `${displayValue('chunk_token_ratio', val).toFixed(1)}<span class="text-xs font-normal text-text-faint">\u00d7</span>`;
}

export function fmtTail(val) {
  if (val == null) return '--';
  return `${displayValue('effective_itl_tail_ratio', val).toFixed(1)}<span class="text-xs font-normal text-text-faint">\u00d7</span>`;
}

function _tsMillis(ts) {
  if (ts == null) return NaN;
  const ms = ts instanceof Date ? ts.getTime() : new Date(ts).getTime();
  return Number.isFinite(ms) ? ms : NaN;
}

export function timeAgo(ts) {
  // One parse, one invalid answer. `new Date('not-a-date').getTime()` is NaN,
  // and the old code fed that straight into fmtSeconds, printing
  // "NaNmo ago"; a future clock produced "0s ago".
  const ms = _tsMillis(ts);
  if (!Number.isFinite(ms)) return 'never';
  const diff = (Date.now() - ms) / 1000;
  if (diff <= 0) return 'just now';
  return `${fmtSeconds(diff)} ago`;
}

export function fmtSince(ts) {
  const ms = _tsMillis(ts);
  if (!Number.isFinite(ms)) return '';
  const diff = (Date.now() - ms) / 1000;
  if (diff <= 0) return '';
  return fmtSeconds(diff);
}

export { fmtSeconds };

export function fmtEventTime(ts) {
  if (!ts) return '';
  const d = ts instanceof Date ? ts : new Date(ts);
  if (isNaN(d.getTime())) return '';
  const now = new Date();
  const sameYear = d.getFullYear() === now.getFullYear();
  const dateOpts = sameYear ? { month: 'short', day: 'numeric' } : { month: 'short', day: 'numeric', year: 'numeric' };
  const time = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  return `${d.toLocaleDateString([], dateOpts)} ${time}`;
}

// Charts and the history table describe the same instant, so they read the same
// clock: 24-hour, zero-padded. Before this existed the chart tooltip printed
// "11/18 07:15" while the table beside it printed "07:15 AM" for one event.
// Notifications keep fmtEventTime's locale 12-hour prose; they are a different
// surface with no adjacent axis to agree with.
export function fmtClock(ts) {
  if (!ts) return '';
  const d = ts instanceof Date ? ts : new Date(ts);
  if (isNaN(d.getTime())) return '';
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
}

export function fmtDateTime(ts) {
  if (!ts) return '';
  const d = ts instanceof Date ? ts : new Date(ts);
  if (isNaN(d.getTime())) return '';
  return `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${fmtClock(d)}`;
}

function fmtMetricValue(metric, lt) {
  const label = state.metricLabels[metric] || metric;
  let val;
  switch (metric) {
    case 'tps': val = fmtTpsPlain(lt.tps); break;
    case 'ttft': val = fmtLatency(lt.ttft_ms); break;
    case 'stall_count': val = String(lt.stall_count ?? 0); break;
    case 'raw_p99_itl_ms': val = fmtLatency(lt.raw_p99_itl_ms); break;
    case 'raw_median_itl_ms': val = fmtLatency(lt.raw_median_itl_ms); break;
    case 'raw_max_itl_ms': val = fmtLatency(lt.raw_max_itl_ms); break;
    case 'effective_itl_tail_ratio': val = lt.effective_itl_tail_ratio != null ? `${lt.effective_itl_tail_ratio_estimated ? '~' : ''}${displayValue('effective_itl_tail_ratio', lt.effective_itl_tail_ratio).toFixed(1)}\u00d7` : '--'; break;
    case 'chunk_token_ratio': val = lt.chunk_token_ratio != null ? `${displayValue('chunk_token_ratio', lt.chunk_token_ratio).toFixed(1)}\u00d7` : '--'; break;
    case 'chunk_token_cv': val = lt.chunk_token_cv != null ? displayValue('chunk_token_cv', lt.chunk_token_cv).toFixed(2) : '--'; break;
    case 'burst_arrival_pct': val = lt.burst_arrival_pct != null ? `${displayValue('burst_arrival_pct', lt.burst_arrival_pct).toFixed(1)}%` : '--'; break;
    default: val = '--';
  }
  return `${label}: ${esc(val)}`;
}

function degradedDesc(lt) {
  const r = (lt.degraded_reason || '').split(',')[0].trim();
  if (r === 'critical_tier' && lt.critical_metrics?.length) {
    return ['Critical metrics:', ...lt.critical_metrics.map(m => fmtMetricValue(m, lt))];
  }
  if (r === 'stream_error') return ['Stream interrupted after tokens were received.', 'Metrics are computed from partial output.'];
  if (r === 'insufficient_output') return ['Output below minimum threshold for reliable metrics.', 'Too few tokens or chunks received.'];
  if (r === 'test_retry') return ['Test failed, retrying.'];
  return ['Performance below acceptable thresholds.', 'Metrics may be less reliable.'];
}

function degradedDescText(lt) {
  const segs = degradedDesc(lt);
  if (segs.length <= 1) return segs[0] || '';
  const first = segs[0];
  if (first.endsWith(':')) return first + ' ' + segs.slice(1).join('; ');
  return segs.join(' ');
}

function _metricValue(metric, lt) {
  const map = {
    tps: 'tps', ttft: 'ttft_ms', stall_count: 'stall_count',
    raw_p99_itl_ms: 'raw_p99_itl_ms', raw_median_itl_ms: 'raw_median_itl_ms',
    raw_max_itl_ms: 'raw_max_itl_ms', effective_itl_tail_ratio: 'effective_itl_tail_ratio',
    chunk_token_ratio: 'chunk_token_ratio', chunk_token_cv: 'chunk_token_cv',
    burst_arrival_pct: 'burst_arrival_pct',
  };
  return lt[map[metric]] ?? null;
}

export function degradedDescHTML(lt) {
  const r = (lt.degraded_reason || '').split(',')[0].trim();
  if (r === 'critical_tier' && lt.critical_metrics?.length) {
    const lines = lt.critical_metrics.map(m => {
      const colorCls = _tierColor(m, _metricValue(m, lt));
      const dot = colorCls ? `<span class="${colorCls}">●</span>` : '';
      return `${fmtMetricValue(m, lt)} ${dot}`;
    });
    return 'Critical metrics:<br>' + lines.join('<br>');
  }
  return degradedDesc(lt).join('<br>');
}

export function recordErrorText(h) {
  if (h.degraded) return degradedDescText(h);
  const retry = h.retry_attempt ? `↻ Retry ${h.retry_attempt}/${h.retry_total || '?'}` : '';
  const msg = h.error || '';
  const parts = [retry, msg].filter(Boolean);
  return parts.join(' \u2014 ');
}

// ── Empty-data wording ─────────────────────────────────────────────────────
// One owner for "why is this surface empty". Every fact it needs is already
// shipped: `data_start_epoch` says retained rows exist, `archived` says the
// model is no longer tested, and the request lifecycle says whether an answer
// arrived at all. The client cannot tell "never tested" from "every row was
// pruned" (both leave `data_start_epoch` null), so that sentence is true for
// both, and a failed fetch is never reported as "no data".
export const NO_RECORDS_TEXT = 'No test records are stored for this model.';

const EMPTY_CHART_TEXT = {
  archivedNoRows: 'Archived \u2014 no test records are stored',
  archivedRows: 'Archived \u2014 recorded history is in the detail view',
  noData: 'No data yet',
  window: 'No data in this window',
  tooFew: 'Not enough samples to plot',
  noSeries: 'No benchmark data to plot',
  failed: 'Could not load this chart',
};

// Where the surface changes what a sentence means. The card sits outside the
// detail view, so "recorded history is in the detail view" points somewhere to
// go. The modal *is* that view, so the same sentence names a place the reader
// is already looking at; it points at the History table below the chart instead.
//
// The modal also plots two series families from two endpoints. Its empty
// sentence therefore names the active view, which is the renderer's own state:
// once a window is empty, the payload cannot say which family has no rows.
const EMPTY_CHART_SURFACE_TEXT = {
  modal: {
    archivedRows: {
      benchmark: 'No benchmark data to plot for this archived model \u2014 see History below',
      health: 'No health-check data to plot for this archived model \u2014 see History below',
    },
  },
};

function _surfaceChartText(facts, kind) {
  const entry = EMPTY_CHART_SURFACE_TEXT[facts.surface]?.[kind];
  if (!entry) return '';
  if (typeof entry === 'string') return entry;
  // Every non-health view (speed, consistency, scores) plots benchmark buckets.
  return entry[facts.view === 'health' ? 'health' : 'benchmark'] || '';
}

function _emptyChartKind({ failed = false, archived = false, hasData = false, windowEmpty = false, tooFew = false } = {}) {
  if (failed) return 'failed';
  if (archived) return hasData ? 'archivedRows' : 'archivedNoRows';
  // One bucket is data, not a gap: a single position cannot draw a line, but
  // "No data yet" would contradict the metric tile rendered from that test.
  if (tooFew) return 'tooFew';
  if (!hasData) return 'noData';
  if (windowEmpty) return 'window';
  // Rows exist but none of them is a benchmark sample (for example a
  // health-only model), so this is not a window gap and not "yet".
  return 'noSeries';
}

export function emptyChartText(facts = {}) {
  const kind = _emptyChartKind(facts);
  return _surfaceChartText(facts, kind) || EMPTY_CHART_TEXT[kind];
}

// The placeholder's data-state is the explicit contract between a caller that
// knows a richer fact and initChart(): one bucket may replace only `auto`/unset,
// never an archive/failure/window/no-series explanation.
export function emptyChartState(facts = {}) {
  const kind = _emptyChartKind(facts);
  if (kind === 'failed') return 'failed';
  if (kind === 'archivedRows' || kind === 'archivedNoRows') return 'archived';
  if (kind === 'window') return 'window';
  if (kind === 'tooFew') return 'tooFew';
  if (kind === 'noSeries') return 'noSeries';
  return 'auto';
}

// ── Registry-state wording ─────────────────────────────────────────────────
// The fleet summary and the filter's empty state describe the same registry, so
// they print the same sentences from this one owner. "No models configured" is
// reserved for a registry that really is empty; a registry with no results yet
// says so, and a failed load never borrows the configuration advice.
export const REGISTRY_COPY = {
  none: 'No models configured',
  noneBody: 'Add a provider and its models to config/models.yaml; the server applies the file automatically.',
  noResults: (n) => `${n} ${n === 1 ? 'model' : 'models'} \u00b7 no results yet`,
  loading: 'Loading models\u2026',
  failedTitle: "Can't reach the server",
  failedBody: 'Retrying automatically\u2026',
  retry: 'Retry now',
  reload: 'Reload page',
};

export function metricCellHTML({ label, tipKey, colorVar, valueCls, valueHTML, id, metric = '', rawValue = null, mode = 'card', extra = '', wrapperCls: wrapperOverride = '' }) {
  const isCard = mode === 'card';
  // A metric tile is a readout row: a label may wrap at narrow track widths,
  // but its value must stay on the same baseline as its siblings. Both modes
  // therefore lay the tile out as a column with the value pinned to the end.
  const _baseWrapperCls = isCard
    ? 'flex flex-col justify-between'
    : 'bg-raised rounded-lg p-2 border border-border-subtle flex flex-col justify-between';
  const wrapperCls = wrapperOverride || _baseWrapperCls;
  const valSizeCls = 'text-base';
  const labelSpacing = 'mb-0.5';
  const labelCls = `text-[10px] font-medium uppercase tracking-wider ${labelSpacing} tip-label`;
  // The inline color is a var with no JS copy of the value: tokens.css is the
  // only owner, and a fallback here would be a second, silently stale palette.
  const colorStyle = colorVar ? `style="color:var(--chart-label-cc-${colorVar})"` : '';
  const idAttr = id ? ` id="${id}"` : '';
  const tier = metric ? tierWord(metric, rawValue) : '';
  const meter = metric ? _tierMeterHTML(metric, rawValue) : '';
  // A metric without a tier (network jitter) still gets a name when it is a
  // focusable group; only the tier clause is optional.
  const aria = metric
    ? ` aria-label="${esc(label)} ${esc(plainText(valueHTML))}${tier ? `, ${esc(tier)}` : ''}"`
    : '';
  // Card tiles are readouts, not controls: the card's name button is the single
  // keyboard stop and its description carries the same facts. The modal grid is
  // the keyboard path to a single measurement, so its cells are focusable and
  // the shared `focusin` handler shows the tier-scale tooltip on focus.
  const focus = isCard ? '' : ' role="group" tabindex="0"';
  return `<div class="${wrapperCls}" data-tip="${tipKey}"${focus}${aria}>
    <div class="${labelCls}" ${colorStyle}>${label}${extra}</div>
    <div${idAttr} class="${valSizeCls} font-bold ${valueCls}">${valueHTML}${meter}</div>
  </div>`;
}

