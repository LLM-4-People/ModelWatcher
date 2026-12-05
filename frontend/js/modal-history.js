// Modal history table: sortable columns, day separators, load-more pagination,
// and mobile accordion view. Benchmark and health tabs share rendering but
// use different column sets (BENCH_COLS vs HEALTH_COLS).
import { esc, plainText, setHTML, logError, logWarn, logTag, withPreservedFocus, _localDateISO, isRendered } from './utils.js';
import { LS, storageGet } from './state.js';
import { tpsColor, ttftColor, stallColor, p99ItlColor, tailColor, batchingColor, fmtLatency, fmtLatencyCompact, fmtTps, fmtTail, fmtBatching, fmtMsCompact, fmtClock, STATUS_TEXT, recordErrorText, degradedDescHTML, metricLabel } from './format.js';
import { registerTip } from './tooltips.js';
import { fetchHistory, HISTORY_PAGE_SIZE } from './api.js';
import {
  rowIdentity as _rowIdentity, historyRowIdentity as _historyRowIdentity,
  sameHistoryRow, adoptRowId, compareRows, sortComparator, insertHistoryRow,
  appendHistoryRows, mergeLiveRows, uncommittedRows, capHistoryRows,
} from './history-rows.js';
import { _updateHistRangeLabel, getHistSince, getHistUntil, histWindowTag, setHistFetchStatus, setHistWindowResetFn, setHistFocusHandoffFn, setOpenModelKey as _setOpenModelKey } from './modal-ranges.js';

export { _rowIdentity, _historyRowIdentity, sameHistoryRow as _sameHistoryRow };

let _sortCol = 'time';
let _sortDir = 'desc';
// The sort that produced each cached array. A tab switch or a column hide resets
// the requested sort without refetching, so the rows can still be in the server
// order of the previous sort while the header claims time/desc.
let _rowsSort = { benchmark: null, health: null };
// The window each cached page (and its load-more cursor) was fetched under. The
// tag is owned by the range module (`histWindowTag`: resolved range key plus the
// absolute since/until pair), so "same window" cannot be re-derived here from a
// label or a timestamp. A tab's payload is only usable while this matches the
// current window; a range change resets both tags through the range owner.
let _rowsWindow = { benchmark: null, health: null };
let _benchmarkHistory = [];
let _healthTableRows = null;
let _hasMoreBenchmark = false;
let _hasMoreHealth = false;
let _loadingMore = false;
// A failed next page keeps the loaded rows and the cursor, and is the only
// state that paints the load-more error/Retry. It is cleared by the next
// successful page, a new first page, a tab/range change, or a new open.
let _loadMoreFailed = false;
// The rows each tab got from server pages. The live-row cap is derived from this
// baseline, so a live prepend can never evict a page the reader deliberately
// loaded. One page of live rows sits above the baseline before the oldest live
// row is trimmed. `_pageRowIds` is the provenance set behind that count: it is
// replaced on a first page, extended on Load more, and never joined by a live
// row.
let _loadedBaseline = { benchmark: 0, health: 0 };
let _pageRowIds = { benchmark: new Set(), health: new Set() };
// The cursor row of a next page that is in flight. Trimming must keep it until
// the page lands: the server cursor is strictly older than that row, so a
// discarded cursor can never be returned and the loaded sequence would gap.
let _pinnedCursor = { benchmark: null, health: null };
// The first page currently allowed to publish and the live rows that arrived
// while it was in flight. The buffer is keyed by the request's model, window and
// sort; only a record that belongs to that exact request may join it. The page
// owns the order, not the truth: the buffer is merged after the assignment.
let _firstPage = null;
let _liveBuffer = [];
const _LIVE_ROW_BUFFER = HISTORY_PAGE_SIZE;
let _loadMoreObserver = null;
let _historyTab = 'benchmark';
let _theadRO = null;
const _collapsedDays = new Set();
// Mobile accordion expansion is a render input, not DOM state: a live result
// re-renders the accordion and used to collapse every open row. Keys are the
// same identity `data-focus-key` uses (`row_id`, else the row's measurement
// identity), and the set is cleared per open/close so a fresh modal starts
// collapsed.
const _expandedRows = new Set();
let _openModelKey = null;

// One identity for a history row, derived only from the row itself. The
// timestamp is the full-precision ISO value (or the epoch when a legacy row has
// no timestamp); request_id discriminates rows sharing a timestamp; retry_attempt
// and test_type discriminate retries. request_id/test_type are URI-encoded so a
// provider-supplied separator cannot merge two identities, and the result is
// attribute-safe (no quotes, spaces, or newlines). No counter, row position, or
// page participates.
//
// Identity, same-row dedupe and order live in history-rows.js so the cursor and
// merge rules are executable without the DOM; this module re-exports the two
// names its other consumers and contracts use.

export function setOpenModelKey(key) { _openModelKey = key; _setOpenModelKey(key); }

export function _sortIndicator(sort) {
  if (sort !== _sortCol) return '\u21c5';
  return _sortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function _okTdCls(h) {
  if (h.retry_attempt) return STATUS_TEXT.degraded;
  if (h.degraded) return STATUS_TEXT.degraded;
  return h.success ? STATUS_TEXT.online : STATUS_TEXT.error;
}

function _okCell(h) {
  if (h.retry_attempt) return _okTipCell(h, `\u21bb ${h.retry_attempt}/${h.retry_total || '?'}`, esc(recordErrorText(h) || 'Retry'), true);
  if (h.degraded) return _okTipCell(h, '\u26a0', degradedDescHTML(h), true);
  if (h.success) return '\u2713';
  return _okTipCell(h, '\u2717', esc(recordErrorText(h) || 'Failed'), true);
}

function _okTipCell(h, symbol, tipContent, copyable) {
  const id = `ok-${_rowIdentity(h)}`;
  const rid = h.request_id ? `<br><span class="text-text-muted">req: ${esc(h.request_id)}</span>` : '';
  const full = tipContent + rid;
  registerTip(id, full);
  const copyAttr = copyable ? ' data-copy-tip' : '';
  // A read-only status icon is not a tab stop. The reason travels as the cell's
  // text alternative instead, so assistive tech gets it without a focus stop
  // whose only content was a tooltip.
  return `<span data-tip-id="${esc(id)}" role="img" aria-label="${esc(plainText(full))}"${copyAttr}>${symbol}</span>`;
}

// The mobile summary is a value grid: the column headers exist only on the
// table surface, so each summary value carries its own label in a visually
// hidden span. The OK glyph alone gave the row an accessible name of
// "04:46 592.3ms 193.3t/s 0 ✓"; the state is now spelled out and the visible
// glyph is hidden from assistive tech so it is not announced twice.
function _okAccState(h) {
  if (h.retry_attempt) return `retry ${h.retry_attempt}/${h.retry_total || '?'}`;
  if (h.degraded) return 'degraded';
  return h.success ? '\u2713' : 'failed';
}

function _accMessageHTML(h) {
  const rid = h.request_id ? `<div class="mt-0.5 text-text-muted">req: ${esc(h.request_id)}</div>` : '';
  if (h.retry_attempt) {
    const msg = esc(recordErrorText(h) || 'Retry');
    return `<div class="mt-1 text-status-degraded">${msg}</div>${rid}`;
  }
  if (h.degraded) {
    return `<div class="mt-1 text-status-degraded">\u26a0 ${degradedDescHTML(h)}</div>${rid}`;
  }
  if (!h.success) {
    const msg = esc(recordErrorText(h) || 'Failed');
    return `<div class="mt-1 text-status-error">\u2717 ${msg}</div>${rid}`;
  }
  return '';
}

export const BENCH_COLS = [
  {
    id: 'time', label: 'Time', sort: 'time', field: 'ts_epoch',
    tdCls: () => 'text-text-muted',
    cell(h) { return h.timestamp ? fmtClock(h.timestamp) : '--'; },
  },
  {
    id: 'ttft', metric: 'ttft', sort: 'ttft', field: 'ttft_ms', tip: 'ttft',
    tdCls: h => ttftColor(h.ttft_ms),
    cell(h) { return fmtLatency(h.ttft_ms); },
    summaryCell(h) { return fmtLatencyCompact(h.ttft_ms); },
    summaryLabel(h) { return fmtLatency(h.ttft_ms); },
  },
  {
    id: 'tps', metric: 'tps', sort: 'tps', field: 'tps', tip: 'tps',
    tdCls: h => tpsColor(h.tps),
    cell(h) { return fmtTps(h.tps); },
  },
  {
    id: 'stalls', metric: 'stall_count', sort: 'stalls', field: 'stall_count', tip: 'stall',
    tdCls: h => stallColor(h.stall_count),
    cell(h) { return h.stall_count != null ? h.stall_count : '--'; },
  },
  {
    id: 'p99', metric: 'raw_p99_itl_ms', sort: 'p99', field: 'raw_p99_itl_ms', tier2: true, tip: 'p99Itl',
    tdCls: h => p99ItlColor(h.raw_p99_itl_ms),
    cell(h) { return h.raw_p99_itl_ms != null ? fmtLatency(h.raw_p99_itl_ms) : '--'; },
  },
  {
    id: 'batch', metric: 'chunk_token_ratio', sort: 'batch', field: 'chunk_token_ratio', tier2: true, tip: 'batching',
    tdCls: h => batchingColor(h.chunk_token_ratio),
    cell(h) { return fmtBatching(h.chunk_token_ratio); },
  },
  {
    id: 'tail', metric: 'effective_itl_tail_ratio', sort: 'tail', field: 'effective_itl_tail_ratio', tier2: true, tip: 'itlTailRatio',
    tdCls: h => tailColor(h.effective_itl_tail_ratio),
    cell(h) { return h.effective_itl_tail_ratio != null ? fmtTail(h.effective_itl_tail_ratio) : '--'; },
  },

  {
    id: 'jitter', metric: 'network_jitter_ms', tier2: true, tip: 'networkJitter',
    cell(h) { return h.network_jitter_ms != null ? fmtMsCompact(h.network_jitter_ms) : '--'; },
  },

  {
    id: 'ok', label: 'OK', tip: 'ok',
    tdCls: _okTdCls,
    cell: _okCell,
  },

];

export const HEALTH_COLS = [
  {
    id: 'time', label: 'Time', sort: 'time', field: 'ts_epoch',
    tdCls: () => 'text-text-muted',
    cell(h) { return h.timestamp ? fmtClock(h.timestamp) : '--'; },
  },
  {
    id: 'ttft', metric: 'ttft', sort: 'ttft', field: 'ttft_ms', tip: 'ttft',
    tdCls: h => ttftColor(h.ttft_ms),
    cell(h) { return fmtLatency(h.ttft_ms); },
    summaryCell(h) { return fmtLatencyCompact(h.ttft_ms); },
    summaryLabel(h) { return fmtLatency(h.ttft_ms); },
  },
  {
    id: 'ok', label: 'OK', tip: 'ok',
    tdCls: _okTdCls,
    cell: _okCell,
  },
];

// Sort id -> record field, derived from the column owner (no second list).
const _SORT_FIELDS = new Map(
  [...BENCH_COLS, ...HEALTH_COLS].filter(c => c.sort).map(c => [c.sort, c.field]),
);

const _BENCH_ACC_SUMMARY = new Set(BENCH_COLS.filter(c => !c.tier2).map(c => c.id));
const _BENCH_ACC_DETAIL = BENCH_COLS.filter(c => c.tier2);
const _HEALTH_ACC_SUMMARY = new Set(HEALTH_COLS.filter(c => !c.tier2).map(c => c.id));
const _HEALTH_ACC_DETAIL = HEALTH_COLS.filter(c => c.tier2);

function _tier2VisibleNow() {
  if (_historyTab === 'health') return true;
  if (_tier2Session !== null) return _tier2Session;
  return storageGet(LS.TABLE_COLS) === '1';
}
function _colsFor(tab, showTier2) {
  const cols = tab === 'health' ? HEALTH_COLS : BENCH_COLS;
  return showTier2 ? cols : cols.filter(c => !c.tier2);
}

// A sort column is only meaningful while it is an active (visible) column of
// the current tab. `time` is always active.
function _sortIsActive(showTier2) {
  if (_sortCol === 'time') return true;
  return _colsFor(_historyTab, showTier2).some(c => c.sort === _sortCol);
}

// Column-visibility owner: the "+ Columns" toggle only writes localStorage, so
// the transition is observed here (the single place that decides tier-2
// visibility). Hiding the sorted tier-2 column must drop the sort to time/desc,
// otherwise requests keep `sort=-p99` and _loadMoreHTML() suppresses pagination.
let _tier2Visible = null;
export function _showTier2() {
  const visible = _tier2VisibleNow();
  if (_tier2Visible !== null && _tier2Visible !== visible && !_sortIsActive(visible)) {
    _sortCol = 'time';
    _sortDir = 'desc';
  }
  _tier2Visible = visible;
  return visible;
}

// A failed preference write still has to drive this session's view. The
// override is set only by the control owner after storageSet returned false,
// cleared by the next successful write, and cleared when another tab's write
// arrives so a stale local failure cannot hide the external choice.
let _tier2Session = null;
export function setTier2Session(show) { _tier2Session = !!show; }
export function clearTier2Session() { _tier2Session = null; }

// One painter for the + Columns control, derived from the same effective
// visibility fact the table uses. The initial build, the click handler, the tab
// handoff and a cross-tab storage event all call this, so class/aria-pressed
// cannot describe a different state than the rendered columns.
export function paintTableColsControl() {
  const btn = document.getElementById('toggle-cols');
  if (!btn) return null;
  const show = _showTier2();
  btn.classList.toggle('active', show);
  btn.setAttribute('aria-pressed', String(show));
  return show;
}

function _activeCols() {
  return _colsFor(_historyTab, _showTier2());
}
function _colSpan() { return _activeCols().length; }

// Column headers are metric labels: one owner (backend/state.py METRIC_LABELS
// via /api/config). "Time" and "OK" are structural headers, not metrics.
function _colLabel(c) { return c.metric ? metricLabel(c.metric) : c.label; }

function _hdrHTML(c) {
  const cls = [];
  const label = _colLabel(c);
  if (c.sort) cls.push('sortable');
  if (c.tip) cls.push('tip-label');
  if (c.sort) {
    // A real focus target: the native button gives Enter/Space activation for
    // free and keeps one tab stop per sortable column. `aria-sort` lives on the
    // header cell (that is where assistive tech reads it).
    const tip = c.tip ? ` data-tip="${c.tip}"` : '';
    const indicator = `<span class="sort-ind" aria-hidden="true">${_sortIndicator(c.sort)}</span>`;
    return `<th scope="col" class="${cls.join(' ')}" data-sort="${c.sort}" data-sort-label="${label.replace(/\u00a0/g, ' ')}" aria-sort="none"><button type="button" class="hist-sort-btn" data-focus-key="sort:${c.sort}"${tip}>${label}${indicator}</button></th>`;
  }
  // The header text is its own name; the tooltip is an enhancement, not a
  // reason to add a second tab stop beside the sortable columns' buttons.
  const tipAttr = c.tip ? ` data-tip="${c.tip}"` : '';
  return `<th scope="col" class="${cls.join(' ')}"${tipAttr}>${label}</th>`;
}

function _cellHTML(c, h) {
  const cls = [];
  if (c.id !== 'ok') cls.push('font-mono');
  const dyn = c.tdCls ? c.tdCls(h) : '';
  if (dyn) cls.push(dyn);
  return `<td class="${cls.join(' ')}">${c.cell(h)}</td>`;
}

// The table's accessible name follows the active tab. It is a caption, not an
// `aria-label` on `#history-grid`: this owner renders the headers on every tab
// switch and page append, so the name cannot go stale, while the modal's
// visible "History" label stays the only printed one. `visually-hidden` keeps
// the caption out of the layout.
function _captionHTML() {
  return `<caption class="visually-hidden">${_historyTab === 'health' ? 'Health' : 'Benchmark'} history</caption>`;
}

export function _headerHTML() {
  const cols = _activeCols();
  return `${_captionHTML()}<thead><tr>${cols.map(_hdrHTML).join('')}</tr></thead>`;
}

function _dayLabel(ts) {
  const d = new Date(ts);
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const yesterday = new Date(today); yesterday.setDate(yesterday.getDate() - 1);
  const rowDay = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  if (rowDay.getTime() === today.getTime()) return 'Today';
  if (rowDay.getTime() === yesterday.getTime()) return 'Yesterday';
  return d.toLocaleDateString([], { month: 'short', day: 'numeric' });
}

function _rowDayKey(ts) {
  const d = new Date(ts);
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
}

export function _historyRowsHTML(history) {
  let prevDay = '';
  const parts = [];
  const cols = _activeCols();
  const span = _colSpan();
  for (const h of history) {
    const dayKey = h.timestamp ? _rowDayKey(h.timestamp) : '';
    if (dayKey && dayKey !== prevDay) {
      prevDay = dayKey;
      const iso = _localDateISO(h.timestamp);
      parts.push(`<tr class="hist-day" data-date="${esc(iso)}"><td colspan="${span}"><button type="button" class="hist-day-inner" data-day-toggle data-focus-key="day:table:${esc(iso)}" aria-expanded="true"><span class="day-label">${_dayLabel(h.timestamp)}</span><span class="day-chevron" aria-hidden="true">▸</span></button></td></tr>`);
    }
    let rowCls = '';
    if (h.retry_attempt) { rowCls = 'row-retry'; }
    else if (h.degraded) { rowCls = 'row-degraded'; }
    else if (!h.success) { rowCls = 'row-error'; }
    // The row identity is also the scroll anchor: a live prepend inserts above
    // the reader, so the renderer re-anchors to the first visible row instead of
    // restoring a numeric offset that now names a different row.
    parts.push(`<tr${rowCls ? ` class="${rowCls}"` : ''} data-history-key="${esc(_historyRowIdentity(h))}">${cols.map(c => _cellHTML(c, h)).join('')}</tr>`);
  }
  return parts.join('');
}

export function _accordionItems(history) {
  let prevDay = '';
  const isHealth = _historyTab === 'health';
  const cols = _activeCols();
  const accSummary = isHealth ? _HEALTH_ACC_SUMMARY : _BENCH_ACC_SUMMARY;
  const accDetail = isHealth ? _HEALTH_ACC_DETAIL : _BENCH_ACC_DETAIL;
  return history.map(h => {
    let html = '';
    const dayKey = h.timestamp ? _rowDayKey(h.timestamp) : '';
    if (dayKey && dayKey !== prevDay) {
      prevDay = dayKey;
      html += `<button type="button" class="day-sep-acc" data-date="${esc(_localDateISO(h.timestamp))}" data-day-toggle data-focus-key="day:acc:${esc(_localDateISO(h.timestamp))}" aria-expanded="true"><span class="day-chevron" aria-hidden="true">▸</span>${_dayLabel(h.timestamp)}</button>`;
    }
    const borderCls = h.retry_attempt ? 'border-l-2 border-l-status-degraded border-border-default' : h.degraded ? 'border-l-2 border-l-status-degraded border-border-default' : !h.success ? 'border-l-2 border-l-status-error border-border-default' : 'border-border-default';
    const detailHTML = accDetail.map(c => {
      const val = c.cell(h);
      if (!val && c.id === 'error') return '';
      const dyn = c.tdCls ? c.tdCls(h) : '';
      const cls = dyn ? ` ${dyn}` : '';
      const label = _colLabel(c).replace(/\u00a0/g, ' ');
      return `<div>${label} <span class="font-mono${cls}">${val}</span></div>`;
    }).join('');
    const msgHTML = _accMessageHTML(h);
    const _ACC_COL_WEIGHTS = { time: 1.2, ttft: 1.4, tps: 1.6, stalls: 0.9, p99: 1.3, batch: 1.1, tail: 1.1, jitter: 1.1, ok: 0.7 };
    const _stripHtml = s => typeof s === 'string' ? s.replace(/<[^>]+>/g, '') : String(s ?? '');
    const summaryColDefs = cols.filter(c => accSummary.has(c.id));
    const weights = summaryColDefs.map(c => _ACC_COL_WEIGHTS[c.id] || 1);
    // The weights are the wide-row proportions, but every `fr` track has an
    // `auto` minimum unless it says otherwise. At 200 % text the five tracks'
    // min-content width exceeded the accordion and the whole modal body grew
    // horizontally (TPS/Stalls/OK were clipped with no detail panel to recover
    // them). `minmax(0, …fr)` is the grid equivalent of `min-width: 0`; the
    // compact container queries below then reflow the same values over two or
    // three lines when the text is too large for five tracks.
    const gridCols = `--acc-cols:${weights.map(w => `minmax(0, ${w}fr)`).join(' ')}`;
    const summaryCols = summaryColDefs.map(c => {
      const dyn = c.tdCls ? c.tdCls(h) : '';
      const cls = ['font-mono', dyn].filter(Boolean).join(' ');
      const label = _colLabel(c).replace(/\u00a0/g, ' ');
      const summaryValue = c.summaryCell ? c.summaryCell(h) : c.cell(h);
      const exactValue = c.summaryLabel ? c.summaryLabel(h) : summaryValue;
      const value = _stripHtml(summaryValue);
      const spoken = _stripHtml(exactValue);
      const content = c.id === 'ok'
        ? `<span class="visually-hidden">${esc(label)}: ${_okAccState(h)}</span><span aria-hidden="true">${value}</span>`
        : `<span class="visually-hidden">${esc(label)}: ${esc(spoken)}</span><span aria-hidden="true">${value}</span>`;
      return `<span class="${cls}">${content}</span>`;
    }).join('');
    const hasDetail = msgHTML.length > 0 || detailHTML.length > 0;
    const rowKey = _historyRowIdentity(h);
    const expanded = hasDetail && _expandedRows.has(rowKey);
    const chevron = hasDetail ? `<svg class="w-3 h-3 text-text-faint transition-transform${expanded ? ' rotate-180' : ''}" viewBox="0 0 20 20" fill="currentColor"><path fill-rule="evenodd" d="M5.23 7.21a.75.75 0 011.06.02L10 11.168l3.71-3.938a.75.75 0 111.08 1.04l-4.25 4.5a.75.75 0 01-1.08 0l-4.25-4.5a.75.75 0 01.02-1.06z" clip-rule="evenodd"/></svg>` : '';
    // Only a row with something to reveal is a control. A clean health success
    // has no detail (`_HEALTH_ACC_DETAIL` is the benchmark tier-2 columns and
    // the message is empty), and the old markup still emitted a focusable
    // <button> with no data-acc-toggle, no aria-expanded and an always-hidden
    // panel: a dead focus stop announced as a button. Without detail the row
    // keeps the same layout as a plain element — no button semantics, no
    // focus key, no tab stop.
    const summaryTag = hasDetail ? 'button' : 'div';
    const summaryAttrs = hasDetail
      ? ` type="button" data-focus-key="row:acc:${esc(rowKey)}" data-acc-toggle data-acc-key="${esc(rowKey)}" aria-expanded="${expanded}"`
      : '';
    return html + `
    <div class="acc-item ${borderCls}" data-acc-row data-acc-row-key="${esc(rowKey)}">
      <${summaryTag}${summaryAttrs} class="w-full flex items-center justify-between px-2 py-2 text-left">
        <div class="acc-summary ${isHealth ? 'acc-summary-health' : 'acc-summary-bench'} grid items-center text-xs" style="${gridCols};flex:1;min-width:0">
          ${summaryCols}
        </div>
        ${chevron}
      </${summaryTag}>
      ${hasDetail ? `<div class="${expanded ? 'px-2 pb-2 text-[11px]' : 'hidden px-2 pb-2 text-[11px]'}" data-acc-detail>
        ${detailHTML ? `<div class="grid grid-cols-2 gap-x-4 gap-y-1">${detailHTML}</div>` : ''}
        ${msgHTML}
      </div>` : ''}
    </div>`;
  }).join('');
}

export function _bindDaySepClicks() {
  document.querySelectorAll('.hist-day, .day-sep-acc').forEach(el => {
    el.addEventListener('click', () => _toggleDayCollapse(el));
  });
}

function _toggleDayCollapse(dayEl) {
  const date = dayEl.dataset.date;
  let collapsed;
  if (date) {
    if (_collapsedDays.has(date)) { _collapsedDays.delete(date); collapsed = false; }
    else { _collapsedDays.add(date); collapsed = true; }
  } else {
    collapsed = dayEl.classList.toggle('day-collapsed');
  }
  dayEl.classList.toggle('day-collapsed', collapsed);
  const toggle = (typeof dayEl.matches === 'function' && dayEl.matches('[data-day-toggle]'))
    ? dayEl
    : dayEl.querySelector('[data-day-toggle]');
  if (toggle) toggle.setAttribute('aria-expanded', String(!collapsed));
  const chevron = dayEl.querySelector('.day-chevron');
  if (chevron) chevron.textContent = collapsed ? '▾' : '▸';
  const isAcc = dayEl.classList.contains('day-sep-acc');
  const dayEnd = isAcc ? 'day-sep-acc' : 'hist-day';
  let sibling = dayEl.nextElementSibling;
  while (sibling && !sibling.classList.contains(dayEnd)) {
    if (!sibling.classList.contains('load-more-row'))
      sibling.classList.toggle('day-row-hidden', collapsed);
    sibling = sibling.nextElementSibling;
  }
  _reobserveLoadMore();
}

export function _reobserveLoadMore() {
  if (!_loadMoreObserver) return;
  const sentinel = document.querySelector('#history-grid .load-more-row');
  if (sentinel) {
    _loadMoreObserver.disconnect();
    _loadMoreObserver.observe(sentinel);
  }
}

function _restoreCollapsedDays() {
  if (!_collapsedDays.size) return;
  document.querySelectorAll('.hist-day, .day-sep-acc').forEach(el => {
    const date = el.dataset.date;
    if (!date || !_collapsedDays.has(date)) return;
    el.classList.add('day-collapsed');
    const toggle = (typeof el.matches === 'function' && el.matches('[data-day-toggle]'))
      ? el
      : el.querySelector('[data-day-toggle]');
    if (toggle) toggle.setAttribute('aria-expanded', 'false');
    const chevron = el.querySelector('.day-chevron');
    if (chevron) chevron.textContent = '▾';
    const isAcc = el.classList.contains('day-sep-acc');
    const dayEnd = isAcc ? 'day-sep-acc' : 'hist-day';
    let sibling = el.nextElementSibling;
    while (sibling && !sibling.classList.contains(dayEnd)) {
      if (!sibling.classList.contains('load-more-row'))
        sibling.classList.add('day-row-hidden');
      sibling = sibling.nextElementSibling;
    }
  });
}

export function _measureTheadHeight() {
  const th = document.querySelector('.hist-table thead');
  if (!th) return;
  if (_theadRO) { _theadRO.disconnect(); _theadRO = null; }
  const ms = document.getElementById('modal-scroll');
  if (!ms) return;
  _theadRO = new ResizeObserver(entries => {
    if (!ms.isConnected) return;
    const h = entries[0]?.contentBoxSize?.[0]?.blockSize ?? entries[0]?.contentRect?.height;
    if (h != null) ms.style.setProperty('--thead-h', h + 'px');
  });
  _theadRO.observe(th);
}

export function _sortParam() {
  const prefix = _sortDir === 'desc' ? '-' : '';
  return `${prefix}${_sortCol}`;
}

// Owner of "are the cached rows in the order the header and the pagination
// assume?". A tab switch or a column hide resets the requested sort to time/desc
// without refetching, leaving rows in the previous sort's server order. Returns
// true when the caller must refetch; a complete page (has_more false) is re-sorted
// locally, an incomplete one is not, because the next cursor must be a row the
// server placed last for THIS sort.
export function _syncHistoryOrder(tab = _historyTab) {
  _showTier2();  // may reset a sort whose tier-2 column was just hidden
  // A first page captured for another sort has no authority over this order.
  // Supersede it here, before comparing the cached sort: the caller's refetch
  // (or the storage listener's) then cannot race a response that would install
  // rows the header no longer names. The seq bump rejects the stale answer even
  // if a caller only repaints. Live rows buffered for it stay in the buffer: the
  // replacing first page owns their disposition and merges them after install.
  const firstPage = _firstPage;
  if (firstPage && firstPage.tab === tab && firstPage.sort !== _sortParam()) {
    _firstPage = null;
    _histSeq++;
    return true;
  }
  // A cached payload belongs to the window it was fetched under. The range owner
  // invalidates both tabs on a range change, and this check is the reader's own
  // proof: a payload from another window is a cache miss even when its sort
  // happens to match, so it can never be rendered under the new label.
  if (_rowsWindow[tab] !== histWindowTag()) return true;
  const wanted = _sortParam();
  if (_rowsSort[tab] === wanted) return false;
  const hasMore = tab === 'health' ? _hasMoreHealth : _hasMoreBenchmark;
  if (hasMore) return true;
  const field = _SORT_FIELDS.get(_sortCol);
  if (!field) return true;
  const rows = tab === 'health' ? (_healthTableRows || []) : _benchmarkHistory;
  rows.sort(compareRows(field, _sortDir === 'desc' ? -1 : 1));
  _rowsSort[tab] = wanted;
  return false;
}

export function _activeHistory() {
  return _historyTab === 'health' ? (_healthTableRows || []) : _benchmarkHistory;
}

// One answer for "can the cached cursor request the next page?". The table's
// painted pagination (`_loadMoreHTML`) and the click (`_loadMoreHistory`) used
// to derive this independently, so a failure/sort mismatch could paint a Load
// more button whose handler then rejected the same cursor. A cursor is usable
// only for a time/desc walk over a page fetched for the current window and
// ordered by the active sort; any other state has no cursor to send.
export function _historyCursorUsable(tab = _historyTab) {
  if (_sortParam() !== '-time') return false;
  if (!(tab === 'health' ? _hasMoreHealth : _hasMoreBenchmark)) return false;
  if (_rowsWindow[tab] !== histWindowTag()) return false;
  return _rowsSort[tab] === _sortParam();
}

export function getHistoryTab() { return _historyTab; }

// Tab-switch owner for the sort rule: a tab switch always restarts at
// time/desc (the previous tab's column may not exist here) and invalidates any
// in-flight page so a stale response cannot land in the new tab. The cached rows
// keep the sort that produced them in `_rowsSort`; the caller asks
// `_syncHistoryOrder()` whether it must refetch before rendering them.
export function _setHistoryTab(tab) {
  _historyTab = tab;
  _sortCol = 'time';
  _sortDir = 'desc';
  _histSeq++;
  _loadingMore = false;
  _loadMoreFailed = false;
  // The previous tab's first page (and any live rows buffered for it) is
  // superseded by the seq bump; the caller either reuses this tab's cache or
  // starts its own first page.
  _firstPage = null;
  _liveBuffer = [];
  // The empty note describes the active tab's request. A cached tab renders its
  // rows without a new request, so it must not inherit the other tab's failure.
  setHistFetchStatus('idle');
  // The active tab owns the caption, columns and rows immediately; the request
  // only fills or replaces them. Without this paint the previous tab's table
  // stayed on screen for the whole pending window and forever on a failure, so
  // the active pill and the visible data described different tabs.
  _renderSortedData(false);
}
export function getBenchmarkHistory() { return _benchmarkHistory; }
export function getHealthTableRows() { return _healthTableRows; }

// The final Load more page removes the focused control itself, so the key lookup
// finds nothing and focus would fall to <body> while the dialog is still open.
// The survivor is surface-local: an accordion control stays in the accordion (the
// last remaining row or the active history tab), a table control goes to the
// table's Time header only while the table is rendered. At <640 px the table is
// `display:none`, so focusing its header is a no-op; that surface's survivor is
// the active tab instead. Every candidate is checked for a box before it is
// returned: a connected-but-hidden control cannot accept focus.
function _renderedFocusTarget(el) {
  return isRendered(el) ? el : null;
}

function _historyTabControl(root) {
  if (!root || typeof root.querySelector !== 'function') return null;
  return _renderedFocusTarget(root.querySelector(`#hist-tab-${_historyTab}`))
    || _renderedFocusTarget(root.querySelector('#hist-tab-benchmark, #hist-tab-health'));
}

// One answer for "which history surface is on screen?" and the identity of its
// rows. The table wins when it has boxes (desktop); otherwise the accordion is
// the visible surface (mobile, where the table's wrapper is display:none).
// Anchor capture/restore and the focus survivor both call this, so they cannot
// disagree about the surface or about which row/day identity it prints.
function _hasBox(el) {
  return !!el && typeof el.getClientRects === 'function' && el.getClientRects().length > 0;
}

function _visibleHistorySurface(root) {
  if (!root || typeof root.querySelector !== 'function') return null;
  const table = root.querySelector('#history-grid');
  if (_hasBox(table)) return { name: 'table', prefix: 'table', root: table };
  const accordion = root.querySelector('#history-accordion');
  if (_hasBox(accordion)) return { name: 'accordion', prefix: 'acc', root: accordion };
  return null;
}

function _historySurfaceRows(surface) {
  if (!surface || !surface.root || typeof surface.root.querySelectorAll !== 'function') return [];
  if (surface.name === 'table') {
    const rows = [];
    for (const el of surface.root.querySelectorAll('tbody tr:not(.load-more-row)')) {
      if (el.classList?.contains('hist-day')) {
        if (el.dataset?.date) rows.push({ el, key: `day:${surface.prefix}:${el.dataset.date}` });
      } else if (el.dataset?.historyKey) {
        rows.push({ el, key: `row:${surface.prefix}:${el.dataset.historyKey}` });
      }
    }
    return rows;
  }
  // Accordion day separators are siblings of the items, not children.
  const rows = [];
  for (const el of surface.root.children) {
    if (el.classList?.contains('day-sep-acc')) {
      if (el.dataset?.date) rows.push({ el, key: `day:${surface.prefix}:${el.dataset.date}` });
    } else if (el.classList?.contains('acc-item')) {
      if (el.dataset?.accRowKey) rows.push({ el, key: `row:${surface.prefix}:${el.dataset.accRowKey}` });
    }
  }
  return rows;
}

function _lastAccordionRow(root) {
  const ms = (root && typeof root.querySelector === 'function' ? root.querySelector('#modal-scroll') : null)
    || document.getElementById('modal-scroll');
  const surface = _visibleHistorySurface(ms);
  // A measurable surface that is not the accordion means the table is on screen:
  // never focus a hidden control. A harness without layout has no visible
  // surface at all; the removed control's own key is then the only evidence.
  if (surface && surface.name !== 'accordion') return null;
  const rows = root.querySelectorAll(
    '#history-accordion [data-focus-key^="row:acc:"], #history-accordion [data-focus-key^="day:acc:"]');
  for (let i = rows.length - 1; i >= 0; i--) {
    const target = _renderedFocusTarget(rows[i]);
    if (target) return target;
  }
  return null;
}

function _tableTimeHeader(root) {
  const ms = (root && typeof root.querySelector === 'function' ? root.querySelector('#modal-scroll') : null)
    || document.getElementById('modal-scroll');
  const surface = _visibleHistorySurface(ms);
  if (surface && surface.name !== 'table') return null;
  return _renderedFocusTarget(root.querySelector('#history-grid th[data-sort="time"] button[data-focus-key]'));
}

function _focusSurvivor(root, key) {
  if (key === 'load:acc' || key.startsWith('row:acc:') || key.startsWith('day:acc:')) {
    return _lastAccordionRow(root) || _historyTabControl(root);
  }
  if (key === 'load:table' || key.startsWith('day:table:') || key.startsWith('sort:')) {
    return _tableTimeHeader(root) || _historyTabControl(root);
  }
  return null;
}

// The stable landing for a control the note/chart owner is about to remove.
// The active history tab is visible on every breakpoint, so it is the one
// candidate that needs no surface decision; the surface controls are fallbacks.
function _historyFocusLanding(root) {
  return _historyTabControl(root) || _tableTimeHeader(root) || _lastAccordionRow(root);
}

// Scroll identity is a row, not a number. A live prepend inserts above the
// reader, so restoring the old scrollTop names a different row and shifts the
// reading position by the inserted height. Capture the first row visible in the
// scroll container and its offset, then put the same row back at that offset in
// the same surface. At scrollTop 0 the new row is supposed to appear, so there
// is no reading position to preserve.
function _captureScrollAnchor(ms) {
  if (!ms || typeof ms.getBoundingClientRect !== 'function') return null;
  const surface = _visibleHistorySurface(ms);
  if (!surface) return null;
  const view = ms.getBoundingClientRect();
  // At the very top of the container the new row is supposed to appear; there is
  // no reading position above it to preserve.
  if (!(ms.scrollTop > 0)) return null;
  const rows = _historySurfaceRows(surface);
  // The key carries its surface, so a cross-surface row can never be mistaken
  // for this one. Prefer a data row over its day separator: a prepend joins the
  // day, so anchoring the separator would let the first row below it move.
  const ordered = [...rows.filter(r => r.key.startsWith(`row:${surface.prefix}:`)),
                   ...rows.filter(r => r.key.startsWith(`day:${surface.prefix}:`))];
  for (const { el, key } of ordered) {
    if (typeof el.getBoundingClientRect !== 'function') continue;
    const rect = el.getBoundingClientRect();
    if (rect.bottom <= view.top || rect.top >= view.bottom) continue;
    return { surface: surface.name, key, offset: rect.top - view.top, scrollTop: ms.scrollTop };
  }
  return null;
}

function _restoreScrollAnchor(ms, anchor) {
  const surface = _visibleHistorySurface(ms);
  const match = surface && surface.name === anchor.surface
    ? _historySurfaceRows(surface).find(r => r.key === anchor.key)
    : null;
  if (!match || typeof match.el.getBoundingClientRect !== 'function') {
    ms.scrollTop = anchor.scrollTop;
    return;
  }
  const delta = (match.el.getBoundingClientRect().top - ms.getBoundingClientRect().top) - anchor.offset;
  if (delta) ms.scrollTop += delta;
}

export function _renderSortedData(preserveScroll = false) {
  const modal = document.getElementById('modal');
  const tab = _historyTab === 'health' ? 'health' : 'benchmark';
  // Column visibility is an input to the effective sort. Observe it before the
  // publish gate: a cross-tab hide that this tab has not acted on yet must reset
  // the sort and hide the rows here, not one frame later in `_headerHTML`.
  _showTier2();
  // A tab switch/column hide resets the requested sort without refetching, and
  // a live result can repaint while that refetch is pending. The cached rows
  // still carry the sort that produced them (`_rowsSort`), so publishing them
  // under the reset header paints a false table: the Time header over TPS rows,
  // with a cursor that no longer describes the last row. The publish gate is
  // here, at the one renderer every path goes through (tab switch, live
  // prepend, load-more failure, window reset), and it keeps the honest caption
  // and columns while the body waits for the refetch. A failed refetch then
  // shows its error/Retry without stale rows and without a Load more the cursor
  // cannot use.
  const publishable = _rowsSort[tab] === _sortParam() && _rowsWindow[tab] === histWindowTag();
  // Every rebuild replaces both surfaces, so the focused sort header, day
  // separator, accordion row or Load more button would otherwise drop focus to
  // <body>. `withPreservedFocus` restores it by stable key after the render;
  // keys are per-surface because the hidden surface is still in the DOM.
  withPreservedFocus(modal, () => {
    const ms = document.getElementById('modal-scroll');
    const savedScroll = preserveScroll && ms ? ms.scrollTop : 0;
    const scrollAnchor = preserveScroll ? _captureScrollAnchor(ms) : null;
    const history = publishable ? _activeHistory() : [];
    setHTML(document.getElementById('history-grid'), _headerHTML() + `<tbody>${_historyRowsHTML(history)}${_loadMoreHTML('tr')}</tbody>`);
    setHTML(document.getElementById('history-accordion'), _accordionItems(history) + _loadMoreHTML('div'));
    _restoreCollapsedDays();
    _bindAccordionToggles();
    _bindDaySepClicks();
    _updateSortHeaders();
    _bindSortHeaders();
    _bindLoadMore();
    _measureTheadHeight();
    if (scrollAnchor) _restoreScrollAnchor(ms, scrollAnchor);
    else if (preserveScroll && ms && savedScroll > 0) ms.scrollTop = savedScroll;
    _updateHistRangeLabel(history);
  }, _focusSurvivor);
}

export function _loadMoreHTML(tag) {
  const tab = _historyTab === 'health' ? 'health' : 'benchmark';
  const hasMore = tab === 'health' ? _hasMoreHealth : _hasMoreBenchmark;
  // The backend rejects a (before, before_id) cursor under a non-time sort: a
  // sorted view is the latest page, not a paginated walk. Say so instead of
  // offering a control that cannot work.
  if (_sortParam() !== '-time') {
    if (!hasMore) return '';
    const note = '<span class="text-[10px] text-text-muted">Sorted view shows the latest page &middot; sort by Time \u2193 to load more</span>';
    if (tag === 'tr') return `<tr class="text-center py-3"><td colspan="${_colSpan()}" class="py-3">${note}</td></tr>`;
    return `<div class="text-center py-3">${note}</div>`;
  }
  // Paint pagination from the same predicate the click uses: a pending/failed
  // refetch has no cursor for the reset sort, so the control must be absent
  // rather than visible and inert.
  if (!_historyCursorUsable(tab)) return '';
  const focusKey = tag === 'tr' ? 'load:table' : 'load:acc';
  // A rejected page gets a visible reason and the same control becomes Retry;
  // the cached rows and cursor are untouched, so the click re-requests the same
  // page from the history owner rather than replacing the loaded pages.
  const note = _loadMoreFailed
    ? '<span class="load-more-error text-[10px] text-tier-danger mr-2">Could not load more.</span>'
    : '';
  const label = _loadMoreFailed ? 'Retry' : 'Load more';
  const btn = `<button class="chart-view-pill load-more-btn" data-focus-key="${focusKey}"${_loadingMore ? ' disabled' : ''}>${label}</button>`;
  if (tag === 'tr') return `<tr class="load-more-row"><td colspan="${_colSpan()}" class="text-center py-3">${note}${btn}</td></tr>`;
  return `<div class="load-more-row text-center py-3">${note}${btn}</div>`;
}

export function _bindLoadMore() {
  if (_loadMoreObserver) { _loadMoreObserver.disconnect(); _loadMoreObserver = null; }
  const ms = document.getElementById('modal-scroll');
  const desktopSentinel = document.querySelector('#history-grid .load-more-row');
  // A failed page must not re-arm automatic pagination: re-rendering the note
  // creates a fresh observer whose initial intersecting entry would immediately
  // re-request the same cursor, producing a request/render loop. The Retry
  // button below is the only way to try that page again; a successful page
  // re-renders with `_loadMoreFailed` false and restores the observer.
  if (desktopSentinel && ms && !_loadMoreFailed) {
    _loadMoreObserver = new IntersectionObserver(entries => {
      if (entries.some(e => e.isIntersecting) && !_loadingMore && !_loadMoreFailed) _loadMoreHistory();
    }, { root: ms, rootMargin: '200px' });
    _loadMoreObserver.observe(desktopSentinel);
  }
  document.querySelectorAll('.load-more-btn').forEach(btn => {
    btn.addEventListener('click', _loadMoreHistory);
  });
}

export function _bindSortHeaders() {
  document.querySelectorAll('#history-grid th[data-sort]').forEach(el => {
    el.addEventListener('click', () => {
      const col = el.dataset.sort;
      let newDir;
      if (_sortCol === col) newDir = _sortDir === 'desc' ? 'asc' : 'desc';
      else { _sortCol = col; newDir = 'desc'; }
      _sortDir = newDir;
      _fetchInitialHistory(_openModelKey);
    });
  });
}

export function _updateSortHeaders() {
  document.querySelectorAll('#history-grid th[data-sort]').forEach(el => {
    const col = el.dataset.sort;
    const ind = el.querySelector('.sort-ind');
    if (ind) ind.textContent = _sortIndicator(col);
    if (col === _sortCol) {
      el.setAttribute('aria-sort', _sortDir === 'desc' ? 'descending' : 'ascending');
    } else {
      el.setAttribute('aria-sort', 'none');
    }
  });
}

export function _bindAccordionToggles() {
  document.querySelectorAll('[data-acc-toggle]').forEach(btn => {
    btn.addEventListener('click', () => {
      const expanded = btn.getAttribute('aria-expanded') === 'true';
      btn.setAttribute('aria-expanded', String(!expanded));
      const key = btn.dataset.accKey;
      if (key != null) {
        if (expanded) _expandedRows.delete(key);
        else _expandedRows.add(key);
      }
      const detail = btn.nextElementSibling;
      if (detail) detail.classList.toggle('hidden', expanded);
      const svg = btn.querySelector('svg');
      if (svg) svg.classList.toggle('rotate-180', !expanded);
    });
  });
}

let _histSeq = 0;
// Bumped on every open. The model key cannot distinguish two opens of the same
// model, and a sequence that restarted at 0 could match a request from the
// previous open, so both together decide whether a response may render.
let _openGen = 0;

export function _fetchInitialHistory(modelId) {
  const seq = ++_histSeq;
  const gen = _openGen;
  // A first page supersedes every cursor walk: the in-flight page's guard
  // rejects it, so the new request must own the lock. Without this a sort
  // change during Load more left the button disabled forever.
  _loadingMore = false;
  _loadMoreFailed = false;
  const isHealth = _historyTab === 'health';
  const tab = isHealth ? 'health' : 'benchmark';
  if (isHealth) _hasMoreHealth = false;
  else _hasMoreBenchmark = false;
  const testType = isHealth ? 'health' : 'benchmark';
  const sort = _sortParam();
  // One capture for the request, its tag and any later comparison: the page is
  // tagged with the exact window it asked for, not with whatever the range state
  // happens to be when the response lands.
  const since = getHistSince();
  const until = getHistUntil();
  const windowTag = histWindowTag(since, until);
  const nonDefaultSort = sort !== '-time';
  const limit = nonDefaultSort ? HISTORY_PAGE_SIZE * 4 : HISTORY_PAGE_SIZE;
  // The note owner may only claim emptiness after this request settles; until
  // then it says nothing. A failed/empty-ambiguous answer is reported as a
  // failure with a retry, never as an empty model.
  setHistFetchStatus('pending');
  // The cache no longer owns a usable cursor for the requested sort, so the
  // painted body must say that now: the previous page's Load more was an enabled
  // control whose click this state would reject. Repaint the pending body before
  // the request (the publish gate hides the old sort and `_loadMoreHTML` is
  // absent), and remember the exact request whose live rows may be buffered.
  _firstPage = { tab, modelId, gen, seq, windowTag, sort };
  // `_liveBuffer` is deliberately not cleared here. A first page that
  // supersedes another request inherits the rows buffered for the table it is
  // about to install; the table-scope owners (open/model, range, tab) clear it.
  _pinnedCursor[tab] = null;
  _renderSortedData(false);
  fetchHistory(modelId, null, limit, testType, since, until, sort).then(data => {
    if (_openModelKey !== modelId || _openGen !== gen || _histSeq !== seq) return;
    if (!data) {
      _histFetchFailed(modelId, gen, seq);
      return;
    }
    // Column visibility is part of the effective sort. Observe it before
    // installing: a cross-tab hide can reset the sort while this page is in
    // flight, and installing its rows/_rowsSort would publish the old order
    // under the new header (or blank the table on the next render). Starting the
    // current sort's page is the recovery; a discarded response must never leave
    // the pending/blank state behind.
    _showTier2();
    if (_sortParam() !== sort) {
      _fetchInitialHistory(modelId);
      return;
    }
    const rows = data.history || [];
    // Live rows in the cache were never delivered by a page; a replacement page
    // that does not contain them must carry them, exactly like the rows buffered
    // while this request was in flight. The page stays authoritative for every
    // row it did deliver.
    const carried = _uncommittedRows(tab, rows);
    // The page owns the provenance of every row it delivered. A first page
    // replaces the tab's page-row set; live rows never join it.
    const pageIds = new Set(rows.map(_historyRowIdentity));
    _pageRowIds[tab] = pageIds;
    if (isHealth) {
      _healthTableRows = rows;
      _hasMoreHealth = data.has_more || false;
    } else {
      _benchmarkHistory = rows;
      _hasMoreBenchmark = data.has_more || false;
    }
    _rowsSort[tab] = sort;
    // Publish the window only with the rows it produced: the cursor these rows
    // expose is a cursor for this exact request.
    _rowsWindow[tab] = windowTag;
    _loadedBaseline[tab] = pageIds.size;
    const buffered = _takeLiveBuffer(tab, modelId, gen, windowTag);
    const incoming = carried.concat(buffered);
    let unplaced = 0;
    if (incoming.length) unplaced = _mergeLiveRows(rows, incoming, sort);
    if (unplaced) {
      logWarn(logTag('Modal', '\u2190', 'Warn', 'HistoryOrder'),
        `${unplaced} carried row(s) had no field for sort ${sort}`);
    }
    capHistoryRows(rows, _historyCap(tab), _pinnedCursor[tab], pageIds);
    setHistFetchStatus('done');
    _renderSortedData(false);
  }).catch(e => {
    logError(logTag('Modal', '\u2190', 'Error', 'HistoryFetch'), e);
    _histFetchFailed(modelId, gen, seq);
  });
}

// The cached rows this replacement page does not own: they are either live rows
// that were never delivered by any page (`_pageRowIds` lacks them) or rows that
// arrived while a previous page was in flight. A page row that is also in the
// new page is not carried; if the cached copy has the row id and the new page
// row does not, the server's id is adopted so the cursor still names it.
function _uncommittedRows(tab, pageRows) {
  const rows = tab === 'health' ? (_healthTableRows || []) : _benchmarkHistory;
  return uncommittedRows(rows, pageRows, _pageRowIds[tab]);
}

// The live rows that arrived for this table while a first page was in flight.
// The request's seq/sort may have been superseded by the page now installing;
// the table scope (tab/model/open-generation/window) is the ownership rule, so
// a replacement page inherits the truth the abandoned request buffered. Scope
// changes clear the buffer at their owners.
function _takeLiveBuffer(tab, modelId, gen, windowTag) {
  const fp = _firstPage;
  const rows = _liveBuffer;
  _liveBuffer = [];
  _firstPage = null;
  if (!fp || fp.tab !== tab || fp.modelId !== modelId || fp.gen !== gen
      || fp.windowTag !== windowTag) return [];
  return rows;
}

// A rejected history request is a failure, not an empty model: the note owner
// reports it with a retry (the error itself is logged by the caller). This is
// the one failure handler for both the `!data` answer (a 503 is `null`, not a
// throw) and a transport rejection. The body is republished under the requested
// sort, so the painted pagination cannot outlive the cursor that could serve it.
function _histFetchFailed(modelId, gen, seq) {
  if (_openModelKey !== modelId || _openGen !== gen || _histSeq !== seq) return;
  const fp = _firstPage;
  if (fp && fp.modelId === modelId && fp.gen === gen && fp.seq === seq) {
    const buffered = _liveBuffer.slice();
    _firstPage = null;
    // The buffer is retained, not consumed: a Retry must still merge rows the
    // server has not committed yet. The failed request's rows are also adopted
    // into the cache now, so the failure does not hide truth the page could not
    // have contained.
    if (buffered.length) {
      const rows = fp.tab === 'health' ? (_healthTableRows || []) : _benchmarkHistory;
      if (fp.tab === 'health') _healthTableRows = rows;
      const unplaced = _mergeLiveRows(rows, buffered, fp.sort);
      if (unplaced) {
        logWarn(logTag('Modal', '\u2190', 'Warn', 'HistoryOrder'),
          `${unplaced} buffered row(s) had no field for sort ${fp.sort}`);
      }
      capHistoryRows(rows, _historyCap(fp.tab), _pinnedCursor[fp.tab], _pageRowIds[fp.tab]);
    }
  }
  setHistFetchStatus('failed');
  _renderSortedData(true);
}

// A rejected next page is not a new empty model: keep the rows and cursor and
// paint the load-more-specific failure. The Retry control re-enters
// `_loadMoreHistory` with the same cached cursor; it never replaces the pages
// the reader already has with a fresh first page.
function _loadMoreDidFail(modelId, gen, seq) {
  // A superseded page has no authority over the current page's lock: clearing
  // it here let the next click issue a second request for the same cursor while
  // the current page was still in flight, and both responses appended the same
  // rows. Generation transitions reset the lock themselves.
  if (_openModelKey !== modelId || _openGen !== gen || _histSeq !== seq) return;
  _loadingMore = false;
  _loadMoreFailed = true;
  _renderSortedData(true);
}

export function _loadMoreHistory() {
  if (_loadingMore) return;
  const modelId = _openModelKey;
  // Only a time/desc walk has a cursor. The backend rejects before/before_id
  // under any other sort (400), so no request is attempted in that state.
  if (!modelId || _sortParam() !== '-time') return;
  const isHealth = _historyTab === 'health';
  const tab = isHealth ? 'health' : 'benchmark';
  const since = getHistSince();
  const until = getHistUntil();
  // The same predicate that decides whether the control is painted decides
  // whether its click may request a page: window, active sort and has_more are
  // one fact, so the button and the click cannot disagree.
  if (!_historyCursorUsable(tab)) return;
  const history = _activeHistory();
  // The cursor is a server page row whenever one exists: it carries the row_id
  // half of the composite (ts_epoch, id) cursor. A live row below it has no id;
  // using that row as the cursor would send before_id=null and let the server
  // skip same-timestamp rows. The next page walks below the oldest page row and
  // will re-deliver (and dedupe) any committed live row in between.
  const pageIds = _pageRowIds[tab];
  let last = null;
  for (let i = history.length - 1; i >= 0; i--) {
    if (pageIds && pageIds.has(_historyRowIdentity(history[i]))) { last = history[i]; break; }
  }
  if (!last) last = history.length ? history[history.length - 1] : null;
  const before = last ? last.ts_epoch : null;
  if (before == null) return;
  // Composite cursor: (ts_epoch, id). Legacy/cached rows have no row_id, so the
  // id half is omitted and the server falls back to the timestamp-only path.
  const beforeId = last.row_id != null ? last.row_id : null;
  // The cursor row is the oldest loaded row. A live prepend at the cap must not
  // trim it before this page lands: the server walks strictly older than it, so
  // the row cannot be returned and the next cursor would start below a gap.
  _pinnedCursor[tab] = last;
  // Same sequence as _fetchInitialHistory: a refetch (new range, sort, or tab)
  // supersedes this page. A stale page must not append rows or touch _hasMore.
  const seq = _histSeq;
  const gen = _openGen;
  _loadingMore = true;
  const testType = isHealth ? 'health' : 'benchmark';
  // The page must stay inside the selected range: without since/until the
  // server answers from all history and has_more describes that wider set.
  fetchHistory(modelId, before, HISTORY_PAGE_SIZE, testType, since, until, null, beforeId).then(data => {
    // A superseded page must not touch the current page's lock, rows, or
    // has-more fact; the generation that owns the table resets the lock itself.
    if (_openModelKey !== modelId || _openGen !== gen || _histSeq !== seq) return;
    if (!data) { _loadMoreDidFail(modelId, gen, seq); return; }
    const newRows = data.history || [];
    const pageIds = _pageRowIds[tab];
    // Every row this page delivered is a page row from now on, even when it was
    // already present as a duplicate boundary/live row: the reader loaded it.
    for (const row of newRows) pageIds.add(_historyRowIdentity(row));
    if (isHealth) {
      _hasMoreHealth = data.has_more || false;
      _healthTableRows = _appendHistoryRows(_healthTableRows || [], newRows);
      _loadedBaseline.health = pageIds.size;
    } else {
      _hasMoreBenchmark = data.has_more || false;
      _benchmarkHistory = _appendHistoryRows(_benchmarkHistory, newRows);
      _loadedBaseline.benchmark = pageIds.size;
    }
    _pinnedCursor[tab] = null;
    _loadingMore = false;
    _loadMoreFailed = false;
    _renderSortedData(true);
  }).catch(e => {
    logError(logTag('Modal', '\u2190', 'Error', 'LoadMore'), e);
    _loadMoreDidFail(modelId, gen, seq);
  });
}

// Append a next page without repeating a row the table already holds. The
// cursor is a row identity, so an overlapping or retried page can legitimately
// repeat a boundary row; the shared merge adopts the page's row id and field
// values instead of showing the record twice. Defense in depth: the load-more
// lock above already prevents a superseded request from issuing the same cursor
// twice.
function _appendHistoryRows(rows, incoming) {
  return appendHistoryRows(rows, incoming);
}

// The live cap belongs to the cache, not to the caller: three pages is the floor,
// the rows the reader actually loaded are never evicted, and one page of live
// rows is allowed above that baseline before the oldest live row is trimmed.
// `_loadedBaseline` is the number of page rows, never `rows.length`: live rows
// must not ratchet the budget up by one page per prepend.
function _historyCap(tab) {
  return Math.max(HISTORY_PAGE_SIZE * 3, _loadedBaseline[tab]) + _LIVE_ROW_BUFFER;
}

// Insert one record at the position the given sort assigns it. The comparator
// owner is in history-rows.js; only an unknown sort id has no field and is
// unplaceable, so the caller reports that programming error instead of guessing.
function _insertHistoryRow(rows, record, sort) {
  const cmp = sortComparator(sort, _SORT_FIELDS);
  return cmp ? insertHistoryRow(rows, record, cmp) : false;
}

// Merge rows that a page could not contain through the same sort-aware
// insertion and same-row dedupe as a live prepend. Returns the number of records
// whose sort id has no field (kept at the end so truth is never silently lost).
function _mergeLiveRows(rows, incoming, sort) {
  return mergeLiveRows(rows, incoming, sortComparator(sort, _SORT_FIELDS));
}

export function prependHistoryRecord(record, isHealth) {
  const tab = isHealth ? 'health' : 'benchmark';
  const rows = isHealth ? _healthTableRows : _benchmarkHistory;
  if (!rows) return;
  const firstPage = _firstPage;
  // A first page in flight owns the table until it lands. A live record that
  // belongs to that exact request (model, window, sort) is buffered instead of
  // being dropped or published under the previous sort; the page merges it after
  // the assignment. A record for another request is not this page's truth.
  if (firstPage && firstPage.tab === tab && firstPage.modelId === _openModelKey
      && firstPage.gen === _openGen && firstPage.seq === _histSeq
      && firstPage.windowTag === histWindowTag() && firstPage.sort === _sortParam()) {
    if (!_liveBuffer.some(r => sameHistoryRow(r, record))) _liveBuffer.push(record);
    return;
  }
  // A live record belongs to the window that ends now, which is not necessarily
  // the window this cache was fetched under. Dropping the prepend keeps two
  // windows' rows from mixing; an in-flight page would have buffered it above.
  if (_rowsWindow[tab] !== histWindowTag()) return;
  const existing = rows.find(r => sameHistoryRow(r, record));
  if (existing) {
    adoptRowId(existing, record);
    return;
  }
  // The cached array is ordered by the sort that produced it (`_rowsSort`), which
  // can trail the header while a new sort's first page is in flight. There is no
  // page to buffer into in that state, so the by-sort insertion below is only a
  // provisional place; the refetch path owns the final order.
  const active = _historyTab === tab;
  const sort = _rowsSort[tab] || (active ? _sortParam() : '-time');
  if (!_insertHistoryRow(rows, record, sort)) {
    // An unknown sort id has no field to place the record by. The active tab
    // re-enters the first-page owner; a hidden tab marks its order untrustworthy
    // and keeps the record so reopening refetches around it.
    if (active) {
      if (_openModelKey) _fetchInitialHistory(_openModelKey);
      return;
    }
    // Hidden tab: its cached order is no longer trustworthy; force a refetch
    // the next time the tab is opened.
    _rowsSort[tab] = null;
    rows.unshift(record);
  }
  capHistoryRows(rows, _historyCap(tab), _pinnedCursor[tab], _pageRowIds[tab]);
  if (active) _renderSortedData(true);
}

// The range owner calls this when the selected history window changes. A
// window is a filter over every cached page, not only the tab that is visible
// when it changes, so BOTH tabs lose their rows, cursor and has_more together;
// the active tab's fetch repopulates it. Sort is part of the same payload tag,
// so it is dropped too. Day-collapse and expanded-row state are presentation
// and keep their existing reset semantics (open/close only).
function _resetHistoryWindow() {
  _benchmarkHistory = [];
  _healthTableRows = null;
  _hasMoreBenchmark = false;
  _hasMoreHealth = false;
  _loadingMore = false;
  _loadMoreFailed = false;
  _rowsSort = { benchmark: null, health: null };
  _rowsWindow = { benchmark: null, health: null };
  _loadedBaseline = { benchmark: 0, health: 0 };
  _pageRowIds = { benchmark: new Set(), health: new Set() };
  _pinnedCursor = { benchmark: null, health: null };
  _firstPage = null;
  _liveBuffer = [];
  // The table must not keep painting the previous window while the new page
  // loads (or after it fails). The fetch that follows sets 'pending' before the
  // browser can paint, so this does not flash an empty-window note.
  _renderSortedData(false);
}
// Self-registration, like the chart palette's theme hook: modal-ranges.js owns
// the window, modal.js wires the fetch, and this module owns the caches.
setHistWindowResetFn(_resetHistoryWindow);

export function resetHistoryState() {
  if (_loadMoreObserver) { _loadMoreObserver.disconnect(); _loadMoreObserver = null; }
  if (_theadRO) { _theadRO.disconnect(); _theadRO = null; }
  _healthTableRows = null;
  _benchmarkHistory = [];
  _hasMoreBenchmark = false;
  _hasMoreHealth = false;
  _loadingMore = false;
  _loadMoreFailed = false;
  _historyTab = 'benchmark';
  _tier2Visible = null;
  _collapsedDays.clear();
  _expandedRows.clear();
  _sortCol = 'time';
  _sortDir = 'desc';
  _rowsSort = { benchmark: null, health: null };
  _rowsWindow = { benchmark: null, health: null };
  _loadedBaseline = { benchmark: 0, health: 0 };
  _pageRowIds = { benchmark: new Set(), health: new Set() };
  _pinnedCursor = { benchmark: null, health: null };
  _firstPage = null;
  _liveBuffer = [];
  // _histSeq is deliberately NOT reset: it is monotonic so a response from a
  // previous open can never look current after close → reopen.
}

export function resetHistoryForOpen() {
  _openGen++;
  _healthTableRows = null;
  _benchmarkHistory = [];
  _hasMoreBenchmark = false;
  _hasMoreHealth = false;
  _loadingMore = false;
  _loadMoreFailed = false;
  _historyTab = 'benchmark';
  _tier2Visible = null;
  _rowsSort = { benchmark: null, health: null };
  _rowsWindow = { benchmark: null, health: null };
  _loadedBaseline = { benchmark: 0, health: 0 };
  _pageRowIds = { benchmark: new Set(), health: new Set() };
  _pinnedCursor = { benchmark: null, health: null };
  _firstPage = null;
  _liveBuffer = [];
  _expandedRows.clear();
}

// The history owner registers the one "the note lost its focused control" hand
// off. modal-ranges.js owns the note and cannot import this module back without
// a cycle; the same registration seam already carries the window reset.
setHistFocusHandoffFn(() => _historyFocusLanding(document.getElementById('modal')));

// A second tab can hide the sorted column. `storage` is the only signal this
// module gets for that write, and the effective-sort owner is the only place
// that may reset the sort, supersede an in-flight page, and refetch. An
// unchanged sort still repaints because the visible columns changed. Another
// tab's write is the newer preference; a local failed-write override must not
// hide it, and the control repaints from the same effective fact as the table.
function _onHistoryStorage(e) {
  if (!e || e.key !== LS.TABLE_COLS) return;
  clearTier2Session();
  if (_openModelKey) {
    if (_syncHistoryOrder()) _fetchInitialHistory(_openModelKey);
    else _renderSortedData(true);
  }
  paintTableColsControl();
}

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('storage', _onHistoryStorage);
}
