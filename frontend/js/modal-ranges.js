// Modal time-range state + date-range picker. Manages chart and history range
// independently, persists to localStorage, and provides the shared fetch
// functions (_fetchForRange, _fetchHealthForRange) with a race-guard counter.
import { state, LS } from './state.js';
import { logError, logTag, BP_SM } from './utils.js';
import { fetchChartData } from './api.js';
import { _transformModalBuckets, _calculateBuckets, initChart, updateChartView } from './chart.js';

let _fetchSeq = 0;
let _chartSince = null;
let _chartUntil = null;
let _histSince = null;
let _histUntil = null;
let _histRangeKey = null;
let _histDataStart = null;
let _timeRange = null;
let _dateRangePopover = null;
let _dateRangeClickHandler = null;
let _dateRangeTrigger = null;
let _healthBuckets = null;
let _openModelKey = null;
let _inflightFetches = 0;

let _histFetchFn = null;
let _modalBucketsFn = null;
let _modalInfoHTMLFn = null;

export function setHistFetchFn(fn) { _histFetchFn = fn; }
export function setModalBucketsFn(fn) { _modalBucketsFn = fn; }
export function setModalInfoHTMLFn(fn) { _modalInfoHTMLFn = fn; }
export function setOpenModelKey(key) { _openModelKey = key; }
export function setHealthBuckets(b) { _healthBuckets = b; }
export function getHealthBuckets() { return _healthBuckets; }
export function getHistSince() { return _histSince; }
export function getHistUntil() { return _histUntil; }
export function getChartSince() { return _chartSince; }
export function getTimeRange() { return _timeRange; }

// Initial chart/history ranges come from the backend's resolved map
// (app.yaml time_range defaults -> /api/config time_range_defaults), so a
// reconfigured time_ranges list can never select a key that does not exist.
// Paths here (modal open, date-range Clear) share this one resolution.
export function defaultRangeKeys() {
  const defaults = state.timeRangeDefaults;
  const mobile = window.innerWidth < BP_SM;
  return {
    chart: mobile ? defaults.chart_mobile : defaults.chart,
    history: mobile ? defaults.history_mobile : defaults.history,
  };
}

// ── Fetch sequencing ────────────────────────────────────────────────────────
// One owner for "which fetch may still render". Every network entry point calls
// beginFetch() exactly once and settles it with endFetch() on every exit path.
// A response renders only while its sequence is newest AND the view it was
// started for is still the selected view; the view is never re-derived at
// resolve time. The counter is monotonic across modal opens, so a close/reopen
// can never make an old response look current.
function _selectedView() {
  const v = (localStorage.getItem(LS.CHART_VIEW) || '').trim();
  return (v === 'health' || v === 'consistency' || v === 'scores') ? v : 'speed';
}
export function beginFetch() {
  _fetchSeq += 1;
  _inflightFetches += 1;
  _syncRangeLoading();
  return _fetchSeq;
}

export function endFetch() {
  if (_inflightFetches > 0) _inflightFetches -= 1;
  _syncRangeLoading();
}

export function isFetchCurrent(seq, view) {
  return seq === _fetchSeq && view === _selectedView();
}

// The only place that toggles the pill loading class.
function _syncRangeLoading() {
  const loading = _inflightFetches > 0;
  document.querySelectorAll('[data-range]').forEach(btn => {
    btn.classList.toggle('loading', loading && !btn.classList.contains('active'));
  });
}

export function _localDateISO(val) {
  const d = typeof val === 'number' ? new Date(val * 1000) : new Date(val);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

export function _isRangeEligible(r, availableRanges) {
  if (r.key === 'max') return true;
  return availableRanges.includes(r.key);
}

// History eligibility comes from its own server list. A 4h window holding one
// benchmark is a useful table but a one-point chart, so the chart's resolution
// floor must not reject the configured history default.
export function _isHistoryRangeEligible(r, historyRanges) {
  return _isRangeEligible(r, historyRanges);
}

export function _sinceForRange(rangeKey) {
  if (rangeKey === 'max' || !rangeKey) return null;
  const range = state.timeRanges.find(r => r.key === rangeKey);
  if (!range || !range.seconds) return null;
  return (Date.now() / 1000) - range.seconds;
}

export function _rangeSinceUntil(rangeKey) {
  if (rangeKey === 'max' || !rangeKey || rangeKey === 'custom') return [null, null];
  const range = state.timeRanges.find(r => r.key === rangeKey);
  if (!range || !range.seconds) return [null, null];
  return [(Date.now() / 1000) - range.seconds, null];
}

export function _rangeLabel(since, until) {
  if (since == null && until == null) return 'All time';
  const fmt = (epoch) => {
    const d = new Date(epoch * 1000);
    return d.toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' });
  };
  const from = since != null ? fmt(since) : '\u2212';
  const to = until != null ? fmt(until) : 'now';
  return `${from} \u2192 ${to}`;
}

// One pure rule for "the selected window does not reach the model's first
// record". A bounded window over much older data returns zero rows (or a
// partial page), and before this notice the table looked like "no history".
// `data_start_epoch` is already shipped per model; nothing extra is requested.
export function _histWindowNotice(dataStartEpoch, histSince) {
  if (histSince == null || dataStartEpoch == null) return null;
  if (!(dataStartEpoch < histSince)) return null;
  return {
    text: 'Earlier records exist outside this window.',
    action: 'Show all time',
    rangeKey: 'max',
  };
}

// The history row has no range pills, so all-time needs its own compact
// control. It exists only when the model's history list names `max` (the
// chart's list is a different permission and cannot stand in for it). The
// label is the visible word; the aria-label spells out the action.
export function _histAllControlHTML(historyRanges, activeKey) {
  if (!Array.isArray(historyRanges) || !historyRanges.includes('max')) return '';
  const active = activeKey === 'max' ? ' active' : '';
  return `<button type="button" id="hist-all-range" class="chart-view-pill${active}" data-hist-range="max" aria-label="Show all history">All</button>`;
}

function _renderHistWindowNotice() {
  const el = document.getElementById('hist-window-notice');
  if (!el) return;
  const dataStart = state.metrics[_openModelKey]?.data_start_epoch;
  const notice = _histWindowNotice(dataStart, _histSince);
  if (!notice) {
    el.hidden = true;
    el.textContent = '';
    return;
  }
  el.hidden = false;
  el.innerHTML = `<span>${notice.text}</span><button type="button" class="chart-view-pill hist-show-all">${notice.action}</button>`;
  const btn = el.querySelector('.hist-show-all');
  if (btn) btn.addEventListener('click', () => _applyHistRange(notice.rangeKey));
}

// A bounded window can legitimately hold zero rows without older data existing
// outside it (a gap between runs). In that case the notice never fires and the
// table rendered as an unexplained blank; this is the one remaining signal.
// The notice is the better explanation, so this line yields to it.
function _renderHistEmptyNote(count) {
  const el = document.getElementById('hist-empty-note');
  if (!el) return;
  const dataStart = state.metrics[_openModelKey]?.data_start_epoch;
  const show = count === 0 && !_histWindowNotice(dataStart, _histSince);
  el.hidden = !show;
  el.textContent = show ? 'No records in this window.' : '';
}

// The saved named preset -> eligible key. One owner for the chart and history
// paths: the chart's order is largest eligible at or below the saved duration,
// else the smallest eligible above it, else `max`. A saved key that no longer
// exists (renamed range) resolves like a zero-duration one, i.e. the largest
// eligible window. `max` is always eligible (all time).
export function resolveRangeKey(savedKey, ranges, isEligible) {
  // `max` is a semantic all-time key: it must survive even when this config's
  // range list does not name it (the backend may add it later, or a user saved
  // it under a build that offered it).
  if (savedKey === 'max') return 'max';
  const savedR = ranges.find(r => r.key === savedKey);
  if (savedR && isEligible(savedR)) return savedKey;
  const savedSec = savedR?.seconds || 0;
  const candidates = ranges.filter(r => r.key !== 'max' && isEligible(r));
  const under = savedSec > 0
    ? candidates.filter(r => r.seconds <= savedSec).sort((a, b) => b.seconds - a.seconds)
    : [];
  const over = savedSec > 0
    ? candidates.filter(r => r.seconds > savedSec).sort((a, b) => a.seconds - b.seconds)
    : candidates.slice().sort((a, b) => b.seconds - a.seconds);
  if (under.length > 0) return under[0].key;
  if (over.length > 0) return over[0].key;
  return 'max';
}

export function _updateHistRangeLabel(history) {
  // Data extent is display information, never a filter. Writing it into
  // _histSince pinned "Max" to the first page's oldest row and persisted the
  // pin, so the label stopped saying "All time" and every later request was
  // bounded by an accidental `since`.
  let earliest = null;
  if (history && history.length) {
    for (const h of history) {
      if (h.ts_epoch != null && (earliest == null || h.ts_epoch < earliest)) earliest = h.ts_epoch;
    }
  }
  _histDataStart = earliest;
  const label = document.getElementById('hist-range-label');
  if (label) {
    label.textContent = _rangeLabel(_histSince, _histUntil);
    label.title = (_histSince == null && _histUntil == null && _histDataStart != null)
      ? `Earliest loaded record: ${new Date(_histDataStart * 1000).toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' })}`
      : '';
  }
  _renderHistWindowNotice();
  _renderHistEmptyNote(history ? history.length : 0);
}

export function _rangePillsHTML(ranges, activeKey, availableRanges, attrName, customLabel, showCustom = true) {
  const isEligible = (r) => _isRangeEligible(r, availableRanges);
  let html = ranges.map(r => {
    const disabled = r.key !== 'max' && !isEligible(r);
    const active = r.key === activeKey && !disabled;
    if (disabled) return '';
    return `<button class="chart-view-pill${active ? ' active' : ''}" data-${attrName}="${r.key}">${r.label || r.key}</button>`;
  }).join('');
  if (showCustom) {
    html += `<button class="chart-view-pill${activeKey === 'custom' ? ' active' : ''}" data-${attrName}="custom" data-tip="customDateRange" aria-haspopup="dialog" aria-expanded="false" aria-label="${customLabel}"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><rect x="1.5" y="3" width="13" height="11" rx="2"/><path d="M1.5 7h13M5 1v4M11 1v4"/></svg></button>`;
  }
  return html;
}

export function _updatePillUI(attrName, activeKey) {
  document.querySelectorAll(`[data-${attrName}]`).forEach(btn => {
    btn.classList.toggle('active', btn.getAttribute(`data-${attrName}`) === activeKey);
  });
  const active = document.querySelector(`[data-${attrName}="${activeKey}"]`);
  if (active) {
    active.classList.remove('range-changed');
    for (const a of active.getAnimations()) { a.cancel(); a.play(); }
  }
}

export function _updateRangeUI(activeKey) {
  _updatePillUI('range', activeKey);
}

export function _lsSetOrRemove(key, value) {
  if (value != null) localStorage.setItem(key, String(value));
  else localStorage.removeItem(key);
}

export function _applyChartRange(rangeKey) {
  if (rangeKey === _timeRange && rangeKey !== 'custom') return;
  _timeRange = rangeKey;
  const [since] = _rangeSinceUntil(rangeKey);
  _chartSince = since;
  _chartUntil = null;
  if (rangeKey !== 'custom') {
    localStorage.setItem(LS.CHART_RANGE, rangeKey);
    localStorage.removeItem(LS.CHART_SINCE);
    localStorage.removeItem(LS.CHART_UNTIL);
  }
  _updatePillUI('range', rangeKey);
  _fetchForRange(_openModelKey, rangeKey);
}

export function _applyHistRange(rangeKey) {
  // Re-selecting a range must re-apply it: the old early return kept a stale
  // `since` pinned by the (former) data-extent write, so clicking "Max" could
  // never clear it. Skip only when nothing would change.
  const [since, until] = _rangeSinceUntil(rangeKey);
  if (rangeKey === _histRangeKey && since === _histSince && until === _histUntil) return;
  _histRangeKey = rangeKey;
  localStorage.setItem(LS.HIST_RANGE, rangeKey);
  _histSince = since;
  _histUntil = until;
  _lsSetOrRemove(LS.HIST_SINCE, _histSince);
  _lsSetOrRemove(LS.HIST_UNTIL, _histUntil);
  const label = document.getElementById('hist-range-label');
  if (label) { label.textContent = _rangeLabel(_histSince, _histUntil); label.title = ''; }
  _renderHistWindowNotice();
  _updatePillUI('hist-range', rangeKey);
  const histBtn = document.getElementById('hist-custom-range');
  if (histBtn) histBtn.classList.remove('active');
  if (_histFetchFn) _histFetchFn(_openModelKey);
}

export function _applyCustomRange(since, until, target = 'chart') {
  const curS = target === 'history' ? _histSince : _chartSince;
  const curU = target === 'history' ? _histUntil : _chartUntil;
  const sinceSame = (since == null && curS == null) || (since != null && curS != null && _localDateISO(since) === _localDateISO(curS));
  const untilSame = (until == null && curU == null) || (until != null && curU != null && Math.abs(until - curU) < 1);
  if (sinceSame && untilSame && (target === 'history' || _timeRange === 'custom')) return;
  if (target === 'chart') {
    _chartSince = since;
    _chartUntil = until;
    _timeRange = 'custom';
    localStorage.setItem(LS.CHART_RANGE, 'custom');
    _lsSetOrRemove(LS.CHART_SINCE, since);
    _lsSetOrRemove(LS.CHART_UNTIL, until);
    _updatePillUI('range', 'custom');
    _fetchForRange(_openModelKey, 'custom');
  }
  if (target === 'history') {
    _histRangeKey = 'custom';
    localStorage.setItem(LS.HIST_RANGE, 'custom');
    _histSince = since;
    _histUntil = until;
    _lsSetOrRemove(LS.HIST_SINCE, since);
    _lsSetOrRemove(LS.HIST_UNTIL, until);
    const label = document.getElementById('hist-range-label');
    if (label) label.textContent = _rangeLabel(_histSince, _histUntil);
    _updatePillUI('hist-range', 'custom');
    const histBtn = document.getElementById('hist-custom-range');
    if (histBtn) histBtn.classList.add('active');
    if (_histFetchFn) _histFetchFn(_openModelKey);
  }
}

export function _fetchForRange(modelId, rangeKey, view) {
  if (state._backendDown) return;
  const requestedView = view || _selectedView();
  let since, until;
  if (rangeKey === 'custom') {
    since = _chartSince;
    until = _chartUntil;
  } else {
    [since, until] = _rangeSinceUntil(rangeKey);
  }
  _healthBuckets = null;

  // Health is a separate dataset from a separate endpoint; asking for the health
  // view starts that fetch instead of starting a benchmark fetch that could
  // repaint a health chart with benchmark series.
  if (requestedView === 'health') {
    _fetchHealthForRange(modelId, since);
    return;
  }

  const seq = beginFetch();
  fetchChartData(modelId, since, _calculateBuckets(), 'modal', 'benchmark', requestedView, until).then(data => {
    if (!data || _openModelKey !== modelId || !isFetchCurrent(seq, requestedView)) return;
    const buckets = _transformModalBuckets(data.buckets);
    if (_modalBucketsFn) _modalBucketsFn(buckets);
    if (!updateChartView('modal-chart', buckets, true, requestedView)) initChart('modal-chart', buckets, true, requestedView, '', false);
    const infoEl = document.getElementById('modal-info');
    if (infoEl && _modalInfoHTMLFn) {
      const entry = state._modelMap[modelId];
      if (entry) infoEl.innerHTML = _modalInfoHTMLFn(entry, state.metrics[modelId] || {});
    }
  }).catch(e => logError(logTag('Modal', '\u2190', 'Error', 'RangeFetch'), e))
  .finally(endFetch);
}

export function _fetchHealthForRange(modelId, since, switchChart = true) {
  const until = _chartUntil;
  const seq = beginFetch();
  fetchChartData(modelId, since, _calculateBuckets(), 'modal', 'health', 'health', until).then(data => {
    if (!data || _openModelKey !== modelId || !isFetchCurrent(seq, 'health')) return;
    _healthBuckets = _transformModalBuckets(data.buckets);
    if (switchChart) {
      if (!updateChartView('modal-chart', _healthBuckets, true, 'health')) initChart('modal-chart', _healthBuckets, true, 'health', '', false);
    }
  }).catch(e => logError(logTag('Modal', '\u2190', 'Error', 'HealthFetch'), e))
  .finally(endFetch);
}

export function _updateChartViewUI(view) {
  const speedBtn = document.getElementById('chart-view-speed');
  const consistencyBtn = document.getElementById('chart-view-consistency');
  const scoresBtn = document.getElementById('chart-view-scores');
  const healthBtn = document.getElementById('chart-view-health');
  if (speedBtn) speedBtn.classList.toggle('active', view === 'speed');
  if (consistencyBtn) consistencyBtn.classList.toggle('active', view === 'consistency');
  if (scoresBtn) scoresBtn.classList.toggle('active', view === 'scores');
  if (healthBtn) healthBtn.classList.toggle('active', view === 'health');
}

export function isDateRangePopoverOpen() { return !!_dateRangePopover; }
export function getDateRangePopover() { return _dateRangePopover; }

function _setExpanded(el, value) {
  if (el) el.setAttribute('aria-expanded', value ? 'true' : 'false');
}

export function _closeDateRangePopover({ restoreFocus = true } = {}) {
  const trigger = _dateRangeTrigger;
  const wasOpen = !!_dateRangePopover;
  if (_dateRangePopover) { _dateRangePopover.remove(); _dateRangePopover = null; }
  if (_dateRangeClickHandler) { document.removeEventListener('click', _dateRangeClickHandler); _dateRangeClickHandler = null; }
  document.removeEventListener('keydown', _dateRangeEscHandler, true);
  _dateRangeTrigger = null;
  _setExpanded(trigger, false);
  if (wasOpen && restoreFocus && trigger && trigger.isConnected) trigger.focus();
}

export function _dateRangeEscHandler(e) {
  if (e.key !== 'Escape' || !_dateRangePopover) return;
  _closeDateRangePopover();
  e.stopPropagation();
}

const _DATE_NAV_KEYS = ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'];

/** Pure calendar movement: one day, one week, or the Sunday/Saturday bounds. */
export function _dateNavTarget(iso, key) {
  if (!iso || !_DATE_NAV_KEYS.includes(key)) return null;
  const [y, m, d] = iso.split('-').map(Number);
  if (!y || !m || !d) return null;
  const dt = new Date(y, m - 1, d);
  if (key === 'ArrowLeft') dt.setDate(dt.getDate() - 1);
  else if (key === 'ArrowRight') dt.setDate(dt.getDate() + 1);
  else if (key === 'ArrowUp') dt.setDate(dt.getDate() - 7);
  else if (key === 'ArrowDown') dt.setDate(dt.getDate() + 7);
  else if (key === 'Home') dt.setDate(dt.getDate() - dt.getDay());
  else dt.setDate(dt.getDate() + (6 - dt.getDay()));
  return _localDateISO(dt.getTime() / 1000);
}

/**
 * Pure dismissal rule for the one document-level click listener: a click closes
 * the popover only when it lands outside both the popover and its trigger. The
 * trigger's subtree counts as inside, because a click on the button's own SVG
 * (`<rect>`, `<path>`) has the inner element as `target`.
 */
export function _dateRangeOutsideClickCloses(popover, target, trigger) {
  if (!popover || !target) return false;
  if (popover.contains(target)) return false;
  if (trigger && (target === trigger || (typeof trigger.contains === 'function' && trigger.contains(target)))) return false;
  return true;
}

// The trigger is a toggle, not an opener: a second click closes instead of
// closing and immediately re-opening (which also discarded a half-made range).
// A different trigger still switches the popover to its own range/target.
export function _toggleDateRangePicker(anchorEl, dataStartEpoch, target = 'chart') {
  if (isDateRangePopoverOpen() && _dateRangeTrigger === anchorEl) {
    _closeDateRangePopover();
    return;
  }
  _openDateRangePicker(anchorEl, dataStartEpoch, target);
}

// One owner for "this calendar day is outside the selectable range": before the
// model's first data day or after today. Out-of-range days are disabled
// controls (WCAG 1.4.3 inactive-component exemption), so the day-cell builder
// and the keyboard-navigation guard both ask this predicate.
export function _calendarDayOutOfRange(iso, todayISO, minISO) {
  return Boolean((minISO && iso < minISO) || iso > todayISO);
}

// One day cell's markup. The class and the `disabled` attribute are written
// together here, from the same predicate, so a cal-empty cell can never stay
// focusable and a focusable cell can never be dimmed as inactive.
export function _calendarDayCellHTML(iso, day, { todayISO, minISO, isStart = false, isEnd = false, isInRange = false } = {}) {
  const outOfRange = _calendarDayOutOfRange(iso, todayISO, minISO);
  let cls = 'cal-day';
  if (iso === todayISO) cls += ' cal-today';
  if (outOfRange) cls += ' cal-empty';
  if (isStart) cls += ' cal-range-start';
  if (isEnd) cls += ' cal-range-end';
  if (isInRange) cls += ' cal-in-range';
  const selected = isStart || isEnd ? ' aria-pressed="true"' : '';
  return `<button class="${cls}" data-drp-date="${iso}"${selected} ${outOfRange ? 'disabled' : ''}>${day}</button>`;
}

export function _openDateRangePicker(anchorEl, dataStartEpoch, target = 'chart') {
  _closeDateRangePopover({ restoreFocus: false });

  const now = new Date();
  const todayISO = _localDateISO(now.getTime() / 1000);
  const minISO = dataStartEpoch ? _localDateISO(dataStartEpoch) : '';

  const currentSince = target === 'history' ? _histSince : _chartSince;
  const currentUntil = target === 'history' ? _histUntil : _chartUntil;
  let selStart = currentSince ? _localDateISO(currentSince) : '';
  let selEnd = currentUntil ? _localDateISO(currentUntil) : '';

  let viewYear = selStart ? parseInt(selStart.substring(0, 4), 10) : now.getFullYear();
  let viewMonth = selStart ? parseInt(selStart.substring(5, 7), 10) - 1 : now.getMonth();

  const pop = document.createElement('div');
  pop.className = 'date-range-popover';
  pop.setAttribute('role', 'dialog');
  pop.setAttribute('aria-label', 'Select date range');

  const monthNames = ['January','February','March','April','May','June','July','August','September','October','November','December'];
  const dayNames = ['Su','Mo','Tu','We','Th','Fr','Sa'];

  const fmtDate = (iso) => {
    if (!iso) return '';
    const d = new Date(iso + 'T00:00:00');
    return d.toLocaleDateString([], { month: 'short', day: 'numeric' });
  };

  function renderFocusKey() {
    const el = document.activeElement;
    if (!el || !pop.contains(el) || !el.dataset) return '';
    if (el.dataset.drpDate) return `date:${el.dataset.drpDate}`;
    if (el.dataset.calDir) return `nav:${el.dataset.calDir}`;
    if (el.classList.contains('drp-apply')) return 'apply';
    if (el.classList.contains('drp-clear')) return 'clear';
    return '';
  }

  function restorePopoverFocus(key) {
    let el = null;
    if (key.startsWith('date:')) el = pop.querySelector(`[data-drp-date="${key.slice(5)}"]:not([disabled])`);
    else if (key.startsWith('nav:')) el = pop.querySelector(`[data-cal-dir="${key.slice(4)}"]`);
    else if (key === 'apply') el = pop.querySelector('.drp-apply:not([disabled])');
    else if (key === 'clear') el = pop.querySelector('.drp-clear');
    if (!el) el = pop.querySelector('[data-drp-date]:not([disabled])');
    if (!el) el = pop.querySelector('[data-cal-dir="-1"]');
    if (el) el.focus();
  }

  function moveDayFocus(fromIso, key) {
    const targetIso = _dateNavTarget(fromIso, key);
    if (!targetIso) return false;
    if (_calendarDayOutOfRange(targetIso, todayISO, minISO)) return false;
    const [ty, tm] = targetIso.split('-').map(Number);
    if (ty !== viewYear || tm - 1 !== viewMonth) {
      viewYear = ty;
      viewMonth = tm - 1;
      render();
    }
    const el = pop.querySelector(`[data-drp-date="${targetIso}"]:not([disabled])`);
    if (!el) return false;
    el.focus();
    return true;
  }

  function render() {
    const firstDay = new Date(viewYear, viewMonth, 1).getDay();
    const daysInMonth = new Date(viewYear, viewMonth + 1, 0).getDate();
    const selStartMs = selStart ? new Date(selStart + 'T00:00:00').getTime() : 0;
    const selEndMs = selEnd ? new Date(selEnd + 'T00:00:00').getTime() : 0;

    let grid = '';
    dayNames.forEach(d => { grid += `<span class="cal-dow">${d}</span>`; });
    for (let i = 0; i < firstDay; i++) grid += '<span></span>';
    for (let d = 1; d <= daysInMonth; d++) {
      const iso = `${viewYear}-${String(viewMonth + 1).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
      const dayMs = new Date(iso + 'T00:00:00').getTime();
      grid += _calendarDayCellHTML(iso, d, {
        todayISO,
        minISO,
        isStart: iso === selStart,
        isEnd: iso === selEnd,
        isInRange: Boolean(selStart && selEnd && dayMs > selStartMs && dayMs < selEndMs),
      });
    }

    // One owner for "what had focus": read the live control before the grid is
    // rebuilt, then restore that exact control (date cell or month nav) after.
    const restoreFocusKey = renderFocusKey();

    const statusText = !selStart ? 'Select start date'
      : !selEnd ? `${fmtDate(selStart)} \u2192 now`
      : `${fmtDate(selStart)} \u2192 ${fmtDate(selEnd)}`;

    pop.innerHTML = `
      <div class="cal-header">
        <button class="cal-nav" data-cal-dir="-1" aria-label="Previous month">&#8249;</button>
        <span class="cal-month">${monthNames[viewMonth]} ${viewYear}</span>
        <button class="cal-nav" data-cal-dir="1" aria-label="Next month">&#8250;</button>
      </div>
      <div class="drp-status${selEnd ? ' drp-status-complete' : ''}">${statusText}</div>
      <div class="cal-grid">${grid}</div>
      <div class="drp-actions">
        <button class="chart-view-pill drp-clear" type="button">Clear</button>
        <button class="chart-view-pill active drp-apply" type="button" ${!selStart ? 'disabled' : ''}>Apply</button>
      </div>
    `;

    restorePopoverFocus(restoreFocusKey);

    pop.querySelector('[data-cal-dir="-1"]')?.addEventListener('click', (e) => {
      e.stopPropagation();
      viewMonth--;
      if (viewMonth < 0) { viewMonth = 11; viewYear--; }
      render();
    });
    pop.querySelector('[data-cal-dir="1"]')?.addEventListener('click', (e) => {
      e.stopPropagation();
      viewMonth++;
      if (viewMonth > 11) { viewMonth = 0; viewYear++; }
      render();
    });

    pop.querySelector('.cal-grid')?.addEventListener('keydown', (e) => {
      const iso = e.target?.dataset?.drpDate;
      if (!iso || !_DATE_NAV_KEYS.includes(e.key)) return;
      e.preventDefault();
      moveDayFocus(iso, e.key);
    });

    pop.querySelectorAll('[data-drp-date]:not([disabled])').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const iso = btn.dataset.drpDate;
        if (!selStart || selEnd) {
          selStart = iso;
          selEnd = '';
        } else if (iso < selStart) {
          selEnd = selStart;
          selStart = iso;
        } else {
          selEnd = iso;
        }
        render();
      });
    });

    pop.querySelector('.drp-apply')?.addEventListener('click', (e) => {
      e.stopPropagation();
      if (!selStart) { _closeDateRangePopover(); return; }
      const [sy, sm, sd] = selStart.split('-').map(Number);
      const since = new Date(sy, sm - 1, sd).getTime() / 1000;
      let until = null;
      if (selEnd) {
        const [ey, em, ed] = selEnd.split('-').map(Number);
        until = new Date(ey, em - 1, ed, 23, 59, 59).getTime() / 1000;
      }
      _applyCustomRange(since, until, target);
      _closeDateRangePopover();
    });

    pop.querySelector('.drp-clear')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const { chart, history } = defaultRangeKeys();
      if (target === 'history') _applyHistRange(history);
      else _applyChartRange(chart);
      _closeDateRangePopover();
    });
  }

  render();

  const rect = anchorEl.getBoundingClientRect();
  const popW = 268;
  const isMobile = window.innerWidth < 640;
  if (isMobile) {
    pop.style.cssText = 'position:fixed;bottom:0;left:0;right:0;';
  } else {
    pop.style.cssText = `position:fixed;top:-9999px;left:0;width:${popW}px;`;
  }

  document.body.appendChild(pop);

  if (!isMobile) {
    const popH = pop.offsetHeight;
    let top = rect.bottom + 6;
    let left = rect.left + rect.width / 2 - popW / 2;
    if (top + popH > window.innerHeight - 8) top = rect.top - popH - 6;
    if (top < 8) top = 8;
    if (left + popW > window.innerWidth - 8) left = window.innerWidth - popW - 8;
    if (left < 8) left = 8;
    pop.style.top = `${top}px`;
    pop.style.left = `${left}px`;
  }
  _dateRangePopover = pop;
  _dateRangeTrigger = anchorEl;
  anchorEl.setAttribute('aria-haspopup', 'dialog');
  _setExpanded(anchorEl, true);

  _dateRangeClickHandler = (e) => {
    if (_dateRangeOutsideClickCloses(_dateRangePopover, e.target, _dateRangeTrigger)) {
      // The click already moved focus where the user aimed it; do not steal it back.
      _closeDateRangePopover({ restoreFocus: false });
    }
  };
  restorePopoverFocus('');
  setTimeout(() => {
    // One persistent listener, removed by _closeDateRangePopover(). A one-shot
    // listener would be consumed by the first inside click (status line, month
    // label, empty cell) and leave the popover with no outside-click dismissal.
    // If the popover was closed before this timer fired, do not leak the listener.
    if (!_dateRangePopover || !_dateRangeClickHandler) return;
    document.addEventListener('click', _dateRangeClickHandler);
  }, 0);
  // Capture phase: the document-level Escape handler in app.js closes the
  // whole modal, and it was registered first, so stopPropagation in the bubble
  // phase would arrive too late.
  document.addEventListener('keydown', _dateRangeEscHandler, true);
}

export function resetRangeState() {
  _closeDateRangePopover({ restoreFocus: false });
  _chartSince = null;
  _chartUntil = null;
  _histSince = null;
  _histUntil = null;
  _histDataStart = null;
  _histRangeKey = null;
  _timeRange = null;
  // _fetchSeq is deliberately NOT reset: it is monotonic so that a response
  // from a previous open can never look current after close → reopen.
  _healthBuckets = null;
}

export function initRangeStateForOpen(rangeKey, ranges, isHistEligible, defaultHistRange) {
  _timeRange = rangeKey;
  if (rangeKey === 'custom') {
    const savedSince = localStorage.getItem(LS.CHART_SINCE);
    const savedUntil = localStorage.getItem(LS.CHART_UNTIL);
    _chartSince = savedSince ? Number(savedSince) : null;
    _chartUntil = savedUntil ? Number(savedUntil) : null;
  } else {
    [_chartSince, _chartUntil] = _rangeSinceUntil(rangeKey);
  }
  // A named preset always means "this window from now"; a stored absolute
  // `since` is the day it was saved, not the window the user picked. Persist
  // the resolved key (the caller may have rolled an ineligible saved range) so
  // the stored preference names what is actually shown. `custom` keeps its
  // absolute pair verbatim.
  if (rangeKey !== 'custom') {
    if (localStorage.getItem(LS.CHART_RANGE) !== rangeKey) localStorage.setItem(LS.CHART_RANGE, rangeKey);
    localStorage.removeItem(LS.CHART_SINCE);
    localStorage.removeItem(LS.CHART_UNTIL);
  }

  const savedHistRange = localStorage.getItem(LS.HIST_RANGE);
  const savedHistSince = localStorage.getItem(LS.HIST_SINCE);
  const savedHistUntil = localStorage.getItem(LS.HIST_UNTIL);
  if (savedHistRange && savedHistRange !== 'custom') {
    // Saved named preset: discard the frozen absolute pair, revalidate the key
    // against this model's eligibility, and recompute the window at open time.
    // A saved `max` stays `max` with since=null.
    const key = resolveRangeKey(savedHistRange, ranges, isHistEligible);
    _histRangeKey = key;
    [_histSince, _histUntil] = _rangeSinceUntil(key);
    localStorage.setItem(LS.HIST_RANGE, key);
    _lsSetOrRemove(LS.HIST_SINCE, _histSince);
    _lsSetOrRemove(LS.HIST_UNTIL, _histUntil);
  } else if (savedHistRange === 'custom' || savedHistSince || savedHistUntil) {
    // A custom pair is the one thing an absolute window means verbatim.
    _histRangeKey = 'custom';
    _histSince = savedHistSince ? Number(savedHistSince) : null;
    _histUntil = savedHistUntil ? Number(savedHistUntil) : null;
  } else {
    let histRange = defaultHistRange;
    const histR = ranges.find(r => r.key === histRange);
    if (histR && !isHistEligible(histR)) {
      const candidates = ranges.filter(r => isHistEligible(r) && r.key !== 'max').sort((a, b) => a.seconds - b.seconds);
      histRange = candidates.length > 0 ? candidates[0].key : 'max';
    }
    _histRangeKey = histRange;
    localStorage.setItem(LS.HIST_RANGE, histRange);
    const [histSince, histUntil] = _rangeSinceUntil(histRange);
    _histSince = histSince;
    _histUntil = histUntil;
    _lsSetOrRemove(LS.HIST_SINCE, _histSince);
    _lsSetOrRemove(LS.HIST_UNTIL, _histUntil);
  }
  return { chartSince: _chartSince, chartUntil: _chartUntil, histSince: _histSince, histUntil: _histUntil, histRangeKey: _histRangeKey };
}
