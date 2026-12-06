// Date-range picker: one modal-owned popover with a WAI-ARIA calendar grid,
// roving tab stop, month navigation, and viewport-aware placement. Range state,
// presets, eligibility and fetching stay in modal-ranges.js; this module only
// reports the chosen window through callbacks.
import { esc, isMobileViewport, watchBreakpoint, popoverPlacement, _localDateISO, setDialogProjection, restoreDialogFocus, isFocusableClickTarget } from './utils.js';

let _popover = null;
let _trigger = null;
let _watchUnwatch = null;
let _resizeHandler = null;
let _projectionEl = null;
let _applyFrame = null;
let _outsideClickHandler = null;
// The modal panel this popover was opened from, plus the attributes it already
// carried. The popover is its own aria-modal dialog rendered on <body>, so the
// dialog underneath leaves the accessibility tree and the tab order for as long
// as the calendar owns the interaction.
let _modalPanel = null;
let _panelWasInert = false;
let _panelWasAriaHidden = false;

export function isDatePickerOpen() { return !!_popover; }
export function getDatePickerElement() { return _popover; }

function _setExpanded(el, value) {
  if (el) el.setAttribute('aria-expanded', value ? 'true' : 'false');
}

// One owner for entering/leaving the outer dialog's inert projection. The
// popover is not reparented into #modal: the panel clips its overflow and a
// backdrop-filter would become its containing block, and reparenting into a
// scrolled dialog moves the box. A popover that is a sibling dialog in the
// document instead makes the modal panel inert while it is open.
function _enterModalScope(anchor) {
  const panel = anchor && typeof anchor.closest === 'function' ? anchor.closest('#modal-panel') : null;
  if (!panel) return;
  _modalPanel = panel;
  _panelWasInert = panel.hasAttribute('inert');
  _panelWasAriaHidden = panel.getAttribute('aria-hidden') === 'true';
  panel.setAttribute('inert', '');
  panel.setAttribute('aria-hidden', 'true');
}

// The popover's own projection is released by the shared close owner; this
// restores the modal panel's attributes that `_enterModalScope` saved.
function _leaveModalScope() {
  const panel = _modalPanel;
  _modalPanel = null;
  if (panel) {
    if (!_panelWasInert) panel.removeAttribute('inert');
    if (!_panelWasAriaHidden) panel.removeAttribute('aria-hidden');
  }
  _panelWasInert = false;
  _panelWasAriaHidden = false;
}

export function closeDatePicker({ restoreFocus = true } = {}) {
  const trigger = _trigger;
  const wasOpen = !!_popover;
  if (_watchUnwatch) { _watchUnwatch(); _watchUnwatch = null; }
  _unwatchViewport();
  if (_popover) { _popover.remove(); _popover = null; }
  if (_outsideClickHandler) { document.removeEventListener('click', _outsideClickHandler); _outsideClickHandler = null; }
  document.removeEventListener('keydown', _datePickerEscHandler, true);
  _trigger = null;
  // The shared close owner releases the popover projection, restores the modal
  // panel, and only then focuses the trigger - a focus() call on a control
  // inside an inert subtree is a no-op.
  const projectionEl = _projectionEl;
  _projectionEl = null;
  const focusTarget = (wasOpen && restoreFocus && trigger && trigger.isConnected)
    ? trigger : null;
  restoreDialogFocus(projectionEl, focusTarget, { beforeFocus: _leaveModalScope });
  _setExpanded(trigger, false);
}

// Capture phase: the document-level Escape handler in app.js closes the whole
// modal and was registered first, so a bubble-phase handler would run too late.
export function _datePickerEscHandler(e) {
  if (e.key !== 'Escape' || !_popover) return;
  closeDatePicker();
  e.stopPropagation();
}

const _DATE_NAV_KEYS = ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End', 'PageUp', 'PageDown'];
const _DAY_FULL_NAMES = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

// PageUp/PageDown keep the day number, clamping to the target month's last day
// (Mar 31 -> Feb 28) instead of letting Date overflow into the next month.
function _shiftMonth(dt, delta) {
  const day = dt.getDate();
  const probe = new Date(dt.getFullYear(), dt.getMonth() + delta, 1);
  const last = new Date(probe.getFullYear(), probe.getMonth() + 1, 0).getDate();
  dt.setFullYear(probe.getFullYear(), probe.getMonth(), Math.min(day, last));
}

/** Pure calendar movement: one day, one week, the week bounds, or one month. */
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
  else if (key === 'End') dt.setDate(dt.getDate() + (6 - dt.getDay()));
  else if (key === 'PageUp') _shiftMonth(dt, -1);
  else _shiftMonth(dt, 1);
  return _localDateISO(dt.getTime() / 1000);
}

// Pure dismissal rule: close only when the click lands outside the popover and
// its trigger. The trigger's subtree counts as inside, because a click on its
// own SVG (`<rect>`, `<path>`) has the inner element as `target`.
export function _dateRangeOutsideClickCloses(popover, target, trigger) {
  if (!popover || !target) return false;
  if (popover.contains(target)) return false;
  if (trigger && (target === trigger || (typeof trigger.contains === 'function' && trigger.contains(target)))) return false;
  return true;
}

// One owner for "this day is outside the selectable range": before the model's
// first data day or after today. Those cells are disabled controls, and the
// day-cell builder and keyboard guard both ask this predicate.
export function _calendarDayOutOfRange(iso, todayISO, minISO) {
  return Boolean((minISO && iso < minISO) || iso > todayISO);
}

// A gridcell carries the full date as its accessible name (the visible text is
// only "16") plus the selection/range/unavailable state.
export function _calendarDayLabel(iso) {
  const d = new Date(iso + 'T00:00:00');
  if (Number.isNaN(d.getTime())) return String(iso || '');
  return d.toLocaleDateString([], { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' });
}

// The one sentence a selection change is announced with. It is pure so the
// wording can be tested without a live region, and it is called only from the
// day-click path: `render()` also runs on arrow/month navigation, and a status
// region inside that rebuilt markup would chatter on every keystroke.
export function _selectionAnnouncement(selStart, selEnd) {
  if (!selStart) return 'No dates selected.';
  if (!selEnd) return `Start date selected: ${_calendarDayLabel(selStart)}. Choose an end date.`;
  if (selStart === selEnd) return `Date selected: ${_calendarDayLabel(selStart)}.`;
  return `Range selected: ${_calendarDayLabel(selStart)} to ${_calendarDayLabel(selEnd)}.`;
}

// One day cell's markup: the class and `disabled` come from the same predicate,
// so a disabled cell is never focusable. Exactly one cell is a tab stop.
export function _calendarDayCellHTML(iso, day, { todayISO, minISO, isStart = false, isEnd = false, isInRange = false, tabbable = false } = {}) {
  const outOfRange = _calendarDayOutOfRange(iso, todayISO, minISO);
  let cls = 'cal-day';
  if (iso === todayISO) cls += ' cal-today';
  if (outOfRange) cls += ' cal-empty';
  if (isStart) cls += ' cal-range-start';
  if (isEnd) cls += ' cal-range-end';
  if (isInRange) cls += ' cal-in-range';
  const selected = Boolean(isStart || isEnd);
  const state = selected
    ? (isStart && isEnd ? ', selected range start and end' : isStart ? ', selected range start' : ', selected range end')
    : isInRange ? ', in selected range'
      : outOfRange ? ', unavailable' : '';
  const label = `${_calendarDayLabel(iso)}${state}`;
  const tabIndex = outOfRange ? -1 : (tabbable ? 0 : -1);
  return `<button type="button" class="${cls}" data-drp-date="${iso}" role="gridcell" aria-label="${esc(label)}" aria-selected="${selected}" aria-disabled="${outOfRange}" tabindex="${tabIndex}"${outOfRange ? ' disabled' : ''}>${day}</button>`;
}

// ── Date popover placement (one pure rule, two viewports) ───────────────────
// Desktop: a panel centred on its trigger, clamped in the viewport and flipped
// above when needed. Compact: the CSS bottom sheet. Pure so the placement
// matrix is testable without a DOM.
//
// The width is owned by `--date-popover-w` in index.html (`:root`), which the
// popover's own `width:` rule also reads, so the placement math and the painted
// box cannot drift. Read locally because this module stays importable without
// the app's utility layer; the fallback applies only when the property is
// absent, and the layout contract test keeps it equal to the CSS declaration.
const _POPOVER_FALLBACK_W = 268;
function _popoverWidth() {
  if (typeof document === 'undefined' || !document.documentElement
    || typeof getComputedStyle !== 'function') return _POPOVER_FALLBACK_W;
  const px = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--date-popover-w'));
  return Number.isFinite(px) && px > 0 ? px : _POPOVER_FALLBACK_W;
}
export const _DATE_POPOVER_W = _popoverWidth();
const _DATE_POPOVER_PAD = 8;

export function _datePopoverPlacement(anchorRect, viewport, mobile, popHeight = 0) {
  if (mobile) {
    // The sheet's bottom edge is the viewport's, so its only bound is the top
    // margin: a short landscape phone must scroll its grid, not lose the month
    // header above the screen. The height is measured and capped by the applier.
    return {
      mode: 'sheet',
      cssText: 'position:fixed;bottom:0;left:0;right:0;',
      maxHeight: Math.max(0, viewport.height - _DATE_POPOVER_PAD),
    };
  }
  const w = viewport.width;
  const rect = anchorRect || { top: 0, left: 0, width: 0, height: 0, bottom: 0 };
  const popW = Math.min(_DATE_POPOVER_W, Math.max(0, w - _DATE_POPOVER_PAD * 2));
  // Vertical placement is the shared viewport rule: the picker prefers the gap
  // below its trigger and flips above when the measured panel would not fit.
  const placed = popoverPlacement(rect, viewport, popHeight, {
    gap: 6, margin: _DATE_POPOVER_PAD, flip: true,
  });
  const top = placed.top;
  let left = rect.left + rect.width / 2 - popW / 2;
  if (left + popW > w - _DATE_POPOVER_PAD) left = w - popW - _DATE_POPOVER_PAD;
  if (left < _DATE_POPOVER_PAD) left = _DATE_POPOVER_PAD;
  return {
    mode: 'popover', top: Math.round(top), left: Math.round(left), width: popW,
    maxHeight: Math.round(placed.maxHeight),
  };
}

// Presentation is re-applied on open, every breakpoint crossing, and every
// viewport resize: leaving the sheet's inline bottom/left/right after a crossing
// kept a bottom-left sheet, and a compact rotation keeps the compact mode while
// changing the room entirely (a sheet that fitted in portrait loses its header
// in landscape). This is also the one owner of the height cap: the placement
// rule says how much room remains, and the panel is capped only when it would
// not fit, so a short viewport scrolls the calendar grid instead of clipping its
// header and action row. CSS owns the column layout, never a second height.
function _applyDatePopoverMode() {
  const pop = _popover;
  const trigger = _trigger;
  if (!pop) return;
  if (!trigger || trigger.isConnected === false || trigger.offsetParent === null) {
    // A popover anchored to a control that left the DOM (modal rebuild, model
    // switch) has nowhere to point; close it instead of floating over nothing.
    closeDatePicker({ restoreFocus: false });
    return;
  }
  const mobile = isMobileViewport();
  const viewport = { width: window.innerWidth, height: window.innerHeight };
  const rect = trigger.getBoundingClientRect();
  const provisional = _datePopoverPlacement(rect, viewport, mobile, 0);
  if (provisional.mode === 'sheet') {
    // The cssText assignment also clears any cap from the previous mode, so the
    // measurement below is the natural height.
    pop.style.cssText = provisional.cssText;
    if (pop.offsetHeight > provisional.maxHeight) pop.style.maxHeight = `${provisional.maxHeight}px`;
    return;
  }
  // Measure at the final width, then place with the real height.
  pop.style.cssText = `position:fixed;top:-9999px;left:0;width:${provisional.width}px;`;
  const placed = _datePopoverPlacement(rect, viewport, false, pop.offsetHeight);
  pop.style.top = `${placed.top}px`; pop.style.left = `${placed.left}px`;
  if (pop.offsetHeight > placed.maxHeight) pop.style.maxHeight = `${placed.maxHeight}px`;
}

// One scheduled apply for both viewport triggers. A breakpoint crossing also
// emits resize events, so scheduling through requestAnimationFrame coalesces
// the watcher and the resize listener into one measurement per frame instead of
// applying twice. No timer, no polling, no work per pixel: the listener only
// arms this frame, and `_applyDatePopoverMode` reads the final size.
function _scheduleDatePopoverApply() {
  if (_applyFrame !== null) return;
  if (typeof requestAnimationFrame !== 'function') {
    _applyDatePopoverMode();
    return;
  }
  _applyFrame = requestAnimationFrame(() => {
    _applyFrame = null;
    _applyDatePopoverMode();
  });
}

// A closed popover owns no queued frame: a stale callback could otherwise apply
// the previous viewport to the next open.
function _cancelScheduledApply() {
  if (_applyFrame === null) return;
  if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(_applyFrame);
  _applyFrame = null;
}

// The resize listener exists only while the popover is open. It is re-armed on
// every open and removed on every close path, which all funnel through
// closeDatePicker(); nothing survives the panel it belongs to.
function _watchViewport() {
  if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') return;
  _resizeHandler = () => _scheduleDatePopoverApply();
  window.addEventListener('resize', _resizeHandler, { passive: true });
}

function _unwatchViewport() {
  if (_resizeHandler && typeof window !== 'undefined' && typeof window.removeEventListener === 'function') {
    window.removeEventListener('resize', _resizeHandler);
  }
  _resizeHandler = null;
  _cancelScheduledApply();
}

// The trigger is a toggle: a second click closes instead of closing and
// re-opening (which also discarded a half-made range). A different trigger
// still switches the popover to its own window/callbacks.
export function toggleDatePicker(options) {
  if (_popover && _trigger === options?.anchor) {
    closeDatePicker();
    return;
  }
  openDatePicker(options);
}

export function openDatePicker({ anchor, initial = {}, minEpoch = null, onApply, onClear = null } = {}) {
  if (!anchor) throw new TypeError('openDatePicker requires an anchor element');
  if (typeof onApply !== 'function') throw new TypeError('openDatePicker requires an onApply callback');
  closeDatePicker({ restoreFocus: false });

  const now = new Date();
  const todayISO = _localDateISO(now.getTime() / 1000);
  const minISO = minEpoch ? _localDateISO(minEpoch) : '';

  let selStart = initial.since ? _localDateISO(initial.since) : '';
  let selEnd = initial.until ? _localDateISO(initial.until) : '';

  let viewYear = selStart ? parseInt(selStart.substring(0, 4), 10) : now.getFullYear();
  let viewMonth = selStart ? parseInt(selStart.substring(5, 7), 10) - 1 : now.getMonth();
  // One tab stop, starting on the selected start (or today), following the
  // keyboard instead of making 30 day buttons 30 stops.
  let rovingISO = selStart || todayISO;

  const pop = document.createElement('div');
  pop.className = 'date-range-popover';
  pop.setAttribute('role', 'dialog');
  // The popover owns the interaction while it is open: one named, modal dialog
  // layered above the detail dialog (whose panel is marked inert below).
  pop.setAttribute('aria-modal', 'true');
  pop.setAttribute('aria-label', 'Select date range');

  // Two persistent children of the dialog: `render()` rewrites only the content
  // box, so a status announcement below is a text *change* inside a node that
  // stays in the accessibility tree. Rebuilding the live region with the rest
  // of the markup would re-announce the same summary on every month/arrow
  // navigation, which is why the region lives outside the rendered subtree.
  const content = document.createElement('div');
  content.className = 'drp-content';
  const live = document.createElement('div');
  live.className = 'visually-hidden';
  live.setAttribute('role', 'status');
  live.setAttribute('aria-live', 'polite');
  live.setAttribute('aria-atomic', 'true');
  pop.appendChild(content);
  pop.appendChild(live);

  const monthNames = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
  const dayNames = ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'];

  const fmtDate = (iso) => !iso ? '' : new Date(iso + 'T00:00:00').toLocaleDateString(
    [], { month: 'short', day: 'numeric' });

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
    // Default: the grid's single roving tab stop, not merely the first day.
    if (!el) el = pop.querySelector('[data-drp-date][tabindex="0"]:not([disabled])');
    if (!el) el = pop.querySelector('[data-drp-date]:not([disabled])');
    if (!el) el = pop.querySelector('[data-cal-dir="-1"]');
    if (el) el.focus();
  }

  // The month's one tab stop: the roving date when visible, else its first day.
  function rovingInView() {
    const prefix = `${viewYear}-${String(viewMonth + 1).padStart(2, '0')}`;
    if (rovingISO && rovingISO.startsWith(prefix) && !_calendarDayOutOfRange(rovingISO, todayISO, minISO)) return rovingISO;
    const days = new Date(viewYear, viewMonth + 1, 0).getDate();
    for (let d = 1; d <= days; d++) {
      const iso = `${prefix}-${String(d).padStart(2, '0')}`;
      if (!_calendarDayOutOfRange(iso, todayISO, minISO)) return iso;
    }
    return '';
  }

  function moveDayFocus(fromIso, key) {
    const targetIso = _dateNavTarget(fromIso, key);
    if (!targetIso) return false;
    if (_calendarDayOutOfRange(targetIso, todayISO, minISO)) return false;
    rovingISO = targetIso;
    const [ty, tm] = targetIso.split('-').map(Number);
    if (ty !== viewYear || tm - 1 !== viewMonth) {
      viewYear = ty;
      viewMonth = tm - 1;
      render();
    } else {
      // Same month: move the single tab stop without rebuilding the grid.
      pop.querySelectorAll('[data-drp-date]').forEach(b =>
        b.setAttribute('tabindex', b.dataset.drpDate === targetIso ? '0' : '-1'));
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

    const tabbable = rovingInView();
    const cellFor = (iso, d, opts) => _calendarDayCellHTML(iso, d, {
      todayISO, minISO, ...opts, tabbable: iso === tabbable,
    });

    let grid = '<div role="row" class="cal-row">' + dayNames.map((d, i) =>
      `<span class="cal-dow" role="columnheader" aria-label="${_DAY_FULL_NAMES[i]}">${d}</span>`
    ).join('') + '</div>';
    let row = '';
    for (let i = 0; i < firstDay; i++) row += '<span role="gridcell" class="cal-blank" aria-hidden="true"></span>';
    for (let d = 1; d <= daysInMonth; d++) {
      const iso = `${viewYear}-${String(viewMonth + 1).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
      const dayMs = new Date(iso + 'T00:00:00').getTime();
      row += cellFor(iso, d, {
        isStart: iso === selStart,
        isEnd: iso === selEnd,
        isInRange: Boolean(selStart && selEnd && dayMs > selStartMs && dayMs < selEndMs),
      });
      if ((firstDay + d) % 7 === 0) { grid += `<div role="row" class="cal-row">${row}</div>`; row = ''; }
    }
    if (row) {
      // A partial final row is still a row; pad it to the seven-column geometry.
      const cellsInRow = (row.match(/role="gridcell"/g) || []).length;
      for (let i = cellsInRow; i < 7; i++) row += '<span role="gridcell" class="cal-blank" aria-hidden="true"></span>';
      grid += `<div role="row" class="cal-row">${row}</div>`;
    }

    // One owner for "what had focus": read the live control before the grid is
    // rebuilt, then restore that exact control (date cell or month nav) after.
    const restoreFocusKey = renderFocusKey();

    const statusText = !selStart ? 'Select start date'
      : !selEnd ? `${fmtDate(selStart)} \u2192 now`
      : `${fmtDate(selStart)} \u2192 ${fmtDate(selEnd)}`;

    content.innerHTML = `
      <div class="cal-header">
        <button class="cal-nav" data-cal-dir="-1" aria-label="Previous month">&#8249;</button>
        <span class="cal-month" id="cal-month-label" aria-live="polite">${monthNames[viewMonth]} ${viewYear}</span>
        <button class="cal-nav" data-cal-dir="1" aria-label="Next month">&#8250;</button>
      </div>
      <div class="drp-status${selEnd ? ' drp-status-complete' : ''}">${statusText}</div>
      <div class="cal-grid" role="grid" aria-labelledby="cal-month-label">${grid}</div>
      <div class="drp-actions">
        <button class="chart-view-pill drp-clear" type="button">Clear</button>
        <button class="chart-view-pill active drp-apply" type="button" ${!selStart ? 'disabled' : ''}>Apply</button>
      </div>
    `;

    restorePopoverFocus(restoreFocusKey);

    pop.querySelector('[data-cal-dir="-1"]')?.addEventListener('click', (e) => {
      e.stopPropagation();
      if (--viewMonth < 0) { viewMonth = 11; viewYear--; }
      render();
    });
    pop.querySelector('[data-cal-dir="1"]')?.addEventListener('click', (e) => {
      e.stopPropagation();
      if (++viewMonth > 11) { viewMonth = 0; viewYear++; }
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
        const iso = btn.dataset.drpDate; rovingISO = iso;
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
        // The visible summary was just rebuilt with the same facts; this is the
        // only path that announces them (a click covers Enter/Space too).
        live.textContent = _selectionAnnouncement(selStart, selEnd);
      });
    });

    pop.querySelector('.drp-apply')?.addEventListener('click', (e) => {
      e.stopPropagation();
      if (!selStart) { closeDatePicker(); return; }
      const [sy, sm, sd] = selStart.split('-').map(Number);
      const since = new Date(sy, sm - 1, sd).getTime() / 1000;
      let until = null;
      if (selEnd) {
        const [ey, em, ed] = selEnd.split('-').map(Number);
        // The last instant of the selected local day: next local midnight
        // minus one microsecond. Every server bound is inclusive
        // (ts_epoch <= until), so ending at 23:59:59.000 silently dropped the
        // final second's fractional-timestamp records while the label claimed
        // the whole day. new Date(y, m-1, d+1) rolls the calendar in local
        // time, so a 23 h/25 h DST day still ends at its own midnight.
        const nextMidnight = new Date(ey, em - 1, ed + 1).getTime() / 1000;
        until = nextMidnight - 1e-6;
      }
      // Close in `finally`: a throwing consumer must not leave an orphaned
      // popover whose trigger still advertises aria-expanded.
      try { onApply(since, until); } finally { closeDatePicker(); }
    });

    pop.querySelector('.drp-clear')?.addEventListener('click', (e) => {
      e.stopPropagation();
      try { if (onClear) onClear(); } finally { closeDatePicker(); }
    });
  }

  render();

  // Append before placing: desktop measures the real height; compact uses CSS.
  pop.style.cssText = 'position:fixed;top:-9999px;left:0;';
  document.body.appendChild(pop);
  _enterModalScope(anchor);

  _popover = pop;
  _projectionEl = pop;
  setDialogProjection(pop);
  _trigger = anchor;
  anchor.setAttribute('aria-haspopup', 'dialog');
  _setExpanded(anchor, true);
  _applyDatePopoverMode();
  // The applier is also the "this anchor is gone" owner: when the trigger has
  // left the DOM it closes the popover, so an open must stop here instead of
  // arming the resize/matchMedia watchers for a panel that no longer exists.
  if (!_popover) return;
  if (_watchUnwatch) _watchUnwatch();
  _watchUnwatch = watchBreakpoint(() => _scheduleDatePopoverApply());
  _watchViewport();

  _outsideClickHandler = (e) => {
    if (_dateRangeOutsideClickCloses(_popover, e.target, _trigger)) {
      // A click on a real control keeps the focus it moved (or is about to
      // move); only a non-focusable surface leaves the page on <body>. Restore
      // the trigger in that case, after the close owner has made it
      // focusable again, instead of stealing focus from the user's target.
      const active = document.activeElement;
      const restoreFocus = !isFocusableClickTarget(e.target)
        && (!active || active === document.body || active === document.documentElement);
      closeDatePicker({ restoreFocus });
    }
  };
  restorePopoverFocus('');
  setTimeout(() => {
    // Persistent listener, removed by closeDatePicker(); a one-shot would be
    // consumed by the first inside click. A popover closed before this timer
    // fired must not leak the listener.
    if (!_popover || !_outsideClickHandler) return;
    document.addEventListener('click', _outsideClickHandler);
  }, 0);
  document.addEventListener('keydown', _datePickerEscHandler, true);
}
