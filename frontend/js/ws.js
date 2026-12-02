// WebSocket connection + message routing. Auto-reconnect with exponential
// backoff (3s→60s); backend-down backoff clamped to min 15s. Staleness detection
// force-reconnects if no message in 5 min. Routes result/audit/probe/notification
// messages to the appropriate state mutations and UI scheduling.
import { state, setMetrics, adjustCount, applyConfig, carryFullAuditResult, applyArchivedProjection, reconcileArchivedSummaries } from './state.js';
import { isOK, logError, logInfo, logWarn, logDebug, cap, logTag, stripEphemeral, setWSStatusText } from './utils.js';
import { api, fetchProviderMetrics, fetchModelInfoCapabilities, recoverBackend, probeBackend, probeLiveness, trackFail } from './api.js';
import { refreshModelList, renderSchedule, buildProviderSections, modelKeys, mergeModelInfo } from './dom.js';
import { renderHelpLegends } from './help.js';
import { handleNotification, refreshNotifHistory, syncNotifSettingsUI } from './notifications.js';
import { syncWSPrefs } from './prefs.js';
import { scheduleUI } from './frame.js';
import { clearModelChartCache, getCardView } from './chart.js';
import { refreshScoreRanges, invalidateFilterCache } from './filter.js';
import { cacheSet } from './cache.js';

const _STALE_MS = 5 * 60 * 1000;
const _STALE_CHECK_MS = 60 * 1000;
const _CARD_BUCKET_DEBOUNCE_MS = 5000;
const _CARD_BUCKET_MIN_MS = 30000;
let _cardBucketDebounce = null;
let _lastCardBucketRefresh = 0;

function _tsEpoch(record) {
  return record.timestamp ? new Date(record.timestamp).getTime() / 1000 : Date.now() / 1000;
}

// Reachability (`isOK`) answers "did the endpoint reply"; `last_success_*` means
// "the last benchmark completed". A reasoning-only 200 is available but not a
// success, so it must never advance the success slot. The server owns the same
// rule: `db.record_result_async` and `load_all_last_successful_benchmarks` use
// `available && success`, so a degraded benchmark that completed advances both
// the server epoch and this slot, and `_wsLogTag` still reports it Degraded.
// One owner for both the state write and the log tag.
function _isSuccessfulResult(record) {
  return !!record.success && record.available !== false;
}

export function refreshCardBuckets(force) {
  if (!force && Date.now() - _lastCardBucketRefresh < _CARD_BUCKET_MIN_MS) return;
  _lastCardBucketRefresh = Date.now();
  fetchProviderMetrics(state.providerOrder, { cardBuckets: true }).then(metrics => {
    if (!metrics) return;
    const updated = [];
    for (const [key, data] of Object.entries(metrics)) {
      if (data.card_buckets && state.metrics[key]) {
        state.metrics[key].card_buckets = data.card_buckets;
        clearModelChartCache(key);
        updated.push(key);
      }
    }
    // This is the only collection fetch a WS-connected page makes (the 30 s
    // poll returns while the socket is live), so it is also the reconciliation
    // path for an archive the page never heard about: a bucket-only copy left
    // the card on Offline and counted in the fleet total.
    const archived = {};
    for (const [key, data] of Object.entries(metrics)) {
      archived[key] = data.archived ? (data.archived_by ?? true) : false;
    }
    const projected = applyArchivedProjection(archived);
    if (projected.length) invalidateFilterCache();
    if (updated.length || projected.length) {
      scheduleUI({ models: updated.length ? updated : projected, summary: true, providers: true });
    }
  }).catch(e => logError(logTag('API', '←', 'Error', 'CardBucketRefresh'), e));
}

function scheduleCardBucketRefresh() {
  if (_cardBucketDebounce) return;
  _cardBucketDebounce = setTimeout(() => { _cardBucketDebounce = null; refreshCardBuckets(); }, _CARD_BUCKET_DEBOUNCE_MS);
}

// One owner for "the server's authoritative snapshot differs from this page":
// fetch the detail + card-bucket body, cache it, apply it, and drop chart memos
// for every refreshed model. Callers own their own scheduling because they know
// which surfaces changed (a config reload rebuilds the list first; an unarchive
// only needs the archived key). Returns the applied body, or null when the
// fetch was a no-op (304/backend down) and nothing changed.
function _refreshAllMetrics() {
  return fetchProviderMetrics(state.providerOrder, {
    detailProviders: [...state.fetchedProviders],
    cardBuckets: true,
  }).then(metrics => {
    if (!metrics) return null;
    cacheSet('metrics_initial', stripEphemeral(metrics), 300);
    setMetrics(metrics);
    for (const k of Object.keys(metrics)) clearModelChartCache(k);
    const now = Date.now();
    for (const p of state.providerOrder) state._providerDataAt[p] = now;
    return metrics;
  });
}

// ── Registry reconciliation ────────────────────────────────────────────────
// The socket carries measurements, not configuration. A config change applied
// while the page was disconnected (or before a model's first result) only
// exists on the HTTP registry, so a reconnect and an unknown-model message both
// converge through this one owner.

const _REGISTRY_SYNC_DEBOUNCE_MS = 1200;
let _registrySyncTimer = null;
let _registrySyncInFlight = null;

function _membershipChanged(beforeModels, beforeProviders) {
  if (state.models.length !== beforeModels.size) return true;
  for (const k of beforeModels) if (!state._modelMap[k]) return true;
  if (state.providerOrder.length !== beforeProviders.size) return true;
  for (const p of beforeProviders) if (!state.providerOrder.includes(p)) return true;
  return false;
}

export function syncRegistry() {
  if (_registrySyncInFlight) return _registrySyncInFlight;
  _registrySyncInFlight = (async () => {
    const beforeModels = modelKeys();
    const beforeProviders = new Set(state.providerOrder);
    const providers = await refreshModelList({ rebuild: false });
    if (!providers) return null;
    cacheSet('providers_full', providers, 3600);
    const changed = _membershipChanged(beforeModels, beforeProviders);
    if (changed) buildProviderSections();
    const metrics = await fetchProviderMetrics(state.providerOrder, { cardBuckets: true });
    if (metrics) {
      cacheSet('metrics_initial', stripEphemeral(metrics), 300);
      setMetrics(metrics);
      for (const k of Object.keys(metrics)) clearModelChartCache(k);
      const now = Date.now();
      for (const p of state.providerOrder) {
        state._providerDataAt[p] = now;
        state.fetchedProviders.add(p);
      }
      scheduleUI({ models: Object.keys(metrics), summary: true, providers: true });
    }
    return { changed, metrics };
  })().finally(() => { _registrySyncInFlight = null; });
  return _registrySyncInFlight;
}

function _scheduleRegistrySync() {
  if (_registrySyncTimer) return;
  _registrySyncTimer = setTimeout(() => {
    _registrySyncTimer = null;
    syncRegistry().catch(e => logError(logTag('WS', '\u2190', 'Error', 'RegistrySync'), e));
  }, _REGISTRY_SYNC_DEBOUNCE_MS);
}

export function updateWSStatus(s) {
  const el = document.getElementById('ws-status');
  if (!el) return;
  const c = { connected: 'bg-success-400', disconnected: 'bg-danger-400', error: 'bg-danger-400', connecting: 'ws-dot-connecting', restarting: 'bg-warn-400 ws-dot-pulse', down: 'bg-danger-400' };
  el.className = `ml-2 inline-block w-2.5 h-2.5 rounded-full ${c[s] || c.connecting}`;
  el.setAttribute('data-tip', 'ws_' + s);
  // The dot is a live region: the status word goes into its text node (and the
  // accessible name) instead of leaving the state in a class/attribute.
  setWSStatusText(el, s);
}

function _wsLogTag(msg) {
  const type = cap(msg.type);
  const tt = msg.test_type || msg.record?.test_type;
  const subtype = tt ? cap(tt) : null;
  const model = msg.model || null;
  let detail = null;
  if (msg.type === 'testing') detail = msg.testing ? 'Start' : 'End';
  else if (msg.type === 'result' && msg.record) {
    if (msg.record.retry_attempt) detail = `Retry ${msg.record.retry_attempt}/${msg.record.retry_total || '?'}`;
    else if (msg.record.degraded) detail = 'Degraded';
    else if (_isSuccessfulResult(msg.record)) detail = 'OK';
    else detail = 'Fail';
  } else if (msg.type === "result_batch" && msg.results) detail = `${Object.keys(msg.results).length} models`;
  else if (msg.type === "notification" && msg.notification) detail = cap(msg.notification.event_type);
  else if (msg.type === 'server_shutdown') detail = cap(msg.reason);
  return logTag('WS', '←', type, subtype, model, detail);
}

function handleWS(msg) {
  const needsModel = msg.type === 'testing' || msg.type === 'result';
  if (needsModel && !msg.model) return;
  // The HTTP registry owns membership. A measurement for a model the page does
  // not know is either a config change missed while disconnected or a stale
  // producer; fabricating a metrics slot would inflate the fleet/provider counts
  // with no card. Reconcile the registry instead and drop the payload.
  const modelScoped = needsModel || msg.type === 'audit_result' || msg.type === 'probe_result';
  if (modelScoped && msg.model && !state._modelMap[msg.model]) {
    _scheduleRegistrySync();
    return;
  }
  if (msg.type === 'testing') {
    if (!state.metrics[msg.model]) state.metrics[msg.model] = {};
    const prev = state.metrics[msg.model].status;
    const prevTesting = !!state.metrics[msg.model].testing;
    const testType = msg.test_type || 'benchmark';
    state.metrics[msg.model].testing = msg.testing;
    state.metrics[msg.model].testing_type = msg.testing ? testType : null;
    const isBenchmarkTest = msg.testing && testType !== 'health';
    adjustCount(msg.model, prev, prev, prevTesting, isBenchmarkTest);
    if (testType !== 'health') scheduleUI({ models: [msg.model], summary: true, providers: true });
  }
  if (msg.type === 'result') {
    const prev = state.metrics[msg.model];
    if (!prev) state.metrics[msg.model] = {};
    const prevStatus = prev?.status || 'unknown';
    const prevTesting = !!prev?.testing;
    const isRetry = !!msg.record.retry_attempt;
    const testType = msg.test_type || msg.record?.test_type || 'benchmark';
    const isHealth = testType === 'health';
    const modal = { modelId: msg.model, record: msg.record, testType };

    if (isRetry) {
      if (!isHealth) {
        state.metrics[msg.model].retry_attempt = msg.record.retry_attempt;
        state.metrics[msg.model].retry_total = msg.record.retry_total;
      }
      state.metrics[msg.model].status = msg.status || 'unknown';
      state.metrics[msg.model].degraded_source = msg.degraded_source ?? null;
      state.metrics[msg.model].uptime_pct = msg.uptime_pct;
      adjustCount(msg.model, prevStatus, msg.status || 'unknown', prevTesting, state.metrics[msg.model].testing_type === 'benchmark');
      scheduleUI({ models: [msg.model], summary: true, providers: true, modal });
    } else {
      const nextStatus = msg.status || 'unknown';
      if (nextStatus !== prevStatus) logInfo(logTag('Model', '←', 'Status', msg.model, `${prevStatus} → ${nextStatus}`));
      const nowOk = isOK(msg.record);
      if (isHealth) {
        state.metrics[msg.model].status = nextStatus;
        state.metrics[msg.model].degraded_source = msg.degraded_source ?? null;
        state.metrics[msg.model].uptime_pct = msg.uptime_pct;
        if (state.metrics[msg.model].testing_type !== 'benchmark') {
          state.metrics[msg.model].testing = false;
          state.metrics[msg.model].testing_type = null;
          state.metrics[msg.model].retry_attempt = null;
          state.metrics[msg.model].retry_total = null;
        }
        state.metrics[msg.model].health_ts_epoch = _tsEpoch(msg.record);
        state.metrics[msg.model].health_success = nowOk;
        state.metrics[msg.model].health_error = nowOk ? null : (msg.record.error || null);
        state.metrics[msg.model].health_ttft_ms = msg.record.ttft_ms ?? null;
        state.metrics[msg.model].health_request_id = msg.record.request_id ?? null;
        if (nowOk) state.metrics[msg.model].health_success_epoch = _tsEpoch(msg.record);
        adjustCount(msg.model, prevStatus, nextStatus, prevTesting, state.metrics[msg.model].testing_type === 'benchmark');
      } else {
        Object.assign(state.metrics[msg.model], {
          last_test: msg.record,
          status: nextStatus,
          degraded_source: msg.degraded_source ?? null,
          uptime_pct: msg.uptime_pct,
        });
        if (_isSuccessfulResult(msg.record)) {
          state.metrics[msg.model].last_success_epoch = _tsEpoch(msg.record);
          state.metrics[msg.model].last_success_test = msg.record;
        }
        state.metrics[msg.model].testing = false;
        state.metrics[msg.model].testing_type = null;
        state.metrics[msg.model].retry_attempt = null;
        state.metrics[msg.model].retry_total = null;
        state.metrics[msg.model].health_ts_epoch = _tsEpoch(msg.record);
        state.metrics[msg.model].health_success = nowOk;
        state.metrics[msg.model].health_error = nowOk ? null : (msg.record.error || null);
        state.metrics[msg.model].health_request_id = msg.record.request_id ?? null;
        state.metrics[msg.model].last_benchmark_epoch = _tsEpoch(msg.record);
        adjustCount(msg.model, prevStatus, nextStatus, prevTesting, false);
      }
      // A model is archived on the envelope (`msg.archived`) or already in the
      // registry projection. Project on either side: a late/out-of-order
      // result must not re-assign a degraded `last_test` onto an archived card.
      // The history payload above still receives the raw record.
      const archivedEntry = state._modelMap[msg.model];
      if (msg.archived || archivedEntry?.archived) {
        applyArchivedProjection({
          [msg.model]: msg.archived_by ?? archivedEntry?.archived_by ?? true,
        });
      }
      if (msg.scores != null) state.metrics[msg.model].scores = msg.scores;
      if (msg.trends != null) state.metrics[msg.model].trends = msg.trends;
      clearModelChartCache(msg.model, getCardView());
      scheduleUI({ models: [msg.model], summary: true, providers: true, modal });
      if (!isHealth) scheduleCardBucketRefresh();
    }
  }
  if (msg.type === 'result_batch') {
    // Batched result messages - process each model's result individually
    const results = msg.results;
    if (!results) return;
    const models = Object.keys(results);
    for (const mk of models) {
      const rmsg = results[mk];
      // Reconstruct as individual result message and process
      handleWS({ type: 'result', model: mk, record: rmsg.record, uptime_pct: rmsg.uptime_pct,
        test_type: rmsg.test_type, status: rmsg.status, degraded_source: rmsg.degraded_source ?? null,
        archived: rmsg.archived, archived_by: rmsg.archived_by, scores: rmsg.scores, trends: rmsg.trends });
    }
    return;
  }
  if (msg.type === 'archive') {
    // `{type:"archive", models:{key:"auto"|"manual"|false}}` is emitted by the
    // server's archive sequence once per persisted batch (manual archives reach
    // the page through `config_updated` instead). It is the only delivery path
    // for a runtime auto-archive: the 30 s poll is skipped while the socket is
    // live. A `false` entry is a successful re-probe unarchive; the health
    // envelope that preceded it still carried the archived projection, so the
    // server's current metrics are the only truthful source for its status.
    //
    // The summary reconcile runs first: it needs the model's own last status,
    // which the projection is about to replace with 'unknown'.
    const providers = reconcileArchivedSummaries(msg.models);
    const keys = applyArchivedProjection(msg.models);
    if (!keys.length) return;
    invalidateFilterCache();
    const schedule = (ids) => scheduleUI({ models: [...new Set(ids)], summary: true, providers: true });
    if (keys.some(k => msg.models[k] === false)) {
      _refreshAllMetrics()
        .then(metrics => schedule(metrics ? [...keys, ...Object.keys(metrics)] : keys))
        .catch(e => {
          logError(logTag('API', '\u2190', 'Error', 'UnarchiveRefresh'), e);
          schedule(keys);
        });
      return;
    }
    // An archive-only batch still needs an HTTP refresh when a provider has a
    // live sibling: the local reconcile above made its counts exact, but the
    // server's score/trend medians excluded the archived model while the ones
    // the page held did not. When every affected provider is entirely archived
    // the zero projection recalcCounts() applied is exactly what the server
    // would send, so the fast path stays network-free.
    const live = providers.filter(p => state.models.some(e => e.provider === p && !e.archived));
    if (!live.length) {
      schedule(keys);
      return;
    }
    // Render the exact local reconcile now, then confirm the medians. A failed
    // or slow fetch therefore leaves a truthful header on screen instead of the
    // pre-archive numbers.
    schedule(keys);
    // Targeted, and partial-scoped: a single-provider body must not withdraw
    // the other providers' server ownership (see api.requestedMetricsScope).
    fetchProviderMetrics(live, { cardBuckets: true })
      .then(metrics => {
        if (!metrics) return;
        setMetrics(metrics, 'partial');
        for (const k of Object.keys(metrics)) clearModelChartCache(k);
        const now = Date.now();
        for (const p of live) state._providerDataAt[p] = now;
        schedule(Object.keys(metrics));
      })
      .catch(e => logError(logTag('API', '\u2190', 'Error', 'ArchiveRefresh'), e));
    return;
  }
  if (msg.type === 'notification') {
    handleNotification(msg.notification);
  }
  if (msg.type === 'audit_result') {
    if (!msg.model || !state.metrics[msg.model]) return;
    const ar = msg.result;
    if (ar) {
      // Same carry rule as the poll merge: keep a full cached result (suites +
      // evals, fetched via /api/audit) only while the incoming record describes
      // the same run. A newer broadcast must not inherit the older full result.
      state.metrics[msg.model].last_audit_result =
        carryFullAuditResult(state.metrics[msg.model].last_audit_result, ar);
      state.metrics[msg.model].last_audit_epoch = ar.ts_epoch;
      state.metrics[msg.model].testing_audit = false;
      scheduleUI({ models: [msg.model], modal: { modelId: msg.model } });
    } else {
      state.metrics[msg.model].testing_audit = false;
      state.metrics[msg.model].last_audit_epoch = Date.now() / 1000;
    }
  }
  if (msg.type === 'probe_result') {
    if (!msg.model || !state.metrics[msg.model]) return;
    const pr = msg.result;
    if (pr) {
      state.metrics[msg.model].last_probe_result = pr;
      state.metrics[msg.model].last_probe_epoch = pr.ts_epoch;
      state.metrics[msg.model].testing_probe = false;
      // The probe payload is an observation, not the effective capability set:
      // a models.yaml declaration outranks it and only the server's merged
      // projection knows that. Assigning the raw booleans here flipped a
      // declared-off badge on, so refetch /api/model-info (whose ETag the
      // probe write invalidates) and apply the effective summary instead.
      fetchModelInfoCapabilities()
        .then(caps => { if (caps) mergeModelInfo(caps); })
        .catch(e => logError(logTag('API', '\u2190', 'Error', 'ModelInfoCaps'), e));
    } else {
      state.metrics[msg.model].testing_probe = false;
      state.metrics[msg.model].last_probe_epoch = Date.now() / 1000;
    }
    scheduleUI({ models: [msg.model], modal: { modelId: msg.model } });
  }
  if (msg.type === 'config_updated') {
    logInfo(logTag('WS', '←', 'Config', 'Updated'));
    api('/api/config').then(cfg => {
      if (!cfg) return;
      cacheSet('config', cfg, 3600);
      applyConfig(cfg);
      if (cfg.color_thresholds) { refreshScoreRanges(); renderHelpLegends(); syncNotifSettingsUI(); }
      renderSchedule();
    }).catch(e => logError(logTag('API', '←', 'Error', 'Config'), e));
    refreshNotifHistory();
    refreshModelList().then(providers => {
      if (providers) cacheSet('providers_full', providers, 3600);
      _refreshAllMetrics().then(metrics => {
        if (metrics) scheduleUI({ models: Object.keys(metrics), summary: true, providers: true });
      }).catch(e => logError(logTag('API', '←', 'Error', 'MetricsRefresh'), e));
    }).catch(e => logError(logTag('API', '←', 'Error', 'ModelList'), e));
  }
  if (msg.type === 'server_shutdown') {
    logWarn(logTag('WS', '←', 'Shutdown', msg.reason || null));
    state._wsRestarting = true;
    updateWSStatus('restarting');
  }
}

let _staleCheckId = null;

function _checkStale() {
  if (!state._wsConnected) return;
  const stale = Date.now() - state._lastWsMsg;
  if (stale > _STALE_MS) {
    logWarn(logTag('WS', '←', 'Stale', `${Math.round(stale / 1000)}s`));
    if (state.ws) state.ws.close(4000, 'stale');
  }
}

// Foreground reachability is a liveness question: `/health` is 503 during a
// full provider outage while `/livez` stays 200, and readiness must never close
// a socket that is still delivering. Only an unreachable process (or a liveness
// 503, i.e. shutdown) is a dead transport.
function _dropStaleSocket() {
  if (state.ws) state.ws.close(4000, 'stale');
}

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'visible') return;
  _wsBackoff = 3000;
  if (state._wsConnected) {
    probeLiveness().then(up => {
      if (up) return;
      logWarn(logTag('WS', '→', 'Reconnect', 'Foreground'));
      _dropStaleSocket();
    }).catch(err => {
      logWarn(logTag('WS', '→', 'Reconnect', 'Foreground'), err);
      _dropStaleSocket();
    });
  } else if (state._backendDown) {
    probeBackend().then(up => { if (up) connectWS(); });
  } else if (_wsConnectTimer) {
    clearTimeout(_wsConnectTimer);
    _wsConnectTimer = null;
    connectWS();
  }
});

let _wsFirstOpen = true;
let _wsBackoff = 3000;
let _wsConnectTimer = null;

// A new socket supersedes the current one. Detach the old handlers before
// closing: a late `onclose` from a socket the app no longer owns must not clear
// the live connection flag or arm a second reconnect timer.
function _detachSocket(ws) {
  if (!ws) return;
  ws.onopen = null;
  ws.onclose = null;
  ws.onerror = null;
  ws.onmessage = null;
  try { ws.close(4001, 'superseded'); } catch (e) { logError(logTag('WS', '\u2190', 'Error', 'Detach'), e); }
}

export function connectWS() {
  if (_wsConnectTimer) { clearTimeout(_wsConnectTimer); _wsConnectTimer = null; }
  _detachSocket(state.ws);
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  // Every handler checks ownership before it writes shared state: `state.ws` is
  // the one authority for which socket is live.
  ws.onopen = () => {
    if (state.ws !== ws) return;
    _wsBackoff = 3000; recoverBackend(); state._wsConnected = true; state._lastWsMsg = Date.now();
    updateWSStatus('connected'); logInfo(logTag('WS', '\u2190', 'Open')); syncWSPrefs();
    if (_wsFirstOpen) { _wsFirstOpen = false; return; }
    refreshNotifHistory();
    // A config change applied while the socket was down reaches the client only
    // through the HTTP registry. Reconcile it before the metrics refresh.
    syncRegistry().catch(e => logError(logTag('API', '\u2190', 'Error', 'RegistrySync'), e));
  };
  ws.onclose = (event) => {
    if (state.ws !== ws) return;
    state.ws = null;
    state._wsConnected = false;
    const isRestart = state._wsRestarting || event.code === 1012;
    state._wsRestarting = false;
    if (!isRestart) trackFail();
    const isDown = state._backendDown;
    if (isDown) { _wsBackoff = Math.max(_wsBackoff, 15000); }
    const status = isDown ? 'down' : (isRestart ? 'restarting' : 'disconnected');
    updateWSStatus(status);
    logInfo(logTag('WS', '←', 'Close', String(event.code), isRestart ? 'Restarting' : isDown ? 'Down' : 'Reconnect'));
    const delay = isRestart ? 1000 : _wsBackoff;
    _wsBackoff = Math.min(_wsBackoff * 2, 60000);
    _wsConnectTimer = setTimeout(connectWS, delay);
  };
  ws.onerror = () => {
    if (state.ws !== ws) return;
    logWarn(logTag('WS', '←', 'Error')); updateWSStatus('error');
  };
  ws.onmessage = (e) => {
    if (state.ws !== ws) return;
    state._lastWsMsg = Date.now();
    try { const msg = JSON.parse(e.data); logDebug(_wsLogTag(msg)); handleWS(msg); } catch (err) { logError(logTag('WS', '←', 'Error', 'Parse'), err); }
  };
  if (_staleCheckId) clearInterval(_staleCheckId);
  _staleCheckId = setInterval(_checkStale, _STALE_CHECK_MS);
  state.ws = ws;
}
