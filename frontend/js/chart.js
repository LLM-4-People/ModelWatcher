// Chart.js lifecycle: lazy loading, lazy init via IntersectionObserver, cleanup
// of offscreen charts, and card view switching. Chart instances store _buckets,
// _view, _full, _modelId as the source of truth for updates.
import { state, _chartReady, setChartReady, LS, storageGet, storageSet } from './state.js';
import { slug, logError, logDebug, logTag, focusIfRendered } from './utils.js';
import { emptyChartText } from './format.js';
import {
  evenTimeTicksPlugin, dayBoundaryPlugin, thresholdPlugin,
  cardZonesPlugin, gradientPlugin, glowPlugin,
} from './chart-plugins.js';
import {
  _buildDatasets, chartOptions, chartAriaLabel, _phId, chartPhHTML,
} from './chart-helpers.js';
import {
  _axisConfig, _dataRange, _transformCardBuckets, _transformModalBuckets,
  _calculateBuckets, _hasCardViewData, _readParentSize,
} from './chart-scale.js';
import { chartColors } from './theme.js';


const _nextFrame = (cb) => requestAnimationFrame(() => requestAnimationFrame(cb));

let _chartObserver = null;
const _pendingCharts = new Map();
let _viewGen = 0;
const _TTL_MS = 5000;
const _lastFetch = new Map();
const _INIT_BATCH = 3;
const _INIT_YIELD_EVERY = 5;
const _INIT_YIELD_MS = 16;
let _initQueue = [];
let _initInFlight = 0;
let _initSinceYield = 0;
// Per-canvas cap on re-queueing inits invalidated by a card-view switch, so a
// flapping generation cannot spin the drain loop forever.
const _MAX_STALE_INIT_REQUEUES = 2;
const _staleInitRequeues = new Map();

export function clearModelChartCache(modelId, view) {
  if (!modelId) return;
  if (view) {
    _lastFetch.delete(modelId + ':' + view);
  } else {
    for (const key of _lastFetch.keys()) {
      if (key.startsWith(modelId + ':')) _lastFetch.delete(key);
    }
  }
}

export function _fetchMetaClear() {
  _lastFetch.clear();
}

export const CHART_VIEWS = [
  { key: 'speed', label: 'TPS + TTFT', tip: 'chartSpeed' },
  { key: 'consistency', label: 'P99 ITL (raw) + Batching', tip: 'chartConsistency' },
  { key: 'scores', label: 'C / S / R', tip: 'chartScores' },
  { key: 'health', label: 'Health + TTFT', tip: 'chartHealth' },
];

// Card charts have room for three short pills. The health view is modal-only:
// card buckets are benchmark-only, so a "health" pill would plot benchmark TTFT
// under a health label.
export const CARD_VIEWS = [
  { key: 'speed', label: 'TPS', tip: 'chartSpeed' },
  { key: 'consistency', label: 'ITL', tip: 'chartConsistency' },
  { key: 'scores', label: 'Scores', tip: 'chartScores' },
];

export function getCardView() {
  const saved = storageGet(LS.CARD_VIEW);
  return CARD_VIEWS.some(v => v.key === saved) ? saved : 'speed';
}

function setCardView(view) {
  storageSet(LS.CARD_VIEW, view);
}

// Single owner for "the vendored Chart.js bundle did not load". Callers must
// not surface a raw error string; the placeholder is the user-facing report.
export function chartLoadErrorHTML() {
  return '<span class="text-status-error">Chart library failed to load. Reload the page to retry.</span>';
}

// The chart placeholder can contain an interactive Retry. Replacing its
// innerHTML or hiding it removes the focused control and drops focus to
// <body> inside the open dialog, so every writer releases focus first. The
// fallback is supplied by the surface owner (modal range pill vs. card control)
// because the two surfaces have different stable controls; this helper never
// guesses with a generic focus key.
function _releasePlaceholderFocus(ph, fallback = null) {
  const active = document.activeElement;
  if (!ph || !active || active === ph || typeof ph.contains !== 'function' || !ph.contains(active)) return;
  focusIfRendered(typeof fallback === 'function' ? fallback() : fallback);
}

// The default fallback when a caller does not name one: the chart's own
// surface supplies the control. The modal's active range pill is the nearest
// stable control; a card's own view pill is the card's equivalent.
function _chartPlaceholderFallback(canvasId) {
  const canvas = document.getElementById(canvasId);
  const modalBody = canvas && typeof canvas.closest === 'function'
    ? canvas.closest('#modal-body') : null;
  if (modalBody) {
    return modalBody.querySelector('[data-range].active')
      || modalBody.querySelector('[data-view].active')
      || document.getElementById('modal-close');
  }
  const pills = document.getElementById('chart-view-pills');
  return pills ? (pills.querySelector('[data-card-view].active')
    || pills.querySelector('[data-card-view]')) : null;
}

export function reportChartLoadFailure(canvasId, err, focusFallback = null) {
  logError(logTag('Chart', '\u2190', 'Error', 'VendorLoad', canvasId), err);
  const ph = document.getElementById(_phId(canvasId));
  if (!ph) return;
  _releasePlaceholderFocus(ph, focusFallback || (() => _chartPlaceholderFallback(canvasId)));
  ph.classList.remove('hidden');
  ph.innerHTML = chartLoadErrorHTML();
  if (ph.dataset) ph.dataset.state = 'failed';
}

// Paint a resolved "no series" state over a canvas. Releasing the instance is
// part of it: a stale chart must not stay visible underneath a failure notice.
// `html` is trusted module text (the empty-state owner in format.js, plus the
// caller's retry control when the fetch failed); `interactive` keeps that
// control clickable instead of the placeholder's default pointer-events-none.
export function setChartPlaceholder(canvasId, html, { interactive = false, phState = 'auto', focusFallback = null } = {}) {
  const ph = document.getElementById(_phId(canvasId));
  _releasePlaceholderFocus(ph, focusFallback || (() => _chartPlaceholderFallback(canvasId)));
  const chart = state.charts[canvasId];
  if (chart) { chart.destroy(); delete state.charts[canvasId]; }
  const canvas = document.getElementById(canvasId);
  _releaseOrphanedChart(canvas);
  const ctx = canvas && canvas.getContext('2d');
  if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!ph) return null;
  ph.innerHTML = html;
  if (ph.dataset) ph.dataset.state = phState;
  ph.classList.toggle('pointer-events-none', !interactive);
  ph.classList.remove('hidden');
  return ph;
}

// An archived card draws no series (the server withholds card_buckets for it),
// so the instance painted before the archive must go, along with any queued
// build that a later scroll would otherwise resurrect. Modal charts are never
// touched: the archive projection only reaches a card.
export function releaseCardChart(modelId, html, phState = 'auto', focusFallback = null) {
  if (!modelId) return;
  const canvasId = `chart-${slug(modelId)}`;
  _pendingCharts.delete(canvasId);
  _staleInitRequeues.delete(canvasId);
  setChartPlaceholder(canvasId, html, { phState, focusFallback });
}

// Chart.js ships Helvetica/#666 defaults. The page is Inter with token colors,
// so an unstyled canvas is the one surface that reads as an embedded library.
// Set the one global default here — every chart passes through this loader —
// and re-apply when the webfont finishes swapping, because the canvas can lay
// out before `document.fonts.ready`.
function _applyChartDefaults() {
  if (typeof Chart === 'undefined') return;
  // `document.body` can be absent in a worker/test harness, and a missing
  // family must not abort chart construction: leave Chart.js's own default.
  const body = document.body;
  const family = body ? getComputedStyle(body).fontFamily : '';
  if (family) Chart.defaults.font.family = family;
  const tick = chartColors().tick;
  if (tick) Chart.defaults.color = tick;
}

let _fontsWatched = false;
function _watchFonts() {
  _applyChartDefaults();
  if (_fontsWatched) return;
  _fontsWatched = true;
  if (!document.fonts?.ready) return;
  document.fonts.ready.then(() => {
    _applyChartDefaults();
    for (const chart of Object.values(state.charts)) chart?.update?.('none');
  }).catch(e => logError(logTag('Chart', '\u2190', 'Error', 'FontsReady'), e));
}

// The canvas is the only surface with no text alternative of its own. chart.js
// owns this write for every chart; the old card-zone plugin named every canvas
// "TPS tier bands", including modal speed charts that plot two series.
function _nameCanvas(canvas, buckets, full, view) {
  if (!canvas?.setAttribute) return;
  if (!Array.isArray(buckets) || buckets.length < 2) {
    canvas.removeAttribute('role');
    canvas.removeAttribute('aria-label');
    return;
  }
  const label = chartAriaLabel(buckets, view, full);
  canvas.setAttribute('role', 'img');
  canvas.setAttribute('aria-label', label);
}

// "Build when ready" has one owner: `initChart` queues the request here while
// the vendored bundle is still loading, and the single loader promise replays
// them once BOTH vendor scripts have run. A caller that replays its own bucket
// list (the old modal.js health/benchmark branch) inevitably covers one view and
// misses another, so no caller may do it.
//
// Readiness is not `typeof Chart`: the date adapter is a second script, and a
// chart built between the two registered the time scale's methods and threw.
// `_vendorReady` flips in the adapter's own onload, which is the only point
// where both files are known to have executed.
let _vendorReady = typeof Chart !== 'undefined';
let _loadSeq = 0;
const _pendingBuilds = new Map();
// A queued build belongs to the canvas *and* to the owner that was current when
// it was requested. openModal/closeModal replace or hide that canvas, so they
// cancel: the entry is dropped and the generation bumped, which also rejects a
// build whose flush is already scheduled (a stale model must never paint into
// the next modal's canvas).
const _canvasGen = new Map();

export function cancelPendingChart(canvasId) {
  _pendingBuilds.delete(canvasId);
  _canvasGen.set(canvasId, (_canvasGen.get(canvasId) || 0) + 1);
  _staleInitRequeues.delete(canvasId);
}

function _flushPendingBuilds() {
  if (!_vendorReady) return;
  const pending = [..._pendingBuilds.values()];
  _pendingBuilds.clear();
  for (const p of pending) {
    if ((p.gen || 0) !== (_canvasGen.get(p.canvasId) || 0)) continue;
    try {
      initChart(p.canvasId, p.buckets, p.full, p.view, p.modelId, p.size);
    } catch (err) {
      // The build existed only because the vendor was late; a construction that
      // still fails is reported once instead of looping forever.
      const canvas = document.getElementById(p.canvasId);
      if (canvas) _releaseOrphanedChart(canvas);
      reportChartLoadFailure(p.canvasId, err);
    }
  }
}

export function _loadChartJS() {
  if (_chartReady) return _chartReady;
  if (typeof Chart !== 'undefined') {
    // The bundle is already on the page and this loader did not put it there, so
    // there is no adapter step left to wait for. Queued builds are replayed
    // before this returns, like the resolved path below.
    _applyChartDefaults();
    const p = Promise.resolve();
    setChartReady(p);
    _vendorReady = true;
    _watchFonts();
    _flushPendingBuilds();
    return p;
  }
  const seq = ++_loadSeq;
  const prefix = window.__STATIC_PREFIX__;
  const promise = new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = `${prefix}/js/vendor/chart.umd.min.js`;
    s.onload = () => {
      if (typeof Chart !== 'undefined' && Chart.LogarithmicScale) {
        Chart.register(Chart.LogarithmicScale);
      }
      const a = document.createElement('script');
      a.src = `${prefix}/js/vendor/chartjs-adapter-date-fns.bundle.min.js`;
      a.onload = resolve;
      a.onerror = reject;
      document.head.appendChild(a);
    };
    s.onerror = reject;
    document.head.appendChild(s);
  });
  setChartReady(promise);
  // The replay point. Registered before any caller's continuation, so the
  // queued charts exist by the time a caller inspects `state.charts`.
  promise.then(() => {
    if (seq !== _loadSeq) return;
    _vendorReady = true;
    _watchFonts();
    _flushPendingBuilds();
  }, () => {
    if (seq !== _loadSeq) return;
    // A rejected vendor chain must not stay memoized: without this, every later
    // initChart awaited a permanently rejected promise and never retried. The
    // queued canvases get their failure placeholder from initChart's own catch.
    _pendingBuilds.clear();
    _vendorReady = false;
    setChartReady(null);
  });
  return promise;
}

// Chart.js marks a canvas "in use" until that instance is destroyed. An init
// that throws after construction (e.g. the time scale ran before the vendored
// adapter registered) never reaches `state.charts`, so the canvas stayed
// poisoned and every later init threw "Canvas is already in use". Release the
// orphan; a live chart that `state.charts` still owns is destroyed by the
// caller before this runs.
function _releaseOrphanedChart(canvas) {
  if (typeof Chart === 'undefined' || typeof Chart.getChart !== 'function') return;
  const orphan = Chart.getChart(canvas);
  if (orphan) orphan.destroy();
}

export function initChart(canvasId, buckets, full, view = 'speed', modelId = '', size = null, focusFallback = null) {
  logDebug(logTag('Chart', '\u2192', 'Init', modelId || canvasId, full ? 'Full' : 'Card'));
  const canvas = document.getElementById(canvasId);
  if (!canvas) return;
  const phId = _phId(canvasId);
  const phEl = document.getElementById(phId);
  const phState = phEl?.dataset?.state || phEl?.getAttribute?.('data-state') || '';
  _nameCanvas(canvas, buckets, full, view);
  if (buckets.length < 2) {
    // A single bucket is data with no line to draw. Paint that state only over
    // the default placeholder; a caller that already explained an archive,
    // failure, bounded window, or no-series model owns that surface.
    if (buckets.length === 1 && phEl && phEl !== canvas && (!phState || phState === 'auto')) {
      phEl.textContent = emptyChartText({ tooFew: true });
      if (phEl.dataset) phEl.dataset.state = 'tooFew';
    } else if (full && phEl && phEl !== canvas && (!phState || phState === 'auto')
      && phEl.textContent === 'Loading chart\u2026') {
      phEl.textContent = emptyChartText({});
      if (phEl.dataset) phEl.dataset.state = 'auto';
    }
    if (!_vendorReady) {
      // No points and no library: the placeholder is already the whole state.
      _pendingBuilds.delete(canvasId);
      if (phEl && phEl !== canvas) phEl.classList.remove('hidden');
      return;
    }
    if (state.charts[canvasId]) { state.charts[canvasId].destroy(); delete state.charts[canvasId]; }
    _releaseOrphanedChart(canvas);
    const ctx = canvas.getContext('2d');
    if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
    if (phEl && phEl !== canvas) phEl.classList.remove('hidden');
    return;
  }
  if (!_vendorReady) {
    // The fetch can win the race against the vendor bundle, and the bundle is
    // not the only file: `Chart` exists before the date adapter has registered.
    // Queue it; the loader promise replays every queued canvas exactly once.
    _pendingBuilds.set(canvasId, {
      canvasId, buckets, full, view, modelId, size,
      gen: _canvasGen.get(canvasId) || 0,
    });
    logDebug(logTag('Chart', '\u2190', 'Defer', modelId || canvasId, view));
    // Starting the loader here is a side effect; a rejection must still reach
    // the placeholder owner for THIS canvas (one reporting path for every
    // caller), not only the global rejection net.
    _loadChartJS().catch(e => reportChartLoadFailure(canvasId, e));
    return;
  }
  const { w: pw, h: ph } = size || _readParentSize(canvas);
  if (state.charts[canvasId]) { state.charts[canvasId].destroy(); delete state.charts[canvasId]; }
  _releaseOrphanedChart(canvas);
  canvas.style.display = 'block';
  canvas.style.boxSizing = 'border-box';
  canvas.style.width = pw + 'px';
  canvas.style.height = ph + 'px';
  canvas.width = pw;
  canvas.height = ph;
  const ctx = canvas.getContext('2d');

  const bucketed = buckets.length > 1 && buckets.some(b => b.count > 1);

  const labels = buckets.map(b => b.timestamp);
  const datasets = _buildDatasets(buckets, full, view);

  // No caller ever passed expanded=true (the "fullscreen" chart in modal.js's
  // header comment does not exist), so the axis branch is dead: charts always
  // use the normal axis density.
  const axisRanges = _axisConfig(buckets, full, view, false);

  const opts = chartOptions(full, view, axisRanges, false, pw, ph);
  const range = _dataRange(buckets, view);
  if (range.min != null) opts.scales.x.min = range.min;
  if (range.max != null) opts.scales.x.max = range.max;

  const chart = new Chart(ctx, {
    type: 'line',
    data: { labels, datasets },
    options: opts,
    plugins: [evenTimeTicksPlugin, dayBoundaryPlugin, cardZonesPlugin, gradientPlugin, glowPlugin, ...(full ? [thresholdPlugin] : [])],
  });
  chart._buckets = buckets;
  chart._bucketed = bucketed;
  chart._view = view;
  chart._full = full;
  chart._modelId = modelId;
  _nameCanvas(canvas, buckets, full, view);
  chart.update('none');
  state.charts[canvasId] = chart;
  if (phEl && phEl !== canvas) {
    _releasePlaceholderFocus(phEl, focusFallback || (() => _chartPlaceholderFallback(canvasId)));
    phEl.classList.add('hidden');
  }
}

export function updateChartView(canvasId, buckets, full, view, modelId = '') {
  const chart = state.charts[canvasId];
  if (!chart) return false;
  // openModal rebuilds #modal-body, so the id may now resolve to a different
  // <canvas>. A chart is bound to the element it was constructed on; updating a
  // detached one paints nothing and the visible canvas stays blank. Release it
  // and report false so the caller's initChart() claims the current element.
  const canvas = document.getElementById(canvasId);
  if (chart.canvas !== canvas) {
    chart.destroy();
    delete state.charts[canvasId];
    return false;
  }
  if (chart._full !== full) return false;
  if (chart._view === view && chart._buckets === buckets) return true;
  if (!buckets || buckets.length < 2) return false;
  chart._buckets = buckets;
  chart._bucketed = buckets.length > 1 && buckets.some(b => b.count > 1);
  chart._view = view;
  if (modelId) chart._modelId = modelId;
  chart.data.labels = buckets.map(b => b.timestamp);
  chart.data.datasets = _buildDatasets(buckets, full, view);

  const axisRanges = _axisConfig(buckets, full, view, false);

  const { w: pw, h: ph } = _readParentSize(canvas);
  const opts = chartOptions(full, view, axisRanges, false, pw, ph);
  const range = _dataRange(buckets, view);
  if (range.min != null) opts.scales.x.min = range.min;
  if (range.max != null) opts.scales.x.max = range.max;

  chart.options.scales = opts.scales;
  chart.options.plugins = opts.plugins || chart.options.plugins;
  if (opts.scales.y) chart.options.scales.y = opts.scales.y;
  if (opts.scales.y1) chart.options.scales.y1 = opts.scales.y1;
  else delete chart.options.scales.y1;

  _nameCanvas(canvas, buckets, full, view);
  chart.update('none');
  return true;
}

export function updateChartForModel(modelId) {
  const entry = state._modelMap[modelId];
  if (!entry) return;
  const canvasId = `chart-${slug(entry.id)}`;
  const chart = state.charts[canvasId];
  if (!chart || chart._full) return;
  const view = getCardView();
  if (chart._view !== view) {
    _scheduleChartInit(canvasId);
    return;
  }
  const cacheKey = modelId + ':' + view;
  const lastFetchTime = _lastFetch.get(cacheKey);
  if (lastFetchTime && Date.now() - lastFetchTime < _TTL_MS) return;

  const m = state.metrics[modelId];
  const embedded = _hasCardViewData(m?.card_buckets, view);
  if (!embedded) return;
  const buckets = _transformCardBuckets(m.card_buckets, view);
  if (!buckets || buckets.length < 2) return;
  _lastFetch.set(cacheKey, Date.now());
  chart._buckets = buckets;
  chart._bucketed = buckets.length > 1 && buckets.some(b => b.count > 1);
  chart.data.labels = buckets.map(b => b.timestamp);
  const newDS = _buildDatasets(buckets, false, view);
  if (chart.data.datasets.length !== newDS.length) {
    initChart(canvasId, buckets, false, view, chart._modelId);
    return;
  }
  for (let i = 0; i < newDS.length; i++) {
    const target = chart.data.datasets[i];
    const src = newDS[i];
    target.data = src.data;
    target.borderColor = src.borderColor;
    target.backgroundColor = src.backgroundColor;
    target._gradientColor = src._gradientColor;
    target._glow = src._glow;
    target.pointRadius = src.pointRadius;
    target.pointBackgroundColor = src.pointBackgroundColor;
    target.fill = src.fill;
  }
  const range = _dataRange(buckets, view);
  chart.options.scales.x.min = range.min;
  chart.options.scales.x.max = range.max;
  _nameCanvas(chart.canvas, buckets, false, view);
  chart.update('none');
}

export function _resizeCharts() {
  const toResize = [];
  const toDestroy = [];
  for (const [id, chart] of Object.entries(state.charts)) {
    const canvas = chart.canvas;
    if (!canvas) continue;
    const { w, h } = _readParentSize(canvas);
    if (w === 0 || h === 0) continue;
    if (typeof Chart !== 'undefined' && !Chart.getChart(canvas)) {
      delete state.charts[id];
      if (chart._modelId && !_pendingCharts.has(id)) _pendingCharts.set(id, { modelId: chart._modelId });
      _scheduleChartInit(id);
      continue;
    }
    if (canvas.width === w && canvas.height === h) continue;
    if (chart._full || _isCanvasNearViewport(canvas)) {
      toResize.push({ chart, w, h });
    } else {
      toDestroy.push(id);
    }
  }
  for (const id of toDestroy) {
    const chart = state.charts[id];
    if (!chart) continue;
    const modelId = chart._modelId;
    chart.destroy();
    delete state.charts[id];
    _offscreenSince.delete(id);
    const phEl = document.getElementById(_phId(id));
    if (phEl) phEl.classList.remove('hidden');
    if (!_pendingCharts.has(id) && modelId) _pendingCharts.set(id, { modelId });
  }
  for (const { chart, w, h } of toResize) {
    if (!state.charts[chart.canvas?.id]) continue;
    chart.resize(w, h);
  }
}

// The bucket cache has a single owner: _calculateBuckets() in chart-scale.js
// (one 'modal' entry, shape {w, n}). Invalidate it by asking that owner to
// recompute from the current viewport instead of naming the storage key here.
export function invalidateBucketCache() {
  _calculateBuckets(true);
}

let _cleanupTimer = null;
const _CLEANUP_INTERVAL = 60_000;
const _OFFSCREEN_DESTROY_MS = 120_000;
const _OFFSCREEN_MARGIN = 300;
const _offscreenSince = new Map();

function _isCanvasNearViewport(canvas) {
  if (!canvas || !canvas.isConnected) return false;
  if (canvas.closest('[hidden]')) return false;
  const rect = canvas.getBoundingClientRect();
  if (rect.height === 0 || rect.width === 0) {
    const parent = canvas.closest('.provider-content');
    if (parent) {
      const style = getComputedStyle(parent);
      if (style.gridTemplateRows?.startsWith('0') || style.display === 'none') return true;
    }
  }
  return rect.bottom > -_OFFSCREEN_MARGIN && rect.top < window.innerHeight + _OFFSCREEN_MARGIN;
}

function _startCleanupTimer() {
  if (_cleanupTimer) return;
  _cleanupTimer = setInterval(() => {
    const now = Date.now();
    for (const [canvasId, chart] of Object.entries(state.charts)) {
      if (chart._full) continue;
      if (_isCanvasNearViewport(chart.canvas)) {
        _offscreenSince.delete(canvasId);
        continue;
      }
      if (!_offscreenSince.has(canvasId)) _offscreenSince.set(canvasId, now);
      if (now - _offscreenSince.get(canvasId) < _OFFSCREEN_DESTROY_MS) continue;
      chart.destroy();
      delete state.charts[canvasId];
      _offscreenSince.delete(canvasId);
      const phEl = document.getElementById(_phId(canvasId));
      if (phEl) phEl.classList.remove('hidden');
      if (!_pendingCharts.has(canvasId)) {
        const mid = chart._modelId || '';
        if (mid) _pendingCharts.set(canvasId, { modelId: mid });
      }
      const canvas = document.getElementById(canvasId);
      if (canvas && _chartObserver) _chartObserver.observe(canvas);
    }
  }, _CLEANUP_INTERVAL);
}

function _stopCleanupTimer() {
  if (_cleanupTimer) { clearInterval(_cleanupTimer); _cleanupTimer = null; }
}

let _scrollRaf = 0;
function _onScroll() {
  if (_scrollRaf) return;
  _scrollRaf = requestAnimationFrame(() => {
    _scrollRaf = 0;
    if (!_pendingCharts.size) return;
    for (const [canvasId] of _pendingCharts) {
      if (state.charts[canvasId]) continue;
      const canvas = document.getElementById(canvasId);
      if (!canvas || !_isCanvasNearViewport(canvas)) continue;
      _scheduleChartInit(canvasId);
    }
  });
}

export function refreshVisibleCharts() {
  requestAnimationFrame(() => {
    if (!_pendingCharts.size) return;
    for (const [canvasId] of _pendingCharts) {
      if (state.charts[canvasId]) continue;
      const canvas = document.getElementById(canvasId);
      if (!canvas || !_isCanvasNearViewport(canvas)) continue;
      _scheduleChartInit(canvasId);
    }
  });
}

function initLazyChartObserver() {
  if (_chartObserver) return _chartObserver;
  _chartObserver = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      const canvasId = entry.target.id;
      if (!canvasId) continue;
      if (entry.isIntersecting) _scheduleChartInit(canvasId);
    }
  }, { rootMargin: `${_OFFSCREEN_MARGIN}px 0px`, threshold: 0 });
  window.addEventListener('scroll', _onScroll, { passive: true });
  _startCleanupTimer();
  return _chartObserver;
}

function _scheduleChartInit(canvasId) {
  if (state.charts[canvasId]) {
    const canvas = document.getElementById(canvasId);
    if (typeof Chart !== 'undefined' && canvas && !Chart.getChart(canvas)) {
      delete state.charts[canvasId];
    } else {
      return;
    }
  }
  const pending = _pendingCharts.get(canvasId);
  if (!pending) return;
  if (!_initQueue.includes(canvasId)) _initQueue.push(canvasId);
  _initSinceYield = 0;
  _drainInitQueue();
}

function _scheduleNextDrain() {
  _initSinceYield++;
  if (_initSinceYield >= _INIT_YIELD_EVERY && _initQueue.length > 0) {
    _initSinceYield = 0;
    setTimeout(_drainInitQueue, _INIT_YIELD_MS);
  } else {
    _drainInitQueue();
  }
}

// A card-view switch bumps _viewGen while inits are in flight, which makes the
// buckets computed for the old view stale. Cutting the work would leave the card
// blank until a scroll/resize (switchCardView only updates charts that already
// exist), so re-queue it for the current generation. Bounded per canvas: a
// generation that flaps during every retry must not spin the drain loop.
function _requeueStaleInit(canvasId) {
  if (!_pendingCharts.has(canvasId)) return;
  const attempts = (_staleInitRequeues.get(canvasId) || 0) + 1;
  if (attempts > _MAX_STALE_INIT_REQUEUES) {
    _staleInitRequeues.delete(canvasId);
    return;
  }
  _staleInitRequeues.set(canvasId, attempts);
  if (!_initQueue.includes(canvasId)) _initQueue.push(canvasId);
}

function _drainInitQueue() {
  while (_initInFlight < _INIT_BATCH && _initQueue.length) {
    const canvasId = _initQueue.shift();
    if (state.charts[canvasId] || !_pendingCharts.has(canvasId)) continue;
    _initInFlight++;
    const pending = _pendingCharts.get(canvasId);
    const gen = _viewGen;
    const view = getCardView();
    const modelId = pending.modelId;
    const canvas = document.getElementById(canvasId);
    const size = canvas ? _readParentSize(canvas) : null;

    const m = state.metrics[modelId];
    const embedded = _hasCardViewData(m?.card_buckets, view);

    if (!embedded) { _initInFlight--; _scheduleNextDrain(); continue; }
    const buckets = _transformCardBuckets(m.card_buckets, view);
    if (!buckets || buckets.length === 0) { _initInFlight--; _scheduleNextDrain(); continue; }
    _lastFetch.set(modelId + ':' + view, Date.now());
    _loadChartJS().then(() => {
      if (state.charts[canvasId]) { _initInFlight--; _scheduleNextDrain(); return; }
      if (gen !== _viewGen) {
        _initInFlight--;
        _requeueStaleInit(canvasId);
        _scheduleNextDrain();
        return;
      }
      _nextFrame(() => {
        if (state.charts[canvasId]) { _initInFlight--; _scheduleNextDrain(); return; }
        // The generation can still change between the load and the paint.
        if (gen !== _viewGen) {
          _initInFlight--;
          _requeueStaleInit(canvasId);
          _scheduleNextDrain();
          return;
        }
        _staleInitRequeues.delete(canvasId); // chain ended - reset the bound
        initChart(canvasId, buckets, false, view, modelId, size);
        _initInFlight--;
        _scheduleNextDrain();
      });
    }).catch(e => { reportChartLoadFailure(canvasId, e); _initInFlight--; _scheduleNextDrain(); });
  }
}

export function observeChart(canvasId, modelId) {
  const observer = initLazyChartObserver();
  _pendingCharts.set(canvasId, { modelId });
  const canvas = document.getElementById(canvasId);
  if (canvas) observer.observe(canvas);
}

export function disconnectLazyChartObserver() {
  if (_chartObserver) {
    _chartObserver.disconnect();
    _chartObserver = null;
  }
  window.removeEventListener('scroll', _onScroll, { passive: true });
  if (_scrollRaf) { cancelAnimationFrame(_scrollRaf); _scrollRaf = 0; }
  _stopCleanupTimer();
  _pendingCharts.clear();
  _initQueue = [];
  _initInFlight = 0;
  _initSinceYield = 0;
  _staleInitRequeues.clear();
}

export function unobserveChartsInContainer(container) {
  if (!_chartObserver) return;
  const canvases = container.querySelectorAll('canvas');
  for (const canvas of canvases) {
    const canvasId = canvas.id;
    if (!canvasId) continue;
    _chartObserver.unobserve(canvas);
    _pendingCharts.delete(canvasId);
    _staleInitRequeues.delete(canvasId);
  }
}

export function initPendingChartsInContainer(container) {
  const canvases = container.querySelectorAll('canvas');
  const resizeEntries = [];
  for (const canvas of canvases) {
    const canvasId = canvas.id;
    if (!canvasId) continue;
    if (canvas.closest('[hidden]')) continue;
    if (state.charts[canvasId]) {
      if (typeof Chart !== 'undefined' && !Chart.getChart(canvas)) {
        delete state.charts[canvasId];
      } else {
        resizeEntries.push({ canvas, ..._readParentSize(canvas) });
        continue;
      }
    }
    if (_pendingCharts.has(canvasId)) {
      _scheduleChartInit(canvasId);
    }
  }
  for (const { canvas, w, h } of resizeEntries) {
    canvas.style.width = w + 'px';
    canvas.style.height = h + 'px';
    canvas.width = w;
    canvas.height = h;
    const chart = state.charts[canvas.id];
    if (chart) chart.resize();
  }
}

export function switchCardView(view) {
  const prev = getCardView();
  if (view === prev) return;
  setCardView(view);
  _viewGen++;
  _lastFetch.clear();
  for (const [canvasId, chart] of Object.entries(state.charts)) {
    if (chart._full) continue;
    const modelId = chart._modelId;
    if (!modelId) continue;
    const cacheKey = modelId + ':' + view;
    _lastFetch.set(cacheKey, Date.now());

    const m = state.metrics[modelId];
    const embedded = _hasCardViewData(m?.card_buckets, view);
    if (!embedded) continue;
    const buckets = _transformCardBuckets(m.card_buckets, view);
    if (!buckets || buckets.length < 2 || !state.charts[canvasId] || state.charts[canvasId]._full) continue;
    chart._buckets = buckets;
    chart._bucketed = buckets.length > 1 && buckets.some(b => b.count > 1);
    chart._view = view;
    chart.data.labels = buckets.map(b => b.timestamp);
    chart.data.datasets = _buildDatasets(buckets, false, view);
    // Only this branch rebuilt the series, so only this branch owns the name.
    // A chart skipped above for lack of view data keeps the name it still plots.
    _nameCanvas(chart.canvas, buckets, false, view);
    const range = _dataRange(buckets, view);
    chart.options.scales.x.min = range.min;
    chart.options.scales.x.max = range.max;
    chart.update('none');
  }
  updateCardViewUI(view);
}

function updateCardViewUI(view) {
  document.querySelectorAll('[data-card-view]').forEach(btn => {
    const on = btn.dataset.cardView === view;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-pressed', String(on));
  });
}

export {
  chartPhHTML,
  _transformModalBuckets,
  _calculateBuckets,
};
