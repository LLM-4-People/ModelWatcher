// Modal time-range state + date-range picker. Manages chart and history range
// independently, persists to localStorage, and provides the shared fetch
// functions (_fetchForRange, _fetchHealthForRange) with a race-guard counter.
import { state, LS, storageGet, storageSet, storageRemove } from './state.js';
import { logError, logTag, esc, isMobileViewport, _localDateISO, focusIfRendered } from './utils.js';
import { fetchChartData, requestRefusal } from './api.js';
import { emptyChartText, emptyChartState, NO_RECORDS_TEXT } from './format.js';
import { _transformModalBuckets, _calculateBuckets, initChart, updateChartView, setChartPlaceholder } from './chart.js';
import { closeDatePicker } from './datepicker.js';

let _fetchSeq = 0;
let _chartSince = null;
let _chartUntil = null;
let _histSince = null;
let _histUntil = null;
let _histRangeKey = null;
let _histDataStart = null;
let _timeRange = null;
let _healthBuckets = null;
let _openModelKey = null;
let _inflightFetches = 0;
// History request lifecycle for the open model. The empty note may only claim
// "no records" after a completed successful response; 'failed' is reported as a
// failure with a retry, never as an empty model.
let _histStatus = 'idle';
// The note's last written signature. Re-rendering an unchanged note was
// removing a focused Retry and replacing it with an identical button, so the
// writer skips a no-op (and therefore keeps the focus).
let _histNoteSig = null;

let _histFetchFn = null;
let _histWindowResetFn = null;
let _histFocusHandoffFn = null;
let _modalBucketsFn = null;
let _modalInfoRepaintFn = null;

export function setHistFetchFn(fn) { _histFetchFn = fn; }
// The history owner registers its stable focus landing here. The note owns the
// Retry control and must hand focus off before it clears that control, but it
// cannot import the history module back without a cycle.
export function setHistFocusHandoffFn(fn) { _histFocusHandoffFn = fn; }
// The history owner registers the one "a new window starts" reset here. The
// range module owns what a window IS, so it also owns when every cache built
// under the previous one stops being usable.
export function setHistWindowResetFn(fn) { _histWindowResetFn = fn; }
export function setModalBucketsFn(fn) { _modalBucketsFn = fn; }
export function setModalInfoRepaintFn(fn) { _modalInfoRepaintFn = fn; }
export function setOpenModelKey(key) { _openModelKey = key; }
export function setHealthBuckets(b) { _healthBuckets = b; }
export function getHealthBuckets() { return _healthBuckets; }
export function getHistSince() { return _histSince; }
export function getHistUntil() { return _histUntil; }
export function getChartSince() { return _chartSince; }
export function getChartUntil() { return _chartUntil; }
export function getTimeRange() { return _timeRange; }
// The history fetch owner reports its lifecycle here, so the note cannot be
// painted before the request settles (the modal's deferred slot renders first).
export function setHistFetchStatus(status) { _histStatus = status; }

// Initial chart/history ranges come from the backend's resolved map
// (app.yaml time_range defaults -> /api/config time_range_defaults), so a
// reconfigured time_ranges list can never select a key that does not exist.
// Paths here (modal open, date-range Clear) share this one resolution.
// A missing config is `null`, never `undefined`: initRangeStateForOpen must not
// persist a key it could not resolve.
export function defaultRangeKeys() {
  const defaults = state.timeRangeDefaults || {};
  const mobile = isMobileViewport();
  const chart = mobile ? defaults.chart_mobile : defaults.chart;
  const history = mobile ? defaults.history_mobile : defaults.history;
  return { chart: chart || null, history: history || null };
}

// ── Fetch sequencing ────────────────────────────────────────────────────────
// One owner for "which fetch may still render". Every network entry point calls
// beginFetch() exactly once and settles it with endFetch() on every exit path.
// A response renders only while its sequence is newest AND the view it was
// started for is still the selected view; the view is never re-derived at
// resolve time. The counter is monotonic across modal opens, so a close/reopen
// can never make an old response look current.
function _selectedView() {
  const v = (storageGet(LS.CHART_VIEW) || '').trim();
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

// Range eligibility has exactly one owner: the server's list for this model
// (`available_ranges` for the chart, `history_ranges` for the table). `max` is a
// selectable key like any other - the server omits it when the model has nothing
// to plot - so it must never be admitted on the client's own authority.
export function _isRangeEligible(r, availableRanges) {
  return Array.isArray(availableRanges) && availableRanges.includes(r.key);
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

// The identity of the history window a cached page was fetched under: the
// resolved range key plus the absolute since/until pair that request carried.
// The sort is a separate axis (a sort change refetches inside the same window)
// and a timestamp is not an identity (two windows can start at the same
// instant). `modal-history.js` tags both cached tabs with this value and
// compares it again at read time, so the tag's shape has exactly one owner here.
export function histWindowTag(since = _histSince, until = _histUntil) {
  return JSON.stringify([_histRangeKey ?? null, since ?? null, until ?? null]);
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

// Shown when the model's server list offers no selectable preset. "All time"
// would claim a window the table never selected; this says exactly what the pill
// row shows (no preset, only the calendar).
export const NO_RANGE_TEXT = 'No selectable range';

function _histRangeText() {
  if (_histRangeKey == null) return NO_RANGE_TEXT;
  return _rangeLabel(_histSince, _histUntil);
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

function _renderHistWindowNotice() {
  const el = document.getElementById('hist-window-notice');
  if (!el) return;
  const dataStart = state.metrics?.[_openModelKey]?.data_start_epoch;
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

// The history table's empty note. One owner for the wording, derived from the
// request lifecycle (a failed fetch is not an empty model), the retained-row
// fact, and the selected window. The client cannot tell "never tested" from
// "every row was pruned" - both leave `data_start_epoch` null - so that
// sentence is true for both. A failure offers the same fetch owner again.
function _histEmptyNote(count) {
  if (_histStatus === 'failed') {
    // A refusal is the server's own answer, not a failed connection. A
    // permanent 4xx prints its sentence with no Retry (the same window would be
    // refused again); a transient 4xx or a 5xx keeps the Retry control. The slot
    // is per model and tagged with the request sequence, so it cannot be a
    // previous window's message.
    const refusal = requestRefusal('history', _openModelKey);
    if (refusal) return { text: refusal.text ?? refusal, retry: refusal.retry === true };
    return { text: 'Could not load history.', retry: true };
  }
  if (_histStatus !== 'done' || count > 0) return null;
  const dataStart = state.metrics?.[_openModelKey]?.data_start_epoch;
  if (_histWindowNotice(dataStart, _histSince)) return null;
  if (_histSince == null) return { text: NO_RECORDS_TEXT, retry: false };
  return { text: 'No records in this window.', retry: false };
}

function _renderHistEmptyNote(count) {
  const el = document.getElementById('hist-empty-note');
  if (!el) return;
  const note = _histEmptyNote(count);
  const signature = note ? `${note.text}\u0000${note.retry}` : '';
  // An unchanged note is already on screen. Rewriting it would replace a focused
  // Retry with an identical button and drop focus to <body>; a live prepend or a
  // repeated pending render must not do that.
  if (signature === _histNoteSig) return;
  // The control being removed may own focus. Hand it to the history surface
  // before the write, so a successful retry and a second failure both keep focus
  // inside the open dialog. The history module registers the landing through
  // `setHistFocusHandoffFn` (it cannot be imported back here without a cycle).
  if (_histFocusHandoffFn && typeof el.contains === 'function'
      && el.contains(document.activeElement)) {
    focusIfRendered(_histFocusHandoffFn());
  }
  _histNoteSig = signature;
  if (!note) {
    el.hidden = true;
    el.textContent = '';
    return;
  }
  el.hidden = false;
  el.textContent = note.text;
  if (!note.retry) return;
  el.innerHTML = `<span>${esc(note.text)}</span><button type="button" class="chart-view-pill hist-retry">Retry</button>`;
  const btn = el.querySelector('.hist-retry');
  if (btn) btn.addEventListener('click', () => { if (_histFetchFn) _histFetchFn(_openModelKey); });
}

// The stable control a released chart placeholder hands focus to in this
// dialog: the active range pill is nearest, then the active view pill, then the
// dialog's close button. The card surface supplies its own control; focusing a
// generic [data-focus-key] here would land on an arbitrary element.
export function modalChartFocusFallback() {
  return document.querySelector('#modal-body [data-range].active')
    || document.querySelector('#modal-body [data-view].active')
    || document.getElementById('modal-close');
}

// The modal chart's resolved no-series state. The facts come from data the page
// already holds: `data_start_epoch` (retained rows exist), the registry archive
// flag, and whether the request was bounded or failed. A failed fetch offers the
// caller's own fetch owner again; it is never reported as "no data".
function _renderChartEmpty(modelId, { failed, since, until, retry, tooFew, view, refusal }) {
  if (_openModelKey !== modelId) return;
  const entry = state._modelMap?.[modelId];
  const data = state.metrics?.[modelId] || {};
  const facts = {
    failed: !!failed,
    archived: !!entry?.archived,
    hasData: data.data_start_epoch != null,
    windowEmpty: since != null || until != null,
    tooFew: !!tooFew,
    // This renderer only paints the detail view's chart: the word owner uses
    // the surface to point at the History table below instead of at "the detail
    // view", which is where the reader already is.
    surface: 'modal',
    // The requested view is the renderer's own state. An empty window cannot
    // say whether it lacks benchmark or health rows, so the caller that knows
    // which fetch failed must pass it through.
    view,
  };
  const text = refusal ? (refusal.text ?? refusal) : emptyChartText(facts);
  const phState = emptyChartState(facts);
  if (refusal && refusal.retry !== true) {
    // A permanent refusal is a statement about the request, not a transient
    // failure: the same window would be refused again, so no Retry control is
    // offered and no lower preset is chosen for the reader. The server's
    // sentence is the one message; `esc` treats it as text, never as markup.
    setChartPlaceholder('modal-chart', esc(text), { phState, focusFallback: modalChartFocusFallback });
    return;
  }
  if (!failed && !refusal) { setChartPlaceholder('modal-chart', esc(text), { phState, focusFallback: modalChartFocusFallback }); return; }
  const ph = setChartPlaceholder(
    'modal-chart',
    `<span>${esc(text)}</span><button type="button" class="chart-view-pill chart-retry">Retry</button>`,
    { interactive: true, phState, focusFallback: modalChartFocusFallback },
  );
  const btn = ph ? ph.querySelector('.chart-retry') : null;
  if (btn && typeof retry === 'function') btn.addEventListener('click', retry);
}

// The saved named preset -> eligible key. One owner for the chart and history
// paths: the chart's order is largest eligible at or below the saved duration,
// else the smallest eligible above it, else `max`. `max` is a selectable key like
// any other: it survives only while the server included it, because the server
// omits it for a model with nothing to plot. Nothing eligible returns `null` -
// the caller renders the "no selectable range" state instead of an unlabelled
// All time.
export function resolveRangeKey(savedKey, ranges, isEligible) {
  const eligible = ranges.filter(r => isEligible(r));
  if (!eligible.length) return null;
  if (eligible.some(r => r.key === savedKey)) return savedKey;
  const savedR = ranges.find(r => r.key === savedKey);
  const savedSec = savedR?.seconds || 0;
  const candidates = eligible.filter(r => r.key !== 'max');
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

// The configured default is a preference, not a guarantee. An unset default
// resolves like any unknown key (the largest eligible window); a configured one
// the model cannot fill falls to the smallest eligible window, because a table
// default should start narrow rather than jump to all time.
export function resolveDefaultKey(preferred, ranges, isEligible) {
  const configured = !!preferred && ranges.some(r => r.key === preferred);
  if (!configured) return resolveRangeKey('', ranges, isEligible);
  const r = ranges.find(x => x.key === preferred);
  if (isEligible(r)) return preferred;
  const candidates = ranges.filter(x => x.key !== 'max' && isEligible(x))
    .sort((a, b) => a.seconds - b.seconds);
  return candidates.length ? candidates[0].key : resolveRangeKey('', ranges, isEligible);
}

// Persist a resolved key only when it does not replace a preference the user
// can still rely on. Resolution is model-local (eligibility comes from the
// model being opened) while storage is global, so a per-model fallback must
// stay an in-memory choice for this open: one visit to an archived or empty
// model rolled a saved 4h/12h to `max` and every later model opened All-time.
// The two safe writes are an eligible saved preset (the key the user picked) and
// a first run that resolved a real window. `max` is the no-eligible-window
// fallback, so without a saved preference it is never adopted globally. A key
// the configured list no longer names is a retired preset and may be replaced.
function _persistResolvedKey(savedKey, rangeKey, ranges) {
  if (rangeKey == null) return false;
  if (!savedKey) return rangeKey !== 'max';
  if (savedKey === rangeKey) return true;
  return !ranges.some(r => r.key === savedKey);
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
    label.textContent = _histRangeText();
    label.title = (_histSince == null && _histUntil == null && _histDataStart != null)
      ? `Earliest loaded record: ${new Date(_histDataStart * 1000).toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' })}`
      : '';
  }
  _renderHistWindowNotice();
  _renderHistEmptyNote(history ? history.length : 0);
}

export function _rangePillsHTML(ranges, activeKey, availableRanges, attrName, customLabel, showCustom = true, isEligible = _isRangeEligible) {
  const eligible = ranges.filter(r => isEligible(r, availableRanges));
  // No eligible preset is a state of its own: say so instead of leaving a row
  // that shows only the calendar under an "All time" label.
  let html = eligible.length
    ? ''
    : `<span class="text-[10px] text-text-muted">${NO_RANGE_TEXT}</span>`;
  html += eligible.map(r => {
    const active = r.key === activeKey;
    return `<button type="button" class="chart-view-pill${active ? ' active' : ''}" data-${attrName}="${r.key}" aria-pressed="${active}">${r.label || r.key}</button>`;
  }).join('');
  if (showCustom) {
    html += `<button type="button" class="chart-view-pill${activeKey === 'custom' ? ' active' : ''}" data-${attrName}="custom" data-tip="customDateRange" aria-haspopup="dialog" aria-expanded="false" aria-label="${customLabel}"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><rect x="1.5" y="3" width="13" height="11" rx="2"/><path d="M1.5 7h13M5 1v4M11 1v4"/></svg></button>`;
  }
  return html;
}

export function _updatePillUI(attrName, activeKey) {
  document.querySelectorAll(`[data-${attrName}]`).forEach(btn => {
    const on = btn.getAttribute(`data-${attrName}`) === activeKey;
    btn.classList.toggle('active', on);
    // The custom-range opener advertises aria-haspopup/aria-expanded (it opens a
    // dialog, it is not a pressed state); every other pill is a toggle button.
    if (!btn.hasAttribute('aria-haspopup')) btn.setAttribute('aria-pressed', String(on));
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
  // `setItem(k, undefined)` stores the literal "undefined"; a resolved range is
  // always a key or a finite epoch.
  if (value != null && value !== '') storageSet(key, value);
  else storageRemove(key);
}

export function _applyChartRange(rangeKey) {
  // `null` is a real state (the model offers no selectable preset): the chart
  // still fetches the all-time window, and no pill is active. `undefined` means
  // the caller resolved nothing at all, which must not clear a selection.
  if (rangeKey === undefined) return;
  if (rangeKey === _timeRange && rangeKey !== 'custom') return;
  _timeRange = rangeKey;
  const [since] = _rangeSinceUntil(rangeKey);
  _chartSince = since;
  _chartUntil = null;
  if (rangeKey !== 'custom') {
    _lsSetOrRemove(LS.CHART_RANGE, rangeKey);
    storageRemove(LS.CHART_SINCE);
    storageRemove(LS.CHART_UNTIL);
  }
  _updatePillUI('range', rangeKey);
  _fetchForRange(_openModelKey, rangeKey);
}

// A window is a filter over EVERY cached history page, not only the tab that is
// visible when it changes: the other tab's rows and its load-more cursor belong
// to the previous window, and rendering or paginating them under the new label
// is a data-truth defect. Both tabs are dropped here, symmetric with the
// benchmark-bucket clear in _fetchForRange(); the active tab's fetch refills it.
function _resetHistoryWindow() {
  if (_histWindowResetFn) _histWindowResetFn();
}

export function _applyHistRange(rangeKey) {
  // Re-selecting a range must re-apply it: the old early return kept a stale
  // `since` pinned by the (former) data-extent write, so clicking "Max" could
  // never clear it. Skip only when nothing would change. `null` is the "no
  // selectable preset" state: an all-time fetch whose label says so.
  if (rangeKey === undefined) return;
  const [since, until] = _rangeSinceUntil(rangeKey);
  if (rangeKey === _histRangeKey && since === _histSince && until === _histUntil) return;
  _histRangeKey = rangeKey;
  _lsSetOrRemove(LS.HIST_RANGE, rangeKey);
  _histSince = since;
  _histUntil = until;
  _lsSetOrRemove(LS.HIST_SINCE, _histSince);
  _lsSetOrRemove(LS.HIST_UNTIL, _histUntil);
  _resetHistoryWindow();
  const label = document.getElementById('hist-range-label');
  if (label) { label.textContent = _histRangeText(); label.title = ''; }
  _renderHistWindowNotice();
  _updatePillUI('hist-range', rangeKey);
  if (_histFetchFn) _histFetchFn(_openModelKey);
}

export function _applyCustomRange(since, until, target = 'chart') {
  const curS = target === 'history' ? _histSince : _chartSince;
  const curU = target === 'history' ? _histUntil : _chartUntil;
  const sinceSame = (since == null && curS == null) || (since != null && curS != null && _localDateISO(since) === _localDateISO(curS));
  // 1 ms, not 1 s: a legacy saved bound of 23:59:59.000 is one second short of
  // the day, and a 1 s tolerance called it "unchanged", keeping the defect
  // after the picker started sending the day's last instant (next midnight
  // minus 1e-6). Re-applying the same window still matches exactly.
  const untilSame = (until == null && curU == null) || (until != null && curU != null && Math.abs(until - curU) < 1e-3);
  if (sinceSame && untilSame && (target === 'history' || _timeRange === 'custom')) return;
  if (target === 'chart') {
    _chartSince = since;
    _chartUntil = until;
    _timeRange = 'custom';
    storageSet(LS.CHART_RANGE, 'custom');
    _lsSetOrRemove(LS.CHART_SINCE, since);
    _lsSetOrRemove(LS.CHART_UNTIL, until);
    _updatePillUI('range', 'custom');
    _fetchForRange(_openModelKey, 'custom');
  }
  if (target === 'history') {
    _histRangeKey = 'custom';
    storageSet(LS.HIST_RANGE, 'custom');
    _histSince = since;
    _histUntil = until;
    _lsSetOrRemove(LS.HIST_SINCE, since);
    _lsSetOrRemove(LS.HIST_UNTIL, until);
    _resetHistoryWindow();
    const label = document.getElementById('hist-range-label');
    if (label) label.textContent = _histRangeText();
    _updatePillUI('hist-range', 'custom');
    if (_histFetchFn) _histFetchFn(_openModelKey);
  }
}

export function _fetchForRange(modelId, rangeKey, view) {
  const requestedView = view || _selectedView();
  let since, until;
  if (rangeKey === 'custom') {
    since = _chartSince;
    until = _chartUntil;
  } else {
    [since, until] = _rangeSinceUntil(rangeKey);
  }
  _healthBuckets = null;
  // A range is a window for EVERY view, so both bucket caches are invalidated
  // together. The benchmark buckets live in modal.js (`_modalBuckets`, written
  // only through setModalBucketsFn and cleared only on open/close) and the view
  // pill treats a non-empty list as current, so a range change made while the
  // Health view was selected left the old window's benchmark series to be
  // repainted under the new pill. Clearing both here puts the pill's existing
  // refetch branch back in charge; selecting a view without changing the range
  // never reaches this function, so the same-window cache is still reused.
  if (_modalBucketsFn) _modalBucketsFn([]);

  // Health is a separate dataset from a separate endpoint; asking for the health
  // view starts that fetch instead of starting a benchmark fetch that could
  // repaint a health chart with benchmark series.
  if (requestedView === 'health') {
    _fetchHealthForRange(modelId, since);
    return;
  }

  const seq = beginFetch();
  const retry = () => _fetchForRange(modelId, _timeRange, requestedView);
  const failed = () => {
    if (_openModelKey !== modelId || !isFetchCurrent(seq, requestedView)) return;
    _renderChartEmpty(modelId, { failed: true, since, until, retry, view: requestedView });
  };
  // A down backend short-circuits before any request; that is not "no data".
  if (state._backendDown) {
    _renderChartEmpty(modelId, { failed: true, since, until, retry, view: requestedView });
    endFetch();
    return;
  }
  fetchChartData(modelId, since, _calculateBuckets(), 'modal', 'benchmark', requestedView, until).then(data => {
    if (_openModelKey !== modelId || !isFetchCurrent(seq, requestedView)) return;
    if (!data) {
      _renderChartEmpty(modelId, {
        failed: true, since, until, retry, view: requestedView,
        refusal: requestRefusal('chart', modelId),
      });
      return;
    }
    const buckets = _transformModalBuckets(data.buckets);
    if (buckets.length < 2) {
      // A completed response with nothing to plot is an empty state, never a
      // permanent "Loading chart…". One bucket is data with no line to draw.
      _renderChartEmpty(modelId, {
        failed: false, since, until, tooFew: buckets.length === 1, view: requestedView,
      });
      return;
    }
    if (_modalBucketsFn) _modalBucketsFn(buckets);
    if (!updateChartView('modal-chart', buckets, true, requestedView, modelId)) initChart('modal-chart', buckets, true, requestedView, modelId, false, modalChartFocusFallback);
    // The modal owns the #modal-info repaint (and its focus preservation); the
    // chart answer only supplies the reason to repaint.
    if (_modalInfoRepaintFn) _modalInfoRepaintFn(modelId);
  }).catch(e => { logError(logTag('Modal', '\u2190', 'Error', 'RangeFetch'), e); failed(); })
  .finally(endFetch);
}

export function _fetchHealthForRange(modelId, since, switchChart = true) {
  const until = _chartUntil;
  const seq = beginFetch();
  const retry = () => _fetchHealthForRange(modelId, since, true);
  if (state._backendDown) {
    if (switchChart) _renderChartEmpty(modelId, { failed: true, since, until, retry, view: 'health' });
    endFetch();
    return;
  }
  fetchChartData(modelId, since, _calculateBuckets(), 'modal', 'health', 'health', until).then(data => {
    if (_openModelKey !== modelId || !isFetchCurrent(seq, 'health')) return;
    if (!data) {
      if (switchChart) {
        _renderChartEmpty(modelId, {
          failed: true, since, until, retry, view: 'health',
          refusal: requestRefusal('chart', modelId),
        });
      }
      return;
    }
    _healthBuckets = _transformModalBuckets(data.buckets);
    if (_healthBuckets.length < 2) {
      if (switchChart) {
        _renderChartEmpty(modelId, {
          failed: false, since, until, tooFew: _healthBuckets.length === 1, view: 'health',
        });
      }
      return;
    }
    if (switchChart) {
      if (!updateChartView('modal-chart', _healthBuckets, true, 'health', modelId)) initChart('modal-chart', _healthBuckets, true, 'health', modelId, false, modalChartFocusFallback);
    }
  }).catch(e => {
    logError(logTag('Modal', '\u2190', 'Error', 'HealthFetch'), e);
    if (switchChart && _openModelKey === modelId && isFetchCurrent(seq, 'health')) {
      _renderChartEmpty(modelId, { failed: true, since, until, retry, view: 'health' });
    }
  })
  .finally(endFetch);
}

export function _updateChartViewUI(view) {
  const speedBtn = document.getElementById('chart-view-speed');
  const consistencyBtn = document.getElementById('chart-view-consistency');
  const scoresBtn = document.getElementById('chart-view-scores');
  const healthBtn = document.getElementById('chart-view-health');
  const apply = (btn, on) => {
    if (!btn) return;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-pressed', String(on));
  };
  apply(speedBtn, view === 'speed');
  apply(consistencyBtn, view === 'consistency');
  apply(scoresBtn, view === 'scores');
  apply(healthBtn, view === 'health');
}

export function resetRangeState() {
  closeDatePicker({ restoreFocus: false });
  _chartSince = null;
  _chartUntil = null;
  _histSince = null;
  _histUntil = null;
  _histDataStart = null;
  _histRangeKey = null;
  _timeRange = null;
  _histStatus = 'idle';
  _histNoteSig = null;
  // _fetchSeq is deliberately NOT reset: it is monotonic so that a response
  // from a previous open can never look current after close → reopen.
  _healthBuckets = null;
}

export function initRangeStateForOpen(rangeKey, ranges, isHistEligible, defaultHistRange) {
  // A new open never inherits the previous model's request outcome; the slot
  // may not exist yet, so the note must stay silent until this open's fetch
  // reports back.
  _histStatus = 'idle';
  _histNoteSig = null;
  if (!Array.isArray(ranges) || ranges.length === 0) {
    // /api/config has not arrived, so no key can be resolved against the
    // configured list. Resolving anyway wrote `max` over the saved chart and
    // history preferences (and the literal "undefined" when no default slot
    // existed), and the write was permanent: reopening after config arrived
    // restored the corrupted value. Persist nothing and leave the range
    // unselected; reopening after config applies the saved preference.
    _timeRange = null;
    _chartSince = null;
    _chartUntil = null;
    _histSince = null;
    _histUntil = null;
    _histRangeKey = null;
    return { chartSince: null, chartUntil: null, histSince: null, histUntil: null, histRangeKey: null };
  }
  _timeRange = rangeKey;
  if (rangeKey === 'custom') {
    const savedSince = storageGet(LS.CHART_SINCE);
    const savedUntil = storageGet(LS.CHART_UNTIL);
    _chartSince = savedSince ? Number(savedSince) : null;
    _chartUntil = savedUntil ? Number(savedUntil) : null;
  } else {
    [_chartSince, _chartUntil] = _rangeSinceUntil(rangeKey);
  }
  // A named preset always means "this window from now"; a stored absolute
  // `since` is the day it was saved, not the window the user picked. Write the
  // resolved key only when it is the key the user picked (or this first open
  // resolved a real window): a fallback rolled for this model is shown for this
  // open and must not replace the global preference. A saved chart `custom` is
  // revalidated through `resolveRangeKey` like any retired key and may resolve
  // to a named preset; only the history table restores its absolute pair
  // verbatim.
  const savedChartRange = storageGet(LS.CHART_RANGE);
  if (rangeKey !== 'custom') {
    if (_persistResolvedKey(savedChartRange, rangeKey, ranges)) {
      storageSet(LS.CHART_RANGE, rangeKey);
      storageRemove(LS.CHART_SINCE);
      storageRemove(LS.CHART_UNTIL);
    }
  }

  const savedHistRange = storageGet(LS.HIST_RANGE);
  const savedHistSince = storageGet(LS.HIST_SINCE);
  const savedHistUntil = storageGet(LS.HIST_UNTIL);
  if (savedHistRange && savedHistRange !== 'custom') {
    // Saved named preset: discard the frozen absolute pair, revalidate the key
    // against this model's eligibility, and recompute the window at open time.
    // A saved `max` stays `max` with since=null. A roll is per-open: persist it
    // only when it does not replace a still-configured saved preference.
    const key = resolveRangeKey(savedHistRange, ranges, isHistEligible);
    _histRangeKey = key;
    [_histSince, _histUntil] = _rangeSinceUntil(key);
    if (_persistResolvedKey(savedHistRange, key, ranges)) {
      storageSet(LS.HIST_RANGE, key);
      _lsSetOrRemove(LS.HIST_SINCE, _histSince);
      _lsSetOrRemove(LS.HIST_UNTIL, _histUntil);
    }
  } else if (savedHistRange === 'custom' || savedHistSince || savedHistUntil) {
    // A custom pair is the one thing an absolute window means verbatim.
    _histRangeKey = 'custom';
    _histSince = savedHistSince ? Number(savedHistSince) : null;
    _histUntil = savedHistUntil ? Number(savedHistUntil) : null;
  } else {
    // The configured default is resolved against this model's server list by
    // the one default owner: an unset/unknown default becomes the largest
    // eligible window, a configured one the model cannot fill becomes the
    // smallest eligible window, and nothing eligible is `null`.
    const histRange = resolveDefaultKey(defaultHistRange, ranges, isHistEligible);
    _histRangeKey = histRange;
    [_histSince, _histUntil] = _rangeSinceUntil(histRange);
    if (_persistResolvedKey(null, histRange, ranges)) {
      _lsSetOrRemove(LS.HIST_RANGE, histRange);
      _lsSetOrRemove(LS.HIST_SINCE, _histSince);
      _lsSetOrRemove(LS.HIST_UNTIL, _histUntil);
    }
  }
  return { chartSince: _chartSince, chartUntil: _chartUntil, histSince: _histSince, histUntil: _histUntil, histRangeKey: _histRangeKey };
}
