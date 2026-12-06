// Entry point. Uses cache-then-network pattern: IndexedDB cache renders
// instantly on revisit (Phase 1), then fresh data overwrites (Phase 2).
// initNotifSystem MUST run before connectWS so prefs load before the WS
// onopen sync - otherwise the server filters out all notifications.
import { state, setMetrics, applyConfig, beginConfigRequest, settleConfigRequest, configRequestInFlight, LS, storageGet, storageSet } from './state.js';
import { logError, logWarn, logInfo, logTag, reportClientError, stripEphemeral, initChromeMetrics, addCamelCaseBreaks } from './utils.js';
import { api, deployVersionAction, probeBackend, probeLiveness, fetchProviderMetrics, fetchProviders, fetchModelInfoCapabilities } from './api.js';
import { initTooltips } from './tooltips.js';
import { _resizeCharts, invalidateBucketCache, _fetchMetaClear } from './chart.js';
import { renderSchedule, toggleProvider, toggleAllProviders, modelKeys, buildProviderSections, setScheduleUI, mergeModelInfo, acceptRegistryAnswer, beginRegistryRefresh, beginCapsRefresh, setRegistryLoad, updateFleetSummary } from './dom.js';
import { openModal, closeModal } from './modal-loader.js';
import { closeNotifPanel, initNotifSystem, ensurePushInit, setCloseHelpPanel, syncNotifSettingsUI } from './notifications.js';
import { buildNotifPrefs } from './prefs.js';
import { closeHelpPanel, initHelpPanel, isHelpPanelOpen, setCloseNotifPanel, renderHelpLegends } from './help.js';
import { connectWS, updateWSStatus, refreshCardBuckets, syncRegistry, setConfigAcceptedHook } from './ws.js';
import { initTheme } from './theme.js';
import { scheduleUI } from './frame.js';
import { cacheGet, cacheSet } from './cache.js';
import { initFilter, refreshScoreRanges } from './filter.js';

function _applyCfg(cfg, { confirmed = false, gen = null } = {}) {
  // `api()` returns null for 304 as well as for transport/backend-down, so every
  // caller (init, recovery poll) can pass a missing config. One guard here.
  // A missing answer still renders the schedule: the header shows the em-dash
  // placeholder instead of an empty box, and `applyConfig` never runs, so no
  // cadence is invented.
  //
  // `confirmed` defaults to false: only a caller that knows this body came from
  // the network may set `state.configConfirmed`, so a future caller cannot
  // accidentally claim a cached/default answer is current. `api()` returns null
  // on a 304, so no 304 path can reach `applyConfig` at all. `gen` is captured
  // when the request starts; a body overtaken by a WS config fetch is rejected
  // here before it can revert fields or confirm the retry gate.
  if (!cfg) { renderSchedule(); return false; }
  if (applyConfig(cfg, { confirmed, gen }) === false) return false;
  // The acceptance point persists the body. Writing the cache from a later
  // continuation let an older accepted Phase-2 body overwrite a newer body a
  // WS refresh had already accepted and cached; initiating the readwrite
  // transaction here, in acceptance order, keeps IndexedDB from inverting them.
  // A rejected/older body returned above and files neither cache entry nor
  // validator (api() files the ETag only after this hook accepts).
  if (confirmed) cacheSet('config', cfg, 3600);
  if (cfg.color_thresholds) { refreshScoreRanges(); renderHelpLegends(); syncNotifSettingsUI(); }
  renderSchedule();
  // A config answer can change the metric vocabulary and the tier palette
  // without changing any measurement, and `/api/providers` + `/api/metrics`
  // may both answer 304 to the same refresh. Repaint the whole fleet and the
  // open modal from the accepted body so the labels, descriptions, aria tiers
  // and colours land now instead of on the next result. A 304 has no body and
  // reaches neither this function nor the cache.
  if (confirmed) {
    const openId = document.getElementById('modal-chk')?.dataset.mwModel;
    scheduleUI({
      models: Object.keys(state.metrics), summary: true, providers: true,
      ...(openId ? { modal: { modelId: openId } } : {}),
    });
  }
  return true;
}

// The WS/reconnect trigger reaches the same acceptance owner without importing
// app.js (which imports ws.js). `setConfigAcceptedHook` is the one wiring point.
setConfigAcceptedHook(_applyCfg);

// One deploy-poll pass: read the deployed static version and apply the single
// decision owner's answer (api.js). The collaborators are injected so the Node
// harness executes the reload side effect instead of matching source text.
export function pollDeployVersion(api, state, loc, deployVersionAction) {
  return api('/api/deploy-version').then(d => {
    if (!d || !d.version) return;
    // A changed version always reloads, even on the first poll after an outage,
    // so a deploy that landed while the API was down is never adopted silently
    // onto an old bundle.
    const action = deployVersionAction(state._deployVersion, d.version);
    state._deployVersion = d.version;
    if (action === 'reload') {
      logInfo(logTag('App', '←', 'Deploy', 'Changed'));
      loc.reload();
    }
  });
}

window.onerror = (msg, src, line, col, err) => { logError(logTag('App', 'Err'), err || new Error(msg)); reportClientError({ message: String(msg), source: src || '', line, col, stack: err?.stack || '', type: 'error', url: location.href, ua: navigator.userAgent }); return true; };
window.addEventListener('unhandledrejection', e => { e.preventDefault(); const r = e.reason; logError(logTag('App', 'Rej'), r); reportClientError({ message: String(r?.message || r), stack: r?.stack || '', type: 'rejection', url: location.href, ua: navigator.userAgent }); });

let _resizeTimer;
window.addEventListener('resize', () => {
  clearTimeout(_resizeTimer);
  _resizeTimer = setTimeout(() => {
    invalidateBucketCache();
    _fetchMetaClear();
    _resizeCharts();
  }, 150);
});

document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  if (isHelpPanelOpen()) { closeHelpPanel(); return; }
  const panel = document.getElementById('notif-panel');
  if (panel && panel.classList.contains('open')) { closeNotifPanel(); return; }
  closeModal();
});

document.addEventListener('click', e => {
  const modal = document.getElementById('modal');
  if (e.target === modal) closeModal();
  const closeBtn = document.getElementById('modal-close');
  if (e.target === closeBtn) closeModal();

  const toggleAll = e.target.closest('[data-action]');
  if (toggleAll) {
    toggleAllProviders(toggleAll.dataset.action);
    return;
  }

  const providerHeader = e.target.closest('.provider-header');
  if (providerHeader) {
    if (e.target.closest('.provider-link')) return;
    const sec = providerHeader.closest('.provider-section');
    if (sec) toggleProvider(sec.dataset.providerSlug);
    return;
  }

  const card = e.target.closest('[data-model-key]');
  if (card) {
    if (e.target.closest('.provider-link')) return;
    // data-model-key holds the raw model key ("Provider::model"), not a slug:
    // a slug can collide, and an id collision must never select another model.
    const modelKey = card.dataset.modelKey;
    if (modelKey) openModal(modelKey);
  }
});

// Cards open on pointer click. Keyboard activation is the model-name button
// inside the card, so no document-level Enter/Space handler is needed.

document.addEventListener('animationend', e => { if (e.animationName === 'fade-in') e.target.classList.remove('fade-in'); });


function _measureClientRTT() {
  try {
    const nav = performance.getEntriesByType('navigation')[0];
    if (nav && nav.connectEnd > nav.connectStart && nav.connectStart > 0) {
      const tcpRtt = nav.connectEnd - nav.connectStart;
      const tlsRtt = nav.secureConnectionStart > 0
        ? (nav.connectEnd - nav.secureConnectionStart) : 0;
      const rtt = Math.round(tcpRtt + (tlsRtt || 0));
      if (rtt > 0) { state.clientRTT = rtt; return; }
    }
  } catch (e) { logError(logTag('App', '←', 'Error', 'RTT'), e); }
  _measureClientRTTFresh();
}

function _measureClientRTTFresh() {
  const t0 = performance.now();
  // Reachability is the liveness owner's question: readiness (`/health`) is 503
  // during a provider outage, which used to skip the sample for no reason.
  probeLiveness()
    .then(up => {
      if (!up) return;
      const ms = Math.round(performance.now() - t0);
      if (ms > 1) state.clientRTT = Math.round(ms / 2);
    })
    .catch(e => logWarn(logTag('App', '\u2190', 'Warn', 'RTTProbe'), e));
}





if ('serviceWorker' in navigator) {
  let _swRefreshing = false;
  let wasControlled = Boolean(navigator.serviceWorker.controller);
  navigator.serviceWorker.addEventListener('controllerchange', () => {
    if (!wasControlled) { wasControlled = true; return; }
    if (_swRefreshing) return;
    _swRefreshing = true;
    location.reload();
  });
  navigator.serviceWorker.addEventListener('message', (e) => {
    if (e.data?.type === 'sw_needs_prefs' && e.ports?.[0]) {
      let cid = storageGet(LS.CLIENT_ID);
      if (!cid) { cid = 'c_' + Array.from(crypto.getRandomValues(new Uint8Array(4)), b => b.toString(16).padStart(2, '0')).join(''); storageSet(LS.CLIENT_ID, cid); }
      const prefs = buildNotifPrefs();
      e.ports[0].postMessage({ client_id: cid, prefs });
    }
  });
}

// The registry retry, on the existing recovery tick. `syncRegistry()` is the one
// owner (fetch, apply, rebuild, refresh metrics, cache) and the load fact is
// written by its own owner (`refreshModelList` -> `setRegistryLoad`); this pass
// only re-records a failed outcome, so a tick that still cannot reach the route
// keeps the gate armed. It deliberately feeds neither `trackFail()` nor
// `connectWS()`: a registry-only failure says nothing about backend
// reachability, and routing it into the backend-wide accounting flipped the
// offline banner and rebuilt a healthy socket every 15 s.
function _retryRegistryLoad() {
  return syncRegistry()
    .then(r => {
      // A discriminated outcome: a 304 is `{status:'unchanged'}` and a failure
      // is `{status:'failed'}`. `null` is only a legacy/stand-in return, so it
      // falls back to the load fact the registry owner wrote — a 304 records
      // 'ready', a real failure records 'failed'.
      const failed = r ? r.status === 'failed' : state.registryLoad === 'failed';
      if (failed) setRegistryLoad('failed');
    })
    .catch(e => { logError(logTag('App', '\u2190', 'Error', 'RecoverySync'), e); setRegistryLoad('failed'); });
}

async function init() {
  logInfo(logTag('App', '→', 'Init', 'Loading'));
  // A one-word app name has no natural break opportunity for the compact
  // header's two-line fallback; the zero-width boundaries keep the full visible
  // identity instead of clipping it at root32 with horizontal insets.
  addCamelCaseBreaks(document.querySelector?.('.header-home-link h1'));
  setScheduleUI(scheduleUI);
  initTooltips();
  initTheme();
  updateWSStatus('connecting');
  initNotifSystem();
  // Help and the two close-panel cross-wirings are part of the interactive
  // shell, not idle work: deferring them behind requestIdleCallback left
  // #help-btn dead for the whole startup fetch window (and forever under rIC
  // starvation). Only the network-heavy push registration is deferred.
  initHelpPanel();
  setCloseHelpPanel(closeHelpPanel);
  setCloseNotifPanel(closeNotifPanel);
  connectWS();

  // Phase 1: render from cache (instant on revisit). `cacheGet` resolves a miss
  // by contract, but a cache failure must still not skip Phase 2: `allSettled`
  // keeps one rejected read from aborting the whole phase. The cache paint is
  // the earliest registry/capabilities writer, so its request positions are
  // opened before the cache read: a WS refresh delivered while IndexedDB is
  // still opening begins after this participant and its newer answer wins at
  // the one acceptance owner instead of being reverted by the older cached
  // body (C-ADJ-2).
  const cachedRegistrySeq = beginRegistryRefresh();
  const cachedCapsSeq = beginCapsRefresh();
  const cached = await Promise.allSettled([
    cacheGet('providers_full'), cacheGet('config'), cacheGet('metrics_initial'), cacheGet('model_info_caps'),
  ]);
  const [cachedProviders, cachedConfig, cachedMetrics, cachedCaps] = cached.map(r => (
    r.status === 'fulfilled' ? r.value : null
  ));
  for (const r of cached) {
    if (r.status === 'rejected') logWarn(logTag('App', '←', 'Warn', 'CacheRead'), r.reason);
  }
  let renderedFromCache = false;
  let cachedKeys = null;
  if (cachedConfig) { _applyCfg(cachedConfig, { confirmed: false, gen: 0 }); }
  if (cachedProviders) {
    // A first paint, not a live answer: a stamped `/api/metrics` body applied by
    // a socket-driven refresh may already be displayed, and this cached copy is
    // older by construction. Its archive flags defer to that body. The same
    // sequence gate as Phase 2/reconnect/WS decides whether it still owns the
    // registry; a newer live apply that answered during the cache read wins.
    const cachedAnswer = { ok: true, unchanged: false, providers: cachedProviders };
    if (acceptRegistryAnswer(cachedAnswer, cachedRegistrySeq, { source: 'cache' })) {
      if (cachedCaps) mergeModelInfo(cachedCaps, { seq: cachedCapsSeq });
      if (cachedMetrics) {
        setMetrics(cachedMetrics);
        for (const p of state.providerOrder) state.fetchedProviders.add(p);
      }
      buildProviderSections();
      // The Phase-1 DOM mirrors this set, not the network registry the Phase-2
      // acceptance applies below. Capture it here or the Phase-2 comparison
      // always sees the network set twice and never rebuilds a stale cached
      // card into the live registry.
      cachedKeys = modelKeys();
      if (cachedMetrics) {
        scheduleUI({ models: Object.keys(cachedMetrics), summary: true, providers: true });
      }
      renderedFromCache = true;
      initFilter();
      logInfo(logTag('App', '←', 'Cache', 'Rendered', `${Object.keys(cachedMetrics || {}).length} models`));
    } else {
      logInfo(logTag('App', '←', 'Cache', 'Superseded'));
    }
  }

  // Phase 2: fetch fresh data (parallel) - providers + model capabilities.
  // The registry/capabilities request sequences are opened before the fetches;
  // their acceptance owner drops a captured body when a newer refresh (a WS
  // `config_updated` or a reconnect) has answered in the meantime.
  const cfgGen = beginConfigRequest();
  const registrySeq = beginRegistryRefresh();
  const capsSeq = beginCapsRefresh();
  const [cfg, registry, capsData] = await Promise.all([
    // The acceptance hook applies the body while the request still owns the
    // lifecycle, so the API owner files the ETag only for an accepted
    // representation. Settle the generation as soon as the config answer lands
    // (including a transport failure or 304), so the recovery tick is not
    // blocked by a slow registry/capabilities fetch and a failed generation is
    // retried.
    api('/api/config', {
      accept: c => _applyCfg(c, { confirmed: true, gen: cfgGen }),
      onNotModified: () => settleConfigRequest(cfgGen, true),
    }).finally(() => settleConfigRequest(cfgGen)),
    fetchProviders(null),
    fetchModelInfoCapabilities(),
  ]);
  if (!cfg) _applyCfg(null);   // a missing body still paints the em-dash placeholder
  // One acceptance owner writes the registry/load/cache facts. It returns false
  // when a newer socket/reconnect refresh already owns them, so this older
  // captured Phase-2 body cannot revert membership, capability fields or the
  // persisted registry.
  if (acceptRegistryAnswer(registry, registrySeq) && registry.providers) {
    cacheSet('providers_full', registry.providers, 3600);
  }
  if (mergeModelInfo(capsData, { seq: capsSeq })) {
    cacheSet('model_info_caps', capsData, 3600);
  }

  // Fire deploy-version check in background - not on critical path
  api('/api/deploy-version').then(d => {
    if (d?.version) state._deployVersion = d.version;
  }).catch(e => logError(logTag('App', '←', 'Error', 'DeployVersion'), e));

  const prevKeys = renderedFromCache ? cachedKeys : null;

  const metricsData = await fetchProviderMetrics(state.providerOrder, { cardBuckets: true });
  if (metricsData) {
    cacheSet('metrics_initial', stripEphemeral(metricsData), 300);
    setMetrics(metricsData);
    const now = Date.now();
    for (const p of state.providerOrder) {
      state._providerDataAt[p] = now;
      state.fetchedProviders.add(p);
    }
  }

  // Build sections AFTER data is available - renders real cards directly, no skeleton→real CLS
  // Also rebuild if previously rendered without metrics (partial cache)
  const needRebuild = !renderedFromCache || !cachedMetrics;
  if (prevKeys) {
    const newKeys = modelKeys();
    let changed = newKeys.size !== prevKeys.size;
    if (!changed) for (const k of newKeys) { if (!prevKeys.has(k)) { changed = true; break; } }
    if (changed || needRebuild) buildProviderSections();
  } else {
    buildProviderSections();
  }
  // Registry settle is its own owner: an empty or failed registry has no
  // metrics body to schedule this summary, so the live region would stay empty.
  updateFleetSummary();
  initFilter();

  if (metricsData) {
    scheduleUI({ models: Object.keys(metricsData), summary: true, providers: true });
  }

  _measureClientRTT();

  setInterval(() => scheduleUI({ checkLines: true }), 30000);

  setInterval(() => {
    if (state._wsConnected) return;
    const toFetch = state.providerOrder;
    fetchProviderMetrics(toFetch, { detailProviders: [...state.fetchedProviders] }).then(metrics => {
      if (!metrics) return;
      cacheSet('metrics_initial', stripEphemeral(metrics), 300);
      setMetrics(metrics);
      const now = Date.now();
      for (const p of state.providerOrder) { state._providerDataAt[p] = now; }
      scheduleUI({ models: Object.keys(metrics), summary: true, providers: true });
    }).catch(e => logError(logTag('App', '←', 'Error', 'MetricsPoll'), e));
  }, 30000);

  setInterval(() => refreshCardBuckets(), 5 * 60 * 1000);

  setInterval(() => {
    pollDeployVersion(api, state, location, deployVersionAction)
      .catch(e => logError(logTag('App', '←', 'Error', 'VersionPoll'), e));
  }, 60000);

  // Defer only the push registration (SW + VAPID + subscription): it needs the
  // network and nothing on the page depends on it being wired first. The
  // timeout argument bounds rIC starvation so the bell cannot stay in its
  // "Checking…" state for the session.
  const _ric = window.requestIdleCallback || (cb => setTimeout(cb, 1));
  _ric(() => {
    ensurePushInit().catch(e => logError(logTag('Push', '←', 'Error', 'Init'), e));
  }, { timeout: 2000 });

  setInterval(() => {
    // One retry tick, two independent preconditions with two owners.
    //
    // (a) The backend was marked down by the data path: `probeBackend()` asks the
    // liveness question, and a 200 proves the process, so the work the outage
    // aborted is re-run (a partial fetch started from the empty
    // `state.providerOrder` this page never filled fetched nothing, so the
    // dashboard stayed blank). The socket is rebuilt only when there is no live
    // one: an open socket answered the probe, and recreating it on every tick
    // churned the transport for nothing.
    if (state._backendDown) {
      probeBackend().then(up => {
        if (!up) return;
        logInfo(logTag('App', '←', 'Recovered', 'Backend up'));
        if (!state.ws) { updateWSStatus('connecting'); connectWS(); }
        const cfgGen = beginConfigRequest();
        api('/api/config', {
          accept: c => _applyCfg(c, { confirmed: true, gen: cfgGen }),
          onNotModified: () => settleConfigRequest(cfgGen, true),
        }).catch(e => logError(logTag('App', '\u2190', 'Error', 'RecoveryConfig'), e)).finally(() => settleConfigRequest(cfgGen));
        _retryRegistryLoad();
      });
      return;
    }
    // (b) `/api/config` has not been confirmed by the network for the newest
    // request generation. The IndexedDB first paint also writes
    // `benchmarkInterval` (and the other config fields), so a non-null interval
    // only says "some config was applied", not "the server answered this
    // session": a warm cache plus one failed Phase-2 fetch kept hour-old
    // words/thresholds/intervals forever. `state.configConfirmed` is that fact
    // for the newest generation: `beginConfigRequest()` clears it, and only
    // `applyConfig(cfg, { confirmed: true })` for that generation sets it; a
    // 304 carries no body but confirms the representation its filed validator
    // describes (the validator is only filed after an accepted body). A request
    // already in flight blocks this tick: a slow-but-successful answer must not
    // be superseded every 15 s by a newer generation that can never apply.
    // `configRequestInFlight` bounds a hung request so the gate cannot stay
    // closed forever.
    // On a real answer the whole card fleet is repainted so the new tier
    // thresholds and labels land instead of waiting for the next result.
    if (!state.configConfirmed && !configRequestInFlight()) {
      const cfgGen = beginConfigRequest();
      api('/api/config', {
        accept: c => _applyCfg(c, { confirmed: true, gen: cfgGen }),
        onNotModified: () => settleConfigRequest(cfgGen, true),
      }).then(c => {
        if (c) scheduleUI({ models: Object.keys(state.metrics), summary: true, providers: true });
      }).catch(e => logError(logTag('App', '\u2190', 'Error', 'RecoveryConfig'), e)).finally(() => settleConfigRequest(cfgGen));
    }
    // (c) `/api/providers` has not answered. Route-specific, so it has its own
    // load fact (`state.registryLoad`) and no liveness probe: /livez, the socket
    // and /api/metrics can all be healthy while this one route fails, and this
    // must never touch the banner, the socket or the backend-wide streak. A
    // single failed registry fetch never sets the backend-down flag, so without
    // this the page stayed pinned to its cached (or empty) registry for the
    // session, with the retired model's card and counts.
    if (state.registryLoad !== 'failed') return;
    _retryRegistryLoad();
  }, 15000);

  logInfo(logTag('App', '→', 'Init', 'Complete', `${Object.keys(state.metrics).length} models`));
}

initChromeMetrics();
init().catch(e => logError(logTag('App', '←', 'Error', 'Init'), e));
