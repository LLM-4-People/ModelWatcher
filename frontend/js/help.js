// Help/reference panel with Legend + Glossary tabs. Uses callback pattern
// (setCloseNotifPanel) instead of importing notifications.js to avoid a cycle.
import { HELP, esc, initSheetDrag, collapsibleHTML, setHTML, dotHTML, trapTabIn, topModalDialog, toggleCollapsible, watchBreakpoint, setBodyLock, restoreDialogFocus, setDialogProjection } from './utils.js';
import { tierScaleHTML, FRESHNESS_TIERS, TIER_DOT_BG } from './format.js';
import { STATUS_LEGEND, STATUS_VIEW, statusViewLabel } from './status.js';
import { state, _NOTIF_OPTS } from './state.js';

let _closeNotifPanelFn = null;
export function setCloseNotifPanel(fn) { _closeNotifPanelFn = fn; }

// ── Glossary category definitions (single source of truth for grouping) ────

// The glossary's status rows are derived from the legend's own list, so a state
// the legend (or the server vocabulary behind it) renders cannot be missing
// here. The glossary key `offline` is the server's `error` state; that mapping is
// declared once, at this derivation, and the label resolves through
// `statusViewLabel` at render time.
const _GLOSSARY_STATUS_KEY = Object.fromEntries(
  STATUS_LEGEND.map(k => [k === 'error' ? 'offline' : k, k]),
);

const HELP_CATEGORIES = [
  { id: 'status', label: 'Status & Health', keys: ['models', ...Object.keys(_GLOSSARY_STATUS_KEY), 'degraded_critical_tier', 'degraded_stream_error', 'degraded_insufficient_output'] },
  { id: 'core', label: 'Core Metrics', keys: ['ttft', 'tps', 'uptime', 'p99Itl', 'itlReliable', 'scores'] },
  { id: 'stream', label: 'Stream Quality', keys: ['stall', 'consistency', 'batching', 'medianItl', 'avgItl', 'maxItl', 'hiccups', 'effectiveItl', 'itlTailRatio'] },
  { id: 'output', label: 'Output & Timing', keys: ['ok', 'testType', 'completionTokens', 'chunksObserved', 'reasoning', 'maxChunk', 'finishReason', 'chunkCv', 'tpot', 'totalLatency', 'thinkingDuration', 'errorMsg', 'retry'] },
  { id: 'network', label: 'Network & Stalls', keys: ['networkJitter', 'burstArrivals', 'burstArrival', 'frameBatch', 'shrinkage', 'stallFirst', 'stallLast', 'stallClusters', 'stallRatio'] },
  { id: 'charts', label: 'Charts', keys: ['chartSpeed', 'chartConsistency', 'chartScores', 'chartHealth'] },
  { id: 'connection', label: 'Connection', keys: ['ws_connected', 'ws_disconnected', 'ws_connecting', 'ws_error', 'ws_restarting', 'ws_down'] },
  { id: 'notifications', label: 'Notifications', notifOpts: true },
];

const HELP_LABELS = {
  models: 'Models',
  degraded_critical_tier: 'Critical tier', degraded_stream_error: 'Stream error',
  degraded_insufficient_output: 'Insufficient output',
  scores: 'Scores', ttft: 'TTFT', tps: 'TPS', uptime: 'Uptime', stall: 'Stalls', consistency: 'Consistency',
  p99Itl: 'P99 ITL (raw)', medianItl: 'Med ITL (raw)', maxItl: 'Max ITL (raw)', itlReliable: 'ITL reliable',
  avgItl: 'Avg ITL (raw)', hiccups: 'Hiccups', effectiveItl: 'Effective ITL',
  itlTailRatio: 'Tail ratio (eff.)', batching: 'Batching',
  ok: 'OK column', testType: 'Test type', reasoning: 'Thinking tokens',
  completionTokens: 'Output tokens', chunksObserved: 'Chunks observed', maxChunk: 'Max chunk',
  finishReason: 'Finish reason', chunkCv: 'Chunk CV',
  tpot: 'TPOT', totalLatency: 'Total latency', thinkingDuration: 'Thinking duration',
  errorMsg: 'Error message', retry: 'Retry attempt',
  stallFirst: 'First stall', stallLast: 'Last stall', stallClusters: 'Stall clusters', stallRatio: 'Stall ratio',
  networkJitter: 'Net jitter', burstArrivals: 'Burst arrivals', burstArrival: 'Burst %',
  frameBatch: 'Frame batch', shrinkage: 'Shrinkage',
  ws_connected: 'Connected', ws_disconnected: 'Disconnected',
  ws_connecting: 'Connecting', ws_error: 'Connection error',
  ws_restarting: 'Restarting', ws_down: 'Server down',
  chartSpeed: 'Speed chart', chartConsistency: 'Consistency chart',
  chartScores: 'Scores chart', chartHealth: 'Health chart',
};

// Card charts paint tier bands for a single metric, but the speed view plots
// TPS and TTFT on independent axes, so the glossary has to say which series the
// background describes or a band reads as belonging to the other one.
const _CHART_BAND_NOTE = {
  label: 'Card bands',
  html: 'Card background bands describe the chart\u2019s primary metric (TPS in Speed, P99 ITL in Consistency, TTFT in Health, composite score in Scores) - not every plotted series.',
};

// ── Legend definitions (used by renderHelpLegends) ──────────────────────────
// The rows and their words are owned by status.js, the same vocabulary the
// filter chips and the card description use. `STATUS_ITEMS` used to live here
// and omitted the never-tested state entirely.

// ── Legend item HTML builders ───────────────────────────────────────────────

function _legendDotItem(dotCls, label, count, labelCls = '') {
  const countHTML = count != null ? `<span class="text-text-faint">${count}</span>` : '';
  return `<span class="flex items-center gap-1.5 text-[10px]">${dotHTML(dotCls)}<span class="text-text-muted${labelCls ? ` ${labelCls}` : ''}">${esc(label)}</span>${countHTML}</span>`;
}

function _legendStatusHTML() {
  return STATUS_LEGEND.map(k => _legendDotItem(STATUS_VIEW[k].dot, statusViewLabel(k))).join('');
}

function _legendPerformanceHTML() {
  const tiers = state.colorThresholds?.tiers;
  if (!tiers) return '';
  const criticalIdx = tiers.length - 1;
  return tiers.map((t, i) => {
    const isCritical = i === criticalIdx;
    return _legendDotItem(TIER_DOT_BG[t.color] || 'bg-text-faint', t.label, null, isCritical ? 'underline' : '');
  }).join('');
}

function _legendFreshnessHTML() {
  return FRESHNESS_TIERS.map(t => _legendDotItem(t.dot, t.label)).join('');
}

// Glossary labels resolve through the server vocabulary at render time; the key
// table itself is derived from the legend above (`offline` is the `error` state).

// ── Glossary rendering (dynamic, reads from hELP) ──────────────────────────

function _glossarySectionHTML(cat) {
  const items = cat.notifOpts
    ? _NOTIF_OPTS.map(o => ({ label: o.label, html: esc(o.help) }))
    : cat.keys.filter(k => HELP[k] != null).map(k => {
        const label = _GLOSSARY_STATUS_KEY[k]
          ? statusViewLabel(_GLOSSARY_STATUS_KEY[k])
          : (HELP_LABELS[k] || k);
        const html = HELP[k] + (tierScaleHTML(k) || '');
        return { label, html };
      });
  if (cat.id === 'charts') items.push(_CHART_BAND_NOTE);
  if (!items.length) return '';
  const bodyHTML = items.map(it => `<div class="help-item"><span class="help-item-label">${esc(it.label)}</span><span class="help-item-desc">${it.html}</span></div>`).join('');
  return collapsibleHTML({ id: cat.id, title: cat.label, bodyHTML, open: _expandedSection === cat.id });
}

// ── Panel state ────────────────────────────────────────────────────────────

let _open = false;
let _activeTab = 'legend';
let _expandedSection = null; // only one section open at a time
let _closeTimer = 0;
// The slide is 250 ms; `transitionend` is the primary signal and this is the
// fallback for `prefers-reduced-motion: reduce` (transition: none) and for a
// cancelled transition.
const _CLOSE_FALLBACK_MS = 320;

// ── Panel open / close ─────────────────────────────────────────────────────

function _panelEl() { return document.getElementById('help-panel'); }

// The help panel declares modal semantics (aria-modal, body lock, focus trap),
// so its scrim is present on every viewport while it is open. It used to be a
// compact-only affordance; on desktop the panel was modal but transparent to
// pointer events, so a click aimed at a card behind it closed Help and opened
// the model modal in the same gesture. One applier owns the scrim on open and
// on every breakpoint crossing.
const _HELP_LOCK_OWNER = 'help-panel';

// A control counts as focusable only when it actually renders: `display:none`
// (the close button at <=639 px) and a collapsed/inert accordion body both leave
// a button in the DOM that cannot take focus. `getClientRects()` answers the
// first, `closest('[inert]')` the second.
function _focusTargets(panel) {
  return [...panel.querySelectorAll('button, a[href], [tabindex]:not([tabindex="-1"])')]
    .filter(el => !el.disabled && el.getClientRects().length > 0 && !el.closest('[inert]'));
}

// One owner of "where focus goes when the dialog gains it": the first control of
// the current layout (desktop close button, compact first tab).
function _focusFirstControl(panel) {
  const target = _focusTargets(panel)[0];
  if (target) target.focus({ preventScroll: true });
  return target || null;
}

// Dialog-trigger semantics live with the panel state: open/close is the only
// place `_open` changes, so aria-expanded cannot drift from what is rendered.
function _setTriggerExpanded(expanded) {
  document.getElementById('help-btn')?.setAttribute('aria-expanded', expanded ? 'true' : 'false');
}

function _applyHelpScrimMode() {
  if (!_open) return;
  const backdrop = document.getElementById('help-backdrop');
  // Present on every viewport: the dialog is modal, so the scrim must both
  // consume outside clicks and close Help. It is the top layer above the cards
  // (z 59) and below the panel (z 60).
  if (backdrop) backdrop.classList.add('open');
  const panel = _panelEl();
  if (!panel) return;
  // Crossing the breakpoint can hide the control that had focus (the close
  // button is display:none in the compact layout), which leaves the modal
  // dialog open with focus on <body> and Escape unable to restore it to
  // #help-btn. Containment rule: while the dialog is open, focus stays inside.
  const active = document.activeElement;
  const inside = active && active !== panel && panel.contains(active)
    && active.getClientRects().length > 0 && !active.closest('[inert]');
  if (!inside) _focusFirstControl(panel);
}

// The closed panel must not publish dialog semantics and must not keep its
// controls in the tab order. `inert` + `aria-hidden` are applied at the start
// of the close (correct tab order during the slide); `hidden` is applied after
// it so the box disappears too. Opening reverses both before the slide starts.
function _finishClose() {
  clearTimeout(_closeTimer);
  _closeTimer = 0;
  if (_open) return;
  const panel = _panelEl();
  if (panel) panel.hidden = true;
}

function _onPanelTransitionEnd(e) {
  if (e.target === e.currentTarget && e.propertyName === 'transform') _finishClose();
}

function openHelpPanel() {
  if (_open) return;
  _open = true;
  const panel = _panelEl();
  const backdrop = document.getElementById('help-backdrop');
  if (!panel) return;
  clearTimeout(_closeTimer);
  _closeTimer = 0;
  panel.hidden = false;
  panel.removeAttribute('inert');
  panel.removeAttribute('aria-hidden');
  panel.setAttribute('aria-modal', 'true');
  setDialogProjection(panel, [backdrop]);
  if (_closeNotifPanelFn) _closeNotifPanelFn();
  _renderTab();
  // Flush the closed layout so the browser has a "from" style to animate; a
  // hidden element was never laid out at translateX(100%).
  void panel.offsetWidth;
  panel.classList.add('open');
  _setTriggerExpanded(true);
  // Applies the backdrop for the current layout, moves focus to the first
  // control of that layout (shared containment rule), and locks the body, so
  // the dialog never opens with focus still on the trigger.
  _applyHelpScrimMode();
  setBodyLock(_HELP_LOCK_OWNER, true);
}

// The panel declares aria-modal, so focus must stay inside it while open.
document.addEventListener('keydown', e => {
  if (!_open) return;
  const panel = _panelEl();
  if (panel && topModalDialog() === panel) trapTabIn(panel, e);
});

export function closeHelpPanel() {
  if (!_open) return;
  _open = false;
  _setTriggerExpanded(false);
  const panel = _panelEl();
  const backdrop = document.getElementById('help-backdrop');
  const btn = document.getElementById('help-btn');
  // Containment rule (shared with the notification sheet, filter panels and
  // date popover): Escape / the close button leave focus inside the panel, a
  // scrim press parks it on <body>, and both return to the opener; a click on a
  // real outside control has already moved focus there and must keep it.
  // Release the projection before restoring focus: the opener is header
  // chrome, and focus() on an inert control is a no-op.
  restoreDialogFocus(panel, btn, { onlyInside: true });
  if (panel) panel.classList.remove('open');
  if (backdrop) backdrop.classList.remove('open');
  setBodyLock(_HELP_LOCK_OWNER, false);
  if (panel) {
    panel.removeAttribute('aria-modal');
    panel.setAttribute('inert', '');
    panel.setAttribute('aria-hidden', 'true');
    clearTimeout(_closeTimer);
    _closeTimer = setTimeout(_finishClose, _CLOSE_FALLBACK_MS);
  }
}

function toggleHelpPanel() {
  _open ? closeHelpPanel() : openHelpPanel();
}

export function isHelpPanelOpen() { return _open; }

// ── Tab switching (WAI-ARIA tabs: one selected tab, roving tabindex) ──────

function _tabsIn(panel) { return [...panel.querySelectorAll('.help-tab')]; }

function _switchTab(tab, focusTab = false) {
  _activeTab = tab;
  _expandedSection = null; // collapse all when switching tabs
  const panel = _panelEl();
  if (!panel) return;
  _tabsIn(panel).forEach(b => {
    const on = b.dataset.tab === tab;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', String(on));
    b.setAttribute('tabindex', on ? '0' : '-1');
    if (on && focusTab) b.focus();
  });
  panel.querySelectorAll('.help-tab-content').forEach(c => {
    const on = c.id === `help-tab-${tab}`;
    c.classList.toggle('active', on);
    c.hidden = !on;
  });
  if (tab === 'glossary') _renderGlossary();
}

// Automatic activation: the arrow/Home/End keys move selection and focus.
function _tabKeydown(e) {
  const panel = _panelEl();
  if (!panel) return;
  const tabs = _tabsIn(panel);
  const idx = tabs.findIndex(b => b.dataset.tab === _activeTab);
  if (idx < 0) return;
  let next = -1;
  if (e.key === 'ArrowRight') next = (idx + 1) % tabs.length;
  else if (e.key === 'ArrowLeft') next = (idx - 1 + tabs.length) % tabs.length;
  else if (e.key === 'Home') next = 0;
  else if (e.key === 'End') next = tabs.length - 1;
  if (next < 0) return;
  e.preventDefault();
  _switchTab(tabs[next].dataset.tab, true);
}

// ── Content rendering ──────────────────────────────────────────────────────

export function renderHelpLegends() {
  const el = document.getElementById('help-legend-content');
  if (!el) return;
  const sec = (sectionId, title, html, tip) => collapsibleHTML({
    id: sectionId, title, bodyHTML: `<div class="flex flex-col gap-1 px-4 py-2 legend-inner">${html}</div>`,
    open: _expandedSection === sectionId, tipKey: tip,
  });
  el.innerHTML =
    sec('legend-status', 'Status', _legendStatusHTML(), 'statusLegend') +
    sec('legend-performance', 'Performance', _legendPerformanceHTML(), 'performanceLegend') +
    sec('legend-freshness', 'Freshness', _legendFreshnessHTML(), 'freshnessLegend');
}

export function updateStatusLegend() {
  const el = document.getElementById('help-legend-content');
  if (!el) return;
  const statusSection = el.querySelector('[data-section="legend-status"]');
  if (!statusSection) return;
  const inner = statusSection.querySelector('.acc-body .legend-inner');
  if (inner) setHTML(inner, _legendStatusHTML());
}

function _renderGlossary() {
  const el = document.getElementById('help-glossary-content');
  if (!el) return;
  el.innerHTML = HELP_CATEGORIES.map(cat => _glossarySectionHTML(cat)).join('');
}

function _renderTab() {
  if (_activeTab === 'legend') renderHelpLegends();
  else _renderGlossary();
}

// ── Section accordion ─────────────────────────────────────────────────────

function _toggleSection(sectionId) {
  const panel = _panelEl();
  if (!panel) return;
  // The visible state lives in the button's `data-state` (owned by
  // utils.toggleCollapsible). A tab switch resets `_expandedSection` without
  // rebuilding every section, so deriving the next state from the private
  // variable made the first click on a still-open section a no-op.
  const section = [...panel.querySelectorAll('.acc-section')]
    .find(sec => sec.dataset.section === sectionId);
  const clickedBtn = section?.querySelector('.acc-btn');
  const next = clickedBtn?.dataset.state === 'open' ? null : sectionId;
  _expandedSection = next;
  panel.querySelectorAll('.acc-section').forEach(sec => {
    const id = sec.dataset.section;
    if (!id) return;
    const btn = sec.querySelector('.acc-btn');
    if (!btn) return;
    // utils.toggleCollapsible is the single owner of the expanded state, the
    // aria-expanded flag, and the closed body's aria-hidden/inert.
    if ((btn.dataset.state === 'open') !== (id === next)) toggleCollapsible(btn);
  });
}

// ── Event wiring ───────────────────────────────────────────────────────────

export function initHelpPanel() {
  const panel = document.getElementById('help-panel');
  const backdrop = document.getElementById('help-backdrop');
  const btn = document.getElementById('help-btn');

  if (btn) btn.addEventListener('click', toggleHelpPanel);
  if (backdrop) backdrop.addEventListener('click', closeHelpPanel);

  if (panel) {
    panel.addEventListener('transitionend', _onPanelTransitionEnd);
    panel.querySelectorAll('.help-tab').forEach(b => {
      b.addEventListener('click', () => _switchTab(b.dataset.tab));
      b.addEventListener('keydown', _tabKeydown);
    });
    panel.addEventListener('click', e => {
      const secBtn = e.target.closest('.acc-btn');
      if (secBtn) {
        const sec = secBtn.closest('.acc-section');
        if (sec) _toggleSection(sec.dataset.section);
        return;
      }
      if (e.target.closest('.help-close-btn')) { closeHelpPanel(); return; }
    });
    panel.addEventListener('click', e => e.stopPropagation());
  }

  document.addEventListener('click', e => {
    if (!_open) return;
    if (e.target.closest('#help-panel')) return;
    if (e.target.closest('#help-btn')) return;
    closeHelpPanel();
  });

  initSheetDrag({ handleSelector: '.help-drag-handle', panelId: 'help-panel', closeFn: closeHelpPanel, snapMs: 200 });
  watchBreakpoint(() => _applyHelpScrimMode());
  // The markup ships the initial tab state; syncing it from `_activeTab` keeps
  // aria-selected / tabindex / [hidden] owned by the same code after any rebuild.
  _switchTab(_activeTab);
  renderHelpLegends();
}
