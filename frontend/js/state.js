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
  colorThresholds: {},
  eventLabels: {},
  metricLabels: {},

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
  _chartColorsDirty: true,
  _counts: { online: 0, degraded: 0, error: 0, testing: 0 },
  fetchedProviders: new Set(),
  _providerDataAt: {},
  _modelCaps: null,
};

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
// evals describe different runs.
export function carryFullAuditResult(prevAudit, nextAudit) {
  if (!nextAudit) return prevAudit;
  if (nextAudit.suites?.length) return nextAudit;
  if (!prevAudit?.suites?.length) return nextAudit;
  const sameRun = nextAudit.ts_epoch == null || prevAudit.ts_epoch === nextAudit.ts_epoch;
  return sameRun ? prevAudit : nextAudit;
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
        if (by) m.archived_by = by; else delete m.archived_by;
        // Same current-status projection the server publishes: an archived
        // model has no live status and no degradation metadata.
        m.status = 'unknown';
        m.testing = false;
        m.testing_type = null;
        delete m.degraded_source;
        delete m.degraded_since;
        delete m.tps_degraded_since;
        delete m.ttft_degraded_since;
      } else {
        delete m.archived;
        delete m.archived_by;
      }
    }
    const entry = state._modelMap[key];
    if (entry) {
      if (archived) {
        entry.archived = true;
        if (by) entry.archived_by = by; else delete entry.archived_by;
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

// An entry's measurements come from one server generation. `last_benchmark_epoch`,
// `health_ts_epoch`, and `last_success_epoch` are the timestamps of the newest
// benchmark/health/success this entry describes; the newest of them is the
// snapshot's identity for ordering two copies of the same model. A poll that
// started before a WS result can arrive after it, so `setMetrics` must not let
// the older generation overwrite the newer one field-by-field.
function _entryFreshness(entry) {
  let newest = null;
  for (const key of ['last_benchmark_epoch', 'health_ts_epoch', 'last_success_epoch']) {
    const value = entry?.[key];
    if (typeof value === 'number' && Number.isFinite(value)) {
      newest = newest == null ? value : Math.max(newest, value);
    }
  }
  return newest;
}

export function setMetrics(metrics) {
  if (!metrics) return;
  const ps = metrics.providers;
  if (ps) {
    delete metrics.providers;
    Object.assign(state.providerSummaries, ps);
  }
  // Keys whose incoming snapshot is older than what is already displayed. Their
  // measurements stay untouched; only the server-owned archive flag may be
  // applied (and only in the archive direction, so an older copy cannot erase an
  // archive the newer generation already reported).
  const stale = new Set();
  if (state.metrics && state.metrics !== metrics) {
    for (const k of Object.keys(metrics)) {
      const prev = state.metrics[k];
      const incoming = metrics[k];
      if (prev && incoming) {
        const prevStamp = _entryFreshness(prev);
        const incomingStamp = _entryFreshness(incoming);
        if (prevStamp != null && incomingStamp != null && incomingStamp < prevStamp) {
          stale.add(k);
          continue;
        }
        for (const e of _EPHEMERAL) {
          if (prev[e] !== undefined && incoming[e] === undefined) incoming[e] = prev[e];
        }
        if (incoming.last_audit_result !== undefined) {
          incoming.last_audit_result = carryFullAuditResult(prev.last_audit_result, incoming.last_audit_result);
        }
        if (prev.card_buckets !== undefined && incoming.card_buckets === undefined) incoming.card_buckets = prev.card_buckets;
      }
    }
    for (const k of Object.keys(metrics)) {
      if (stale.has(k)) continue;
      if (state.metrics[k]) Object.assign(state.metrics[k], metrics[k]);
      else state.metrics[k] = metrics[k];
    }
  } else {
    state.metrics = metrics;
  }
  // archived/archived_by are server-owned: the API omits them for a live model,
  // so the projection both applies and clears them on both owners. A stale
  // snapshot may still add an archive (never miss one) but may not clear it.
  const archived = {};
  for (const k of Object.keys(metrics)) {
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
  // surviving in `state.metrics` (and any future consumer).
  const known = new Set(state.models.map(e => e.id));
  for (const k of Object.keys(state.metrics)) {
    if (!known.has(k)) delete state.metrics[k];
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
      // reason, and a runtime archive never produces a refetch).
      ps.counts = { online: 0, degraded: 0, error: 0, testing: 0 };
      ps.total = 0;
      delete ps.scores;
      delete ps.trends;
      delete ps.since_ts;
      continue;
    }
    const counted = countByStatus(entries, state.metrics);
    const hasData = entries.some(e => state.metrics[e.id]?.status);
    if (hasData) { ps.counts = counted; ps.total = entries.length; }
  }
}

export function adjustCount(modelId, prevStatus, nextStatus, prevTesting, nextTesting) {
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

export function applyConfig(cfg) {
  if (!cfg) return;
  if (cfg.color_thresholds) state.colorThresholds = cfg.color_thresholds;
  if (cfg.event_labels) state.eventLabels = cfg.event_labels;
  if (cfg.metric_labels) state.metricLabels = cfg.metric_labels;

  if (cfg.benchmark_interval_seconds != null) state.benchmarkInterval = cfg.benchmark_interval_seconds;
  if (cfg.health_interval_seconds != null) state.healthInterval = cfg.health_interval_seconds;
  if (cfg.health_enabled != null) state.healthEnabled = cfg.health_enabled;
  if (cfg.audit_enabled != null) state.auditEnabled = cfg.audit_enabled;
  if (cfg.audit_interval_seconds != null) state.auditInterval = cfg.audit_interval_seconds;
  if (cfg.probe_enabled != null) state.probeEnabled = cfg.probe_enabled;
  if (cfg.probe_interval_seconds != null) state.probeInterval = cfg.probe_interval_seconds;
  if (cfg.time_ranges) state.timeRanges = cfg.time_ranges;
  if (cfg.time_range_defaults) state.timeRangeDefaults = cfg.time_range_defaults;
  if (cfg.audit_suites) state.auditSuites = cfg.audit_suites;
}
