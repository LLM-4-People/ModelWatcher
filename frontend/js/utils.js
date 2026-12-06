// Pure helpers + shared UI primitives (leaf node - zero imports from other modules).
// Exports HELP dict, logging, HTML escaping, collapsible system, touch detection.
export const HELP = {
  models: 'Total models being monitored.<br>Updated when config changes.',
  online: 'Models responding successfully.<br>Status is refreshed by each health check and benchmark run; the TTFT tile shows the newest of the two, and the other readings come from the last benchmark.',
  testing: 'Models currently running a benchmark.<br>Tests run sequentially within each provider.',
  offline: 'Model is offline - the most recent test failed to get a response.<br>Click a card for error details; hover the badge for the error message.',
  unknown: 'No test has been recorded for this model yet - or every row it had has been pruned by retention.<br>The first test result moves it out of this state.',
  degraded: 'Model is degraded - performance below acceptable thresholds.<br>Causes:<br>\u2022 Critical tier \u2014 two or more metrics at the worst level<br>\u2022 Stream error \u2014 stream interrupted after tokens<br>\u2022 Insufficient output \u2014 too few tokens for reliable metrics',
  degraded_critical_tier: 'Two or more metrics reached the Critical (worst) tier, indicating severely degraded performance.<br>Look for the underlined values.',
  degraded_stream_error: 'The stream was interrupted by an error after tokens were received.<br>Metrics are computed from the partial output.',
  degraded_insufficient_output: 'The model produced output but below the minimum threshold for reliable metrics.<br>The stream completed but with too few tokens or chunks.',
  ws_connected: 'Connected - receiving live updates.<br>Results appear instantly when tests complete.',
  ws_disconnected: 'Disconnected - will retry automatically.<br>Updates may be delayed until reconnected.',
  ws_connecting: 'Connecting to server...<br>Live updates will begin once connected.',
  ws_error: 'Connection error - will retry automatically.<br>Check your network connection.',
  ws_restarting: 'Server is restarting - reconnecting...<br>Live updates will resume shortly.',
  ws_down: 'Server unreachable - will retry automatically when connection is restored.',
  ttft: 'Delay before the model starts generating.<br>For thinking models, this is time to first reasoning token.',
  tps: 'Wall-clock tokens per second (includes stalls and thinking tokens).',
  itlReliable: 'Raw ITL metrics are trustworthy measurements.<br>✓ = shrinkage OK, low burst, enough samples.',
  uptime: 'Successful test percentage over recent runs.',
  stall: 'A visible pause between words (the server\u2019s stall threshold).',
  chunkCv: 'Coefficient of variation of per-chunk token counts.<br>Low CV = uniform chunks (reliable ITL). High CV = uneven chunks (ITL less meaningful).',
  testType: 'Test type: health check (reachability + TTFT only) or benchmark (full streaming).',
  consistency: 'Output smoothness based on stalls, tail ratio, batching, and chunk CV.',
  p99Itl: 'Worst gap you regularly experience (99th percentile).<br>Computed from raw (unnormalized) inter-chunk latencies.',
  medianItl: 'Typical gap between tokens (raw, unnormalized).',
  maxItl: 'Single longest gap between tokens (raw, unnormalized).',
  itlTailRatio: 'How much worse slow tokens are vs typical ones (P99/P50 of effective, token-normalized ITLs).<br>High ratio = inconsistent output delivery.',
  effectiveItl: 'Token-normalized ITL - each inter-chunk gap divided by the token count of the second chunk.<br>Removes batching artifacts, reflecting per-token generation latency.',
  chunksObserved: 'Number of SSE chunks received from the provider.<br>Each chunk may contain one or more tokens.',
  maxChunk: 'Largest token count in a single SSE chunk (via tiktoken).',
  finishReason: 'Why the model stopped generating.<br>"length" = hit token limit. "stop" = model chose to stop.',
  hiccups: 'Inter-chunk gaps far above this model\u2019s typical inter-chunk time (adaptive threshold).<br>Less severe than stalls but indicate uneven delivery.',
  avgItl: 'Mean inter-chunk latency.',
  tpot: 'Time per output token - generation time divided by (tokens − 1).<br>Excludes first token, more reliable for cross-provider comparison than TPS.',
  totalLatency: 'Wall-clock time from request start to last token received.',
  thinkingDuration: 'Time spent in the thinking/reasoning phase before the visible answer.',
  stallFirst: 'Where the first stall ended, as a percentage of the output delivered (0% = before the first token, 100% = the end).',
  stallLast: 'Where the last stall ended, as a percentage of the output delivered (0% = before the first token, a stall in the final gap reads 100%).',
  stallClusters: 'Number of distinct groups of stalls (stalls close together count as one cluster).',
  stallRatio: 'Share of inter-token gaps that were stalls; not a share of time (one long stall counts once, however long it lasted).',
  ok: 'Whether the test request succeeded or failed.<br><span class="text-status-online">✓</span> success<br><span class="text-status-degraded">⚠</span> degraded / retry attempt<br><span class="text-status-error">✗</span> failure',
  batching: 'Tokens per SSE delivery from the provider.<br>One token per chunk = token-by-token (ideal). Higher = batched delivery.',
  reasoning: 'Thinking tokens spent on chain-of-thought reasoning. Included in total output count. Generated before the visible answer.',
  completionTokens: 'Total output tokens (includes thinking tokens for reasoning models). Provider-reported, or counted via tiktoken.',
  networkJitter: 'Network jitter - variability of round-trip times to this provider.<br>High jitter inflates ITL, stall count, and tail ratio.',
  burstArrivals: 'Chunks that arrived in sub-millisecond gaps (proxy buffering).<br>High burst rate means ITL gaps reflect proxy flush timing, not server generation.',
  burstArrival: 'Percentage of chunks arriving in sub-millisecond gaps.<br>High burst indicates proxy/CDN buffering is coalescing tokens.',
  frameBatch: 'Percentage of tokens in TCP frames containing ≥2 SSE events.<br>Distinguishes server-side batching from network-level coalescing.',
  shrinkage: 'How much the effective (token-normalized) ITL extremes were pulled toward the median (0-1).<br>1.0 = no adjustment. 0.0 = fully smoothed (very high jitter). The raw ITL values are never adjusted.',
  errorMsg: 'Error message for failed test requests.<br>Click to expand full stack trace.',
  retry: 'A retry attempt. Each retry appears as its own history entry with the error that triggered it. Only the final attempt determines the model\'s status.',
  statusLegend: 'Current health of monitored models. Counts update live as tests complete.',
  performanceLegend: 'Metric tier color scale. Higher tiers (top) = better performance.',
  freshnessLegend: 'How recently the model was tested. Based on time since last check.',
  scores: 'Composite scores. C and S score benchmark samples; R scores every final check (benchmarks and health checks).<br>C = Consistency (ITL tail, batching, stalls)<br>S = Speed (TPS trend)<br>R = Reliability (availability weighted with degradation quality across all final checks)<br>↑↓ = trend direction over the shown timeframe.',
  chartSpeed: 'Speed view - TPS (tokens/second) and TTFT (time to first token) over time.',
  chartConsistency: 'Consistency view - P99 ITL (raw, worst regular gap) and batching ratio over time.',
  chartScores: 'Score view - Consistency, Speed, and Reliability composite scores (0-100) over time.',
  chartHealth: 'Health view - TTFT from lightweight reachability checks over time.',
  jumpToBtn: 'Jump to this date in history.',
  collapseDay: 'Click a day header to collapse or expand its rows.',
  customDateRange: 'Select a custom date range.',
  toggleColumns: 'Show or hide extra columns (P99 ITL (raw), Batch, Tail (eff.), Jitter).',
  modelInfo: 'Model metadata from the provider API. Click the card for full details.',
  capabilities: 'Model capabilities:<br>\u2022 Thinking \u2014 chain-of-thought reasoning<br>\u2022 Vision \u2014 image understanding<br>\u2022 Tools \u2014 function/tool calling<br>\u2022 Cache \u2014 prompt caching<br>\u2022 JSON \u2014 structured output',
  themeToggle: 'Switch between light and dark theme.<br>Sets preference for this browser.',
  notifyToggle: 'Notification settings and recent alerts.<br>Open the panel to view history or configure event filters and push delivery.',
  notifSettings: 'Open settings panel.<br>Configure notification event filters, push delivery, and per-provider alerts.',
  helpToggle: 'Help, glossary, and reference panel.<br>Metric explanations and status legends.',
  githubRepo: 'View source code on GitHub.<br>Report issues, contribute, or star the project.',
};

function _fmtDuration(s) {
  s = Math.max(0, Math.floor(s));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60), rm = m % 60;
  if (h < 24) return rm ? `${h}h ${rm}m` : `${h}h`;
  const d = Math.floor(h / 24), rh = h % 24;
  if (d < 7) return rh ? `${d}d ${rh}h` : `${d}d`;
  const w = Math.floor(d / 7), rd = d % 7;
  if (w < 4) return rd ? `${w}w ${rd}d` : `${w}w`;
  const mo = Math.floor(w / 4), rw = w % 4;
  return rw ? `${mo}mo ${rw}w` : `${mo}mo`;
}

export function fmtSeconds(s) {
  if (s == null) return '--';
  return _fmtDuration(s);
}

// ── Archived wording ───────────────────────────────────────────────────────
// The one archived-history fact: the badge tooltip and the card description both
// name whether rows exist, so the two surfaces cannot disagree.
export function archivedHistoryLine(hasRecords) {
  return hasRecords
    ? 'Recorded test rows are kept and remain in the detail view.'
    : 'No test records are stored for this model.';
}

// One owner for the truth about an archived model: it is no longer tested, rows
// already recorded are retained (archived rows are exempt from retention), and
// the tooltip must not claim history the model does not have. `hasRecords` is
// the server-owned fact (`data_start_epoch`), supplied by the badge renderer.
// The auto-archive cadence is raw server seconds and is formatted here, so a
// null `recheck` says rechecks are disabled rather than inventing one.
//
// `word` is the archived status noun owned by status.js (`ARCHIVED_LABELS`).
// utils.js is the leaf module and cannot import status.js, so the badge passes
// the resolved word in the same options object.
export function archivedTip(source, hasRecords, { offlineSeconds = null, recheckSeconds = null, word = 'Archived' } = {}) {
  let why = 'This model is archived.';
  let enable = '';
  if (source === 'manual') {
    why = 'Manually archived via models.yaml.';
    enable = '<br>Remove the archived flag from the config to re-enable.';
  } else if (source === 'auto') {
    const offline = offlineSeconds != null ? fmtSeconds(offlineSeconds) : null;
    const recheck = recheckSeconds != null ? fmtSeconds(recheckSeconds) : null;
    const after = offline ? ` after ${offline} offline` : ' after the configured offline period';
    if (recheck) {
      why = `Auto-archived${after}. Rechecked every ${recheck}; a successful check restores it.`;
      enable = '<br>Set archived: false in the config to re-enable.';
    } else {
      why = `Auto-archived${after}. Automatic rechecks are disabled; it stays archived until archived: false is set manually in the config.`;
    }
  }
  return `${why} ${word} models are not tested. ${archivedHistoryLine(hasRecords)}${enable}`;
}

const _P = () => (window.__APP_NAME__ || 'ModelWatcher') + ':';
const _LL = () => window.__LOG_LEVEL__ ?? 2;  // 0=debug, 1=info, 2=warn, 3=error
const _fmt = (s, a) => { let i = 0; return s.replace(/%[sdfo]/g, () => a[i++] ?? ''); };

export function logDebug(ctx, ...args) { if (_LL() <= 0) console.debug(_P() + ' ' + _fmt(ctx, args)); }
export function logInfo(ctx, ...args)  { if (_LL() <= 1) console.info(_P() + ' ' + _fmt(ctx, args)); }
export function logWarn(ctx, ...args)  { if (_LL() <= 2) console.warn(_P() + ' ' + _fmt(ctx, args)); }
export function logError(ctx, err) {
  console.error(_P() + ' ' + ctx, err instanceof Error ? err : err ?? '');
}

const _errTS = { last: 0, count: 0 };
export function reportClientError(payload) {
  const now = Date.now();
  if (now - _errTS.last < 1000) { if (++_errTS.count > 5) return; } else { _errTS.last = now; _errTS.count = 1; }
  try {
    fetch('/api/client-error', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      keepalive: true,
      credentials: 'same-origin',
    }).catch(e => logWarn(logTag('Utils', '\u2190', 'Warn', 'ClientErrorReport'), e));
  } catch (e) { console.warn('[ModelWatcher] client error report failed', e); }
}

const _TAB_SELECTOR = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

// Outside-click focus policy: a real control the user clicked keeps focus; a
// non-focusable surface does not. An inert subtree is not focusable even when
// its markup matches the tab-stop selector.
export function isFocusableClickTarget(target) {
  if (!target || typeof target.closest !== 'function') return false;
  const el = target.closest(_TAB_SELECTOR);
  if (!el || el.closest('[inert]')) return false;
  return typeof el.getClientRects !== 'function' || el.getClientRects().length > 0;
}

// One owner for "which modal dialog is on top". Several dialogs publish
// aria-modal="true"; without this, two document-level Tab handlers both trap
// and the older one can pull focus out of the topmost sheet. The highest
// painted z-index wins; a hidden/class-hidden dialog is not a candidate.
export function topModalDialog(exclude = null) {
  let top = null;
  let topZ = -Infinity;
  for (const el of document.querySelectorAll('[aria-modal="true"]')) {
    if (el === exclude) continue;
    if (el.classList.contains('hidden') || el.hidden) continue;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || el.getClientRects().length === 0) continue;
    const z = Number.parseInt(cs.zIndex, 10);
    const score = Number.isFinite(z) ? z : 0;
    if (score >= topZ) { topZ = score; top = el; }
  }
  return top;
}

/**
 * Keep Tab focus inside an open dialog. Returns true when the event was handled.
 * Dialogs are rebuilt while open, so callers pass the live container each time
 * instead of caching a focusable list.
 *
 * `extraScopes` are rendered outside the dialog (a popover appended to <body>)
 * but are still part of its focus scope, so the trap cycles through the union
 * instead of yanking focus back into the container.
 */
export function trapTabIn(container, e, extraScopes = []) {
  if (e.key !== 'Tab' || !container) return false;
  const scopes = [container, ...extraScopes].filter(s => s && typeof s.querySelectorAll === 'function');
  const focusables = scopes
    .flatMap(root => [...root.querySelectorAll(_TAB_SELECTOR)])
    // A roving tab stop (`tabindex="-1"`, e.g. the inactive Help tab) still
    // matches the `button` branch of the selector. Only controls in the real
    // tab order may be a wrap target, or Shift+Tab from the active tab falls
    // through to the footer while the dialog stays open. `tabIndex` is a
    // property of every real DOM element; the selector keeps matching nodes
    // that are not focusable at all, so the property filter is the owner.
    .filter(el => el.tabIndex >= 0 && el.offsetParent !== null);
  if (!focusables.length) return false;
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  const active = document.activeElement;
  const inside = scopes.some(root => root.contains(active));
  if (e.shiftKey && (active === first || !inside)) { e.preventDefault(); last.focus(); return true; }
  if (!e.shiftKey && (active === last || !inside)) { e.preventDefault(); first.focus(); return true; }
  return false;
}

// ── Dialog projection ────────────────────────────────────────────────────────
// `aria-modal` is declarative; the page behind an open dialog stays in the
// accessibility tree unless it is actually inert. One stack-aware owner here
// covers every dialog: every element child of <body> that is not the active
// dialog (or its scrim) is projected only while at least one dialog is open,
// and the previous values are restored when the last one closes. The
// projection is generic, so a body-level surface added by another module
// cannot reintroduce a leak; script/style/noscript are left untouched, and a
// body-attached popover created after the projection (the date picker) is
// outside the saved set, so it remains usable while the dialog underneath it
// is inert.
const _DIALOG_STACK = [];
const _PROJECTION_SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT']);
let _projectionSaved = null;
let _projectionEnrolled = null;
let _dialogSurfaceSaved = null;

function _projectionExposed() {
  const exposed = new Set();
  for (const entry of _DIALOG_STACK) {
    exposed.add(entry.dialog);
    for (const extra of entry.extras) exposed.add(extra);
  }
  return exposed;
}

function _stackSurfaces() {
  const dialogs = new Set();
  const all = new Set();
  for (const entry of _DIALOG_STACK) {
    dialogs.add(entry.dialog);
    all.add(entry.dialog);
    for (const extra of entry.extras) all.add(extra);
  }
  return { dialogs, all };
}

function _projectionTargets() {
  if (typeof document === 'undefined' || !document.body) return [];
  const children = document.body.children;
  if (!children) return [];
  const exposed = _projectionExposed();
  return Array.from(children).filter(el =>
    !_PROJECTION_SKIP_TAGS.has(el.tagName) && !exposed.has(el)
    // Already hidden by its owner: projecting it would only hide stale
    // attributes to restore on close.
    && !el.hidden
    && !(el.hasAttribute('inert') && el.getAttribute('aria-hidden') === 'true'));
}

function _saveProjectionAttrs(el) {
  return { inert: el.hasAttribute('inert'), ariaHidden: el.getAttribute('aria-hidden') };
}

function _restoreProjectionAttrs(el, prev) {
  if (prev.inert) el.setAttribute('inert', '');
  else el.removeAttribute('inert');
  if (prev.ariaHidden === null) el.removeAttribute('aria-hidden');
  else el.setAttribute('aria-hidden', prev.ariaHidden);
}

function _projectElement(el) {
  el.setAttribute('inert', '');
  el.setAttribute('aria-hidden', 'true');
}

function _restoreProjection() {
  if (_projectionSaved) {
    for (const [el, prev] of _projectionSaved) _restoreProjectionAttrs(el, prev);
    _projectionSaved = null;
  }
  _projectionEnrolled = null;
  if (_dialogSurfaceSaved) {
    for (const [el, prev] of _dialogSurfaceSaved) _restoreProjectionAttrs(el, prev);
    _dialogSurfaceSaved = null;
  }
}

function _applyDialogProjection(active) {
  if (!active) { _restoreProjection(); return; }
  const exposed = _projectionExposed();
  const { dialogs, all } = _stackSurfaces();
  const firstProjection = !_projectionSaved;
  if (!_projectionSaved) {
    _projectionSaved = new Map();
    _projectionEnrolled = new Set();
  }
  if (!_dialogSurfaceSaved) _dialogSurfaceSaved = new Map();
  // Page chrome. An element that just became a dialog surface is removed from
  // this map without restoring a stale snapshot when its own open path already
  // cleared the projected attributes; if it still carries exactly our
  // `inert` + `aria-hidden` pair, the projection is restored first.
  for (const [el, prev] of [..._projectionSaved]) {
    if (!el.isConnected) { _projectionSaved.delete(el); continue; }
    if (!exposed.has(el)) {
      // Reassert the projection on every stack mutation: a dialog close must
      // not leave page chrome exposed because an attribute was cleared while
      // another dialog owned the stack.
      _projectElement(el);
      continue;
    }
    if (!dialogs.has(el)
        || (el.hasAttribute('inert') && el.getAttribute('aria-hidden') === 'true')) {
      _restoreProjectionAttrs(el, prev);
    }
    _projectionSaved.delete(el);
  }
  // A body child created after the first projection (the date popover and the
  // outside focus probe are the real cases) stays outside the saved set, so a
  // later stack mutation must not retroactively make it inert. Only the first
  // projection enrolls new page chrome; an enrolled element that is promoted
  // to a dialog and then released is re-projected by the enrolled pass.
  if (firstProjection) {
    for (const el of _projectionTargets()) {
      _projectionEnrolled.add(el);
      _projectionSaved.set(el, _saveProjectionAttrs(el));
      _projectElement(el);
    }
  } else {
    for (const el of _projectionEnrolled) {
      if (!el.isConnected) { _projectionEnrolled.delete(el); continue; }
      if (exposed.has(el) || all.has(el) || _projectionSaved.has(el)) continue;
      _projectionSaved.set(el, _saveProjectionAttrs(el));
      _projectElement(el);
    }
  }
  // The dialog stack. Only the topmost dialog and its extras stay exposed; a
  // lower dialog is saved once and projected until it becomes top again. Every
  // stack mutation reconciles both directions, so a second pre-existing dialog
  // is promoted instead of leaving the lower dialog exposed.
  const top = _DIALOG_STACK[_DIALOG_STACK.length - 1];
  const topSurfaces = new Set(top ? [top.dialog, ...top.extras] : []);
  for (const [el, prev] of [..._dialogSurfaceSaved]) {
    if (!el.isConnected || topSurfaces.has(el) || !all.has(el)) {
      _restoreProjectionAttrs(el, prev);
      _dialogSurfaceSaved.delete(el);
    }
  }
  for (const el of all) {
    if (!el || topSurfaces.has(el) || _dialogSurfaceSaved.has(el)) continue;
    _dialogSurfaceSaved.set(el, _saveProjectionAttrs(el));
    _projectElement(el);
  }
}

export function setDialogProjection(dialog, extras = []) {
  if (!dialog) return;
  if (!_DIALOG_STACK.some(entry => entry.dialog === dialog)) {
    _DIALOG_STACK.push({ dialog, extras: (extras || []).filter(Boolean) });
  }
  _applyDialogProjection(true);
}

export function clearDialogProjection(dialog) {
  const i = _DIALOG_STACK.findIndex(entry => entry.dialog === dialog);
  if (i !== -1) _DIALOG_STACK.splice(i, 1);
  _applyDialogProjection(_DIALOG_STACK.length > 0);
}

// ── Chrome measurements ─────────────────────────────────────────────────────
// One ResizeObserver owns both sticky heights. The skip link and the toast tray
// consume the measured values, so a safe-area inset, a root-font change, or a
// wrapped meta line cannot leave either anchor calibrated to a stale size.
const _CHROME_BOOT = (typeof globalThis !== 'undefined' && globalThis.__MW_CHROME_BOOT__) || null;
export const CHROME_TIGHT_ROOT = (_CHROME_BOOT && _CHROME_BOOT.tightRoot) || 24;
export const CHROME_WORDMARK_RESERVE_ROOT =
  (_CHROME_BOOT && _CHROME_BOOT.wordmarkReserveRoot) || 44;
let _chromeObserver = null;
let _chromeTight = false;
let _chromeLarge = null;
let _chromeWordmarkReserve = null;

function _publishChromeMetrics(header, footer, defer = true) {
  if (typeof document === 'undefined') return;
  const root = document.documentElement;
  if (header) root.style.setProperty('--header-h', `${Math.ceil(header.getBoundingClientRect().height)}px`);
  if (footer) root.style.setProperty('--footer-h', `${Math.ceil(footer.getBoundingClientRect().height)}px`);
  if (typeof window === 'undefined' || typeof getComputedStyle !== 'function') return;
  const compact = window.innerWidth < BP_SM;
  const rootPx = parseFloat(getComputedStyle(root).fontSize) || 16;
  const large = rootPx >= CHROME_TIGHT_ROOT;
  const reserveWordmark = large && rootPx >= CHROME_WORDMARK_RESERVE_ROOT;
  if (_chromeLarge === null) {
    _chromeLarge = root.classList.contains('header-large-text');
    _chromeWordmarkReserve = root.classList.contains('header-wordmark-reserve');
  }
  if (large !== _chromeLarge || reserveWordmark !== _chromeWordmarkReserve) {
    _chromeLarge = large;
    _chromeWordmarkReserve = reserveWordmark;
    _applyHeaderLargeText(root, large, reserveWordmark, defer);
  }
  const tight = compact && large;
  if (tight !== _chromeTight) {
    _chromeTight = tight;
    _applyHeaderTight(root, tight, defer);
  }
  // The large-text clamp makes the fleet summary a keyboard disclosure. When a
  // runtime root change leaves large text, the same owner clears the stale tab
  // stop so a normal-root header does not keep an extra focus target.
  if (!large) {
    const fleet = document.getElementById('fleet-summary');
    if (fleet) {
      fleet.removeAttribute('tabindex');
      fleet.removeAttribute('data-tip-id');
    }
  }
  // The toast tray normally clears both measured bars. When the between-bars
  // room is smaller than half a toast (the 275 % text + 44 px inset case), the
  // bottom anchor would collapse the tray; mark it so the compact CSS anchors
  // it below the header with a usable floor and lets it overlay the footer.
  const tray = document.getElementById('toast-container');
  if (tray && compact && header && footer) {
    const room = window.innerHeight
      - header.getBoundingClientRect().height
      - footer.getBoundingClientRect().height - 16;
    tray.classList.toggle('toast-tray-overlay', room < 64);
  }
  // The measured wordmark is the one owner of wrap vs ellipsis. At compact
  // widths and 200 % roots any name shape wraps when its one-line width does
  // not fit; normal desktop roots keep the base ellipsis. The single-line
  // width is measured on a detached clone, not by removing the class from the
  // live h1 inside this ResizeObserver callback: a live flip changes the header
  // height and produces a ResizeObserver loop error.
  const title = document.querySelector('.header-home-link h1');
  if (title) {
    // Keep one CSS px of tolerance at the fit boundary. `clientWidth` is an
    // integer while the clone's one-line width is fractional; at 320/root16
    // the name measured 107.2 px in a 107 px box, so a strict `>` added
    // `wordmark-wrap` on the fonts.ready re-publish after the first paint
    // (h1 24 -> 19.2) even though the name still paints on one line. A name
    // that overflows by more than a pixel still wraps; the 200 %-text roots
    // keep the same geometry because their CSS wrap rule is class-independent.
    const wrap = (compact || rootPx >= CHROME_TIGHT_ROOT)
      && _wordmarkSingleLineWidth(title) > title.clientWidth + 1;
    _applyWordmarkWrap(title, wrap, defer);
  }
}

let _headerLargeRaf = 0;

function _applyHeaderLargeText(root, large, reserveWordmark, defer = true) {
  const apply = () => {
    _headerLargeRaf = 0;
    root.classList.toggle('header-large-text', large);
    root.classList.toggle('header-wordmark-reserve', reserveWordmark);
  };
  // Same split as the tight class: the initial measurement is pre-paint, a
  // runtime root-font change defers out of the observer callback.
  if (!defer || typeof requestAnimationFrame !== 'function') { apply(); return; }
  if (_headerLargeRaf) return;
  _headerLargeRaf = requestAnimationFrame(apply);
}

let _headerTightRaf = 0;

function _applyHeaderTight(root, tight, defer = true) {
  const apply = () => {
    _headerTightRaf = 0;
    root.classList.toggle('header-tight', tight);
  };
  // The initial measurement runs before the first paint, outside the observer:
  // applying it synchronously keeps the first painted header settled instead of
  // splitting the two classes across two post-paint frames.
  if (!defer || typeof requestAnimationFrame !== 'function') { apply(); return; }
  // The class changes the header height; toggling it inside the observer
  // callback makes the same ResizeObserver deliver an undelivered-notification
  // loop on the 640 -> 320/root32 resize. Apply it on the next frame instead.
  if (_headerTightRaf) cancelAnimationFrame(_headerTightRaf);
  _headerTightRaf = requestAnimationFrame(apply);
}

let _wordmarkWrapRaf = 0;

function _applyWordmarkWrap(title, wrap, defer = true) {
  if (title.classList.contains('wordmark-wrap') === wrap) return;
  const apply = () => {
    _wordmarkWrapRaf = 0;
    if (title.isConnected) title.classList.toggle('wordmark-wrap', wrap);
  };
  // Same split as the tight class: the initial call is pre-paint, observer
  // callbacks still defer to avoid the ResizeObserver loop.
  if (!defer || typeof requestAnimationFrame !== 'function') { apply(); return; }
  // Defer the live class mutation out of the ResizeObserver callback: the
  // header height changes, and a synchronous flip makes Chromium report an
  // undelivered-notification loop. The next observer pass sees a stable state.
  if (_wordmarkWrapRaf) cancelAnimationFrame(_wordmarkWrapRaf);
  _wordmarkWrapRaf = requestAnimationFrame(apply);
}

function _wordmarkSingleLineWidth(el) {
  // The classic pre-paint boot owns the measurement; it runs before this
  // module and its clone is identical. The local body is the Node-test
  // fallback for modules imported without a document bootstrap.
  if (_CHROME_BOOT && typeof _CHROME_BOOT.singleLineWidth === 'function') {
    return _CHROME_BOOT.singleLineWidth(el);
  }
  const cs = getComputedStyle(el);
  const clone = el.cloneNode(true);
  clone.textContent = el.textContent;
  clone.removeAttribute('id');
  clone.classList.remove('wordmark-wrap');
  clone.style.cssText = [
    'position:fixed', 'left:-10000px', 'top:0', 'visibility:hidden',
    'display:block', 'margin:0', 'padding:0', 'border:0',
    'box-sizing:border-box', 'white-space:nowrap', 'width:max-content',
    'max-width:none', 'overflow:visible', 'text-overflow:clip',
    `font-family:${cs.fontFamily}`, `font-size:${cs.fontSize}`,
    `font-weight:${cs.fontWeight}`, `font-style:${cs.fontStyle}`,
    `letter-spacing:${cs.letterSpacing}`, `line-height:${cs.lineHeight}`,
    `text-transform:${cs.textTransform}`, `word-spacing:${cs.wordSpacing}`,
  ].join(';');
  document.body.appendChild(clone);
  const width = clone.getBoundingClientRect().width;
  clone.remove();
  return width;
}

let _fontsReadyBound = false;

export function initChromeMetrics() {
  if (typeof ResizeObserver === 'undefined' || typeof document === 'undefined') return;
  const header = document.querySelector('header.float-bar');
  const footer = document.querySelector('footer.float-bar');
  if (!header && !footer) return;
  if (_chromeObserver) _chromeObserver.disconnect();
  _chromeObserver = new ResizeObserver(() => _publishChromeMetrics(header, footer));
  // Border-box: a safe-area inset changes the sticky bar's padding/height
  // without changing its content box, and the content-box default misses it.
  if (header) _chromeObserver.observe(header, { box: 'border-box' });
  if (footer) _chromeObserver.observe(footer, { box: 'border-box' });
  // Synchronous: the initial measurement is not inside the observer callback,
  // so both classes land in the first painted state.
  _publishChromeMetrics(header, footer, false);
  // A fault-tolerant fallback face can still change a measured width (a
  // platform-local face is not byte-identical to Inter). Re-run the same owner
  // once the real font is active, outside the observer callback. With the
  // metric-compatible fallback this is a no-op for every documented case.
  if (!_fontsReadyBound && document.fonts && document.fonts.ready) {
    _fontsReadyBound = true;
    document.fonts.ready
      .then(() => _publishChromeMetrics(header, footer, false))
      .catch(e => logWarn(logTag('Utils', '\u2190', 'Warn', 'FontsReady'), e));
  }
}

// The 200 % text boundary shared by the header and the fleet-summary clamp.
export function isLargeTextRoot() {
  if (typeof document === 'undefined' || typeof getComputedStyle !== 'function') return false;
  const rootPx = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
  return rootPx >= CHROME_TIGHT_ROOT;
}

export function cap(s) { return s ? s.charAt(0).toUpperCase() + s.slice(1) : ''; }

// Shared colored dot HTML - used by help legends, filter status options, etc.
const _DOT_SIZE = { 2: 'w-2 h-2', 2.5: 'w-2.5 h-2.5', 3: 'w-3 h-3' };
export function dotHTML(cls, size = 2) {
  return `<span class="${_DOT_SIZE[size] || _DOT_SIZE[2]} rounded-full ${cls}" aria-hidden="true"></span>`;
}

export function setHTML(el, html) {
  if (el && el.innerHTML !== html) el.innerHTML = html;
}

export function setText(el, text) {
  const t = text ?? '';
  if (el && el.textContent !== t) el.textContent = t;
}

export function setClass(el, cls) {
  if (el && el.className !== cls) el.className = cls;
}

// A one-word brand name has no natural break opportunity, so a narrow header
// would clip it instead of wrapping. Insert zero-width <wbr> boundaries at
// lower/digit-to-upper-case transitions; <wbr> contributes no text, so
// textContent and the accessible name stay exactly the configured app name.
export function addCamelCaseBreaks(el) {
  if (!el || typeof document === 'undefined') return;
  const text = el.textContent || '';
  if (text.length < 2) return;
  const chunks = [];
  let start = 0;
  for (let i = 1; i < text.length; i++) {
    if (/[a-z0-9]/.test(text[i - 1]) && /[A-Z]/.test(text[i])) {
      chunks.push(text.slice(start, i));
      start = i;
    }
  }
  if (!chunks.length) return;
  chunks.push(text.slice(start));
  el.textContent = '';
  chunks.forEach((chunk, i) => {
    if (i > 0) el.appendChild(document.createElement('wbr'));
    el.appendChild(document.createTextNode(chunk));
  });
}

// The WebSocket dot is a live region, so its state has to be a word, not only a
// class name and an aria-label: a live region announces changes to its subtree
// text. One owner for the vocabulary and the write; ws.js owns the socket
// states, and api.js reports the backend-down fact to ws.js through its one
// registration hook instead of knowing the socket vocabulary.
export const WS_STATUS_TEXT = {
  connected: 'Connected',
  connecting: 'Connecting',
  disconnected: 'Reconnecting',
  restarting: 'Restarting',
  error: 'Offline',
  down: 'Offline',
};

export function setWSStatusText(el, key) {
  const text = WS_STATUS_TEXT[key] || WS_STATUS_TEXT.connecting;
  if (!el) return text;
  el.setAttribute('aria-label', text);
  const node = typeof document !== 'undefined' ? document.getElementById('ws-status-text') : null;
  if (node) setText(node, text);
  return text;
}

// ── Focus preservation across a subtree rebuild ─────────────────────────────
// A render that replaces `innerHTML` detaches the focused control and the browser
// drops focus to <body>. Every rebuildable control carries a stable
// `data-focus-key`; the renderer wraps its writes in `withPreservedFocus`, which
// captures the key first and puts focus back on the same logical control.
export function focusKeyOf(el) {
  const holder = el && typeof el.closest === 'function' ? el.closest('[data-focus-key]') : null;
  return holder ? holder.getAttribute('data-focus-key') : null;
}

// `fallback(root, capturedKey)` names a survivor for the case where the render
// removed the focused control itself (the final Load more page). Without it the
// dialog keeps focus on <body> until the next Tab; a generic "first key" fallback
// would be worse than none because it jumps to a day separator or a row.
//
// Every restore is programmatic and must not scroll: the renderer already put
// the scroll container back where the user was, and a focus-induced scroll of
// the recreated Load more button (bottom of the table) re-armed the modal's
// IntersectionObserver, so one click loaded another page and so on.
export function withPreservedFocus(root, render, fallback = null) {
  const active = typeof document !== 'undefined' ? document.activeElement : null;
  const key = active && root && typeof root.contains === 'function' && root.contains(active)
    ? focusKeyOf(active)
    : null;
  render();
  if (!key || !root || typeof root.querySelectorAll !== 'function') return;
  // The rebuild did not detach the control: leave focus where it is.
  if (active && active.isConnected && root.contains(active)) return;
  const next = [...root.querySelectorAll('[data-focus-key]')]
    .find(el => el.getAttribute('data-focus-key') === key);
  // A keyed control that survived but is no longer rendered (a collapsed
  // provider, an active filter, a closed panel) cannot take focus; let the
  // caller's fallback choose a visible control instead of silently dropping
  // the keyboard user to <body>.
  if (focusIfRendered(next)) return;
  if (typeof fallback !== 'function') return;
  const survivor = fallback(root, key);
  focusIfRendered(survivor);
}

export function logTag(comp, dir, type, ...rest) {
  return `${comp} ${dir} ${type}${rest.filter(Boolean).map(s => ' - ' + s).join('')}`;
}

// Element ids derived from a model key (card-, chart-, caps-, scores-...) must be
// injective: the readable part collapses every non-[A-Za-z0-9_-] character to '_',
// so the raw name is hashed as well. `Prov::gpt-4.1` and `Prov::gpt-4_1` sanitize
// to the same string but keep distinct ids.
function _stableHash(s) {
  let h = 0x811c9dc5; // FNV-1a 32-bit
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return (h >>> 0).toString(16).padStart(8, '0');
}

export function slug(s) {
  const raw = String(s ?? '');
  return raw.replace(/[^a-zA-Z0-9_-]/g, '_') + '-' + _stableHash(raw);
}

export function parseModelKey(mk) {
  const idx = mk.indexOf('::');
  if (idx < 0) return { provider: '', model: mk };
  return { provider: mk.slice(0, idx), model: mk.slice(idx + 2) };
}

export function isOK(r) { return r.available != null ? r.available : r.success; }

const _escMap = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const _escRe = /[&<>"']/g;
export function esc(s) {
  if (s == null) return '';
  return String(s).replace(_escRe, c => _escMap[c]);
}

// Tooltip bodies are authored as small HTML fragments (`<br>`, colour dots).
// Accessible descriptions must be plain text, so the same fragment source feeds
// both surfaces through one converter instead of a second hand-rolled strip.
export function plainText(html) {
  return String(html ?? '')
    .replace(/<br\s*\/?>/gi, ' ')
    .replace(/<[^>]+>/g, ' ')
    .replace(/&nbsp;/g, ' ')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&')
    .replace(/\s+/g, ' ')
    .trim();
}

let _recentTouch = false;
let _recentTouchTimer = 0;
let _touchMoved = false;

// Touch listeners are browser-only, but this is the leaf module every Node
// contract imports: a document-less run must still load it (the guarded globals
// below and `_cssPx` rely on the same rule).
if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('touchstart', () => {
    _recentTouch = true; _touchMoved = false; clearTimeout(_recentTouchTimer);
  }, { passive: true });
  document.addEventListener('touchmove', () => { _touchMoved = true; }, { passive: true });
  document.addEventListener('touchend', () => {
    clearTimeout(_recentTouchTimer);
    _recentTouchTimer = setTimeout(() => { _recentTouch = false; }, 400);
  }, { passive: true });
}

export function isRecentTouch() { return _recentTouch; }
export function wasTouchMove() { return _touchMoved; }

export const isTouchDevice = typeof window !== 'undefined'
  && ('ontouchstart' in window || (typeof navigator !== 'undefined' && navigator.maxTouchPoints > 0));

export function initSheetDrag({ handleSelector, panelId, closeFn, threshold = 60, snapMs = 200 }) {
  const panel = document.getElementById(panelId);
  if (!panel) return;
  const handle = panel.querySelector(handleSelector);
  if (!handle) return;
  let startY = 0;
  handle.addEventListener('touchstart', e => { startY = e.touches[0].clientY; }, { passive: true });
  handle.addEventListener('touchmove', e => {
    const dy = e.touches[0].clientY - startY;
    if (dy > 0) { panel.style.transition = 'none'; panel.style.transform = `translateY(${dy}px)`; }
  }, { passive: true });
  handle.addEventListener('touchend', e => {
    const dy = e.changedTouches[0].clientY - startY;
    panel.style.transition = snapMs ? `transform ${snapMs}ms ease-out` : '';
    panel.style.transform = '';
    if (dy > threshold) closeFn();
  });
}

// ── Layout constants read from their CSS owner ──────────────────────────────
// `index.html` declares `--bp-sm` in `:root`. Browser media queries cannot
// consume a custom property, so the property is the declaration of record and
// the layout contract test enforces that every @media width in index.html and
// input.css, and every consumer below, agrees with it. Read once and cached:
// this is a fixed layout constant, not theme state.
const _cssPxCache = new Map();
function _cssPx(name) {
  if (_cssPxCache.has(name)) return _cssPxCache.get(name);
  let value = null;
  if (typeof document !== 'undefined' && document.documentElement
    && typeof getComputedStyle === 'function') {
    try {
      const n = parseFloat(getComputedStyle(document.documentElement).getPropertyValue(name));
      if (Number.isFinite(n) && n > 0) value = n;
    } catch (e) {
      logWarn(`Could not read the ${name} layout constant`, e);
    }
  }
  _cssPxCache.set(name, value);
  return value;
}

// The compact-layout breakpoint. The fallback only applies when the property is
// absent (a bare module test with no document); the deployed page always
// declares it in `:root`.
export const BP_SM = _cssPx('--bp-sm') ?? 640;
// One query string for "compact layout", derived from the one breakpoint. The
// read and the watch below both use it, so they cannot disagree at the edge.
const _MOBILE_MQ = `(max-width: ${BP_SM - 1}px)`;

// ── One viewport-mode owner ─────────────────────────────────────────────────
// Every overlay (notification sheet, date popover, help scrim) must react when
// the viewport crosses the compact breakpoint *while it is open*. A snapshot at
// open time leaves a desktop popover clipped or a mobile sheet modal over a
// desktop page. `matchMedia` fires exactly on the crossing; a resize poll would
// re-run layout work on every pixel.
export function isMobileViewport() {
  if (typeof window === 'undefined') return false;
  if (typeof window.matchMedia === 'function') {
    try {
      const mq = window.matchMedia(_MOBILE_MQ);
      return !!(mq && mq.matches);
    } catch (e) {
      logWarn('matchMedia failed; using innerWidth', e);
    }
  }
  return window.innerWidth < BP_SM;
}

// One local calendar-day key (`YYYY-MM-DD`). The picker, range state and the
// history day separators all bucket by the user's local day, so the timezone
// conversion lives once here rather than in each caller.
export function _localDateISO(val) {
  const d = typeof val === 'number' ? new Date(val * 1000) : new Date(val);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

/**
 * Subscribe to compact/expanded crossings. `fn(isMobile)` runs on each change,
 * never on subscribe. Returns an unsubscribe function (a no-op where the
 * browser has no matchMedia, e.g. the Node contract harness).
 */
export function watchBreakpoint(fn) {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return () => {};
  const mq = window.matchMedia(_MOBILE_MQ);
  const handler = (e) => fn(!!e.matches);
  if (typeof mq.addEventListener === 'function') mq.addEventListener('change', handler);
  else if (typeof mq.addListener === 'function') mq.addListener(handler);
  return () => {
    if (typeof mq.removeEventListener === 'function') mq.removeEventListener('change', handler);
    else if (typeof mq.removeListener === 'function') mq.removeListener(handler);
  };
}

// ── One viewport-placement rule for anchored popovers ──────────────────────
// Both overlays that float beside a trigger read this: the date-range popover
// (which may flip above its trigger) and the desktop notification panel (which
// stays below it and shrinks). A popover is never allowed past `margin` from
// the viewport edges; when the requested height cannot fit, `maxHeight` is the
// room that remains so the caller can cap the panel instead of clipping it.
// `right` is the offset from the viewport's right edge for a right-aligned
// panel. Pure: the caller supplies every measurement.
export function popoverPlacement(triggerRect, viewport, panelHeight, { gap = 8, margin = 8, flip = false } = {}) {
  const rect = triggerRect || {};
  const vw = Math.max(0, Number(viewport?.width) || 0);
  const vh = Math.max(0, Number(viewport?.height) || 0);
  const height = Math.max(0, Number(panelHeight) || 0);
  const rectTop = Number(rect.top) || 0;
  const rectBottom = Number.isFinite(rect.bottom) ? Number(rect.bottom) : rectTop;
  const rectRight = Number.isFinite(rect.right) ? Number(rect.right) : 0;
  let top = rectBottom + gap;
  if (flip && height > 0 && top + height > vh - margin) top = rectTop - height - gap;
  // A zero-height panel has nothing to fit, so only the lower margin applies;
  // that keeps the date picker's width-only measuring pass identical to the
  // rule it used before this helper existed.
  top = Math.max(margin, height > 0 ? Math.min(top, vh - height - margin) : top);
  return {
    top,
    maxHeight: Math.max(0, vh - top - margin),
    right: Math.max(margin, vw - rectRight),
  };
}

// ── Body scroll lock (shared by every sheet) ────────────────────────────────
// The notification sheet and the help sheet both own the viewport while open.
// A boolean per caller would let one close unlock the other, so the class is
// present while ANY owner is registered.
const _bodyLocks = new Set();

export function setBodyLock(owner, locked) {
  if (!owner) return;
  if (locked) _bodyLocks.add(owner);
  else _bodyLocks.delete(owner);
  const body = typeof document !== 'undefined' ? document.body : null;
  if (body && body.classList) body.classList.toggle('overflow-hidden', _bodyLocks.size > 0);
}

// ── One containment-based focus-restore rule ────────────────────────────────
// A panel that closes must not steal focus from the control the user just
// clicked (an outside click moved focus there), but a keyboard close, the close
// button, or a scrim press leaves focus inside the panel — or on the document
// body, because a scrim is not focusable — and that is about to be hidden. All
// three cases are one question: did focus go to a real control somewhere else?
// Focus on `<body>`/`<html>` moved nowhere meaningful, so it still belongs to
// the opener; a focused control outside the scope keeps it.
// Call this BEFORE the scope is hidden so `contains` still sees the live control.
// One answer for "can this element actually receive focus right now?": it must
// be connected, and an element with layout must have a box (display:none has
// none). `focusIfRendered` is the one focus handoff every "the focused control
// is about to be removed/hidden" owner uses, so the box test and the no-scroll
// contract cannot drift between the history note, chart placeholder and
// notification view switch.
export function isRendered(el) {
  if (!el || el.isConnected === false) return false;
  return !(typeof el.getClientRects === 'function' && el.getClientRects().length === 0);
}

export function focusIfRendered(el) {
  if (!isRendered(el) || el === document.activeElement || typeof el.focus !== 'function') return false;
  el.focus({ preventScroll: true });
  return true;
}

export function restoreFocusIfInside(scope, target) {
  const doc = typeof document !== 'undefined' ? document : null;
  const active = doc ? doc.activeElement : null;
  if (!scope || !active || typeof scope.contains !== 'function') return false;
  // A scrim press parks activeElement on <body> (Chrome) or <html>; neither can
  // be "outside" in the sense that matters, because the press did not focus
  // another control.
  const focusWentNowhere = active === doc.body || active === doc.documentElement;
  if (!focusWentNowhere && !scope.contains(active)) return false;
  if (!target || target.isConnected === false || typeof target.focus !== 'function') return false;
  try { target.focus({ preventScroll: true }); } catch (e) { logWarn('Focus restore failed', e); return false; }
  return true;
}

/**
 * One owner for closing a dialog and leaving focus where the user was.
 *
 * Order is the contract: a dialog's projection marks the page chrome inert,
 * and `focus()` on a control inside an inert subtree is a silent no-op. The
 * projection must be released *before* the opener is focused. When a lower
 * dialog still owns the projection (stacked sheets), the opener remains inert;
 * focus the exposed dialog instead of silently dropping to <body>.
 *
 * `onlyInside` is the containment rule shared with the filter panels: a close
 * invoked from a real outside control must keep that control focused.
 * `beforeFocus` restores a narrower scope (the date popover's modal panel)
 * between the projection release and the focus attempt.
 */
export function restoreDialogFocus(dialog, target, { onlyInside = false, beforeFocus = null } = {}) {
  const doc = typeof document !== 'undefined' ? document : null;
  const active = doc ? doc.activeElement : null;
  const focusWentNowhere = !!doc && (active === doc.body || active === doc.documentElement);
  const inside = !!(dialog && active && typeof dialog.contains === 'function' && dialog.contains(active));
  if (dialog) clearDialogProjection(dialog);
  if (beforeFocus) beforeFocus();
  if (onlyInside && !focusWentNowhere && !inside) return false;
  const canFocus = el => !!el && el.isConnected !== false
    && typeof el.focus === 'function'
    && !(typeof el.closest === 'function' && el.closest('[inert]'))
    && (typeof el.getClientRects !== 'function' || el.getClientRects().length > 0);
  if (canFocus(target)) {
    target.focus({ preventScroll: true });
    if (!doc || doc.activeElement === target) return true;
  }
  // A null target means the caller deliberately keeps the focus that is
  // already outside (a real control the user clicked). Only a target that was
  // supplied but is still projected gets the exposed-dialog fallback.
  if (!target) return false;
  // A lower dialog still projects the opener. Keep the keyboard user inside
  // the exposed surface instead of restarting at the top of the page. The
  // closing dialog still advertises aria-modal at this point and its own
  // controls are about to become inert, so exclude it from the search.
  const top = topModalDialog(dialog);
  if (top) {
    const next = Array.from(top.querySelectorAll(_TAB_SELECTOR)).find(canFocus);
    if (next) { next.focus({ preventScroll: true }); return true; }
  }
  return false;
}

const _CHEVRON_PATH = 'M5.23 7.21a.75.75 0 011.06.02L10 11.168l3.71-3.938a.75.75 0 111.08 1.04l-4.25 4.5a.75.75 0 01-1.08 0l-4.25-4.5a.75.75 0 01.02-1.06z';

export function chevronSVG(cls = 'acc-chevron', size = 14) {
  return `<svg class="${cls}" style="width:${size}px;height:${size}px" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true"><path fill-rule="evenodd" d="${_CHEVRON_PATH}" clip-rule="evenodd"/></svg>`;
}

export function collapsibleHTML({ id, title, bodyHTML, open = false, tipKey, btnCls, wrapperCls }) {
  const tipAttr = tipKey ? ` data-tip="${tipKey}"` : '';
  const stateAttr = open ? 'open' : 'closed';
  // Height-clipping a 0fr grid keeps the content *rendered*, so a closed body
  // must also leave the accessibility tree and the tab order: `aria-hidden`
  // for assistive tech and `inert` for focus/pointer interaction. The 0fr
  // animation is unaffected because both are semantics, not layout.
  const closedAttr = open ? '' : ' aria-hidden="true" inert';
  const extraBtnCls = btnCls ? ` ${btnCls}` : '';
  const extraWrapCls = wrapperCls ? ` ${wrapperCls}` : '';
  const focusAttr = id ? ` data-focus-key="acc:${id}"` : '';
  return `<div class="acc-section${extraWrapCls}"${id ? ` data-section="${id}"` : ''}>
  <button class="acc-btn${extraBtnCls}"${id ? ` id="acc-${id}"` : ''} data-state="${stateAttr}" aria-expanded="${open}" tabindex="0"${tipAttr}${focusAttr}>
    ${chevronSVG()}<span>${esc(title)}</span>
  </button>
  <div class="acc-body" data-state="${stateAttr}"${closedAttr}${id ? ` role="region" aria-labelledby="acc-${id}"` : ''}><div>${bodyHTML}</div></div>
</div>`;
}

export function toggleCollapsible(btn) {
  if (!btn) return;
  const isOpen = btn.dataset.state === 'open';
  const nextState = isOpen ? 'closed' : 'open';
  const expanded = !isOpen;
  btn.dataset.state = nextState;
  btn.setAttribute('aria-expanded', String(expanded));
  const body = btn.nextElementSibling;
  if (body) {
    body.dataset.state = nextState;
    // One owner sets both the visual state and the semantic state.
    if (expanded) { body.removeAttribute('inert'); body.removeAttribute('aria-hidden'); }
    else { body.setAttribute('inert', ''); body.setAttribute('aria-hidden', 'true'); }
  }
  return expanded;
}

export function kvRow(label, valueHTML, { mono } = {}) {
  if (valueHTML == null || valueHTML === '') return '';
  const cls = mono ? ' kv-mono' : '';
  return `<span class="kv-label">${label}</span><span class="kv-value${cls}">${valueHTML}</span>`;
}

export function kvSep() {
  return '<hr class="kv-sep">';
}

const _SEP = '<hr class="kv-sep">';
export function kvGrids(rows) {
  const groups = [[]];
  for (const r of rows) {
    if (r === _SEP) { groups.push([]); continue; }
    groups[groups.length - 1].push(r);
  }
  return groups.filter(g => g.length)
    .map(g => `<div class="kv-grid">${g.join('')}</div>`)
    .join(_SEP);
}

export const _EPHEMERAL = ['testing', 'testing_type', 'testing_audit', 'retry_attempt', 'retry_total', 'last_audit_result', 'last_audit_epoch', 'testing_probe', 'last_probe_epoch', 'last_probe_result', 'last_success_test', 'last_success_epoch'];

export function stripEphemeral(metrics) {
  const cleaned = {};
  for (const [k, v] of Object.entries(metrics)) {
    // The envelope's build stamp orders the live page against live events; a
    // body cached from a previous session is only a first paint, and a server
    // clock that stepped backwards must not let it block the fresh polls.
    if (k === '_snapshot_ts') continue;
    const rest = { ...(v || {}) };
    for (const e of _EPHEMERAL) delete rest[e];
    cleaned[k] = rest;
  }
  return cleaned;
}

