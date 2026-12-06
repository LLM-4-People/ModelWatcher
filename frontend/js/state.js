// Shared mutable state singleton + constants. The central store every module
// reads from. `state` is a const object (live bindings propagate mutations);
// primitive `let` exports use setter functions (e.g. setChartReady).
import { _EPHEMERAL } from './utils.js';

// Sole owner of every localStorage key. Modules must import this map; the only
// literal spellings left are the render-blocking bootstrap in backend/routes.py
// (it cannot import ES modules) and the legacy keys it deletes. Both are held to
// this map by scripts/tests/test_frontend_storage.py. cache.js's `mw_cache` is
// an IndexedDB database name, not a localStorage key.
export const LS = {
  CLIENT_ID: 'mw_client_id',
  COLLAPSED: 'mw_collapsed',
  THEME: 'mw_theme',
  NOTIF_SETTINGS: 'mw_notif_settings',
  NOTIF_HISTORY: 'mw_notif_history',
  NOTIF_READ_IDS: 'mw_notif_read_ids',
  NOTIF_ENABLED_AT: 'mw_notif_enabled_at',
  NOTIF_LOCAL: 'mw_notif_local',
  NOTIF_ENABLED_ONCE: 'mw_notif_enabled_once',
  SW_CLEANUP: 'mw_sw_cleanup_done',
  PUSH_OPT_OUT: 'mw_push_opt_out',
  CHART_RANGE: 'mw_chart_range',
  CHART_VIEW: 'mw_chart_view',
  CHART_SINCE: 'mw_chart_since',
  CHART_UNTIL: 'mw_chart_until',
  HIST_RANGE: 'mw_hist_range',
  HIST_SINCE: 'mw_hist_since',
  HIST_UNTIL: 'mw_hist_until',
  TABLE_COLS: 'mw_table_cols',
  CARD_VIEW: 'mw_card_view',
  ACC_COLLAPSED: 'mw_acc_collapsed',
  FILTERS: 'mw_filters',
  BUCKET_CACHE: 'mw_buckets2_modal',
};

// One guarded accessor for browser storage. Reading the `localStorage`
// property itself can throw a SecurityError when the browser blocks site data,
// and some embedded engines expose it as null; a write can also fail on quota
// or privacy mode. Persisting a preference is best-effort and must never abort
// module init (the render-blocking FOUC bootstrap already guards the same API;
// it cannot import this module, so its try/catch is the one justified
// duplicate). The return values are the accessor's contract: a missing read is
// null, a failed write/remove is false.
function _ls() {
  try { return globalThis.localStorage || null; } catch (e) { return null; }
}

export function storageGet(key) {
  const store = _ls();
  if (!store) return null;
  try { return store.getItem(key); } catch (e) { return null; }
}

export function storageSet(key, value) {
  const store = _ls();
  if (!store) return false;
  try { store.setItem(key, String(value)); return true; } catch (e) { return false; }
}

export function storageRemove(key) {
  const store = _ls();
  if (!store) return false;
  try { store.removeItem(key); return true; } catch (e) { return false; }
}

export const state = {
  models: [],
  metrics: {},
  ws: null,
  charts: {},
  providerOrder: [],
  timeRanges: [],
  timeRangeDefaults: {},
  clientRTT: null,
  // Intervals are owned by /api/config (app.yaml). These keys stay null until
  // applyConfig() fills them; a seeded copy would state a cadence the server
  // never had when config is unavailable.
  healthInterval: null,
  healthEnabled: true,
  auditEnabled: false,
  auditInterval: null,
  auditSuites: {},
  probeEnabled: false,
  probeInterval: null,
  benchmarkInterval: null,
  // Whether the NEWEST `/api/config` request generation has produced an
  // accepted network body. The IndexedDB first paint also writes
  // `benchmarkInterval`, so a non-null interval is not proof the network
  // answered: a cached config plus one failed Phase-2 fetch used to close the
  // config-retry gate for the session. Starting a newer request clears it, so
  // the gate never inherits an older generation's confirmation; only an
  // accepted body for the newest generation (or a 304 for the validator that
  // body filed, which proves the body is unchanged) re-arms it.
  configConfirmed: false,
  // Monotonic request generation for `/api/config`. A response may only be
  // applied while it still belongs to the newest request; a WS
  // `config_updated` fetch therefore invalidates a phase-2/recovery response
  // that was already in flight, and no stale body can set `configConfirmed`.
  _configRequestGen: 0,
  // The generation whose accepted body last confirmed the newest request. The
  // recovery gate compares this with `_configRequestGen`; keeps the fact that
  // `configConfirmed` is derived rather than an ever-latch.
  _configConfirmedGen: 0,
  // The newest config request that has not settled (0 = none) and its start
  // time. The 15 s recovery tick skips while a request is in flight, so it
  // cannot supersede a slow-but-successful answer with a newer generation every
  // tick; `CONFIG_IN_FLIGHT_LIMIT_MS` bounds a hung request so the tick can
  // eventually retry instead of waiting forever.
  _configInFlightGen: 0,
  _configInFlightAt: 0,
  // Request ordering for the two Phase-2 collaborators fetched beside the
  // config. A caller opens a sequence before its fetch; an answer may replace
  // the rendered registry/capabilities only while no newer request has already
  // answered. A slow older body therefore cannot revert a newer WS refresh or
  // a reconnect's answer. `beginRegistryRefresh`/`beginCapsRefresh` and the
  // apply gate live with the projection owner in dom.js.
  _registryRequestSeq: 0,
  _registryAppliedSeq: 0,
  _capsRequestSeq: 0,
  _capsAppliedSeq: 0,
  // Auto-archive cadence from /api/config. Null recheck means automatic
  // resurrection is disabled; it is never replaced with a guessed default.
  autoArchiveOfflineSeconds: null,
  autoArchiveRecheckSeconds: null,
  colorThresholds: {},
  eventLabels: {},
  metricLabels: {},
  // Server-owned status words (/api/config -> status_labels). Empty until the
  // config lands; status.js falls back to the raw key, exactly like
  // metricLabel().
  statusLabels: {},

  _lastWsMsg: 0,
  _modelMap: {},
  _deployVersion: null,
  _notifyLocal: false,
  _notifHistory: [],
  _notifUnread: 0,
  _notifSettings: {
    enabled: false,
    popups: true,
    offline: true,
    recovered_offline: true,
    recovered_degraded: true,
    degraded: true,
    degraded_tps: true,
    degraded_tps_tier: null,
    recovered_tps: true,
    degraded_ttft: true,
    degraded_ttft_tier: null,
    recovered_ttft: true,
    provider_changed: true,
    model_changed: true,
    providers: [],
  },
  _notifServerConfig: null,
  _notifPushInited: false,
  _notifEnabledAt: null,
  _pushExpired: false,
  _wsRestarting: false,
  _wsConnected: false,
  _apiFailStreak: 0,
  _backendDown: false,
  providerSummaries: {},
  // Providers whose summary came from the last `/api/metrics` payload. The
  // server's counts are the authority for that header until the next payload;
  // recalcCounts derives a summary only for a provider the server omitted (it
  // drops a provider with no live models on purpose). See recalcCounts.
  _serverProviderSummaries: new Set(),
  // The one ordering fact for server answers. Every `/api/metrics` collection
  // body carries `_snapshot_ts` (the server's build time) and every model-scoped
  // WS event carries `_ts_epoch` (the same clock). `_serverStamp` keeps the
  // newest accepted stamp per model and `_serverStampAll` the newest for the
  // envelope as a whole (its provider summaries). A server-owned field is
  // accepted only when its stamp is at least the displayed one; see
  // noteServerEvent and setMetrics.
  _serverStamp: {},
  _serverStampAll: null,
  _chartColorsDirty: true,
  _counts: { online: 0, degraded: 0, error: 0, testing: 0 },
  fetchedProviders: new Set(),
  _providerDataAt: {},
  _modelCaps: null,
  // The registry fetch's outcome, owned where the result is known (app.js):
  // 'loading' until /api/providers settles, 'ready' when it answered (an empty
  // object is a real answer), 'failed' when it returned nothing and no cache
  // was rendered. The filter's empty state reads it so a failed load is never
  // reported as an empty configuration.
  registryLoad: 'loading',
};

// Module-load seed only: `theme.js::_readAllStyles()` overwrites every field from
// the `--chart-cc-*` tokens before the first chart is built, and again on each
// theme change. These values are the dark palette so an unstyled canvas is
// still legible; tokens.css remains the single owner of the real colours.
export const CC = { tps: '#06b6d4', ttft: '#8b5cf6', uptime: '#f97316', tails: '#ec4899', batching: '#14b8a6', scoreC: '#14b8a6', scoreS: '#3b82f6', scoreR: '#22c55e' };

export const _NOTIF_OPTS = [
  { key: 'enabled', label: 'Enable notifications', desc: 'Receive alerts when models go offline, recover, or degrade.', help: 'Enable notifications to receive alerts when models go offline, recover, or degrade.', master: true, onFirstEnable: ['offline', 'recovered_offline', 'recovered_degraded', 'degraded', 'degraded_tps', 'degraded_ttft', 'recovered_tps', 'recovered_ttft', 'provider_changed', 'model_changed'] },
  { key: 'popups', label: 'Toast popups', desc: 'Show popup toasts in-page', help: 'When off, notifications still appear in the bell panel but no popup toasts are shown.' },
  {
    key: 'offline', label: 'Offline', desc: 'Model goes offline or comes back online',
    help: 'Get notified when a model becomes unreachable or recovers from an outage.',
    alert: true,
    down: { key: 'offline', label: '↓ Went offline' },
    up: { key: 'recovered_offline', label: '↑ Came back' },
  },
  {
    key: 'degraded', label: 'Degraded', desc: 'Performance degrades or recovers',
    help: 'Get notified when a model is degraded or recovers from degraded state.',
    alert: true,
    down: { key: 'degraded', label: '↓ Became degraded' },
    up: { key: 'recovered_degraded', label: '↑ Recovered' },
    childrenKeys: ['degraded_tps', 'recovered_tps', 'degraded_ttft', 'recovered_ttft'],
    children: [
      { key: 'degraded_tps', label: 'TPS', desc: 'TPS changes tier', metric: 'tps', tier_picker: 'degraded_tps_tier',
        alert: true,
        down: { key: 'degraded_tps', label: '↓ Worsened' },
        up: { key: 'recovered_tps', label: '↑ Improved' },
      },
      { key: 'degraded_ttft', label: 'TTFT', desc: 'TTFT changes tier', metric: 'ttft', tier_picker: 'degraded_ttft_tier',
        alert: true,
        down: { key: 'degraded_ttft', label: '↓ Worsened' },
        up: { key: 'recovered_ttft', label: '↑ Improved' },
      },
    ],
  },
  { key: 'provider_changed', label: 'Provider changes', desc: 'When a provider is added or removed', help: 'Get notified when a provider is added to or removed from the config.' },
  { key: 'model_changed', label: 'Model changes', desc: 'When a model is added or removed', help: 'Get notified when a model is added to or removed from an existing provider.' },
];

export const _etags = {};

// `/api/metrics` ships `last_audit_result` through stats.lightweight_audit(),
// which deletes `suites`. The modal's full result came from /api/audit, so a
// stripped poll must not erase it - but only while both records describe the
// same run. A newer summary (an audit that ran while the WS was down) must not
// inherit the older full record, or the check line's age and LAST AUDITS'
// evals describe different runs. An explicit `null` is the third, authoritative
// answer: the server's retention projection cleared the slot, so there is no
// audit to carry. `undefined` means this body omitted the field and says
// nothing. The authoritative `last_audit_epoch` is the run identity when it is
// present; the summary's own `ts_epoch` is only a fallback.
export function carryFullAuditResult(prevAudit, nextAudit, nextEpoch) {
  if (nextAudit === null) return null;
  if (nextAudit === undefined) return prevAudit;
  if (nextAudit.suites?.length) return nextAudit;
  if (!prevAudit?.suites?.length) return nextAudit;
  const sameRun = nextEpoch != null
    ? prevAudit.ts_epoch == null || prevAudit.ts_epoch === nextEpoch
    : nextAudit.ts_epoch == null || prevAudit.ts_epoch === nextAudit.ts_epoch;
  return sameRun ? prevAudit : nextAudit;
}

// The archived card's current-status surface carries no degradation story.
// Only the presentation group is removed: every retained numeric field stays on
// `last_test`, because the modal's metric grid reads them. This is the client
// half of the one archived-record projection (the server builder owns the
// REST/broadcast record shape).
const ARCHIVED_CARD_DROP = ['degraded', 'degraded_reason', 'critical_metrics'];

function _archivedCardLastTest(lastTest) {
  if (!lastTest || typeof lastTest !== 'object') return lastTest;
  if (!ARCHIVED_CARD_DROP.some(k => k in lastTest)) return lastTest;
  const projected = { ...lastTest };
  for (const k of ARCHIVED_CARD_DROP) delete projected[k];
  return projected;
}

// The server's provider summary excludes an archived model
// (`backend/stats.py::compute_provider_summaries` skips `_archived_model_keys`).
// The `archive` WS event and the `/api/providers` apply are the two paths that
// learn about an archive with no replacement summary attached, and the 30 s
// metrics poll is skipped while the socket is live, so without this the header
// kept counting the archived model until an unrelated full payload.
//
// Call this BEFORE applyArchivedProjection(): the removed model's own last
// status is exactly what the server summed, so the status bucket and the total
// come out exact. An UNARCHIVE is the same fact in the other direction: the
// server's total counts every live model, so it gains one, while no status
// bucket moves (an archived model, and the model just unarchived until the
// metrics refresh lands, is in none of online/degraded/error — exactly what
// compute_provider_summaries sums). The score/trend medians are not recomputable
// from one model entering or leaving, so they are dropped for the caller's
// targeted refresh to restore — absent beats numbers the server no longer
// publishes. An all-archived provider is left to recalcCounts()'s zero
// projection, which is what the server would send next.
export function reconcileArchivedSummaries(models) {
  const providers = new Set();
  for (const [key, source] of Object.entries(models || {})) {
    const m = state.metrics[key];
    if (!m) continue;
    const provider = state._modelMap[key]?.provider;
    if (!provider) continue;
    const ps = state.providerSummaries[provider];
    if (!ps) continue;
    const archived = source !== false;
    // The one transition guard: a repeat event for a model already in the target
    // state must not move the numbers twice.
    if (archived === !!m.archived) continue;
    const counts = ps.counts;
    if (archived) {
      if (counts) {
        const status = m.status;
        if (status === 'online' || status === 'degraded' || status === 'error') {
          counts[status] = Math.max(0, (counts[status] || 0) - 1);
        }
        if (m.testing && m.testing_type !== 'health') counts.testing = Math.max(0, (counts.testing || 0) - 1);
      }
      if (typeof ps.total === 'number') ps.total = Math.max(0, ps.total - 1);
    } else if (typeof ps.total === 'number') {
      ps.total += 1;
    }
    delete ps.scores;
    delete ps.trends;
    delete ps.since_ts;
    providers.add(provider);
  }
  return [...providers];
}

// The registry is the owner of the archived flag, and a manual archive reaches
// the page through `/api/providers` (`config_updated` -> refreshModelList) with
// no `archive` event and no replacement summary. Project a changed flag exactly
// like the socket event does, so the archived card and its provider header are
// truthful before (and even if) the metrics refresh lands. Only a changed flag
// is projected: an unchanged registry must not rewrite live metrics.
//
// `source` is the provenance of the registry copy, not a fact about the data.
// 'live' is an answer fetched for this page (the manual-archive path above).
// 'cache' is the Phase-1 IndexedDB first paint, which can resolve after a
// socket-driven HTTP refresh already installed a stamped `/api/metrics` body.
// For a model carrying a displayed server stamp, that body owns the archive
// pair: the cached copy is older by construction, so it defers to the stamped
// answer instead of projecting its own flag onto either owner.
export function adoptRegistryArchives({ source = 'live' } = {}) {
  const projection = {};
  for (const m of state.models) {
    const live = state.metrics[m.id];
    if (!live) continue;
    if (source === 'cache' && state._serverStamp[m.id] != null) {
      if (live.archived) {
        m.archived = true;
        // A source-less `true` keeps the source the page already knows, exactly
        // like applyArchivedProjection.
        if (live.archived_by) m.archived_by = live.archived_by;
      } else {
        delete m.archived;
        delete m.archived_by;
      }
      continue;
    }
    if (!!m.archived === !!live.archived) continue;
    projection[m.id] = m.archived ? (m.archived_by ?? true) : false;
  }
  if (!Object.keys(projection).length) return [];
  reconcileArchivedSummaries(projection);
  return applyArchivedProjection(projection);
}

// One archived projection, two owners. `/api/metrics` already answers
// `status:"unknown"` for an archived model, but the `archive` WS event, an
// archived `result`/`result_batch`, and the 5-minute bucket refresh carry no
// status at all. The card reads `entry.archived` (badge, filter, counts) and the
// metrics object (status dot, error/degradation text), so a path that updated
// one owner left a card that said Offline with an Archived badge — or vice
// versa. `models` maps a model key to:
//   false            -> live (clear both owners)
//   true / null      -> archived, source unknown
//   "manual"/"auto"  -> archived with a source
export function applyArchivedProjection(models) {
  const keys = [];
  for (const [key, source] of Object.entries(models || {})) {
    const archived = source !== false;
    const by = typeof source === 'string' ? source : null;
    const m = state.metrics[key];
    if (m) {
      if (archived) {
        m.archived = true;
        // A source-less `true` keeps whatever source the page already knows;
        // only an explicit string rewrites it. A falsy value used to delete it,
        // which erased the Auto/Manual badge tooltip on a late envelope.
        if (by) m.archived_by = by;
        // Same current-status projection the server publishes: an archived
        // model has no live status and no degradation metadata.
        m.status = 'unknown';
        m.testing = false;
        m.testing_type = null;
        delete m.degraded_source;
        delete m.degraded_since;
        delete m.tps_degraded_since;
        delete m.ttft_degraded_since;
        if (m.last_test) m.last_test = _archivedCardLastTest(m.last_test);
        // The canonical builder withholds card_buckets for an archived model;
        // an injection from an older filtered response must not outlive this
        // projection (the archived card draws no series by rule).
        delete m.card_buckets;
        // The off-card status surfaces (`_statusMessage` reads these) belong to
        // the same current-status projection: a retained health error or retry
        // progress must not be announced on a history card.
        delete m.health_error;
        delete m.retry_attempt;
        delete m.retry_total;
      } else {
        delete m.archived;
        delete m.archived_by;
      }
    }
    const entry = state._modelMap[key];
    if (entry) {
      if (archived) {
        entry.archived = true;
        if (by) entry.archived_by = by;
      } else {
        delete entry.archived;
        delete entry.archived_by;
      }
    }
    keys.push(key);
  }
  recalcCounts();
  return keys;
}

// ── Which side owns which per-model key ────────────────────────────────────
// A `/api/metrics` collection entry is the SERVER's full projection for a model
// (`backend/stats.py::build_summary_response`), so every server-owned key is
// replaced by the incoming entry — and a server-owned key the entry omits is
// cleared, because the server omits a nullable field when it is empty.
// `_EPHEMERAL` (utils.js) is the other side and is carried across for the keys
// the poll never ships (retry markers, probe/audit slots, the success slot), so
// their absence from a body is not evidence they ended. `testing`/
// `testing_type` are the exception: an accepted envelope ships the pair and is
// authoritative for it. A poll built before a live event that carried any of
// these is rejected whole by the server-time watermark below.
// Locally derived keys (`archived`/`archived_by`, `card_buckets`) are
// projected below/above and never cleared here.
//
// These five are the keys the server ships only when non-None, so an additive
// merge could never clear them: a health check that failed and later succeeded
// kept printing its error, with the failed check's timestamp, until a reload.
const _SERVER_OMITTED_KEYS = [
  'health_error', 'degraded_source', 'degraded_since', 'tps_degraded_since', 'ttft_degraded_since',
];

// ── One ordering fact for every server answer ───────────────────────────────
// A `/api/metrics` collection body is a snapshot, and a model-scoped WS event is
// a newer observation of the same server. Both now carry the server's own clock
// (`_snapshot_ts` on the envelope, `_ts_epoch` on the event). Ordering copies by
// their measurement timestamps was a guess: it could not see a test start, an
// audit, or a first result with no epochs at all, and it never covered the
// provider summaries merged beside the entries. `noteServerEvent` is the one
// acceptance rule for a live event; the client never invents a stamp from its
// own clock, so browser/server skew cannot enter the comparison.
function _isStamp(value) {
  return typeof value === 'number' && Number.isFinite(value);
}

// Accept a live event at server time `ts` for `model` (or for the envelope as a
// whole when `model` is null) and advance the watermark. Returns false when the
// event is older than what the page already shows, in which case nothing moves.
export function noteServerEvent(model, ts) {
  if (!_isStamp(ts)) return true; // an unstamped legacy event has no ordering
  if (model) {
    const stamp = state._serverStamp[model];
    if (stamp != null && ts < stamp) return false;
    state._serverStamp[model] = Math.max(stamp ?? ts, ts);
  } else if (state._serverStampAll != null && ts < state._serverStampAll) {
    return false;
  }
  state._serverStampAll = Math.max(state._serverStampAll ?? ts, ts);
  return true;
}

// The envelope's build stamp is a transport fact, not a model. Read and remove
// it in one place so no consumer can install it as an entry.
function _takeEnvelopeStamp(metrics) {
  const ts = metrics._snapshot_ts;
  delete metrics._snapshot_ts;
  return _isStamp(ts) ? ts : null;
}

// `scope` is a property of the REQUEST, never of the payload: 'full' when the
// fetch asked for every provider (`api.requestedMetricsScope` owns that answer),
// 'partial' for the lazy provider render and "expand all". The distinction is
// what the ownership set may prune. Inferring it from the body was the defect:
// a routine single-provider answer demoted every other provider to "not
// server-owned", and `recalcCounts()` then rebuilt that header from a cached
// registry that may be older than the last full payload (a retired model
// inflated `total`).
export function setMetrics(metrics, scope = 'full') {
  if (!metrics) return;
  const snapshotTs = _takeEnvelopeStamp(metrics);
  const ps = metrics.providers;
  if (ps) {
    delete metrics.providers;
    // The summaries are one envelope-wide fact and were merged before entries
    // were ever ordered, so a late older poll restored the previous counts,
    // total, scores and trends behind newer cards. Under the watermark the
    // whole section is accepted or dropped with its build. A body with no build
    // stamp (a first paint from IndexedDB) cannot order itself at all: once a
    // stamped answer has been displayed, the summary it carried outranks the
    // cached copy, so the cached section is dropped rather than replacing it.
    const summaryStale = state._serverStampAll != null
      && (snapshotTs == null || snapshotTs < state._serverStampAll);
    if (!summaryStale) {
      Object.assign(state.providerSummaries, ps);
      // The payload carries the server's own per-provider counts. They outrank a
      // registry-derived recompute: the cached registry the page is still showing
      // may be older than the poll that just answered, and a retired model would
      // then inflate `total` against the server's own number. A partial answer can
      // only add ownership; it may never withdraw a provider it did not cover.
      const names = Object.keys(ps);
      if (scope === 'partial') {
        for (const name of names) state._serverProviderSummaries.add(name);
      } else {
        state._serverProviderSummaries = new Set(names);
      }
      if (snapshotTs != null) {
        state._serverStampAll = Math.max(state._serverStampAll ?? snapshotTs, snapshotTs);
      }
    }
  }
  // Keys whose incoming snapshot is older than what is already displayed. Their
  // measurements stay untouched; only the server-owned archive flag may be
  // applied (and only in the archive direction, so an older copy cannot erase an
  // archive the newer generation already reported). A body with no build stamp
  // belongs here for every model that already carries one: it is a cached first
  // paint, so it cannot be newer than the stamped answer the page is showing.
  // It may still fill a model that has no displayed stamp (a first load), and it
  // may never clear an archive.
  const stale = new Set();
  const unstampedStale = new Set();
  if (state.metrics && state.metrics !== metrics) {
    for (const k of Object.keys(metrics)) {
      const prev = state.metrics[k];
      const incoming = metrics[k];
      const stamp = state._serverStamp[k];
      if (snapshotTs != null) {
        if (stamp != null && snapshotTs < stamp) {
          stale.add(k);
          continue;
        }
      } else if (stamp != null) {
        // Everything about this entry is already newer than the body: not only
        // the measurements but the archive pair too, so the whole key is left
        // alone instead of entering the add-only stale projection below.
        unstampedStale.add(k);
        continue;
      }
      if (prev && incoming) {
        for (const s of _SERVER_OMITTED_KEYS) {
          if (incoming[s] === undefined) delete prev[s];
        }
        for (const e of _EPHEMERAL) {
          if (prev[e] !== undefined && incoming[e] === undefined) incoming[e] = prev[e];
        }
        // `testing`/`testing_type` are one fact. The poll ships `testing` on
        // every entry and `testing_type` only while a test runs, so the blind
        // carry above left `testing:false` beside a stale `"benchmark"` burst.
        // An accepted envelope is authoritative for the pair.
        if (incoming.testing !== undefined) {
          incoming.testing_type = incoming.testing
            ? (incoming.testing_type ?? prev.testing_type ?? null)
            : null;
        }
        if (incoming.last_audit_result !== undefined) {
          incoming.last_audit_result = carryFullAuditResult(
            prev.last_audit_result, incoming.last_audit_result, incoming.last_audit_epoch);
        }
        // A live entry that raced a rebuild may arrive without its sparkline
        // payload; an archived entry's canonical projection omits it on
        // purpose, so never resurrect it there.
        if (prev.card_buckets !== undefined && incoming.card_buckets === undefined && !incoming.archived) {
          incoming.card_buckets = prev.card_buckets;
        }
      }
    }
    for (const k of Object.keys(metrics)) {
      if (stale.has(k) || unstampedStale.has(k)) continue;
      if (state.metrics[k]) Object.assign(state.metrics[k], metrics[k]);
      else state.metrics[k] = metrics[k];
      if (snapshotTs != null) {
        state._serverStamp[k] = Math.max(state._serverStamp[k] ?? snapshotTs, snapshotTs);
      }
    }
  } else {
    state.metrics = metrics;
    if (snapshotTs != null) {
      for (const k of Object.keys(metrics)) {
        state._serverStamp[k] = Math.max(state._serverStamp[k] ?? snapshotTs, snapshotTs);
      }
    }
  }
  // archived/archived_by are server-owned: the API omits them for a live model,
  // so the projection both applies and clears them on both owners. A stale
  // snapshot may still add an archive (never miss one) but may not clear it; a
  // body with no build stamp cannot order itself against the displayed entry, so
  // it leaves that entry's archive pair exactly as the stamped answer set it.
  const archived = {};
  for (const k of Object.keys(metrics)) {
    if (unstampedStale.has(k)) continue;
    if (stale.has(k)) {
      if (metrics[k].archived) archived[k] = metrics[k].archived_by ?? true;
      continue;
    }
    archived[k] = metrics[k].archived ? (metrics[k].archived_by ?? true) : false;
  }
  applyArchivedProjection(archived);
}

function countByStatus(entries, metrics) {
  let online = 0, degraded = 0, error = 0, testing = 0;
  for (const e of entries) {
    if (e.archived) continue;
    const m = metrics[e.id];
    if (m?.testing && m.testing_type !== 'health') testing++;
    const s = m?.status;
    const lt = m?.last_test;
    if (s === 'online' && lt?.degraded) { degraded++; }
    else if (s === 'online') online++;
    else if (s === 'degraded') degraded++;
    else if (s === 'error') error++;
  }
  return { online, degraded, error, testing };
}

export function recalcCounts() {
  // The registry is the only owner of which models exist. A metrics key with no
  // registry entry would otherwise inflate nothing in the loop below while still
  // surviving in `state.metrics` (and any future consumer). Membership therefore
  // changes only through a registry apply (`applyProvidersData`, which runs only
  // for data that actually arrived), never through a failed fetch or a poll.
  const known = new Set(state.models.map(e => e.id));
  for (const k of Object.keys(state.metrics)) {
    if (!known.has(k)) delete state.metrics[k];
  }
  // The ordering watermark follows the same membership: a key the registry no
  // longer has must not leave a stamp behind for a later model of that name.
  for (const k of Object.keys(state._serverStamp)) {
    if (!known.has(k)) delete state._serverStamp[k];
  }
  state._counts = countByStatus(state.models, state.metrics);
  for (const provider of Object.keys(state.providerSummaries)) {
    const ps = state.providerSummaries[provider];
    if (!ps) continue;
    const entries = state.models.filter(e => e.provider === provider && !e.archived);
    if (!entries.length && state.models.some(e => e.provider === provider)) {
      // Every registry entry for this provider is archived: there are no live
      // models, so the header must say so instead of keeping the last live
      // counts (the server omits the provider from its payload for the same
      // reason, and a runtime archive never produces a refetch). This holds for
      // a server-sent summary too: a runtime archive is newer than that payload,
      // and the projection below is what the server would send next.
      ps.counts = { online: 0, degraded: 0, error: 0, testing: 0 };
      ps.total = 0;
      delete ps.scores;
      delete ps.trends;
      delete ps.since_ts;
      state._serverProviderSummaries.delete(provider);
      continue;
    }
    // A summary the server sent is never recomputed from the local registry:
    // that is how a stale registry overwrote the counts the page had just
    // received. A provider the server omitted has no `ps` at all until the
    // derivation below fills it (or the registry apply creates one).
    if (state._serverProviderSummaries.has(provider)) continue;
    const counted = countByStatus(entries, state.metrics);
    const hasData = entries.some(e => state.metrics[e.id]?.status);
    if (hasData) { ps.counts = counted; ps.total = entries.length; }
  }
}

export function adjustCount(modelId, prevStatus, nextStatus, prevTesting, nextTesting) {
  // The incremental mirror for a socket-delivered transition. It applies a delta
  // to whatever the header currently shows (server-sent or derived), because a
  // live status change is newer than the payload the summary came from; it never
  // recomputes a total from the registry (recalcCounts owns that rule).
  const c = state._counts;
  if (prevStatus !== nextStatus) {
    if (prevStatus === 'online') c.online = Math.max(0, c.online - 1);
    else if (prevStatus === 'degraded') c.degraded = Math.max(0, c.degraded - 1);
    else if (prevStatus === 'error') c.error = Math.max(0, c.error - 1);
    if (nextStatus === 'online') c.online++;
    else if (nextStatus === 'degraded') c.degraded++;
    else if (nextStatus === 'error') c.error++;
    const provider = modelId.split('::')[0];
    const pc = state.providerSummaries[provider]?.counts;
    if (pc) {
      if (prevStatus === 'online') pc.online = Math.max(0, pc.online - 1);
      else if (prevStatus === 'degraded') pc.degraded = Math.max(0, pc.degraded - 1);
      else if (prevStatus === 'error') pc.error = Math.max(0, pc.error - 1);
      if (nextStatus === 'online') pc.online++;
      else if (nextStatus === 'degraded') pc.degraded++;
      else if (nextStatus === 'error') pc.error++;
    }
  }
  const wasTesting = !!prevTesting;
  const isTesting = !!nextTesting;
  if (wasTesting !== isTesting) {
    c.testing = Math.max(0, c.testing + (isTesting ? 1 : -1));
    const provider = modelId.split('::')[0];
    const pc = state.providerSummaries[provider]?.counts;
    if (pc) {
      pc.testing = Math.max(0, (pc.testing || 0) + (isTesting ? 1 : -1));
    }
  }
}
export let _chartReady = null;

export function setChartReady(promise) { _chartReady = promise; }

// A hung config request must not close the recovery gate forever. Four 15 s
// recovery ticks is long enough for a genuinely slow-but-successful route (the
// single-flight guard protects it) and short enough that a dead transport is
// retried within a minute.
export const CONFIG_IN_FLIGHT_LIMIT_MS = 60000;

// Start one config request and return its generation. The generation rises for
// every caller (cached paint, phase 2, recovery, WS); `applyConfig` accepts a
// body only while its generation still owns the newest request. Starting the
// request also retires the previous generation's confirmation, so a failed
// newer fetch leaves the recovery tick armed instead of inheriting the old
// fact, and records this generation as the one in flight for the single-flight
// recovery gate. `now` is injectable for the lifecycle contract.
export function beginConfigRequest(now = Date.now()) {
  state._configRequestGen += 1;
  state._configInFlightGen = state._configRequestGen;
  state._configInFlightAt = now;
  if (state._configConfirmedGen !== state._configRequestGen) state.configConfirmed = false;
  return state._configRequestGen;
}

// The recovery gate's in-flight fact. A request older than the bound is
// considered abandoned: the tick may start a newer generation, which supersedes
// it. This is the bounded waiter, not a second retry policy.
export function configRequestInFlight(now = Date.now()) {
  return state._configInFlightGen !== 0
    && now - state._configInFlightAt < CONFIG_IN_FLIGHT_LIMIT_MS;
}

// Settle a config request that produced no body (failure, or a 304 whose
// representation is unchanged). Only its own generation may clear the
// in-flight token: a late failure must not release a newer request's guard.
// `unchanged` is the 304 fact: the validator is only filed after an accepted
// body, so a 304 proves the newest generation already holds that body; it
// re-confirms the generation without mutating any field.
export function settleConfigRequest(gen, unchanged = false) {
  if (state._configInFlightGen === gen) {
    state._configInFlightGen = 0;
    state._configInFlightAt = 0;
  }
  if (unchanged && gen === state._configRequestGen) {
    state._configConfirmedGen = gen;
    state.configConfirmed = true;
  }
}

// `confirmed` names the provenance of the body: only a network answer may set
// `configConfirmed` (the config-retry gate reads it). The IndexedDB first paint
// calls this with `{ confirmed: false }`, and a 304 never reaches this function
// at all (`api()` returns null), so neither can claim the page holds a current
// copy. `gen` is the request generation; a body from an older request is
// rejected before it can mutate any field or confirm the gate. This stays the
// only writer of the config fields.
export function applyConfig(cfg, { confirmed = false, gen = null } = {}) {
  if (!cfg) return false;
  if (gen != null && gen !== state._configRequestGen) return false;
  if (confirmed) {
    state._configConfirmedGen = state._configRequestGen;
    state.configConfirmed = true;
    if (state._configInFlightGen === state._configRequestGen) {
      state._configInFlightGen = 0;
      state._configInFlightAt = 0;
    }
  }
  if (cfg.color_thresholds) state.colorThresholds = cfg.color_thresholds;
  if (cfg.event_labels) state.eventLabels = cfg.event_labels;
  if (cfg.metric_labels) state.metricLabels = cfg.metric_labels;
  if (cfg.status_labels) state.statusLabels = cfg.status_labels;

  if (cfg.benchmark_interval_seconds != null) state.benchmarkInterval = cfg.benchmark_interval_seconds;
  if (cfg.health_interval_seconds != null) state.healthInterval = cfg.health_interval_seconds;
  if (cfg.health_enabled != null) state.healthEnabled = cfg.health_enabled;
  if (cfg.audit_enabled != null) state.auditEnabled = cfg.audit_enabled;
  if (cfg.audit_interval_seconds != null) state.auditInterval = cfg.audit_interval_seconds;
  if (cfg.probe_enabled != null) state.probeEnabled = cfg.probe_enabled;
  if (cfg.probe_interval_seconds != null) state.probeInterval = cfg.probe_interval_seconds;
  if ('auto_archive_offline_seconds' in cfg) {
    state.autoArchiveOfflineSeconds = cfg.auto_archive_offline_seconds ?? null;
  }
  if ('auto_archive_recheck_seconds' in cfg) {
    state.autoArchiveRecheckSeconds = cfg.auto_archive_recheck_seconds ?? null;
  }
  if (cfg.time_ranges) state.timeRanges = cfg.time_ranges;
  if (cfg.time_range_defaults) state.timeRangeDefaults = cfg.time_range_defaults;
  if (cfg.audit_suites) state.auditSuites = cfg.audit_suites;
  return true;
}
