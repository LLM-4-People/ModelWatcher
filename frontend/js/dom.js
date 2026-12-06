// DOM rendering: cards, provider sections, badges, status decorations.
// buildCardDOM constructs full innerHTML; updateCardDOM does targeted element
// updates on WS messages. Metric tiles render from last_test only (no fallback).
import { state, recalcCounts, setMetrics, adoptRegistryArchives, LS, storageGet, storageSet } from './state.js';
import { slug, esc, plainText, logError, logDebug, logTag, chevronSVG, setHTML, setClass, setText, withPreservedFocus, isRendered, focusIfRendered, archivedTip, archivedHistoryLine, isLargeTextRoot } from './utils.js';
import { tpsColor, ttftColor, uptimeColor, p99ItlColor, scoreColor, trendArrow, trendColor, trendDelta, fmtTps, fmtScore, fmtScoreValue, fmtTTFT, fmtUptime, fmtSeconds, fmtMsCompact, timeAgo, fmtContext, fmtCritical, STATUS_TEXT, degradedDescHTML, recordErrorText, freshnessTextCls, fmtEventTime, fmtSince, metricCellHTML, syncMetricCell, metricLabel, tierWord, emptyChartText, REGISTRY_COPY } from './format.js';
import { STATUS_VIEW, statusLabel, statusViewLabel, statusSentence, cardStatusKey, ARCHIVED_LABELS } from './status.js';
import { updateStatusLegend } from './help.js';
import { observeChart, unobserveChartsInContainer, initPendingChartsInContainer, disconnectLazyChartObserver, CARD_VIEWS, getCardView, switchCardView, _fetchMetaClear, chartPhHTML, releaseCardChart } from './chart.js';
import { fetchProviderMetrics, fetchProviders, fetchModelInfoCapabilities, requestedMetricsScope, REGISTRY_FAILED } from './api.js';
import { registerTip, registerTextTip } from './tooltips.js';
import { applyFilter, invalidateFilterCache } from './filter.js';

let _scheduleUIFn = null;
export function setScheduleUI(fn) { _scheduleUIFn = fn; }

function _scheduleUI(opts) { if (_scheduleUIFn) _scheduleUIFn(opts); }

let _scrollObserver = null;
let _pendingFetches = new Set();

function visibleModels(providerSlug) {
  return state.models.filter(e =>
    !providerSlug || slug(e.provider) === providerSlug
  );
}

export function statusDecorState(data) {
  if (!data) data = {};
  const lt = data.last_test || {};
  return {
    isD: data.status === 'degraded' || (lt.degraded && data.status !== 'error'),
    isE: data.status === 'error',
    isUnknown: !data.status || data.status === 'unknown',
    isArchived: !!data.archived,
    isBenchmarkTesting: !!(data.testing && data.testing_type !== 'health'),
  };
}

const _decorCache = new WeakMap();

export function applyStatusDecor(el, data) {
  if (!el) return;
  const { isD, isE, isUnknown, isArchived, isBenchmarkTesting } = statusDecorState(data);
  const glow = isArchived ? 'archived-glow' : isD ? 'degraded-glow' : isE ? 'error-glow' : (!isUnknown ? 'online-glow' : '');
  const pulse = isBenchmarkTesting;
  const prev = _decorCache.get(el);
  if (prev && prev.glow === glow && prev.pulse === pulse) return;
  el.classList.remove('online-glow', 'degraded-glow', 'error-glow', 'archived-glow');
  if (glow) el.classList.add(glow);
  if (pulse) el.classList.add('testing-pulse');
  else el.classList.remove('testing-pulse');
  _decorCache.set(el, { glow, pulse });
}

export function providerName(name, url, extraClasses = '', logoSrc = '', title = '') {
  // The logo sits beside the provider's own text; an alt here made every link
  // and heading read "Aster logo Aster". It is decorative, so it has no name.
  const img = logoSrc ? `<img src="${esc(logoSrc)}" alt="" class="provider-logo" loading="lazy">` : '';
  const cls = `provider-link transition-colors ${extraClasses}`.trim();
  const text = esc(name);
  let tipAttr = '';
  if (title) {
    // Stable per-provider id: the card and the modal title register the same key,
    // so re-renders overwrite instead of growing the bounded cache.
    const id = `prov-${slug(name)}`;
    registerTextTip(id, title);
    tipAttr = ` data-tip-id="${id}"`;
  }
  // The text owns its own box. `.provider-link` is an inline-flex row, so a
  // bare text node becomes an anonymous flex item that its `text-overflow:
  // ellipsis` cannot paint; the box shrank and cut the provider mid-word. The
  // span is the one truncation owner for every caller (card and modal title).
  const nameHTML = `<span class="provider-name-text">${text}</span>`;
  const inner = url
    ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer" class="${cls}" data-focus-key="prov:${esc(name)}"${tipAttr}>${img}${nameHTML}</a>`
    : `${img}<span class="${extraClasses}"${tipAttr}>${nameHTML}</span>`;
  return inner;
}

function deferredCardsHTML(count) {
  return Array.from({ length: count }, () =>
    '<div class="skeleton-card"></div>'
  ).join('');
}

// The compact count order and glyphs derive from the one presentation map.
// Counted statuses keep their glyph; the never-tested state has a dot but no
// count, so it is announced only when a caller supplies a count for it.
const _STATUS_ORDER = Object.entries(STATUS_VIEW).filter(([, v]) => v.counts).map(([k]) => k);
const _STATUS_GLYPH = Object.fromEntries(
  Object.entries(STATUS_VIEW).filter(([, v]) => v.glyph).map(([k, v]) => [k, v.glyph]),
);

function _providerScoreBadges(provider) {
  const ps = state.providerSummaries[provider];
  if (!ps) return '';
  const scores = ps.scores;
  if (!scores) return '';
  const trends = ps.trends || {};
  const items = [];
  const tipLines = [];
  const total = ps.total || 0;
  const c = scores.consistency, s = scores.speed, r = scores.reliability;
  const hasAny = c != null || s != null;
  for (const [label, score, trendKey] of [['C', c, 'consistency_score'], ['S', s, 'speed_score'], ['R', r, 'reliability_score']]) {
    const trend = trends[trendKey];
    const item = _scoreItem(label, score, trend, label === 'R' && score == null && hasAny);
    if (item) { items.push(item.html); tipLines.push(item.tipLine); }
  }
  if (!items.length) return '';
  let sinceLine = '';
  if (ps.since_ts != null) {
    sinceLine = `<span class="block text-center w-full text-text-faint">Since ${fmtSince(ps.since_ts * 1000)}</span>`;
  }
  const groupHTML = _scoreGroupHTML(items, tipLines, `pscores-${slug(provider)}`, sinceLine, _scoreSummaryText(scores, trends));
  return groupHTML || '';
}

export function providerCountBadges(counts, total, slugStr, providerName, archivedOnly = false) {
  const idAttr = slugStr ? ` id="phealth-${slugStr}"` : '';
  const hasAny = _STATUS_ORDER.some(k => counts[k] > 0);
  const scoreHTML = providerName ? _providerScoreBadges(providerName) : '';
  const sep = scoreHTML ? '<span class="provider-score-sep"></span>' : '';
  const archivedCount = providerName ? state.models.filter(e => e.provider === providerName && e.archived).length : 0;
  // A bare count says nothing about what it counts. Every archived count is
  // labelled in the visible text and name, so the header cannot read "2" beside
  // two cards that are not live models. The noun is the archived vocabulary's
  // word (`statusSentence` lowercases the one owner), never a local literal.
  const archivedWord = statusSentence('archived');
  const archivedBadge = archivedCount > 0 ? `<span class="text-text-faint">${archivedCount} ${archivedWord}</span>` : '';
  if (!hasAny) {
    // A provider with no live models is omitted from the server summary, so the
    // only truthful label is the archived count itself.
    if (archivedOnly && archivedCount > 0) {
      return `<span class="text-xs ml-auto flex items-center gap-2"${idAttr} role="group" aria-label="${archivedCount} ${archivedWord}"><span class="text-text-faint">${archivedCount} ${archivedWord}</span></span>`;
    }
    if (total === 0 && !scoreHTML && archivedCount === 0) return '';
    const tail = total || '';
    const ariaParts = [];
    if (total) ariaParts.push(`${total} model${total === 1 ? '' : 's'}`);
    if (archivedCount > 0) ariaParts.push(`${archivedCount} ${archivedWord}`);
    const aria = ariaParts.length ? ` role="group" aria-label="${ariaParts.join(', ')}"` : '';
    return `<span class="text-xs ml-auto flex items-center gap-2"${aria}${idAttr}>${scoreHTML}${tail ? sep : ''}${tail}${archivedBadge}</span>`;
  }
  const badges = _STATUS_ORDER
    .filter(k => counts[k] > 0)
    .map(k => `<span class="${STATUS_TEXT[k]}"><span aria-hidden="true">${_STATUS_GLYPH[k]}</span>${counts[k]}</span>`)
    .join('');
  const ariaParts = [_countAriaLabel(counts)];
  if (archivedCount > 0) ariaParts.push(`${archivedCount} ${archivedWord}`);
  const aria = ariaParts.filter(Boolean).join(', ');
  // role="group", not "img": the score badge inside is a focusable tooltip
  // target, and an img's descendants are presentational.
  return `<span class="text-xs ml-auto flex items-center gap-2" role="group" aria-label="${aria}"${idAttr}>${scoreHTML}${sep}${badges}${archivedBadge}</span>`;
}

export function _healthErrorIfNewer(data, lt) {
  if (!data?.health_error) return undefined;
  if (data.health_ts_epoch != null && lt.timestamp) {
    return data.health_ts_epoch > new Date(lt.timestamp).getTime() / 1000 ? data.health_error : undefined;
  }
  return data.health_error;
}

export function _eventTimestamp(data, lt) {
  const healthNewer = data?.health_error && data.health_ts_epoch != null && lt.timestamp &&
    data.health_ts_epoch > new Date(lt.timestamp).getTime() / 1000;
  if (healthNewer) return data.health_ts_epoch * 1000;
  return lt.timestamp || null;
}

export function _statusMessage(data, lt) {
  const isRetry = data.retry_attempt && data.retry_total;
  if (!isRetry && data.status !== 'error' && data.status !== 'degraded' && !lt?.degraded) return '';
  const retry = isRetry ? `↻ Retry ${data.retry_attempt}/${data.retry_total}` : '';
  const msg = _healthErrorIfNewer(data, lt) || recordErrorText(lt) ||
    (data.status === 'error' ? 'Health check failed' : (data.status === 'degraded' || lt?.degraded ? 'Performance degraded' : ''));
  return [retry, msg].filter(Boolean).join(' \u2014 ');
}

// Short score glyph → the server metric key that owns its display name.
const _SCORE_LABEL_KEY = {
  C: 'consistency_score',
  S: 'speed_score',
  R: 'reliability',
};

function _scoreItem(label, score, trend, placeholder = false) {
  const fullName = esc(metricLabel(_SCORE_LABEL_KEY[label] || label));
  if (score == null && !placeholder) return null;
  if (placeholder) {
    const html = `<span class="text-text-muted">${label}</span><span class="text-text-faint">${fmtScore(null)}</span>`;
    const tipLine = `<span class="text-text-muted">${fullName}</span> <span class="text-text-muted">\u00b7</span> <span class="text-text-faint">${fmtScore(null)}</span>`;
    return { html, tipLine };
  }
  const color = scoreColor(score);
  const arrow = trendArrow(trend);
  const arrowCls = trend ? trendColor(trend) : '';
  const arrowSpan = arrow ? `<span class="score-trend ${arrowCls}">${arrow}</span>` : '';
  const html = `<span class="text-text-muted">${label}</span><span class="${color}">${fmtScore(score)}</span>${arrowSpan}`;
  let trendHTML = '';
  if (trend?.direction === 'improving') {
    trendHTML = ` <span class="text-tier-success">${trendDelta(trend)}</span>`;
  } else if (trend?.direction === 'degrading') {
    trendHTML = ` <span class="text-tier-danger">${trendDelta(trend)}</span>`;
  } else if (trend?.direction === 'stable' && trend?.unit) {
    trendHTML = ` <span class="text-text-muted">${trendDelta(trend)}</span>`;
  }
  const tipLine = `<span class="text-text-muted">${fullName}</span> <span class="text-text-muted">\u00b7</span> <span class="${color}">${fmtScore(score)}</span>${trendHTML ? ' <span class="text-text-muted">\u00b7</span>' : ''}${trendHTML}`;
  return { html, tipLine };
}

const _SEP = '<span class="score-sep"></span>';

function _scoreSummaryText(scores, trends) {
  if (!scores) return '';
  // The score words are server vocabulary (`state.metricLabels`), never a
  // second list here: the card description must print what the badges print.
  const defs = [
    ['reliability', 'reliability', 'reliability_score'],
    ['speed_score', 'speed', 'speed_score'],
    ['consistency_score', 'consistency', 'consistency_score'],
  ];
  const parts = [];
  for (const [labelKey, key, trendKey] of defs) {
    const v = scores[key];
    if (v == null) continue;
    const dir = trends?.[trendKey]?.direction || 'stable';
    parts.push(`${metricLabel(labelKey)} ${fmtScoreValue(v)}, ${dir}`);
  }
  return parts.length ? `Scores: ${parts.join('; ')}` : '';
}

function _scoreGroupHTML(items, tipLines, tipId, headerLine, ariaText = '') {
  if (!items.length) return '';
  const content = (headerLine ? headerLine + '<div class="mb-0.5"></div>' : '') + tipLines.join('<br>');
  registerTip(tipId, content);
  // The group is a readout, not a control: its tooltip is a visual enhancement
  // of values the enclosing control already describes. `role="img"` plus the
  // compact summary stops a screen reader reading the raw child spans and
  // arrow glyphs, without adding a tab stop per card.
  const aria = ariaText || plainText(tipLines.join(' ') + ' ' + (headerLine || ''));
  // One atomic flex item per score: its label, value, trend and trailing rule
  // cannot split across rows. Without the wrapper the group's flex-wrap broke
  // between a label and its value, leaving an unlabelled "100pts" on the next
  // line at 320 px / 200 % text.
  const groupItems = items.map((item, i) =>
    `<span class="score-item">${item}${i < items.length - 1 ? _SEP : ''}</span>`);
  return `<span class="score-group" role="img" aria-label="${esc(aria)}" data-tip-id="${tipId}">${groupItems.join('')}</span>`;
}

function _trendSinceLine(data) {
  const rangeStart = data.range_start;
  if (rangeStart) {
    return `<span class="block text-center w-full text-text-faint">Since ${fmtSince(rangeStart * 1000)}</span>`;
  }
  const sinceTs = (data.trends || {}).since_ts;
  if (!sinceTs) return '';
  return `<span class="block text-center w-full text-text-faint">Since ${fmtSince(sinceTs * 1000)}</span>`;
}

function scoreBadges(data, entry) {
  // An archived model's retained composite score is history, exactly like its
  // four benchmark tiles. Rendering it paints a danger-coloured "R 0pts" that
  // reads as a current reliability, which DESIGN.md forbids. Gate here rather
  // than at either render call: buildCardDOM and updateCardDOM share this one
  // owner, so a live archive transition cannot re-introduce the score line.
  if (entry.archived) return '';
  const scores = data.scores;
  if (!scores) return '';
  const trends = data.trends || {};
  const items = [];
  const tipLines = [];
  const c = scores.consistency, s = scores.speed, r = scores.reliability;
  const hasAny = c != null || s != null;
  for (const [label, score, trendKey] of [['C', c, 'consistency_score'], ['S', s, 'speed_score'], ['R', r, 'reliability_score']]) {
    const trend = trends[trendKey];
    const item = _scoreItem(label, score, trend, label === 'R' && score == null && hasAny);
    if (item) { items.push(item.html); tipLines.push(item.tipLine); }
  }
  // The tip id is the model's stable identity, never `data.id`: /api/metrics
  // entries carry no id, so every card used to register the same `scores-` key
  // and the shared registry resolved to the last scored card in DOM order.
  return _scoreGroupHTML(items, tipLines, `scores-${slug(entry.id)}`, _trendSinceLine(data), _scoreSummaryText(scores, trends));
}


const _CAP_DEFS = [
  { key: 'thinking', label: 'Thinking', desc: 'chain-of-thought reasoning' },
  { key: 'supports_vision', label: 'Vision', desc: 'image understanding' },
  { key: 'supports_tools', label: 'Tools', desc: 'function/tool calling' },
  { key: 'supports_cache', label: 'Cache', desc: 'prompt caching' },
  { key: 'supports_structured_output', label: 'JSON', desc: 'structured output' },
];

function capabilitiesBadge(entry) {
  const caps = _CAP_DEFS.filter(c => entry[c.key]);
  if (!caps.length) return '';
  // Stable per-model id: updateCardDOM re-registers on every result, so a counter
  // would churn the tooltip cache and evict entries live nodes still reference.
  const tipId = `caps-${slug(entry.id)}`;
  const tipHTML = `Model capabilities:<br>` + caps.map(c => `\u2022 ${c.label} \u2014 ${c.desc}`).join('<br>');
  registerTip(tipId, tipHTML);
  return `<span class="badge-chip badge-caps" data-tip-id="${tipId}"><span class="text-text-secondary">${caps.map(c => c.label).join(', ')}</span></span>`;
}

// Status words come from the server-owned vocabulary through status.js; this
// module owns only the visible glyph order for the compact fleet counts.
const _COUNT_STATUS_ORDER = Object.keys(STATUS_VIEW);

// Accessible name for a provider/fleet count. The raw state key is never read
// aloud; each count is paired with the same display word the card description
// and legend use ("1 offline", not "1 error").
function _countAriaLabel(counts) {
  return _COUNT_STATUS_ORDER
    .filter(k => (counts[k] || 0) > 0)
    .map(k => `${counts[k]} ${statusSentence(k)}`)
    .join(', ');
}

function _cardDescription(entry, data, lt) {
  const status = `Status: ${statusSentence(cardStatusKey(entry, data.status))}`;
  // An archived card is a retained history entry, not a readout: its sentence
  // names the archive state and whether rows exist, and no metric label, unit,
  // or value (the modal is where retained history is inspected). Keeping this
  // branch ahead of `_cardMetricFacts` is what stops a never-measured sentence
  // from describing a model whose measurements were retired, not missed.
  if (entry.archived) {
    const rows = archivedHistoryLine(data.data_start_epoch != null);
    return `${entry.provider} ${entry.name}. ${status}. ${rows}`;
  }
  const parts = [`${entry.provider} ${entry.name}. ${status}`];
  const caps = _CAP_DEFS.filter(c => entry[c.key]).map(c => c.label);
  if (caps.length) parts.push(`Capabilities: ${caps.join(', ')}`);
  parts.push(_cardMetricFacts(data, lt));
  const scores = _scoreSummaryText(data.scores, data.trends);
  if (scores) parts.push(scores);
  const msg = _statusMessage(data, lt);
  if (msg) parts.push(msg);
  return parts.join('. ');
}

// The model-name button is the card's single keyboard stop, and this description
// is the single carrier of its four readings: the visual tile row is
// `aria-hidden`, so assistive tech is not offered the same fact twice. Each
// fact is built from the same input and formatter as its tile, including the
// "not measured" case that paints an em dash. Live entries only: the archived
// branch above returns before this sentence.
function _cardMetricFacts(data, lt) {
  const isE = data.status === 'error';
  const rows = [
    ['ttft', _latestTTFT(data, lt, isE), fmtTTFT],
    ['tps', lt.tps, fmtTps],
    ['raw_p99_itl_ms', lt.raw_p99_itl_ms, fmtMsCompact],
    ['uptime', data.uptime_pct, fmtUptime],
  ];
  return rows.map(([metric, value, fmt]) => {
    const label = metricLabel(metric);
    if (value == null) return `${label} not measured`;
    const tier = tierWord(metric, value);
    return `${label} ${plainText(fmt(value))}${tier ? `, ${tier}` : ''}`;
  }).join(', ');
}


function offlineBadge(lt, status, data, entry) {
  if (status !== 'error') return '';
  const tipId = `off-${slug(entry.id)}`;
  const errText = _statusMessage(data, lt) || 'Endpoint unreachable';
  const eventTs = _eventTimestamp(data, lt);
  const tsStr = eventTs ? fmtEventTime(eventTs) : '';
  const tipText = tsStr ? `${tsStr} · ${errText}` : errText;
  registerTextTip(tipId, tipText);
  return `<span class="badge-chip" data-tip="offline" data-tip-id="${tipId}"><span class="text-text-muted">\u2717</span><span class="${STATUS_TEXT.error}">${statusLabel('error')}</span></span>`;
}

function degradedBadge(lt, status, entry) {
  if (!lt.degraded && status !== 'degraded') return '';
  const tipId = `deg-${slug(entry.id)}`;
  const desc = degradedDescHTML(lt);
  const tsStr = lt.timestamp ? fmtEventTime(lt.timestamp) : '';
  const tip = tsStr ? `<span class="text-text-muted">${esc(tsStr)}</span><br>${desc}` : desc;
  registerTip(tipId, tip);
  return `<span class="badge-chip" data-tip="degraded" data-tip-id="${tipId}"><span class="text-text-muted">\u26a0</span><span class="${STATUS_TEXT.degraded}">${statusLabel('degraded')}</span></span>`;
}

// The archived badge's tooltip is the one archived wording owner
// (`utils.archivedTip`), fed with the server-owned row fact at each call site:
// `data_start_epoch == null` means this model (or every model under a fully
// archived provider) has no stored test rows, so the tooltip must not claim
// history that does not exist.
function _archivedBadgeHTML(tipId, source, hasRecords) {
  registerTip(tipId, archivedTip(source, hasRecords, {
    offlineSeconds: state.autoArchiveOfflineSeconds,
    recheckSeconds: state.autoArchiveRecheckSeconds,
    word: statusLabel('archived'),
  }));
  return `<span class="badge-chip badge-archived" data-tip-id="${tipId}"><span class="text-text-muted">\u2139</span><span class="text-text-faint">${ARCHIVED_LABELS.archived}</span></span>`;
}

function archivedBadge(entry, data) {
  if (!entry.archived) return '';
  return _archivedBadgeHTML(`arch-${slug(entry.id)}`, entry.archived_by, data?.data_start_epoch != null);
}

function _allArchived(entries) {
  return entries?.length > 0 && entries.every(e => e.archived);
}

// Source shared by every entry in a fully-archived provider (null when mixed/unknown)
function _providerArchivedSource(entries) {
  const first = entries[0]?.archived_by || null;
  if (!first) return null;
  return entries.every(e => e.archived_by === first) ? first : null;
}

function topBadges(lt, status, data, entry) {
  const caps = capabilitiesBadge(entry || {});
  const archived = archivedBadge(entry || {}, data);
  // The server projects an archived entry's status as "unknown"; a stale
  // local status must not add a third badge row and overrun the reserved
  // heading slot. The archive word wins, and capabilities stay because the
  // name button's description also carries them. Two chips is the slot's
  // design maximum at every card width.
  if (archived) return archived + caps;
  const statusBadge = status === 'error' ? offlineBadge(lt, status, data, entry) : degradedBadge(lt, status, entry);
  return statusBadge ? statusBadge + caps : caps;
}

export { topBadges as cardBadges };


export function reliableIndicator(reliable, compact, lt, tipKey = 'itlReliable') {
  if (!reliable) return '';
  if (lt && (lt.degraded || lt.success === false)) return '';
  if (lt && lt.burst_arrival_pct != null && lt.burst_arrival_pct >= 30) return '';
  const cls = compact ? 'text-[10px]' : 'text-xs';
  // The tick is decoration; the hidden text is what assistive tech reads, so
  // the information is not carried only by a glyph and a visual tooltip.
  return `<span class="${cls} text-tier-success" data-tip="${tipKey}" aria-hidden="true"><span class="tip-label">✓</span></span><span class="visually-hidden">ITL measurements are reliable</span>`;
}

// ── Check status line (single chip with inline last-OK) ─────────────────

const _CHK_SYM = {
  ok:       { ch: '●', cls: 'text-tier-success', word: 'OK' },
  degraded: { ch: '▲', cls: 'text-tier-warn', word: 'Degraded' },
  failed:   { ch: '✗', cls: 'text-tier-danger', word: 'Failed' },
  unknown:  { ch: '●', cls: 'text-text-faint', word: 'Not tested' },
};

function _healthSym(success) {
  if (success === true) return _CHK_SYM.ok;
  if (success === false) return _CHK_SYM.failed;
  return _CHK_SYM.unknown;
}

function _benchSym(lt) {
  if (!lt || lt.success == null) return _CHK_SYM.unknown;
  if (lt.success === false) return _CHK_SYM.failed;
  if (lt.degraded) return _CHK_SYM.degraded;
  return _CHK_SYM.ok;
}

function _checkSlot(sym, { full, short }, age, interval, lastOkEpoch, trailingSep = false) {
  const hasData = age != null && interval > 0;
  const timeText = hasData ? fmtSeconds(age) : '-';
  const timeCls = hasData ? freshnessTextCls(age, interval) : 'text-text-faint';
  const failed = sym === _CHK_SYM.failed;
  let html = `<span class="${sym.cls} text-xs leading-none">${sym.ch}</span>`;
  html += `<span class="chk-label-full text-text-muted text-xs">${full}</span>`;
  html += `<span class="chk-label-short text-text-muted text-xs">${short}</span>`;
  html += `<span class="${timeCls} text-xs font-medium">${timeText}</span>`;
  if (failed && lastOkEpoch != null) {
    const okAge = Date.now() / 1000 - lastOkEpoch;
    const okCls = freshnessTextCls(okAge, interval);
    html += `<span class="last-ok"><span class="text-text-faint text-xs">·</span>`;
    html += `<span class="text-text-muted text-xs">OK</span>`;
    html += `<span class="${okCls} text-xs font-medium">${fmtSeconds(okAge)}</span></span>`;
  }
  // The compact CSS hides the full label and shows the abbreviation, so the
  // visible text alone read "HC 12h 38m" to assistive tech. One owner names
  // the slot from the same full/short pair: the full word, the age as spoken
  // text, and the state word (success and the never-tested dot share ●).
  const spokenAge = hasData ? `${timeText} ago` : 'time unknown';
  const aria = esc(`${full} ${spokenAge}, ${sym.word}`);
  // The separator belongs to the slot before it, so a wrapped line never
  // starts with a stray rule: the whole slot, rule included, moves as one
  // flex item.
  if (trailingSep) html += '<span class="score-sep"></span>';
  return `<span class="chk-slot" role="img" aria-label="${aria}">${html}</span>`;
}

export function modalCheckLineHTML(data) {
  const lt = data.last_test || {};
  const now = Date.now() / 1000;
  const hInterval = state.healthInterval;
  const bInterval = state.benchmarkInterval;

  const hAge = data.health_ts_epoch != null ? (now - data.health_ts_epoch) : null;
  const hSym = _healthSym(data.health_success);

  const bAge = data.last_benchmark_epoch != null ? (now - data.last_benchmark_epoch) : null;
  const bSym = _benchSym(lt);
  const auditShown = state.auditEnabled
    && (data.last_audit_result != null || data.last_audit_epoch != null);

  let slots = '';
  if (state.healthEnabled) {
    slots += _checkSlot(hSym, { full: 'Health', short: 'HC' }, hAge, hInterval, data.health_success_epoch, true);
  }
  slots += _checkSlot(bSym, { full: 'Bench', short: 'BM' }, bAge, bInterval, data.last_success_epoch, auditShown);
  if (auditShown) {
    const aInterval = state.auditInterval;
    const aAge = data.last_audit_epoch != null ? (now - data.last_audit_epoch) : null;
    const ar = data.last_audit_result;
    const aTotal = ar?.total;
    const aPassRate = ar?.pass_rate;
    const aSym = !ar ? _CHK_SYM.unknown : aPassRate == null ? _CHK_SYM.unknown : aTotal === 0 ? _CHK_SYM.degraded : aPassRate >= 1 ? _CHK_SYM.ok : aPassRate > 0 ? _CHK_SYM.degraded : _CHK_SYM.failed;
    slots += _checkSlot(aSym, { full: 'Audit', short: 'AU' }, aAge, aInterval, null);
  }

  return `<span class="badge-chip test-line">${slots}</span>`;
}

export function updateTimeAgoLabels() {
  const modalEl = document.getElementById('modal-chk');
  if (modalEl && modalEl.closest('#modal:not(.hidden)')) {
    setHTML(modalEl, modalCheckLineHTML(state.metrics[modalEl.dataset.mwModel] || {}));
  }
  document.querySelectorAll('.notif-item-time[data-ts]').forEach(el => {
    setText(el, timeAgo(el.dataset.ts));
  });
}

function _latestTTFT(data, displayLt, isOffline) {
  if (isOffline) return displayLt.ttft_ms;
  const benchEpoch = data.last_benchmark_epoch || 0;
  const healthEpoch = data.health_ts_epoch || 0;
  if (healthEpoch > benchEpoch && data.health_ttft_ms != null) return data.health_ttft_ms;
  return displayLt.ttft_ms;
}

function _modelInfoLine(entry, safeId) {
  const parts = [];
  const ctxIn = entry.context_window ? fmtContext(entry.context_window) : '';
  const ctxOut = entry.output_context ? fmtContext(entry.output_context) : '';
  if (ctxIn || ctxOut) {
    if (ctxIn && ctxOut && ctxOut !== ctxIn) parts.push(`<span class="text-text-muted">${ctxIn} in</span><span class="text-text-faint/40 mx-0.5" aria-hidden="true">/</span><span class="text-text-muted">${ctxOut} out</span>`);
    else if (ctxIn) parts.push(`<span class="text-text-muted">${ctxIn} ctx</span>`);
    else parts.push(`<span class="text-text-muted">${ctxOut} out</span>`);
  }
  if (entry.quantization) parts.push(`<span class="text-text-muted">${esc(entry.quantization)}</span>`);
  if (entry.param_count && entry.param_count !== '0') parts.push(`<span class="text-text-muted">${esc(entry.param_count)}</span>`);
  if (entry.num_experts) parts.push(`<span class="text-text-muted">MoE</span>`);
  if (!parts.length) return safeId ? `<div id="mi-${safeId}" class="hidden"></div>` : '';
  return `<div id="mi-${safeId}" class="mt-1 text-[10px] text-text-faint flex items-center gap-1 truncate">${parts.join('<span class="text-text-faint/40 mx-0.5" aria-hidden="true">·</span>')}</div>`;
}

function buildCardDOM(entry, data) {
  const lt = data.last_test || {};
  const safeId = slug(entry.id);
  const { isD, isE, isUnknown, isArchived, isBenchmarkTesting } = statusDecorState(data);
  const glowCls = (isBenchmarkTesting ? ' testing-pulse' : '') + (isArchived ? ' archived-glow' : isD ? ' degraded-glow' : isE ? ' error-glow' : isUnknown ? '' : ' online-glow');
  const descId = `card-desc-${safeId}`;
  const nameTag = `<button type="button" class="card-open font-semibold transition-colors" data-focus-key="card-open:${esc(entry.id)}" aria-describedby="${descId}">${esc(entry.name)}</button>`;
  // An archived model is not being tested: its retained benchmark/health
  // measurements are history, not current status. Keep the four-cell grid so
  // the card height does not collapse, but every cell reads "—". The modal is
  // the place where those measurements are inspected. `entry.archived` is the
  // registry owner the badge and the live-update path also read.
  const showMetrics = !entry.archived;
  const ttftVal = _latestTTFT(data, lt, isE);
  const p99Val = lt.raw_p99_itl_ms;
  const ttftHTML = showMetrics && ttftVal != null ? fmtCritical('ttft', ttftVal, fmtTTFT(ttftVal)) : '&mdash;';
  const tpsHTML = showMetrics && lt.tps != null ? fmtCritical('tps', lt.tps, fmtTps(lt.tps)) : '&mdash;';
  const p99HTML = showMetrics && p99Val != null ? fmtCritical('raw_p99_itl_ms', p99Val, fmtMsCompact(p99Val)) : '&mdash;';
  const uptimeHTML = showMetrics && data.uptime_pct != null ? fmtCritical('uptime', data.uptime_pct, fmtUptime(data.uptime_pct)) : '&mdash;';
  const scoreHTML = scoreBadges(data, entry);
  if (entry.description) registerTextTip(`mi-${safeId}`, entry.description);
  return `
  <div id="card-${safeId}" class="min-w-0 bg-raised rounded-xl card-hover cursor-pointer px-3 pt-3 pb-0 ${glowCls}" data-model-key="${esc(entry.id)}" role="group" aria-label="${esc(entry.name)} metrics">
     <div class="card-head flex items-start justify-between shrink-0">
      <div class="flex flex-col min-w-0 overflow-hidden"${entry.description ? ` data-tip-id="mi-${safeId}"` : ''}>
        <h3 class="card-title flex items-center gap-2">
          ${nameTag}
          <span id="testing-label-${safeId}" class="testing-label ${isBenchmarkTesting ? 'inline' : 'hidden'}" data-tip="testing">Testing</span>
        </h3>
         <div class="text-xs font-mono font-normal text-text-muted ml-0 truncate">${esc(entry.model_id)}</div>
        ${_modelInfoLine(entry, safeId)}
      </div>
      <div id="badges-${safeId}" class="flex flex-col gap-1 shrink-0 items-end">
        ${topBadges(lt, data.status, data, entry)}
      </div>
    </div>
    <span id="${descId}" class="visually-hidden">${esc(_cardDescription(entry, data, lt))}</span>
    <div id="scores-${safeId}" class="card-scores flex justify-center mb-1 mt-1">${scoreHTML || ''}</div>
    <div class="card-stats grid grid-cols-4 gap-2 text-center" aria-hidden="true">
      ${metricCellHTML({ label: metricLabel('ttft'), tipKey: 'ttft', colorVar: 'ttft', valueCls: showMetrics && ttftVal != null ? ttftColor(ttftVal) : 'text-text-faint', valueHTML: ttftHTML, id: `ttft-${safeId}`, metric: 'ttft', rawValue: showMetrics ? ttftVal : null })}
      ${metricCellHTML({ label: metricLabel('tps'), tipKey: 'tps', colorVar: 'tps', valueCls: showMetrics && lt.tps != null ? tpsColor(lt.tps) : 'text-text-faint', valueHTML: tpsHTML, id: `tps-${safeId}`, metric: 'tps', rawValue: showMetrics ? lt.tps : null })}
      ${metricCellHTML({ label: metricLabel('raw_p99_itl_ms'), tipKey: 'p99Itl', colorVar: 'tails', valueCls: showMetrics && p99Val != null ? p99ItlColor(p99Val) : 'text-text-faint', valueHTML: p99HTML, id: `p99-${safeId}`, metric: 'raw_p99_itl_ms', rawValue: showMetrics ? p99Val : null })}
      ${metricCellHTML({ label: metricLabel('uptime'), tipKey: 'uptime', colorVar: 'uptime', valueCls: showMetrics && data.uptime_pct != null ? uptimeColor(data.uptime_pct) : 'text-text-faint', valueHTML: uptimeHTML, id: `up-${safeId}`, metric: 'uptime', rawValue: showMetrics ? data.uptime_pct : null })}
    </div>
      <div class="h-36 relative mb-3"><canvas id="chart-${safeId}" class="w-full h-full" width="300" height="144"></canvas>${chartPhHTML('chart-' + safeId, emptyChartText({ archived: isArchived, hasData: data.data_start_epoch != null }), isArchived ? 'archived' : 'auto')}</div>
  </div>`;
}

// The four card tiles, in markup order. The label text is baked into the first
// render; a config answer that arrives later (the cold-start retry) refreshes
// the values through `updateCardDOM` but not the labels, so the P99 tile kept
// printing its raw key while the others only looked right because CSS
// uppercases them.
const _CARD_TILES = [
  ['ttft', 'ttft'],
  ['tps', 'tps'],
  ['p99', 'raw_p99_itl_ms'],
  ['up', 'uptime'],
];

function _refreshCardTileLabels(safeId) {
  for (const [id, metric] of _CARD_TILES) {
    const labelEl = document.getElementById(`${id}-${safeId}`)
      ?.parentElement?.querySelector('.tip-label');
    if (labelEl) setText(labelEl, metricLabel(metric));
  }
}

// The card and its WS/poll update must agree: every state keeps four cells. An
// archived cell shows an explicit em dash, and a live cell that was never
// measured keeps the same shape with the same em dash — DESIGN.md's "tiles
// never reflow" rule. Only the colour and the value distinguish the two.
function _renderCardMetric(el, value, colorFn, formatted, showMetrics, metric) {
  if (!el) return;
  const wrapper = el.parentElement;
  const measured = showMetrics && value != null;
  // A wrapper hidden by an older render must come back: the tile is never
  // collapsed or removed when a value is missing.
  if (wrapper) wrapper.classList.remove('hidden');
  setClass(el, measured ? `text-base font-bold ${colorFn(value)}` : 'text-base font-bold text-text-faint');
  setHTML(el, measured ? formatted : '&mdash;');
  syncMetricCell(el, metric, measured ? value : null);
}

export function updateCardDOM(modelId) {
  const entry = state._modelMap[modelId];
  if (!entry) return;
  const data = state.metrics[modelId] || {};
  const lt = data.last_test || {};
  const safeId = slug(entry.id);
  // A model archived while its sparkline was live keeps the painted instance
  // (state.applyArchivedProjection only drops the payload). The chart owner
  // releases it and paints the archived empty state; a full provider rebuild is
  // no longer required to remove it.
  if (entry.archived) {
    releaseCardChart(entry.id, emptyChartText({ archived: true, hasData: data.data_start_epoch != null }), 'archived');
  }
  const card = document.getElementById(`card-${safeId}`);
  if (!card) return;

  const { isBenchmarkTesting } = statusDecorState(data);

  applyStatusDecor(card, data);

  const testingLabel = document.getElementById(`testing-label-${safeId}`);
  if (testingLabel) { testingLabel.classList.toggle('hidden', !isBenchmarkTesting); testingLabel.classList.toggle('inline', isBenchmarkTesting); }

  setText(document.getElementById(`card-desc-${safeId}`), _cardDescription(entry, data, lt));
  _refreshCardTileLabels(safeId);

  setHTML(document.getElementById(`badges-${safeId}`), topBadges(lt, data.status, data, entry));

  const scoresEl = document.getElementById(`scores-${safeId}`);
  if (scoresEl) {
    const sg = scoreBadges(data, entry);
    // Always keep the reserved score line: the class list must not collapse
    // when a live update clears (or later gains) scores, or the tile row below
    // moves and the card no longer lines up with its neighbours.
    scoresEl.className = 'card-scores flex justify-center mb-1 mt-1';
    setHTML(scoresEl, sg || '');
  }

  const isE = data.status === 'error';
  const showMetrics = !entry.archived;

  const ttftVal = _latestTTFT(data, lt, isE);
  _renderCardMetric(
    document.getElementById(`ttft-${safeId}`), ttftVal, ttftColor,
    ttftVal != null ? fmtCritical('ttft', ttftVal, fmtTTFT(ttftVal)) : '', showMetrics, 'ttft',
  );

  _renderCardMetric(
    document.getElementById(`tps-${safeId}`), lt.tps, tpsColor,
    lt.tps != null ? fmtCritical('tps', lt.tps, fmtTps(lt.tps)) : '', showMetrics, 'tps',
  );

  _renderCardMetric(
    document.getElementById(`up-${safeId}`), data.uptime_pct, uptimeColor,
    data.uptime_pct != null ? fmtCritical('uptime', data.uptime_pct, fmtUptime(data.uptime_pct)) : '', showMetrics, 'uptime',
  );

  const p99Val = lt.raw_p99_itl_ms;
  _renderCardMetric(
    document.getElementById(`p99-${safeId}`), p99Val, p99ItlColor,
    p99Val != null ? fmtCritical('raw_p99_itl_ms', p99Val, fmtMsCompact(p99Val)) : '', showMetrics, 'raw_p99_itl_ms',
  );

  const miEl = document.getElementById(`mi-${safeId}`);
  if (miEl) {
    if (entry.description) registerTextTip(`mi-${safeId}`, entry.description);
    const miHTML = _modelInfoLine(entry, safeId);
    miEl.outerHTML = miHTML;
  }
}


// The interval comes from /api/config only. Until it lands (or when the request
// fails) the header says "unknown" instead of restating an app.yaml value.
function _scheduleIntervalText(seconds) {
  return seconds != null && seconds > 0 ? fmtSeconds(seconds) : '\u2014';
}

// A 12px inline clock replaces the platform-color stopwatch emoji (U+23F1),
// which rendered differently on every OS and ignored the header's token colors.
const _CLOCK_SVG = '<svg class="header-clock" xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';

export function renderSchedule() {
  const el = document.getElementById('schedule-info');
  if (!el) return;
  const parts = [];
  if (state.healthEnabled) parts.push({ key: 'health', label: 'Health', value: _scheduleIntervalText(state.healthInterval) });
  parts.push({ key: 'bench', label: 'Bench', value: _scheduleIntervalText(state.benchmarkInterval) });
  if (state.auditEnabled) parts.push({ key: 'audit', label: 'Audit', value: _scheduleIntervalText(state.auditInterval) });
  const text = parts.map(p => `${p.label}: ${p.value}`).join(' \u00b7 ');
  // Each cadence item is one nowrap box; the separator rides with the item it
  // follows so a wrap can never split "1h 30m" or strand a lone separator on
  // its own row.
  setHTML(el, parts.map((p, i) => `<span class="header-schedule-item">${
    p.key === 'health' ? _CLOCK_SVG : ''}${p.label}: ${esc(p.value)}${
    i < parts.length - 1
      ? ' <span class="text-text-faint" aria-hidden="true">\u00b7</span>'
      : ''}</span>`).join(''));
  // The accessible copy is the cadence owner in the tight compact header,
  // where the visible group is display:none. It is in the AX tree at every
  // width, so the text is never lost to a resize (and the visible group is
  // aria-hidden, so nothing is announced twice). Help's Cadence section is
  // the visible alternative and reads the same text.
  const a11y = document.getElementById('schedule-a11y');
  if (a11y) a11y.textContent = text;
  const help = document.getElementById('schedule-help');
  if (help) help.textContent = text;
  el.title = text;
  // The separator is a leading pseudo-item on the fleet, not a schedule
  // sibling: it can never be the last item on the schedule's line.
  document.getElementById('fleet-summary')
    ?.classList.toggle('has-schedule', parts.length > 0);
}

// A rejected preference write still has to drive this session's view. Set only
// when storageSet returned false; cleared by the next successful write or by a
// cross-tab storage event, so a stale local failure cannot hide another tab's
// choice. `_collapsedProviders()` is the single read owner for every caller.
let _collapsedSession = null;

function _collapsedProviders() {
  if (_collapsedSession) return [..._collapsedSession];
  try { return JSON.parse(storageGet(LS.COLLAPSED) || '[]'); } catch (e) { logError(logTag('DOM', '←', 'Error', 'CollapsedState'), e); return []; }
}
// First visit only: a wall of archived cards dilutes the handful of live
// models. Collapse sections that have no live model and persist the choice, so
// expanding one sticks and a later provider change never re-collapses it.
function _initialCollapsedProviders(grouped) {
  if (storageGet(LS.COLLAPSED) != null) return _collapsedProviders();
  const providers = Object.keys(grouped);
  // A registry with nothing live would otherwise open on an empty page: the
  // archived models are the only content, so leave every section expanded.
  if (!providers.some(p => grouped[p].some(m => !m.archived))) return [];
  const collapsed = providers.filter(p => grouped[p].length && _allArchived(grouped[p])).map(slug);
  _saveCollapsed(collapsed);
  return collapsed;
}
function _saveCollapsed(arr) {
  const saved = storageSet(LS.COLLAPSED, JSON.stringify(arr));
  _collapsedSession = saved ? null : new Set(arr);
  return saved;
}

// The provider toggle survives every card-grid rebuild (collapse, expand, a
// fresh registry render). When the card grid is replaced while a card control
// has focus, the card is intentionally gone; land on the section's disclosure
// control instead of dropping the keyboard user to <body>. The same focus-key
// owner every other rebuild uses does the restore; this is only the survivor
// when the focused key (a card button) no longer exists.
function _providerFocusSurvivor(root) {
  const section = root && typeof root.closest === 'function'
    ? root.closest('.provider-section') : null;
  return section ? section.querySelector('.provider-toggle') : null;
}

// The registry rebuild replaces every section at once. A focused card key is
// restored by `withPreservedFocus` when that model survives the refresh (the
// common case); if it was removed, land on the first disclosure control rather
// than <body>.
function _providerContainerSurvivor(root) {
  return root && typeof root.querySelector === 'function'
    ? root.querySelector('.provider-toggle') : null;
}

function _replaceProviderGrid(grid, html) {
  const content = grid && typeof grid.closest === 'function'
    ? grid.closest('.provider-content') : null;
  if (!content) { grid.innerHTML = html; return; }
  withPreservedFocus(content, () => { grid.innerHTML = html; }, _providerFocusSurvivor);
}

function _deferProviderCards(providerSlug) {
  const content = document.getElementById(`content-${providerSlug}`);
  if (!content) return;
  const grid = content.querySelector('.grid');
  if (!grid) return;
  const cardCount = grid.querySelectorAll('[data-model-key]').length;
  if (cardCount === 0) return;
  unobserveChartsInContainer(grid);
  for (const [id, chart] of Object.entries(state.charts)) {
    const canvas = chart.canvas;
    if (canvas && grid.contains(canvas)) {
      chart.destroy();
      delete state.charts[id];
    }
  }
  const providerName = state.providerOrder.find(p => slug(p) === providerSlug);
  if (providerName) state.fetchedProviders.delete(providerName);
  grid.dataset.deferred = cardCount;
  _replaceProviderGrid(grid, deferredCardsHTML(cardCount));
}

const _STALE_THRESHOLD = 5 * 60 * 1000;

// Render one provider's cards from the metrics already in state.metrics.
// Returns false when there is no usable copy (or the section is gone/hidden),
// in which case the caller must leave the grid deferred. This is the one owner
// of the "data present -> real cards" transition: a fresh fetch, a
// conditional-GET 304 (api() maps it to null) whose cached copy therefore
// matched, and the poll's reclaim of an orphaned skeleton grid all use it.
function _renderProviderFromState(providerName, providerSlug) {
  if (_pendingFetches.has(providerName)) return false;
  const providerModels = state.models.filter(e => e.provider === providerName);
  if (!providerModels.some(e => state.metrics[e.id]?.status)) return false;
  const contentEl = _providerContentEl(providerSlug);
  if (!contentEl || contentEl.classList.contains('collapsed')) return false;
  state.fetchedProviders.add(providerName);
  _renderProviderCards(providerSlug, contentEl);
  initPendingChartsInContainer(contentEl);
  return true;
}

async function _fetchAndRenderProvider(providerName, providerSlug) {
  if (_pendingFetches.has(providerName)) return;
  if (state.fetchedProviders.has(providerName)) return;

  const providerModels = state.models.filter(e => e.provider === providerName);
  const hasMetrics = providerModels.some(e => state.metrics[e.id]?.status);
  const dataAge = Date.now() - (state._providerDataAt[providerName] || 0);
  if (hasMetrics && state._modelCaps && dataAge < _STALE_THRESHOLD) {
    logDebug(logTag('DOM', '→', 'LazyRender', 'Provider', providerName));
    if (_renderProviderFromState(providerName, providerSlug)) {
      _scheduleUI({ models: providerModels.map(e => e.id), providers: true });
    }
    return;
  }

  _pendingFetches.add(providerName);
  logDebug(logTag('DOM', '→', 'LazyFetch', 'Provider', providerName));
  const capsSeq = beginCapsRefresh();
  const fetches = [fetchProviderMetrics([providerName], { cardBuckets: true })];
  if (!state._modelCaps) fetches.push(fetchModelInfoCapabilities());
  const [metricsData, capsData] = await Promise.all(fetches);
  _pendingFetches.delete(providerName);
  if (capsData) mergeModelInfo(capsData, { seq: capsSeq });
  if (!metricsData) {
    // api() collapses a 304 (``your copy is current'') and every failure into
    // null. Render the cached copy when there is one instead of waiting for a
    // network result that may never come. With no copy the grid stays deferred
    // and updateProviderCounts() reclaims it on the next metrics/WS delivery:
    // the one-shot observer has already released this section, so without that
    // per-provider pass it would stay on skeletons for the session.
    if (_renderProviderFromState(providerName, providerSlug)) {
      state._providerDataAt[providerName] = Date.now();
      _scheduleUI({ models: providerModels.map(e => e.id), providers: true });
    }
    return;
  }
  // A single-provider answer must not withdraw the other providers' ownership
  // (see api.requestedMetricsScope): the header it did not carry was not asked
  // about, so it keeps the last server summary until a full poll replaces it.
  setMetrics(metricsData, requestedMetricsScope([providerName]));
  // Re-resolve after the await: a rebuild (config reload, filter) may have
  // replaced the section while the fetch was in flight, and writing into the
  // captured element would render into a detached node.
  if (!_renderProviderFromState(providerName, providerSlug)) return;
  state._providerDataAt[providerName] = Date.now();
  _scheduleUI({ models: Object.keys(metricsData), providers: true });
}

// The one lookup for a provider's card container (null when the section is gone).
function _providerContentEl(providerSlug) {
  return document.getElementById(`content-${providerSlug}`);
}

// The one place that arms lazy provider fetches. Called only from
// buildProviderSections(), after the section DOM it must observe exists.
function initScrollObserver() {
  if (_scrollObserver) _scrollObserver.disconnect();
  const collapsed = _collapsedProviders();
  _scrollObserver = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      const sec = entry.target.closest('.provider-section');
      if (!sec) continue;
      const providerSlug = sec.dataset.providerSlug;
      const providerName = state.providerOrder.find(p => slug(p) === providerSlug);
      if (!providerName) continue;
      _fetchAndRenderProvider(providerName, providerSlug);
      _scrollObserver.unobserve(sec);
    }
  }, { rootMargin: '400px 0px' });
  document.querySelectorAll('.provider-section').forEach(sec => {
    const providerSlug = sec.dataset.providerSlug;
    const providerName = state.providerOrder.find(p => slug(p) === providerSlug);
    if (providerName && !state.fetchedProviders.has(providerName) && !collapsed.includes(providerSlug)) {
      _scrollObserver.observe(sec);
    }
  });
}

function _renderProviderCards(providerSlug, contentEl) {
  const grid = contentEl?.querySelector('.grid');
  if (!grid) return;
  delete grid.dataset.deferred;
  _rebuildGridCards(grid, providerSlug);
  // Honor any active filter on the freshly rendered cards (hidden state, count).
  applyFilter();
}

function _rebuildGridCards(grid, providerSlug) {
  unobserveChartsInContainer(grid);
  for (const [id, chart] of Object.entries(state.charts)) {
    if (chart.canvas && grid.contains(chart.canvas)) {
      chart.destroy();
      delete state.charts[id];
    }
  }
  const entries = visibleModels(providerSlug);
  _replaceProviderGrid(
    grid, entries.map(entry => buildCardDOM(entry, state.metrics[entry.id] || {})).join(''));
  _fetchMetaClear();
  for (const entry of entries) observeChart(`chart-${slug(entry.id)}`, entry.id);
}

export function toggleProvider(providerSlug) {
  logDebug(logTag('DOM', '→', 'Toggle', 'Provider', providerSlug));
  let collapsed = _collapsedProviders();
  const idx = collapsed.indexOf(providerSlug);
  if (idx === -1) collapsed.push(providerSlug); else collapsed.splice(idx, 1);
  _saveCollapsed(collapsed);
  applyProviderCollapse();
}

export function toggleAllProviders(action) {
  if (action === 'expand-all') {
    _saveCollapsed([]);
    const unfetched = state.providerOrder.filter(p => !state.fetchedProviders.has(p));
    if (!state._modelCaps) {
      const capsSeq = beginCapsRefresh();
      fetchModelInfoCapabilities().then(d => {
        if (d) mergeModelInfo(d, { seq: capsSeq });
      }).catch(e => logError(logTag('DOM', '←', 'Error', 'ModelInfoCaps'), e));
    }
    if (unfetched.length > 0) {
        fetchProviderMetrics(unfetched, { cardBuckets: true }).then(data => {
          if (!data) return;
          setMetrics(data, requestedMetricsScope(unfetched));
          const now = Date.now();
          for (const p of unfetched) { state.fetchedProviders.add(p); state._providerDataAt[p] = now; }
        applyProviderCollapse();
        _scheduleUI({ models: Object.keys(data), providers: true });
      }).catch(e => logError(logTag('DOM', '←', 'Error', 'ExpandAllFetch'), e));
    }
  } else if (action === 'collapse-all') {
    _saveCollapsed([...document.querySelectorAll('.provider-toggle[aria-controls]')].map(b => b.getAttribute('aria-controls').replace('content-', '')));
  }
  applyProviderCollapse();
}

function applyProviderCollapse() {
  const collapsed = _collapsedProviders();
  document.querySelectorAll('.provider-section').forEach(sec => {
    const providerSlug = sec.dataset.providerSlug;
    const btn = sec.querySelector('.provider-toggle');
    const content = sec.querySelector('.provider-content');
    const isCollapsed = collapsed.includes(providerSlug);
    if (btn) btn.setAttribute('aria-expanded', String(!isCollapsed));
    if (content) {
      const wasCollapsed = content.classList.contains('collapsed');
      if (isCollapsed) {
        if (!wasCollapsed) {
          content.classList.add('collapsed');
          setTimeout(() => { if (content.classList.contains('collapsed')) _deferProviderCards(providerSlug); }, 200);
        }
      } else {
        if (wasCollapsed) {
          content.classList.remove('collapsed');
          const providerName = state.providerOrder.find(p => slug(p) === providerSlug);
          const hasDeferred = content.querySelector('.grid[data-deferred]');
          if (providerName && !state.fetchedProviders.has(providerName)) {
            _fetchAndRenderProvider(providerName, providerSlug);
          } else if (hasDeferred) {
            _renderProviderCards(providerSlug, content);
            initPendingChartsInContainer(content);
          } else {
            initPendingChartsInContainer(content);
          }
        }
      }
    }
  });
  // The filter count names matches hidden behind a collapsed provider (its
  // cards are deferred), so collapsing or expanding must re-announce it now.
  applyFilter();
  const el = document.getElementById('provider-toggles');
  if (el) {
    const total = document.querySelectorAll('.provider-section').length;
    if (total < 2) { setHTML(el, ''); return; }
    // One persistent control: the same node flips its label and action in
    // place. Replacing innerHTML between "Collapse all" and "Expand all"
    // destroyed the focused button and dropped focus to <body>. It carries no
    // aria-expanded: it is a bulk action, not one disclosure, and in the mixed
    // state "expanded" would be false for the providers that are collapsed.
    let btn = el.querySelector('.provider-toggle-all');
    if (!btn) {
      btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'provider-toggle-all';
      btn.setAttribute('aria-controls', 'provider-sections');
      el.appendChild(btn);
    }
    const allCollapsed = collapsed.length >= total;
    const action = allCollapsed ? 'expand-all' : 'collapse-all';
    if (btn.dataset.action !== action) btn.dataset.action = action;
    setText(btn, allCollapsed ? 'Expand all' : 'Collapse all');
  }
}

function renderChartViewPills() {
  const el = document.getElementById('chart-view-pills');
  if (!el) return;
  const current = getCardView();
  setHTML(el, CARD_VIEWS.map(v =>
    `<button type="button" class="chart-view-pill${v.key === current ? ' active' : ''}" data-card-view="${v.key}" data-tip="${v.tip}" tabindex="0" aria-pressed="${v.key === current}">${v.label}</button>`
  ).join(''));
  el.setAttribute('role', 'group');
  el.setAttribute('aria-label', 'Card chart view');
  el.querySelectorAll('[data-card-view]').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      const view = btn.dataset.cardView;
      if (view) switchCardView(view);
    });
  });
}

function _providerSectionHTML(provider, entries, m, collapsed) {
  const providerSlug = slug(provider);
  const isCollapsed = collapsed.includes(providerSlug);
  const isFetched = state.fetchedProviders.has(provider);
  const isDeferred = isCollapsed || !isFetched;
  const ps = state.providerSummaries[provider];
  const counts = ps?.counts || { online: 0, degraded: 0, error: 0, testing: 0 };
  // No summary means "not measured yet" (or a provider the server omits because
  // every model is archived). Fall back to the live count; for an all-archived
  // provider that is zero, so use the registry size instead of printing "0"
  // beside two cards.
  const liveTotal = entries.filter(e => !e.archived).length;
  const total = ps?.total ?? (liveTotal || entries.length);
  const gridContent = isDeferred
    ? deferredCardsHTML(entries.length)
    : entries.map(entry => buildCardDOM(entry, m[entry.id] || {})).join('');
  const gridAttr = isDeferred ? ` data-deferred="${entries.length}"` : '';
  const url = state.providerUrls[provider];
  const allArchived = _allArchived(entries);
  // The region is named by the heading alone: pointing aria-labelledby at the
  // whole header made the landmark read "Toggle Aster models Aster logo Aster
  // 1 online". The heading's visually hidden " models" makes the name
  // "Aster models" while the visible heading stays just the provider.
  return `
  <div class="mb-2 provider-section rounded-xl${allArchived ? ' provider-archived' : ''}" data-provider-slug="${providerSlug}" id="section-${providerSlug}">
    <div class="provider-header" id="header-${providerSlug}" data-provider-slug="${providerSlug}">
      <button class="provider-toggle" data-focus-key="provider-toggle:${providerSlug}" aria-expanded="${!isCollapsed}" aria-controls="content-${providerSlug}" aria-label="Toggle ${esc(provider)} models" tabindex="0">
        ${chevronSVG('provider-chevron', 16)}
      </button>
      <h2 class="provider-heading" id="pname-${providerSlug}">${providerName(provider, url, 'text-sm font-semibold text-text-secondary uppercase tracking-wider', state.providerLogos[provider], state.providerTitles[provider])}<span class="visually-hidden"> models</span></h2>
      ${allArchived ? _archivedBadgeHTML(`arch-p-${providerSlug}`, _providerArchivedSource(entries), entries.some(e => state.metrics[e.id]?.data_start_epoch != null)) : ''}
      ${providerCountBadges(counts, total, providerSlug, provider, allArchived)}
    </div>
    <div id="content-${providerSlug}" class="provider-content${isCollapsed ? ' collapsed' : ''}" role="region" aria-labelledby="pname-${providerSlug}">
      <div class="provider-inner">
        <div class="model-grid grid gap-2.5 pt-2 pl-2 pr-1.5" style="grid-template-columns:repeat(auto-fill,minmax(340px,1fr))"${gridAttr}>
          ${gridContent}
        </div>
      </div>
    </div>
  </div>`;
}

export function buildProviderSections() {
  for (const key in _phealthCache) delete _phealthCache[key];
  // Full (modal) charts live outside the provider DOM: rebuilding the sections
  // must not tear one down, or a config reload leaves the open modal with no
  // chart and no placeholder until the user clicks a range pill.
  for (const key in state.charts) {
    const chart = state.charts[key];
    if (!chart || chart._full) continue;
    chart.destroy();
    delete state.charts[key];
  }
  disconnectLazyChartObserver();
  const container = document.getElementById('provider-sections');
  if (!container) return;
  const m = state.metrics;
  const grouped = {};
  for (const entry of visibleModels()) {
    if (!grouped[entry.provider]) grouped[entry.provider] = [];
    grouped[entry.provider].push(entry);
  }
  // Fully-archived providers sink to the bottom (stable sort keeps alphabetical order within groups)
  const order = (state.providerOrder.length ? state.providerOrder : Object.keys(grouped)).slice()
    .sort((a, b) => (_allArchived(grouped[a]) ? 1 : 0) - (_allArchived(grouped[b]) ? 1 : 0));
  const collapsed = _initialCollapsedProviders(grouped);

  const sectionsHTML = order.map(provider => {
    const entries = grouped[provider];
    return entries ? _providerSectionHTML(provider, entries, m, collapsed) : '';
  }).join('');
  const focusWasInContainer = container.contains(document.activeElement);
  withPreservedFocus(container, () => { container.innerHTML = sectionsHTML; },
    _providerContainerSurvivor);

  applyProviderCollapse();

  for (const entry of visibleModels()) {
    const providerSlug = slug(entry.provider);
    if (collapsed.includes(providerSlug)) continue;
    if (!state.fetchedProviders.has(entry.provider)) continue;
    observeChart(`chart-${slug(entry.id)}`, entry.id);
  }

  const skel = document.getElementById('skeleton');
  if (skel) skel.remove();
  renderChartViewPills();
  applyFilter();
  // The handoff above runs before the filter pass, so its survivor can be a
  // provider toggle that `applyFilter` immediately hides (or no toggle at all
  // when the registry is empty). Run the filter/empty-state decision first, then
  // give the keyboard user a control that is actually rendered: the first
  // surviving provider/card control, else the action in the revealed
  // empty/filter state. Never leave focus on <body>.
  if (focusWasInContainer) {
    const active = document.activeElement;
    const lost = !active || active === document.body
      || active === document.documentElement || !isRendered(active);
    if (lost) {
      const target = [...container.querySelectorAll('[data-focus-key]')].find(isRendered)
        || ['filter-empty-reload', 'filter-empty-clear']
          .map(id => document.getElementById(id)).find(isRendered);
      focusIfRendered(target);
    }
  }
  // The rebuild replaced every section element, so the previous observations
  // are gone. Re-arm the lazy provider fetches here, where the new DOM is
  // created: a provider added by a config reload would otherwise keep its
  // skeleton cards forever.
  initScrollObserver();
}

export function updateFleetSummary() {
  const el = document.getElementById('fleet-summary');
  if (!el) return;
  const counts = state._counts || {};
  const models = state.models || [];
  const archived = models.filter(m => m.archived).length;
  const load = state.registryLoad || 'loading';
  const meta = el.closest('.header-meta');
  const writeSummary = (summary) => {
    setHTML(el, `<span class="text-text-faint">${esc(summary)}</span>`);
    el.setAttribute('aria-label', summary);
    el.setAttribute('title', summary);
    el.removeAttribute('tabindex');
    el.removeAttribute('data-tip-id');
    el.classList.remove('fleet-summary-clamped');
    meta?.classList.toggle('has-fleet', !!summary);
  };
  // A failed fetch is a reachability answer, not an empty configuration. The
  // old fall-through printed "No models configured" for both; the filter's
  // empty state already owns the two distinct sentences.
  if (load === 'failed') { writeSummary(REGISTRY_COPY.failedTitle); return; }
  if (load === 'ready' && models.length === 0) { writeSummary(REGISTRY_COPY.none); return; }
  // A first-time visitor saw a bare "●4" over 60 dim archived cards. Label the
  // number: the dot is decoration, the word is the meaning. The noun is the
  // archived vocabulary's word, lowercased by `statusSentence`.
  const archivedWord = statusSentence('archived');
  const parts = _STATUS_ORDER.filter(k => counts[k] > 0).map(k =>
    `<span class="${STATUS_TEXT[k]}" aria-hidden="true">${_STATUS_GLYPH[k]}</span><span class="${STATUS_TEXT[k]}">${counts[k]} ${statusViewLabel(k).toLowerCase()}</span>`
  );
  if (archived > 0) parts.push(`<span class="text-text-faint">${archived} ${archivedWord}</span>`);
  const base = _countAriaLabel(counts);
  const suffix = archived > 0 ? `${archived} ${archivedWord}` : '';
  // With a live registry but no results, the truth is "N models · no results
  // yet" plus the archived total. Building only `[base, suffix]` dropped the
  // registry sentence whenever an archived suffix existed (the shipped state
  // read just "59 archived" for 10 live, never-tested models). "No models
  // configured" belongs only to the genuinely empty registry, and the filter's
  // empty state prints the same sentence from the same owner. The live count
  // excludes archived entries: they are a separate retained set, not untested
  // live models, and an all-archived registry still says only its archive
  // total.
  const live = models.length - archived;
  const noResults = !base && live > 0;
  const summary = noResults
    ? [REGISTRY_COPY.noResults(live), suffix].filter(Boolean).join(', ')
    : [base, suffix].filter(Boolean).join(', ')
      || (load === 'ready' ? REGISTRY_COPY.none : '');
  // Every count is one nowrap group with its own separator, so the narrow
  // header can wrap at group boundaries instead of overflowing the viewport by
  // the width of the last segment (337.6 px of text in a 320 px page). The
  // separator belongs to the group before it, which keeps it from becoming an
  // orphan flex item on a line of its own. The aria-label below still names
  // every count, including a segment that wrapped. The no-results sentence is
  // one claim, so it renders as one string: visible text and accessible name
  // are then identical.
  setHTML(el, parts.length && !noResults
    ? parts.map((part, i) => `<span class="fleet-count">${part}${i < parts.length - 1
      ? '<span class="text-text-faint" aria-hidden="true">\u00b7</span>' : ''}</span>`).join('')
    : `<span class="text-text-faint">${esc(summary)}</span>`);
  el.setAttribute('aria-label', summary);
  el.setAttribute('title', summary);
  // The large-text clamp paints one row, so a legal multi-status fleet is
  // ellipsized. Make the full grouped counts available on hover and keyboard
  // focus (the same text the live region announces); a single status group
  // fits and stays a plain live region.
  const grouped = parts.length && !noResults && parts.length > 1;
  if (grouped && isLargeTextRoot()) {
    el.tabIndex = 0;
    el.setAttribute('data-tip-id', 'fleet-summary');
    registerTextTip('fleet-summary', summary);
  } else {
    el.removeAttribute('tabindex');
    el.removeAttribute('data-tip-id');
  }
  // Only the pre-metrics no-results sentence is a three-line transient at
  // 200 % text; clamp it to the settled line count while the full sentence
  // stays in textContent and the aria-label.
  el.classList.toggle('fleet-summary-clamped', noResults && isLargeTextRoot());
  meta?.classList.toggle('has-fleet', !!summary);
}

const _phealthCache = {};

export function updateProviderCounts(changedModelId) {
  const providers = changedModelId
    ? [state._modelMap[changedModelId]?.provider].filter(Boolean)
    : Object.keys(state.providerSummaries);
  for (const provider of providers) {
    const providerSlug = slug(provider);
    // Reclaim an orphaned skeleton grid. A null lazy fetch (304 or failure)
    // leaves the grid deferred and the provider out of fetchedProviders, while
    // the one-shot observer has already released the section; this per-provider
    // pass runs on every metrics/WS delivery, so it is the one retry owner. It
    // renders from state.metrics through the same transition as a successful
    // fetch, and adding the provider to fetchedProviders stops a later
    // observer callback from issuing a duplicate request.
    const content = _providerContentEl(providerSlug);
    const grid = content?.querySelector('.grid');
    if (grid?.dataset.deferred) {
      _renderProviderFromState(provider, providerSlug);
    }
    const ps = state.providerSummaries[provider];
    if (!ps) continue;
    const counts = ps.counts || { online: 0, degraded: 0, error: 0, testing: 0 };
    const archivedOnly = _allArchived(state.models.filter(e => e.provider === provider));
    const html = providerCountBadges(counts, ps.total || 0, providerSlug, provider, archivedOnly);
    if (!html) { const el = document.getElementById(`phealth-${providerSlug}`); el?.remove(); delete _phealthCache[providerSlug]; continue; }
    if (html !== _phealthCache[providerSlug]) {
      _phealthCache[providerSlug] = html;
      const el = document.getElementById(`phealth-${providerSlug}`);
      if (el) {
        const tmp = document.createElement('span');
        tmp.innerHTML = html;
        const replacement = tmp.firstElementChild;
        if (replacement) el.replaceWith(replacement);
      }
    }
  }
}

const _BASE_MODEL_KEYS = new Set(['id', 'provider', 'model_id', 'name', 'hf_id', 'api_url']);
// Delivered by /api/providers on every fetch - absence means "not set", so never carry stale values forward
const _REFRESHED_MODEL_KEYS = new Set(['archived', 'archived_by']);

// The registry region's load state. The fact is written where the fetch result
// is known (app.js and the one registry apply below); the busy attribute is
// DOM decoration owned here, and filter.js reads the fact to choose its copy.
// 'ready' includes an empty registry: that is a configuration answer, not a
// load failure.
export function setRegistryLoad(status) {
  if (status !== 'loading' && status !== 'ready' && status !== 'failed') return;
  state.registryLoad = status;
  const region = document.getElementById('provider-sections');
  if (!region) return;
  if (status === 'loading') region.setAttribute('aria-busy', 'true');
  else if (typeof region.removeAttribute === 'function') region.removeAttribute('aria-busy');
}

// ── Registry/capabilities request ordering ─────────────────────────────────
// The registry and its capabilities are fetched beside `/api/config` at every
// trigger (Phase 2, a reconnect's `syncRegistry`, and a `config_updated`
// refresh). Completion order is not request order: a slow older answer can
// land after a newer one and revert its membership/cache. Each caller opens a
// sequence before its fetch; the acceptance owner applies only an answer no
// newer request has already superseded. This is the registry counterpart of the
// config generation gate.
export function beginRegistryRefresh() {
  state._registryRequestSeq += 1;
  return state._registryRequestSeq;
}

export function beginCapsRefresh() {
  state._capsRequestSeq += 1;
  return state._capsRequestSeq;
}

function _answerOwns(seq, applied) {
  return seq == null || seq >= applied;
}

// One acceptance owner for a `/api/providers` answer. Returns false when a
// newer request already answered; the caller then skips every state, cache and
// load write, including a stale `registryLoad='failed'`. A body is applied, a
// 304 revalidates the rendered copy, and a failed answer records the retry fact.
// `source` is forwarded to the archive projection: the Phase-1 IndexedDB first
// paint is 'cache', every network answer is 'live'.
export function acceptRegistryAnswer(answer, seq, { source = 'live' } = {}) {
  if (!_answerOwns(seq, state._registryAppliedSeq)) return false;
  if (seq != null) state._registryAppliedSeq = seq;
  if (answer.providers) applyProvidersData(answer.providers, { source });
  else if (!answer.ok) setRegistryLoad('failed');
  else setRegistryLoad('ready');
  return true;
}

// `source` is the registry copy's provenance ('live' or 'cache'), forwarded to
// the one archive-projection owner. The Phase-1 IndexedDB first paint passes
// 'cache' so it cannot erase an archive a stamped `/api/metrics` answer already
// displayed; every network answer (initial load, refreshModelList, reconnect)
// is 'live' and keeps the documented registry-owns-the-flag behaviour.
export function applyProvidersData(providers, { source = 'live' } = {}) {
  if (providers) setRegistryLoad('ready');
  const oldMap = state._modelMap;
  state.providerOrder = Object.keys(providers || {}).sort((a, b) => a.localeCompare(b));
  state.providerUrls = {};
  state.providerLogos = {};
  state.providerTitles = {};
  state.models = [];
  state._modelMap = {};
  if (providers) for (const name of state.providerOrder) {
    const p = providers[name];
    state.providerUrls[name] = p.api_url;
    state.providerLogos[name] = p.logo;
    state.providerTitles[name] = p.title;
    if (p.models) for (const m of p.models) {
      const old = oldMap?.[m.id];
      if (old) for (const k of Object.keys(old)) { if (!_BASE_MODEL_KEYS.has(k) && !_REFRESHED_MODEL_KEYS.has(k) && m[k] === undefined) m[k] = old[k]; }
      state.models.push(m);
      state._modelMap[m.id] = m;
    }
  }
  state.models.sort((a, b) => a.name.localeCompare(b.name));
  // A manual archive reaches the page here (`config_updated` -> refreshModelList)
  // with no `archive` event and no replacement summary, so the registry's flag is
  // projected exactly like the socket's before anything renders.
  adoptRegistryArchives({ source });
  // One owner for "the client mirrors the configured registry": every per-model
  // or per-provider cache must drop entries the registry no longer has, or a
  // model removed by a config change keeps its metrics/caps for the session.
  _pruneToRegistry(new Set(state.models.map(m => m.id)), new Set(state.providerOrder));
  invalidateFilterCache(); // names/provider/model_id may have changed → drop search haystacks
  recalcCounts();
  updateStatusLegend();
  // The fleet live region reads the membership and counts this function owns.
  // Repaint only after models and counts are rebuilt: `setRegistryLoad('ready')`
  // above runs before the old registry is cleared, so a repaint there would
  // still print the old fleet (the empty/non-empty reload defect).
  updateFleetSummary();
}

function _pruneToRegistry(modelKeys, providerNames) {
  for (const k of Object.keys(state.metrics)) {
    if (!modelKeys.has(k)) delete state.metrics[k];
  }
  // The ordering watermark is keyed by the same membership: a removed model
  // that returns later is a new entry and must not inherit an old stamp.
  for (const k of Object.keys(state._serverStamp || {})) {
    if (!modelKeys.has(k)) delete state._serverStamp[k];
  }
  if (state._modelCaps) {
    for (const k of Object.keys(state._modelCaps)) {
      if (!modelKeys.has(k)) delete state._modelCaps[k];
    }
  }
  for (const p of [...state.fetchedProviders]) {
    if (!providerNames.has(p)) state.fetchedProviders.delete(p);
  }
  for (const p of Object.keys(state._providerDataAt)) {
    if (!providerNames.has(p)) delete state._providerDataAt[p];
  }
  // Provider summaries are keyed by the same provider names as the registry;
  // a removed provider's summary has no section and no reader, but it must not
  // outlive its registry entry.
  for (const p of Object.keys(state.providerSummaries)) {
    if (!providerNames.has(p)) delete state.providerSummaries[p];
  }
  // The ownership marker follows the summary it describes: a provider removed
  // and later re-added must derive from its own registry, not inherit a
  // "server sent this" fact about a payload that no longer applies.
  for (const p of [...state._serverProviderSummaries]) {
    if (!state.providerSummaries[p]) state._serverProviderSummaries.delete(p);
  }
}

export function mergeModelInfo(caps, { seq = null } = {}) {
  if (!caps) return false;
  if (!_answerOwns(seq, state._capsAppliedSeq)) return false;
  if (seq != null) state._capsAppliedSeq = seq;
  if (!state._modelCaps) state._modelCaps = {};
  Object.assign(state._modelCaps, caps);
  for (const [mk, fields] of Object.entries(caps)) {
    const existing = state._modelMap[mk];
    if (existing) Object.assign(existing, fields);
  }
  // Spec fields (context_window, param_count, capabilities) may have changed,
  // so a previously filtered-out card could now match (or vice-versa).
  applyFilter();
  return true;
}

export function modelKeys() {
  return new Set(state.models.map(m => m.id));
}

export async function refreshModelList({ rebuild = true } = {}) {
  const registrySeq = beginRegistryRefresh();
  const capsSeq = beginCapsRefresh();
  try {
  const [registry, caps] = await Promise.all([
    fetchProviders(null),
    fetchModelInfoCapabilities(),
  ]);
  // The load fact is written where the answer is known, exactly like the initial
  // load: a later failure must arm the 15 s retry (app.js gates on it) or the
  // page keeps the old registry silently for the session, while a 304 proves the
  // rendered copy is current and must never be recorded as a failure. The fleet
  // live region follows the load fact here because no metrics body is guaranteed
  // to schedule a summary repaint on either path. A newer refresh that already
  // answered owns all of it; this captured answer must not revert it (ADJ-1).
  if (!acceptRegistryAnswer(registry, registrySeq)) return null;
  if (!registry.ok) { updateFleetSummary(); return null; }
  // A 304 revalidates only the registry. `/api/model-info` is its own
  // conditional GET, so a config reload can leave the provider list unchanged
  // while capability/context fields did change; applying that answer here
  // keeps the changed path's single merge from being the only one.
  if (caps) mergeModelInfo(caps, { seq: capsSeq });
  if (registry.unchanged) { updateFleetSummary(); return null; }
  const providers = registry.providers;
  if (!providers) return null;
  if (rebuild) buildProviderSections();
  return providers;
  } catch (e) {
    logError(logTag('DOM', '←', 'Error', 'ModelList'), e);
    if (acceptRegistryAnswer(REGISTRY_FAILED, registrySeq)) updateFleetSummary();
    return null;
  }
}

// Another tab's provider choice is the newer preference. Repaint from the same
// storage owner local toggles use, so the section and its aria-expanded control
// cannot keep a stale state. The listener only reads and repaints: a storage
// event is never delivered to the document that wrote the key, so it cannot
// echo a write back into a loop.
if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('storage', (e) => {
    if (!e || e.key !== LS.COLLAPSED) return;
    _collapsedSession = null;
    applyProviderCollapse();
  });
}
