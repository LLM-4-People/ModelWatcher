// Detail modal: full metrics grid, four chart views, fullscreen chart, history
// table with sort/pagination, and audit suites. updateModalIfNeeded does a
// lightweight DOM refresh (no rebuild) when the open model receives a WS result.
import { state, LS, storageGet, storageSet } from './state.js';
import { slug, esc, logWarn, logDebug, logTag, collapsibleHTML, toggleCollapsible, isMobileViewport, watchBreakpoint, kvRow, kvSep, kvGrids, setHTML, setBodyLock, trapTabIn, topModalDialog, withPreservedFocus, setDialogProjection, restoreDialogFocus, HELP } from './utils.js';
import { _tierColor, tpsColor, ttftColor, uptimeColor, p99ItlColor, tailColor, batchingColor, stallColor, fmtNum, _fmtMs, fmtTps, fmtTTFT, fmtUptime, fmtTail, fmtBatching, fmtCritical, fmtMsCompact, fmtContext, fmtPrice, fmtPricePair, fmtEventTime, fmtMetricPercent, timeAgo, STATUS_TEXT, recordErrorText, degradedDescHTML, metricCellHTML, metricLabel, moeDetail } from './format.js';
import { statusLabel } from './status.js';
import { _loadChartJS, initChart, updateChartView, CHART_VIEWS, clearModelChartCache, chartPhHTML, reportChartLoadFailure, cancelPendingChart } from './chart.js';
import { cardBadges, reliableIndicator, modalCheckLineHTML, providerName, _statusMessage, _eventTimestamp, _healthErrorIfNewer, statusDecorState, applyStatusDecor } from './dom.js';
import { api, fetchModelInfoDetail } from './api.js';
import { registerTextTip, clearTips } from './tooltips.js';
import {
  _sinceForRange, _rangeLabel, _updateRangeUI,
  _rangePillsHTML, _applyChartRange, _applyHistRange, _applyCustomRange,
  _fetchForRange, _fetchHealthForRange, _updateChartViewUI,
  _isRangeEligible, _isHistoryRangeEligible,
  setHistFetchFn, setModalBucketsFn, setModalInfoRepaintFn,
  setOpenModelKey as setRangeOpenModelKey, setHealthBuckets,
  getHealthBuckets, getHistSince, getHistUntil, getChartSince, getChartUntil, getTimeRange,
  resetRangeState, initRangeStateForOpen, defaultRangeKeys, resolveRangeKey,
  modalChartFocusFallback,
} from './modal-ranges.js';
import { toggleDatePicker, isDatePickerOpen, getDatePickerElement } from './datepicker.js';
import {
  _renderSortedData,
  _fetchInitialHistory,
  _showTier2, BENCH_COLS,
  paintTableColsControl, setTier2Session, clearTier2Session,
  setOpenModelKey as setHistOpenModelKey, prependHistoryRecord,
  resetHistoryState, resetHistoryForOpen, _syncHistoryOrder,
  getHistoryTab, _setHistoryTab, getBenchmarkHistory, getHealthTableRows,
} from './modal-history.js';

setHistFetchFn(_fetchInitialHistory);
setModalBucketsFn(b => { _modalBuckets = b; });
setModalInfoRepaintFn((modelId) => _repaintModalInfo(modelId));

// The picker owns its calendar; the modal supplies the current window and maps
// Apply/Clear back onto the range owner (chart or history). `clearKey` is this
// open's resolved default, so Clear never selects a preset the model's server
// list does not offer (including the no-preset `null` state).
function _togglePicker(anchor, minEpoch, target, clearKey) {
  const history = target === 'history';
  toggleDatePicker({
    anchor,
    initial: {
      since: history ? getHistSince() : getChartSince(),
      until: history ? getHistUntil() : getChartUntil(),
    },
    minEpoch,
    onApply: (since, until) => _applyCustomRange(since, until, target),
    onClear: () => {
      if (history) _applyHistRange(clearKey);
      else _applyChartRange(clearKey);
    },
  });
}

// The h2's content must be phrasing content only: a <div> is invalid inside a
// heading, and with no separator the accessible name ran the display name and
// the model id together ("…Flashdeepseek-v4.1-flash"). The id line is a
// `display:block` span; "model id:" is a visually hidden label that supplies
// the one separator between the two parts.
export function _modalTitleHTML(entry) {
  const logo = state.providerLogos[entry.provider] || '';
  const url = state.providerUrls[entry.provider] || '';
  const title = state.providerTitles[entry.provider] || '';
  const isMobile = isMobileViewport();
  const pCls = 'text-text-primary';
  let provider;
  if (isMobile && logo) {
    const imgTag = `<img src="${esc(logo)}" alt="${esc(entry.provider)}" class="provider-logo" loading="lazy">`;
    const linkCls = `provider-link transition-colors ${pCls}`.trim();
    let tipAttr = '';
    if (title) { const id = `prov-${slug(entry.provider)}`; registerTextTip(id, title); tipAttr = ` data-tip-id="${id}"`; }
    provider = url
      ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer" class="${linkCls}" data-focus-key="prov:${esc(entry.provider)}"${tipAttr}>${imgTag}</a>`
      : `<span class="${pCls}"${tipAttr}>${imgTag}</span>`;
  } else {
    provider = providerName(entry.provider, url, pCls, logo, title);
  }
  // The provider and its separator are one nowrap group. The compact rules can
  // then put the name on its own full-width row without leaving the `·` alone
  // on a line between them.
  const providerGroup = `<span class="modal-provider-group">${provider}<span class="modal-title-sep text-text-faint mx-1">&middot;</span></span>`;
  return `<span class="flex items-center whitespace-nowrap">${providerGroup}<span class="modal-title-name text-text-secondary">${esc(entry.name)}</span></span><span class="block text-xs font-mono font-normal text-text-muted ml-0 overflow-hidden text-ellipsis whitespace-nowrap"><span class="visually-hidden">model id: </span>${esc(entry.model_id)}</span>`;
}

// A text-only provider wider than the compact close-reserved slot would paint
// as a three-glyph ellipsis. Give it the full row below the close band. The
// decision compares the intrinsic width with the *reserved token* (not the
// current padding), so applying the class cannot make the next measurement
// disagree and flap.
function _fitModalProvider(el) {
  if (!el) return;
  const group = el.querySelector('.modal-provider-group');
  const text = el.querySelector('.provider-name-text');
  if (!group || !text) {
    el.classList.remove('provider-wide');
    delete el.dataset.providerSlot;
    return;
  }
  if (!isMobileViewport()) {
    // The wide row is a compact-only rule; the desktop title already has the
    // full content width.
    el.classList.remove('provider-wide');
    delete el.dataset.providerSlot;
    return;
  }
  // The reservation is the narrow text width the close band leaves. The wide
  // class drops that reservation, so a slot cached from the previous width
  // (or measured with the class on) is stale: a 320->360 resize would keep
  // the 106 px token and an unnecessary own row. Measure with the narrow rule
  // applied, then decide. The synchronous toggle is never painted, and the
  // observer below filters on width changes so the height change cannot feed
  // the callback.
  if (el.classList.contains('provider-wide')) el.classList.remove('provider-wide');
  const slot = text.clientWidth;
  el.dataset.providerSlot = String(slot);
  el.classList.toggle('provider-wide', slot > 0 && text.scrollWidth > slot + 1);
}

// The compact branch (a logo alone) and the desktop branch (logo and name) are
// chosen at render from `isMobileViewport()`. The branch must follow a viewport
// crossing while the dialog stays open: a compact logo-only title keeps its
// compact styling on the desktop grid (the provider name never returns), and a
// desktop title keeps a text box that the compact close reserve truncates. One
// breakpoint subscription owns the crossing; re-rendering the same branch is a
// no-op, so the measured decision stays idempotent in both directions.
let _modalTitleEntry = null;
let _modalTitleUnwatch = null;

function _setModalTitle(el, entry) {
  if (!el) return;
  _modalTitleEntry = entry || null;
  // A previous compact open may have left the measured class on this element;
  // replacing innerHTML does not touch the title's own classes. Clear both so
  // a close-at-320 / reopen-at-360 starts from the new width.
  el.classList.remove('provider-wide');
  delete el.dataset.providerSlot;
  el.innerHTML = _modalTitleHTML(entry);
  el.dataset.modalBranch = isMobileViewport() ? 'compact' : 'desktop';
  _fitModalProvider(el);
}

function _refitModalTitle() {
  const el = document.getElementById('modal-title');
  if (!el || !_modalTitleEntry) return;
  const branch = isMobileViewport() ? 'compact' : 'desktop';
  if (el.dataset.modalBranch === branch) { _fitModalProvider(el); return; }
  // The provider link is a focusable control inside the replaced subtree; the
  // shared focus owner restores it by its stable key.
  withPreservedFocus(document.getElementById('modal'), () => _setModalTitle(el, _modalTitleEntry));
}

let _modalTitleResize = null;
let _modalTitleFrame = 0;
let _modalTitleWidth = 0;

function _scheduleModalTitleFit() {
  if (_modalTitleFrame) return;
  const schedule = typeof requestAnimationFrame === 'function'
    ? requestAnimationFrame
    : (fn) => setTimeout(fn, 0);
  _modalTitleFrame = schedule(() => {
    _modalTitleFrame = 0;
    _refitModalTitle();
  });
}

function _watchModalTitle() {
  if (_modalTitleUnwatch) return;
  _modalTitleUnwatch = watchBreakpoint(() => _refitModalTitle());
  const el = document.getElementById('modal-title');
  if (!el || typeof ResizeObserver !== 'function') return;
  _modalTitleWidth = el.getBoundingClientRect().width;
  // A same-compact width change fires no matchMedia event. The title box is
  // the slot's parent, so observe its width (not the header height, which the
  // wide class itself changes) and refit on the next frame.
  _modalTitleResize = new ResizeObserver((entries) => {
    const width = entries[0] && entries[0].contentRect
      ? entries[0].contentRect.width : 0;
    if (!(width > 0) || Math.abs(width - _modalTitleWidth) < 0.5) return;
    _modalTitleWidth = width;
    _scheduleModalTitleFit();
  });
  _modalTitleResize.observe(el);
}

function _unwatchModalTitle() {
  if (_modalTitleUnwatch) { _modalTitleUnwatch(); _modalTitleUnwatch = null; }
  if (_modalTitleResize) { _modalTitleResize.disconnect(); _modalTitleResize = null; }
  if (_modalTitleFrame) {
    if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(_modalTitleFrame);
    else clearTimeout(_modalTitleFrame);
    _modalTitleFrame = 0;
  }
  _modalTitleWidth = 0;
  _modalTitleEntry = null;
}

let _dataAgeSec = 0;

let _modalBuckets = [];
let _openModelKey = null;
// A new open supersedes every continuation queued on the shared chart-loader
// promise. The model key cannot distinguish two opens of the same model, so the
// deferred range-pill binding checks this generation as well; otherwise a
// close+reopen while Chart.js is loading binds two click handlers to the live
// pills and one Custom click opens then immediately closes the calendar.
let _modalOpenGen = 0;
let _auditFetchSeq = 0;
let _modelInfoFetchSeq = 0;
let _modelInfoOpen = null;
// The epoch whose full record has been answered for the open modal, and the
// request currently allowed to write it (one poll per run, never per result).
let _auditFetchedEpoch = { key: null, epoch: null };
let _auditFetchInFlight = { key: null, epoch: null, seq: 0 };
// /api/audit can still serve the previous run while the new one is written.
// Retry the same epoch with capped backoff until it catches up, so LAST AUDITS
// cannot stay empty for the session after a normal audit. One owner record:
// the model and epoch it answers travel with the timer, so a retry armed for
// one model cannot gate another model at the same epoch. A failed attempt also
// re-arms this owner (bounded count) instead of ending the chain.
const _AUDIT_RETRY_BASE_MS = 2000;
const _AUDIT_RETRY_MAX_MS = 60000;
// Five retries after the first answer: 2 + 4 + 8 + 16 + 32 s. A permanently
// failing endpoint must not be polled for the lifetime of the modal.
const _AUDIT_RETRY_MAX_ATTEMPTS = 5;
let _auditRetry = null; // { modelId, epoch, timer, attempt } or null

// One repaint owner for the two surfaces that display the audit fact. A full
// /api/audit response and the authoritative "no latest" clear must move both
// together, or the check line and LAST AUDITS describe different runs.
function _repaintAudit(modelId, md) {
  _repaintModalInfo(modelId, md);
  const chkEl = document.getElementById('modal-chk');
  if (chkEl && _openModelKey === modelId) {
    chkEl.innerHTML = modalCheckLineHTML(md);
  }
}

// One repaint owner for #modal-info. A detail/chart/audit answer may land while
// focus is inside the accordion; every writer rebuilds the same subtree, so all
// of them restore focus by the same stable keys. Before this owner, three of
// the four writers used plain innerHTML and dropped focus to <body>.
function _repaintModalInfo(modelId, md = state.metrics[modelId] || {}) {
  const infoEl = document.getElementById('modal-info');
  if (!infoEl || _openModelKey !== modelId) return;
  const entry = state._modelMap[modelId] || state.models.find(m => m.id === modelId);
  if (!entry) return;
  withPreservedFocus(document.getElementById('modal'), () => {
    infoEl.innerHTML = _modalInfoHTML(entry, md);
  });
}

// lightweight_audit() deletes `suites`; its array is the one strip discriminator.
function _auditRecordIsFull(result) {
  return Array.isArray(result?.suites) && result.suites.length > 0;
}

// Owner-aware cancel: a success/close may retire only the retry that belongs to
// the same model (and epoch, when the caller names one). A timer for another
// model is not this caller's to disarm.
function _clearAuditRetry(modelId = null, epoch = undefined) {
  if (!_auditRetry) return;
  if (modelId != null && _auditRetry.modelId !== modelId) return;
  if (epoch !== undefined && _auditRetry.epoch !== epoch) return;
  if (_auditRetry.timer) clearTimeout(_auditRetry.timer);
  _auditRetry = null;
}

function _cancelAuditRetry() {
  _clearAuditRetry();
}

function _markAuditSatisfied(modelId, epoch) {
  _auditFetchedEpoch = { key: modelId, epoch };
  // The answer is authoritative for this model+epoch; a retry for another
  // model, or for a different run of this model, is not this caller's to
  // disarm. An authoritative "no latest" (epoch null) retires any owner for
  // the model.
  if (!_auditRetry || _auditRetry.modelId !== modelId) return;
  if (epoch == null || _auditRetry.epoch == null || _auditRetry.epoch === epoch) {
    _clearAuditRetry(modelId);
  }
}

// Arm/replace the single audit retry owner. `attempt` counts the retries that
// already happened; the cap bounds a permanently failing endpoint. The timer
// callback checks both halves of the ownership record, not only the epoch.
function _armAuditRetry(modelId, epoch, attempt) {
  // Nothing to arm (no epoch, or the bounded chain is exhausted): leave any
  // other owner's timer alone.
  if (epoch == null || attempt >= _AUDIT_RETRY_MAX_ATTEMPTS) return;
  _clearAuditRetry();
  const delay = Math.min(_AUDIT_RETRY_BASE_MS * (2 ** Math.min(attempt, 5)), _AUDIT_RETRY_MAX_MS);
  const owner = { modelId, epoch, attempt, timer: null };
  owner.timer = setTimeout(() => {
    if (_auditRetry !== owner) return;
    _auditRetry = null;
    if (_openModelKey === modelId
        && state.metrics[modelId]?.last_audit_epoch === epoch) {
      _fetchAuditEvals(modelId, { epoch, attempt: attempt + 1 });
    }
  }, delay);
  _auditRetry = owner;
}

function _auditFetchFailed(modelId, epoch, attempt, seq) {
  // A superseded request has no authority over the current owner.
  if (_auditFetchSeq !== seq || _openModelKey !== modelId) return;
  _armAuditRetry(modelId, epoch, attempt);
}

function _fetchAuditEvals(modelId, opts = {}) {
  const md = state.metrics[modelId];
  if (!md) return;
  // /api/metrics strips suites; /api/audit is the full record.
  const seq = ++_auditFetchSeq;
  const targetEpoch = opts.epoch ?? md.last_audit_epoch;
  const attempt = opts.attempt ?? 0;
  // A no-latest answer is authoritative only for the state it was based on.
  const basedOnEpoch = md.last_audit_epoch;
  const basedOnResult = md.last_audit_result;
  _auditFetchInFlight = { key: modelId, epoch: targetEpoch, seq };
  api(`/api/audit?model=${encodeURIComponent(modelId)}`).then(data => {
    if (_auditFetchSeq !== seq || _openModelKey !== modelId) return;
    // Failure: the epoch stays unsatisfied. Retry this same owner with capped
    // backoff; a later live update may also fetch once the bounded chain ends.
    if (!data) { _armAuditRetry(modelId, targetEpoch, attempt); return; }
    if (!data.latest) {
      // Clear only the record this answer was based on; a newer live audit wins.
      if (md.last_audit_epoch !== basedOnEpoch || md.last_audit_result !== basedOnResult) return;
      if (md.last_audit_result != null || md.last_audit_epoch != null) {
        md.last_audit_result = null;
        md.last_audit_epoch = null;
        _repaintAudit(modelId, md);
      }
      _markAuditSatisfied(modelId, null);
      return;
    }
    const latest = data.latest;
    // An older record is a previous run: never resurrect it as the current one.
    if (md.last_audit_epoch != null && latest.ts_epoch != null
        && latest.ts_epoch < md.last_audit_epoch) {
      _armAuditRetry(modelId, md.last_audit_epoch, attempt);
      return;
    }
    if (_auditRecordIsFull(latest)) {
      md.last_audit_result = latest;
      // The full record owns its run identity; the guard above rejected older.
      if (typeof latest.ts_epoch === 'number') md.last_audit_epoch = latest.ts_epoch;
      _repaintAudit(modelId, md);
      _markAuditSatisfied(modelId, latest.ts_epoch ?? md.last_audit_epoch);
      return;
    }
    // Authoritative answer with no suites: nothing to show, handled.
    _markAuditSatisfied(modelId, latest.ts_epoch ?? md.last_audit_epoch);
  }).catch(e => {
    logWarn(logTag('Modal', '\u2190', 'Warn', 'AuditFetch'), e);
    _auditFetchFailed(modelId, targetEpoch, attempt, seq);
  }).finally(() => {
    if (_auditFetchInFlight.seq === seq) _auditFetchInFlight = { key: null, epoch: null, seq: 0 };
  });
}

// A stripped summary (or an older full record) for a newer run refetches once
// per (model, epoch); an authoritative empty answer also counts as handled, so
// a stable summary cannot poll /api/audit on every live result.
function _maybeFetchAuditEvals(modelId, data) {
  const epoch = data.last_audit_epoch;
  const result = data.last_audit_result;
  const have = result?.ts_epoch;
  if (epoch == null || (_auditRecordIsFull(result) && have != null && have >= epoch)) {
    _markAuditSatisfied(modelId, epoch ?? null);
    return;
  }
  if (_auditFetchedEpoch.key === modelId && _auditFetchedEpoch.epoch === epoch) return;
  if (_auditFetchInFlight.key === modelId && _auditFetchInFlight.epoch === epoch) return;
  // The retry timer owns this (model, epoch) until it fires.
  if (_auditRetry && _auditRetry.modelId === modelId && _auditRetry.epoch === epoch) return;
  _fetchAuditEvals(modelId, { epoch });
}

function _fetchModelInfoDetail(modelId) {
  const seq = ++_modelInfoFetchSeq;
  fetchModelInfoDetail(modelId).then(data => {
    if (_modelInfoFetchSeq !== seq || _openModelKey !== modelId || !data || !data.latest) return;
    Object.assign(state._modelMap[modelId] || {}, data.latest);
    _repaintModalInfo(modelId);
  }).catch(e => logWarn(logTag('Modal', '\u2190', 'Warn', 'ModelInfoFetch'), e));
}

// ── Last raw benchmark expandable section ─────────────────────────────

function _rawRow(label, value, unit) {
  if (value == null) return '';
  // Every raw millisecond value takes the family's one latency rule
  // (`_fmtMs`: 0.1 ms, the unit boundary pinned, seconds only at 1000 ms).
  // These fields have no display spec, so a local `toFixed(2)` ms→s reimplement
  // printed 4996 as "5.00s" and dropped 4.5 ms from `thinking_duration_ms`.
  if (unit === 'ms') {
    const { n, unit: shownUnit } = _fmtMs(value);
    const msUnit = shownUnit ? `<span class="kv-unit">${shownUnit}</span>` : '';
    return kvRow(label + ':', `${n}${msUnit}`, { mono: true });
  }
  const formatted = Number.isInteger(value) ? String(value) : fmtNum(value, value >= 100 ? 0 : value >= 10 ? 1 : 2);
  const unitHTML = unit ? `<span class="kv-unit">${unit}</span>` : '';
  return kvRow(label + ':', `${formatted}${unitHTML}`, { mono: true });
}

function _rawSectionHTML(lt) {
  if (!lt.success) return '';
  const output = [];
  if (lt.completion_tokens != null) output.push(_rawRow(metricLabel('completion_tokens'), lt.completion_tokens));
  if (lt.token_count != null) output.push(_rawRow(metricLabel('token_count'), lt.token_count));
  if (lt.reasoning_tokens != null) output.push(_rawRow(metricLabel('reasoning_tokens'), lt.reasoning_tokens));
  if (lt.chunk_token_cv != null) output.push(_rawRow(metricLabel('chunk_token_cv'), lt.chunk_token_cv));
  if (lt.chunk_token_max != null) output.push(_rawRow(metricLabel('chunk_token_max'), lt.chunk_token_max, 'tok'));
  if (lt.finish_reason) output.push(kvRow(metricLabel('finish_reason') + ':', esc(lt.finish_reason)));
  const itl = [];
  if (lt.raw_median_itl_ms != null) itl.push(_rawRow(metricLabel('raw_median_itl_ms'), lt.raw_median_itl_ms, 'ms'));
  if (lt.raw_avg_itl_ms != null) itl.push(_rawRow(metricLabel('raw_avg_itl_ms'), lt.raw_avg_itl_ms, 'ms'));
  if (lt.raw_max_itl_ms != null) itl.push(_rawRow(metricLabel('raw_max_itl_ms'), lt.raw_max_itl_ms, 'ms'));
  if (lt.hiccup_count != null) itl.push(_rawRow(metricLabel('hiccup_count'), lt.hiccup_count));
  const eff = [];
  if (lt.effective_median_itl_ms != null) eff.push(_rawRow(metricLabel('effective_median_itl_ms'), lt.effective_median_itl_ms, 'ms'));
  if (lt.effective_avg_itl_ms != null) eff.push(_rawRow(metricLabel('effective_avg_itl_ms'), lt.effective_avg_itl_ms, 'ms'));
  if (lt.effective_p99_itl_ms != null) eff.push(_rawRow(metricLabel('effective_p99_itl_ms'), lt.effective_p99_itl_ms, 'ms'));
  if (lt.effective_itl_tail_ratio != null) eff.push(_rawRow(metricLabel('effective_itl_tail_ratio'), lt.effective_itl_tail_ratio, '×'));
  const timing = [];
  if (lt.tpot_ms != null) timing.push(_rawRow(metricLabel('tpot_ms'), lt.tpot_ms, 'ms'));
  if (lt.total_latency_ms != null) timing.push(_rawRow(metricLabel('total_latency_ms'), lt.total_latency_ms, 'ms'));
  if (lt.thinking_duration_ms != null) timing.push(_rawRow(metricLabel('thinking_duration_ms'), lt.thinking_duration_ms, 'ms'));
  const network = [];
  if (lt.network_jitter_ms != null) network.push(_rawRow(metricLabel('network_jitter_ms'), lt.network_jitter_ms, 'ms'));
  if (lt.shrinkage_factor != null) network.push(kvRow(metricLabel('shrinkage_factor') + ':', `${(lt.shrinkage_factor * 100).toFixed(0)}<span class="kv-unit">%</span>`, { mono: true }));
  if (lt.burst_arrivals != null) network.push(_rawRow(metricLabel('burst_arrivals'), lt.burst_arrivals));
  if (lt.burst_arrival_pct != null) network.push(kvRow(metricLabel('burst_arrival_pct') + ':', `${fmtMetricPercent('burst_arrival_pct', lt.burst_arrival_pct)}<span class="kv-unit">%</span>`, { mono: true }));
  if (lt.frame_batch_pct != null) network.push(kvRow(metricLabel('frame_batch_pct') + ':', `${lt.frame_batch_pct.toFixed(0)}<span class="kv-unit">%</span>`, { mono: true }));
  const stalls = [];
  if (lt.stall_first_pct != null) stalls.push(kvRow(metricLabel('stall_first_pct') + ':', `${lt.stall_first_pct.toFixed(0)}<span class="kv-unit">%</span>`, { mono: true }));
  if (lt.stall_last_pct != null) stalls.push(kvRow(metricLabel('stall_last_pct') + ':', `${lt.stall_last_pct.toFixed(0)}<span class="kv-unit">%</span>`, { mono: true }));
  if (lt.stall_clusters != null) stalls.push(_rawRow(metricLabel('stall_clusters'), lt.stall_clusters));
  if (lt.stall_ratio != null) stalls.push(kvRow(metricLabel('stall_ratio') + ':', `${(lt.stall_ratio * 100).toFixed(0)}<span class="kv-unit">%</span>`, { mono: true }));
  const meta = [];
  if (lt.request_id) meta.push(kvRow(metricLabel('request_id') + ':', esc(lt.request_id), { mono: true }));
  const parts = [...output];
  if (itl.length) { parts.push(kvSep()); parts.push(...itl); }
  if (eff.length) { parts.push(kvSep()); parts.push(...eff); }
  if (timing.length) { parts.push(kvSep()); parts.push(...timing); }
  if (network.length) { parts.push(kvSep()); parts.push(...network); }
  if (stalls.length) { parts.push(kvSep()); parts.push(...stalls); }
  if (meta.length) { parts.push(kvSep()); parts.push(...meta); }
  if (!parts.length) return '';
  return collapsibleHTML({
    id: 'raw-measurements', title: 'LAST RAW BENCHMARK',
    bodyHTML: kvGrids(parts),
    open: _isAccOpen('raw-measurements', false), wrapperCls: 'bg-overlay rounded-lg mb-4 overflow-hidden',
  });
}

function _auditSuiteSection(s, idx) {
  const suite = s.suite || 'unknown';
  const version = s.suite_version || '';
  const url = s.url || null;
  const suiteLabel = version ? `${esc(suite)} v${esc(version)}` : esc(suite);
  const passed = s.passed ?? 0;
  const total = s.total ?? 0;
  const rate = total > 0 && s.pass_rate != null ? (s.pass_rate * 100).toFixed(1) : '--';
  const rateCls = total > 0 && s.pass_rate != null ? _tierColor('audit_pass_rate', s.pass_rate) : 'text-text-muted';
  const duration = s.duration_ms != null ? fmtMsCompact(s.duration_ms) : '';
  const incomplete = total === 0;

  const rows = [];
  // The suite and eval controls are rebuilt by the same modal-info repaint as a
  // keyed accordion header. Their identity is the suite (index disambiguates
  // duplicate names) and the expander's own element id, so focus can be put back
  // without a positional fallback.
  const toolKey = `audit-tool:${idx}:${slug(suite)}`;
  rows.push(kvRow('Tool:', url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer" class="text-tier-accent hover:underline" data-focus-key="${esc(toolKey)}">${esc(suiteLabel)}</a>` : esc(suiteLabel)));

  const params = s.params || {};
  const paramParts = Object.entries(params).map(([k, v]) => {
    if (typeof v === 'boolean') return `${k}=${v}`;
    if (v != null) return `${k}=${esc(String(v))}`;
    return '';
  }).filter(Boolean);
  if (paramParts.length) rows.push(kvRow('Params:', esc(paramParts.join(', '))));

  if (s.ts_epoch) rows.push(kvRow('Tested:', `<span class="text-text-muted">${esc(timeAgo(new Date(s.ts_epoch * 1000).toISOString()))}</span>`));

  if (incomplete && s.error) {
    rows.push(kvRow('Result:', `<span class="text-tier-warn">${esc(s.error)}</span>${duration ? `<span class="kv-unit">${duration}</span>` : ''}`));
  } else {
    rows.push(kvRow('Result:', `<span class="${rateCls}">${passed}/${total} passed</span><span class="kv-unit">(${rate}%)</span>${duration ? `<span class="kv-unit">${duration}</span>` : ''}`));
  }

  const evals = s.evals;
  if (evals && evals.length > 0) {
    rows.push(kvSep());
    for (const e of evals) {
      const ok = e.passed === true;
      const dotCls = ok ? 'bg-success-400' : 'bg-danger-400';
      const nameCls = ok ? 'kv-value' : 'kv-value text-tier-danger';
      const nm = esc(e.name);
      if (!ok && (e.error || e.response)) {
        const errId = `audit-err-${idx}-${slug(e.name)}`;
        rows.push(`<span class="kv-label">${nm}</span><span class="${nameCls}"><span class="inline-block w-1.5 h-1.5 rounded-full ${dotCls} align-middle"></span> <a href="javascript:void(0)" class="text-tier-danger hover:underline" data-expand-err="${errId}" data-focus-key="audit-eval:${esc(errId)}">{...}</a></span>`);
        const detailParts = [];
        if (e.response) {
          const respStr = typeof e.response === 'string' ? e.response : JSON.stringify(e.response, null, 2);
          detailParts.push(`<div class="mb-1"><span class="font-medium text-text-muted">Response:</span></div><pre class="audit-pre">${esc(respStr)}</pre>`);
        }
        if (e.error) detailParts.push(`<div class="mb-1"><span class="font-medium text-text-muted">Error:</span></div><pre class="audit-pre text-tier-danger">${esc(e.error)}</pre>`);
        rows.push(`<div id="${errId}" class="hidden text-xs -mt-1 mb-1" style="grid-column:1/-1">${detailParts.join('')}</div>`);
      } else {
        rows.push(`<span class="kv-label">${nm}</span><span class="${nameCls}"><span class="inline-block w-1.5 h-1.5 rounded-full ${dotCls} align-middle"></span></span>`);
      }
    }
  }

  return kvGrids(rows);
}

function _auditSectionHTML(data) {
  if (!state.auditEnabled) return '';
  const ar = data.last_audit_result;
  if (!ar) return '';

  const suites = ar.suites;
  if (!suites || !suites.length) return '';
  const multiSuite = suites.length > 1;

  if (!multiSuite) {
    const s = suites[0];
    const rows = [];
    return collapsibleHTML({
id: 'audit-results', title: 'LAST AUDITS',


      bodyHTML: _auditSuiteSection({ ...s, ts_epoch: s.ts_epoch || ar.ts_epoch }, 0),
      open: _isAccOpen('audit-results', false), wrapperCls: 'bg-overlay rounded-lg mb-4 overflow-hidden',
    });
  }

  const sections = [];
  for (let i = 0; i < suites.length; i++) {
    sections.push(_auditSuiteSection({ ...suites[i], ts_epoch: suites[i].ts_epoch || ar.ts_epoch }, i));
  }

  return collapsibleHTML({
    id: 'audit-results', title: 'LAST AUDITS',
    bodyHTML: sections.join('<hr class="kv-sep my-2">'),
    open: _isAccOpen('audit-results', false), wrapperCls: 'bg-overlay rounded-lg mb-4 overflow-hidden',
  });
}

// ── Modal info section (DRY: shared by openModal + updateModalIfNeeded) ───

function _accState(id) {
  try { return JSON.parse(storageGet(LS.ACC_COLLAPSED) || '{}'); } catch (e) { logWarn(logTag('Modal', '\u2190', 'Warn', 'AccordionState'), e); return {}; }
}
function _setAccCollapsed(id, closed) {
  const s = _accState();
  s[id] = closed;
  try { storageSet(LS.ACC_COLLAPSED, JSON.stringify(s)); } catch (e) { logWarn(logTag('Modal', '\u2190', 'Warn', 'AccordionState'), e); }
}
function _isAccOpen(id, fallback) {
  const s = _accState();
  return id in s ? !s[id] : fallback;
}

function _toggleCollapsible(btn) {
  if (!btn) return;
  const section = btn.closest('.acc-section');
  const id = section?.dataset.section;
  const expanded = toggleCollapsible(btn);
  if (id) _setAccCollapsed(id, !expanded);
  if (id === 'model-info') _modelInfoOpen = expanded;
}

function _modelInfoSectionHTML(entry) {
  const e = entry || {};
  const ctx = e.context_window ? fmtContext(e.context_window) : '';
  const price = fmtPricePair(e.input_price, e.output_price);
  const cachePrice = e.cache_price != null ? fmtPrice(e.cache_price) : '';
  const outCtx = e.output_context ? fmtContext(e.output_context) : '';
  const caps = [];
  if (e.supports_vision) caps.push('Vision');
  if (e.supports_tools) caps.push('Tools');
  if (e.supports_cache) caps.push('Prompt caching');
  if (e.supports_structured_output) caps.push('Structured output');
  if (e.thinking) caps.push('Thinking');
  const _hasParams = e.param_count && e.param_count !== '0';
  const _hasMoe = !!e.num_experts;
  if (!ctx && !price && !caps.length && !e.description && !e.owner && !e.modalities && !e.tokenizer && !e.license && !e.quantization && !e.served_by && !e.architecture && !_hasParams && !_hasMoe && !e.fingerprint && !e.served_model && !e.fp_server && !e.fp_features) return '';
  const rows = [];
  if (ctx || outCtx) {
    const label = outCtx && ctx ? `${ctx} in / ${outCtx} out` : ctx ? `${ctx}` : `${outCtx} output`;
    rows.push(kvRow('Context:', esc(label), { mono: true }));
  }
  if (price) {
    let priceHTML = `${esc(price)}<span class="kv-unit">/1M tok</span>`;
    const extras = [];
    if (cachePrice) extras.push(`cache: ${esc(cachePrice)}`);
    if (e.reasoning_price != null) extras.push(`reasoning: ${esc(fmtPrice(e.reasoning_price))}`);
    if (e.image_price != null) extras.push(`image: ${esc(fmtPrice(e.image_price))}`);
    if (extras.length) priceHTML += `<span class="kv-unit"> (${extras.join(', ')})</span>`;
    rows.push(kvRow('Price:', priceHTML, { mono: true }));
  }
  const tech = [];
  if (_hasParams) tech.push(kvRow('Parameters:', esc(e.param_count) + (_hasMoe ? ' <span class="kv-unit">MoE</span>' : ''), { mono: true }));
  if (e.architecture) tech.push(kvRow('Architecture:', esc(e.architecture) + (_hasMoe ? ' · MoE' : '')));
  if (_hasMoe) tech.push(kvRow('Experts:', esc(moeDetail(e)), { mono: true }));
  if (e.quantization) tech.push(kvRow('Quantization:', esc(e.quantization)));
  if (caps.length) tech.push(kvRow('Capabilities:', esc(caps.join(', '))));
  if (e.modalities) tech.push(kvRow('Modalities:', esc(e.modalities)));
  if (e.tokenizer) tech.push(kvRow('Tokenizer:', esc(e.tokenizer)));
  if (e.served_by) {
    let sb = esc(e.served_by);
    if (e.engine_version) sb += ` <span class="kv-unit">${esc(e.engine_version)}</span>`;
    if (e.tensor_parallel) sb += ` <span class="kv-unit">tp${e.tensor_parallel}</span>`;
    tech.push(kvRow('Served by:', sb));
  }
  if (e.served_model) tech.push(kvRow('Served model:', esc(e.served_model), { mono: true }));
  if (e.fingerprint) tech.push(kvRow('Fingerprint:', esc(e.fingerprint), { mono: true }));
  if (e.fp_server) tech.push(kvRow('Server:', esc(e.fp_server)));
  if (e.fp_features) tech.push(kvRow('Features:', esc(e.fp_features)));
  if (e.owner) tech.push(kvRow('Owner:', esc(e.owner)));
  if (e.license) tech.push(kvRow('License:', esc(e.license)));
  if (tech.length) { rows.push(kvSep()); rows.push(...tech); }
  if (e.description) { rows.push(kvSep()); rows.push(kvRow('About:', esc(e.description))); }
  const open = _modelInfoOpen ?? _isAccOpen('model-info', !isMobileViewport());
  return collapsibleHTML({
    id: 'model-info', title: 'MODEL INFO',
    bodyHTML: kvGrids(rows),
    open, wrapperCls: 'bg-overlay rounded-lg mb-4 overflow-hidden',
  });
}

export function _modalInfoHTML(entry, data) {
  const lt = data.last_test || {};
  const { isD } = statusDecorState(data);

  return `
    ${(() => {
      const crt = state.clientRTT;
      const art = lt.network_rtt_ms;
      if (crt == null && art == null) return '';
      const parts = [];
      // Two different round trips. "Dashboard RTT" is browser↔dashboard; the
      // test's own TCP+TLS RTT is measured against the provider. Calling the
      // first "Your latency" inside a model panel implied model latency it does
      // not measure.
      if (crt != null && crt > 0) parts.push(`Dashboard RTT: ${crt}ms`);
      if (art != null) parts.push(`Test network RTT: ${Math.round(art)}ms`);
      return `<div class="text-[10px] text-text-muted mb-4">${parts.join(' \u00b7 ')}</div>`;
    })()}
    ${(() => {
      const msg = _statusMessage(data, lt);
      if (!msg) return '';
      const isDeg = isD || !!(data.retry_attempt && data.retry_total);
      const retrying = !!(data.retry_attempt && data.retry_total);
      const eventTs = _eventTimestamp(data, lt);
      const healthNewer = !!_healthErrorIfNewer(data, lt);
      const rid = healthNewer ? (data.health_request_id || lt.request_id) : lt.request_id;
      // This heading is a status word, not a structural "Error" title: the box
      // reports the state that produced the message, so it resolves through the
      // same server vocabulary as the card badge and the legend.
      const head = isDeg ? `\u26a0 ${statusLabel('degraded')}` : statusLabel('error');
      return `
    <div class="${isDeg ? 'bg-warn-500/10 border-warn-500/20' : 'bg-danger-500/10 border-danger-500/20'} border rounded-lg p-3 mb-4">
      <div class="text-xs font-medium ${isDeg ? 'text-tier-warn' : 'text-tier-danger'} mb-1">${head}</div>
      <div class="border-t border-surface-700/30 mb-2"></div><div class="text-[10px] ${isDeg ? STATUS_TEXT.degraded : STATUS_TEXT.error} font-mono">${eventTs ? `<span class="text-text-muted">${esc(fmtEventTime(eventTs))}</span><span class="text-text-muted/40 mx-0.5" aria-hidden="true">\u00b7</span>` : ''}${isDeg && lt.degraded ? degradedDescHTML(lt) : esc(msg || recordErrorText(lt))}</div>
      ${rid ? `<div class="text-[10px] text-text-muted font-mono mt-1.5" title="Provider request ID">req: ${esc(rid)}</div>` : ''}
    </div>`;
    })()}
    ${_modelInfoSectionHTML(entry)}
    <div class="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-2 mb-5">
      ${data.uptime_pct != null ? metricCellHTML({ label: metricLabel('uptime'), tipKey: 'uptime', colorVar: 'uptime', valueCls: uptimeColor(data.uptime_pct), valueHTML: fmtCritical('uptime', data.uptime_pct, fmtUptime(data.uptime_pct)), metric: 'uptime', rawValue: data.uptime_pct, mode: 'modal' }) : ''}
      ${lt.tps != null ? metricCellHTML({ label: metricLabel('tps'), tipKey: 'tps', colorVar: 'tps', valueCls: tpsColor(lt.tps), valueHTML: fmtCritical('tps', lt.tps, fmtTps(lt.tps)), metric: 'tps', rawValue: lt.tps, mode: 'modal' }) : ''}
      ${lt.ttft_ms != null ? metricCellHTML({ label: metricLabel('ttft'), tipKey: 'ttft', colorVar: 'ttft', valueCls: ttftColor(lt.ttft_ms), valueHTML: fmtCritical('ttft', lt.ttft_ms, fmtTTFT(lt.ttft_ms)), metric: 'ttft', rawValue: lt.ttft_ms, mode: 'modal' }) : ''}
      ${lt.raw_p99_itl_ms != null ? metricCellHTML({ label: metricLabel('raw_p99_itl_ms'), tipKey: 'p99Itl', colorVar: 'tails', valueCls: p99ItlColor(lt.raw_p99_itl_ms), valueHTML: fmtCritical('raw_p99_itl_ms', lt.raw_p99_itl_ms, fmtMsCompact(lt.raw_p99_itl_ms)), metric: 'raw_p99_itl_ms', rawValue: lt.raw_p99_itl_ms, mode: 'modal', extra: reliableIndicator(lt.itl_reliable, true, lt, 'itlReliable') }) : ''}
      ${lt.stall_count != null ? metricCellHTML({ label: metricLabel('stall_count'), tipKey: 'stall', valueCls: stallColor(lt.stall_count), valueHTML: String(lt.stall_count), metric: 'stall_count', rawValue: lt.stall_count, mode: 'modal' }) : ''}
      ${lt.effective_itl_tail_ratio != null ? metricCellHTML({ label: metricLabel('effective_itl_tail_ratio'), tipKey: 'itlTailRatio', valueCls: tailColor(lt.effective_itl_tail_ratio), valueHTML: fmtCritical('effective_itl_tail_ratio', lt.effective_itl_tail_ratio, fmtTail(lt.effective_itl_tail_ratio)), metric: 'effective_itl_tail_ratio', rawValue: lt.effective_itl_tail_ratio, mode: 'modal' }) : ''}
      ${lt.chunk_token_ratio != null ? metricCellHTML({ label: metricLabel('chunk_token_ratio'), tipKey: 'batching', valueCls: batchingColor(lt.chunk_token_ratio), valueHTML: fmtBatching(lt.chunk_token_ratio), metric: 'chunk_token_ratio', rawValue: lt.chunk_token_ratio, mode: 'modal' }) : ''}
      ${lt.network_jitter_ms != null ? metricCellHTML({ label: metricLabel('network_jitter_ms'), tipKey: 'networkJitter', valueCls: 'text-text-primary', valueHTML: fmtMsCompact(lt.network_jitter_ms), metric: 'network_jitter_ms', rawValue: lt.network_jitter_ms, mode: 'modal' }) : ''}
    </div>

    ${_rawSectionHTML(lt)}
    ${_auditSectionHTML(data)}`;
}

// ── Modal open/close ────────────────────────────────────────────────────────

let _returnFocusEl = null;
// `utils.setBodyLock` tracks owners in one Set, so a help panel or the mobile
// notification sheet that is also open keeps its own lock when this dialog
// closes. The dialog owns the page scroll for its whole lifetime, including a
// model switch while it stays open.
const _MODAL_LOCK_OWNER = 'modal';

// The scroll container is static markup in index.html, so it keeps the previous
// model's offset across opens. Every rebuild of #modal-body (and the deferred
// history slot) goes through here so a new model always opens at the top.
function _resetModalScroll() {
  const ms = document.getElementById('modal-scroll');
  if (ms) ms.scrollTop = 0;
}

export function openModal(key) {
  logDebug(logTag('Modal', '→', 'Open', key));
  // A build queued for the previous model would paint its series into this
  // modal's canvas (the id is constant). Cancel before anything replaces the
  // body; the generation bump also rejects a build whose flush is scheduled.
  cancelPendingChart('modal-chart');
  const modalEl = document.getElementById('modal');
  // The focus-return target belongs to the first opener for the dialog's whole
  // lifetime. openModal can run again while the dialog is already open (for
  // example a notification action); capturing again would replace the control
  // that opened it with one inside the panel, and close would try to focus a
  // node in the now-hidden dialog. A toast is layered below the open modal
  // (#modal:not(.hidden) ~ #toast-container), so it cannot intercept a click
  // aimed at the close button.
  if (!modalEl || modalEl.classList.contains('hidden')) {
    _returnFocusEl = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  const entry = state._modelMap[key] || state.models.find(m => m.id === key);
  if (!entry) return;
  // Every accepted open (including a same-model reopen) supersedes a pending
  // chart-loader continuation. Capture the generation before the body is
  // rebuilt; the continuation below compares it against the live value.
  const openGen = ++_modalOpenGen;
  // First open locks; a switch to another model re-adds the same owner (a
  // no-op), so the background never becomes scrollable under the dialog.
  setBodyLock(_MODAL_LOCK_OWNER, true);
  _openModelKey = entry.id;
  setRangeOpenModelKey(entry.id);
  setHistOpenModelKey(entry.id);
  setHealthBuckets(null);
  resetHistoryForOpen();
  const data = state.metrics[entry.id] || {};

  const ranges = state.timeRanges;

  const { chart: defaultChartRange, history: defaultHistRange } = defaultRangeKeys();
  const savedRange = storageGet(LS.CHART_RANGE) || '';
  const availableRanges = data.available_ranges || [];
  // Chart eligibility needs enough resolution to plot several points; a history
  // table needs only a window with records. The backend ships both lists so the
  // configured history default (default_history_mobile) is never gated by the
  // chart's rule.
  const historyRanges = data.history_ranges || [];
  const isChartEligible = (r) => _isRangeEligible(r, availableRanges);
  const isHistoryEligible = (r) => _isHistoryRangeEligible(r, historyRanges);

  let rangeKey;
  if (savedRange) {
    // A saved named preset is revalidated against this model and recomputed at
    // open time; an ineligible one rolls to the nearest eligible window (or max)
    // instead of sending a `since` the model has no data for.
    rangeKey = resolveRangeKey(savedRange, ranges, isChartEligible);
  } else {
    const defaultR = ranges.find(r => r.key === defaultChartRange);
    if (defaultR && isChartEligible(defaultR)) rangeKey = defaultChartRange;
    else rangeKey = resolveRangeKey('', ranges, isChartEligible);
  }
  const { histRangeKey: initialHistRange } = initRangeStateForOpen(rangeKey, ranges, isHistoryEligible, defaultHistRange);
  // The history row is a list surface, not the chart: its presets come from
  // `history_ranges` (a 4h table with one benchmark is valid even though it is
  // not a plottable chart). Eligibility has one owner - the server list - so a
  // model whose list omits `max` simply renders no All pill.
  const historyPillsHTML = _rangePillsHTML(
    ranges, initialHistRange, historyRanges, 'hist-range',
    esc(HELP.customDateRange), true, isHistoryEligible,
  );
  const dataStartEpoch = data.data_start_epoch;
  _dataAgeSec = dataStartEpoch ? (Date.now() / 1000 - dataStartEpoch) : 0;

  const titleEl = document.getElementById('modal-title');
  _setModalTitle(titleEl, entry);
  _watchModalTitle();
  const chkEl = document.getElementById('modal-chk');
  if (chkEl) { chkEl.innerHTML = modalCheckLineHTML(data); chkEl.dataset.mwModel = entry.id; }
  const badgesEl = document.getElementById('modal-badges');
  if (badgesEl) badgesEl.innerHTML = cardBadges(data.last_test || {}, data.status, data, entry);
  const decor = document.getElementById('modal-decor');
  applyStatusDecor(decor, data);
  if (decor) decor.classList.add('fade-in');
  if (modalEl) { modalEl.classList.remove('hidden'); modalEl.classList.add('flex'); }
  // The title was built while the dialog was still display:none, so its
  // provider row has no measured width yet. Fit it now that it is rendered.
  _fitModalProvider(titleEl);
  // `aria-modal` is a promise the page chrome must keep too, not only focus.
  setDialogProjection(modalEl);
  // Move focus into the dialog after the projection has made the page inert.
  requestAnimationFrame(() => { document.getElementById('modal-close')?.focus(); });

  _modalBuckets = [];

  const savedView = (storageGet(LS.CHART_VIEW) || '').trim();
  const view = (savedView === 'speed' || savedView === 'consistency' || savedView === 'scores' || savedView === 'health') ? savedView : 'speed';

  const rangePillsHTML = _rangePillsHTML(ranges, rangeKey, availableRanges, 'range', esc(HELP.customDateRange));

  const bodyEl = document.getElementById('modal-body');
  if (bodyEl) bodyEl.innerHTML = `
    <div id="modal-info" class="shrink-0">${_modalInfoHTML(entry, data)}</div>
    <div class="flex items-center gap-1.5 mb-2 shrink-0 modal-pill-row" role="group" aria-label="Chart time range">
      ${rangePillsHTML}
    </div>
    <div class="flex items-center gap-1.5 mb-2 shrink-0 modal-pill-row" role="group" aria-label="Chart view">
      ${CHART_VIEWS.map(v => `<button type="button" id="chart-view-${v.key}" class="chart-view-pill${view === v.key ? ' active' : ''}" data-view="${v.key}" data-tip="${v.tip}" tabindex="0" aria-pressed="${view === v.key}">${v.label}</button>`).join('')}
    </div>
    <div class="mb-5 relative shrink-0 h-[300px]"><canvas id="modal-chart" class="w-full h-full"></canvas>${chartPhHTML('modal-chart', 'Loading chart\u2026')}</div>
    <div id="modal-deferred"></div>
  `;
  _resetModalScroll();

  const openId = entry.id;
  requestAnimationFrame(() => {
    if (_openModelKey !== openId) return;
    const slot = document.getElementById('modal-deferred');
    if (!slot) return;
    // The deferred slot supplies containers only. The history renderer owns the
    // rows, accordion, pagination, sort headers, collapsed days and every binding
    // on all paths, including the one where a fast answer settled before this
    // frame. Hand-writing a second copy here painted 50 rows without the Load
    // more control (and without its handler) whenever the response won the race.
    slot.outerHTML = `
    <div class="flex items-center gap-2 mb-2 shrink-0 modal-pill-row" role="group" aria-label="History test type">
      <span class="text-xs font-medium text-text-primary">History</span>
      <button type="button" id="hist-tab-health" class="chart-view-pill${getHistoryTab() === 'health' ? ' active' : ''}" data-hist-tab="health" aria-pressed="${getHistoryTab() === 'health'}">Health</button>
      <button type="button" id="hist-tab-benchmark" class="chart-view-pill${getHistoryTab() === 'benchmark' ? ' active' : ''}" data-hist-tab="benchmark" aria-pressed="${getHistoryTab() === 'benchmark'}">Bench</button>
        <button type="button" id="toggle-cols" class="chart-view-pill${_showTier2() ? ' active' : ''}${BENCH_COLS.some(c => c.tier2) && getHistoryTab() === 'benchmark' ? '' : ' hidden'}" data-tip="toggleColumns" aria-pressed="${_showTier2()}">+ Columns</button>
     </div>
     <div class="flex items-center gap-2 mb-2 shrink-0 modal-pill-row" role="group" aria-label="History time range">
       <span class="text-[10px] text-text-muted" id="hist-range-label">${_rangeLabel(getHistSince(), getHistUntil())}</span>
       ${historyPillsHTML}
       <span id="hist-window-notice" class="hist-window-notice" hidden></span>
       <span id="hist-empty-note" class="hist-window-notice" hidden></span>
      </div>
        <div class="hidden sm:block w-full">
         <div class="hist-wrap">
         <table class="hist-table" id="history-grid"></table>
         </div>
        </div>
      <div class="sm:hidden" id="history-accordion"></div>`;

    _renderSortedData(false);

    const toggleBtn = document.getElementById('toggle-cols');
    const histTabBenchmark = document.getElementById('hist-tab-benchmark');
    const histTabHealth = document.getElementById('hist-tab-health');

    if (toggleBtn) {
      paintTableColsControl();
      toggleBtn.addEventListener('click', () => {
        const show = !_showTier2();
        // Persisting may fail (quota/blocked site data). Keep the session value
        // and paint from it anyway; a later successful write, or another tab's
        // storage event, clears the override.
        if (storageSet(LS.TABLE_COLS, show ? '1' : '0')) clearTier2Session();
        else setTier2Session(show);
        // Hiding the sorted tier-2 column resets the sort inside the history
        // owner, so the cached order may no longer match the header.
        if (_syncHistoryOrder()) _fetchInitialHistory(openId);
        else _renderSortedData(true);
        paintTableColsControl();
      });
    }
    if (histTabBenchmark) {
      histTabBenchmark.addEventListener('click', () => {
        if (getHistoryTab() === 'benchmark') return;
        _setHistoryTab('benchmark');
        histTabBenchmark.classList.add('active');
        histTabBenchmark.setAttribute('aria-pressed', 'true');
        histTabHealth?.classList.remove('active');
        histTabHealth?.setAttribute('aria-pressed', 'false');
        if (toggleBtn) { toggleBtn.classList.remove('hidden'); paintTableColsControl(); }
        // Cached rows keep the sort they were fetched with; an incomplete set
        // cannot be re-ordered into a valid cursor, so it is refetched.
        if (getBenchmarkHistory().length === 0 || _syncHistoryOrder('benchmark')) {
          _fetchInitialHistory(openId);
        } else {
          _renderSortedData(false);
        }
      });
    }
    if (histTabHealth) {
      histTabHealth.addEventListener('click', () => {
        if (getHistoryTab() === 'health') return;
        _setHistoryTab('health');
        histTabHealth.classList.add('active');
        histTabHealth.setAttribute('aria-pressed', 'true');
        histTabBenchmark?.classList.remove('active');
        histTabBenchmark?.setAttribute('aria-pressed', 'false');
        if (toggleBtn) toggleBtn.classList.add('hidden');
        if (getHealthTableRows() === null || getHealthTableRows().length === 0 || _syncHistoryOrder('health')) {
          _fetchInitialHistory(openId);
        } else {
          _renderSortedData(false);
        }
      });
    }

    document.querySelectorAll('[data-hist-range]').forEach(btn => {
      btn.addEventListener('click', () => {
        if (btn.disabled) return;
        const key = btn.dataset.histRange;
        if (key === 'custom') {
          // A second click closes; the opener would close-then-reopen in one click.
          _togglePicker(btn, dataStartEpoch, 'history', initialHistRange);
          return;
        }
        if (key) _applyHistRange(key);
      });
    });

    const ms = document.getElementById('modal-scroll');
    if (ms && !ms._modelInfoBound) { ms.addEventListener('click', e => { const btn = e.target.closest('[data-section="model-info"] > .acc-btn, [data-section="raw-measurements"] > .acc-btn, [data-section="audit-results"] > .acc-btn'); if (btn) _toggleCollapsible(btn); const errLink = e.target.closest('[data-expand-err]'); if (errLink) { const el = document.getElementById(errLink.dataset.expandErr); if (el) el.classList.toggle('hidden'); e.preventDefault(); } }); ms._modelInfoBound = true; }
    // The deferred history slot replaced content after the first reset; the
    // offset must still be the top of the new model's body.
    _resetModalScroll();
  });

  _loadChartJS().then(() => {
    if (!_openModelKey || _openModelKey !== openId || openGen !== _modalOpenGen) return;
    _updateChartViewUI(view);
    _updateRangeUI(rangeKey);

    document.querySelectorAll('[data-range]').forEach(btn => {
      btn.addEventListener('click', () => {
        if (btn.disabled) return;
        const newRange = btn.dataset.range;
        if (newRange === 'custom') {
          // Toggle: a second click closes and keeps any half-made selection.
          _togglePicker(btn, dataStartEpoch, 'chart', rangeKey);
          return;
        }
        if (!newRange || newRange === getTimeRange()) return;
        _applyChartRange(newRange);
      });
    });

    document.querySelectorAll('#chart-view-speed, #chart-view-consistency, #chart-view-scores, #chart-view-health').forEach(btn => {
      btn.addEventListener('click', () => {
        const newView = btn.dataset.view;
        if (!newView) return;
        const current = storageGet(LS.CHART_VIEW) || 'speed';
        if (newView === current) return;
        storageSet(LS.CHART_VIEW, newView);
        const since = getTimeRange() === 'custom' ? getChartSince() : _sinceForRange(getTimeRange());
        if (newView === 'health' && getHealthBuckets() === null) {
          // The fetch owns the sequence; it invalidates any benchmark response
          // still in flight so a stale render cannot repaint this view.
          _fetchHealthForRange(openId, since);
        } else if (newView === 'health' && getHealthBuckets()) {
          if (!updateChartView('modal-chart', getHealthBuckets(), true, 'health', openId)) initChart('modal-chart', getHealthBuckets(), true, 'health', openId, false, modalChartFocusFallback);
        } else {
          // Opening straight into the health view never fetched benchmark
          // buckets, so the first switch back needs a benchmark fetch.
          if (!_modalBuckets.length) _fetchForRange(openId, getTimeRange());
          else if (!updateChartView('modal-chart', _modalBuckets, true, newView, openId)) initChart('modal-chart', _modalBuckets, true, newView, openId, false, modalChartFocusFallback);
        }
        _updateChartViewUI(newView);
      });
    });

    // The first range fetch can resolve before the vendored Chart.js/date-adapter
    // bundle is ready. `initChart()` owns that race: it queues the request and the
    // loader replays it once the bundle exists, for every view. Nothing here may
    // replay a bucket list of its own - the old health/benchmark branch covered
    // one view and left the other blank.
  }).catch(e => reportChartLoadFailure('modal-chart', e, modalChartFocusFallback));

  _fetchForRange(entry.id, rangeKey, view);
  _fetchInitialHistory(entry.id);
  _fetchAuditEvals(entry.id);
  _fetchModelInfoDetail(entry.id);
}

export function closeModal() {
  // Every close path (Escape, backdrop, the close button, a lazy-loader close)
  // reaches this function; release only this dialog's owner.
  setBodyLock(_MODAL_LOCK_OWNER, false);
  _cancelAuditRetry();
  resetRangeState();
  resetHistoryState();
  setRangeOpenModelKey(null);
  setHistOpenModelKey(null);
  const key = _openModelKey;
  _openModelKey = null;
  _unwatchModalTitle();
  _modalBuckets = [];
  clearTips('ok-');
  if (key) clearModelChartCache(key);
  // A queued build must not construct a chart while the dialog is hidden, and
  // opening the next model must not inherit it.
  cancelPendingChart('modal-chart');
  const modalEl = document.getElementById('modal');
  const decor = document.getElementById('modal-decor');
  if (decor) decor.classList.remove('fade-in');
  if (modalEl) { modalEl.classList.add('hidden'); modalEl.classList.remove('flex'); }
  applyStatusDecor(decor, {});
  if (state.charts['modal-chart']) { state.charts['modal-chart'].destroy(); delete state.charts['modal-chart']; }
  // Return focus to the control that opened the dialog for as long as it is
  // still in the page. If it is gone (filtered out, removed model), fall back to
  // the results region — the landmark the skip link targets — so focus never
  // lands on <body> or inside the dialog that was just hidden.
  const focusTarget = _returnFocusEl && _returnFocusEl.isConnected
    ? _returnFocusEl
    : document.getElementById('provider-sections');
  // The shared close owner releases the projection before focusing the return
  // target, and falls back into the exposed dialog when a lower one remains.
  restoreDialogFocus(modalEl, focusTarget);
  _returnFocusEl = null;
}

// Keep Tab inside the dialog while it is open. The modal body is rebuilt on
// every open, so the listener lives on document and reads focusables live. An
// open date-range popover is a second aria-modal dialog layered above this one
// (the panel is inert while it is open), so Tab cycles inside the popover
// instead of being yanked back into the container.
document.addEventListener('keydown', e => {
  const modal = document.getElementById('modal');
  if (!modal || modal.classList.contains('hidden')) return;
  if (isDatePickerOpen()) { trapTabIn(getDatePickerElement(), e); return; }
  // A higher aria-modal dialog owns focus while it is open (P3-9); without
  // this the modal handler pulls focus out of the mobile notification sheet.
  if (topModalDialog() !== modal) return;
  trapTabIn(modal, e);
});

export function updateModalIfNeeded(modelId, { record, testType } = {}) {
  if (!_openModelKey || _openModelKey !== modelId) return;
  const data = state.metrics[modelId] || {};
  const entry = state._modelMap[modelId];
  if (!entry) return;

  // One capture around the whole modal-info rebuild (not per field): a live
  // result replaces the subtree that owns the focused control.
  withPreservedFocus(document.getElementById('modal'), () => {
    _setModalTitle(document.getElementById('modal-title'), entry);
    setHTML(document.getElementById('modal-chk'), modalCheckLineHTML(data));
    setHTML(document.getElementById('modal-badges'), cardBadges(data.last_test || {}, data.status, data, entry));
    applyStatusDecor(document.getElementById('modal-decor'), data);
    setHTML(document.getElementById('modal-info'), _modalInfoHTML(entry, data));
  });
  _maybeFetchAuditEvals(modelId, data);

  if (!record) return;

  const isHealth = testType === 'health';
  if (getHistSince() != null && record.ts_epoch != null && record.ts_epoch < getHistSince()) return;
  if (getHistUntil() != null && record.ts_epoch != null && record.ts_epoch > getHistUntil()) return;
  prependHistoryRecord(record, isHealth);

  clearModelChartCache(modelId);
}
