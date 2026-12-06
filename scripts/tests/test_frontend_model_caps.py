"""The probe WebSocket message must not own a capability badge.

`models.yaml` declares the effective capability; the probe result is an
observation. `frontend/js/ws.js` used to copy the raw probe booleans into
`state._modelCaps`/`state._modelMap`, a third published surface that bypassed
the server merge and flipped a declared-off badge on. The module now refetches
the effective `/api/model-info` summary; this test executes the real `ws.js`
message path (with its leaf imports stubbed) and requires a declared-false badge
to stay false while the raw observation is still recorded on the metrics entry.
"""

from _frontend_harness import _read, _run_plain_node

_STUBS = {
    "format.mjs": """
export const STATUS_DOT = {
  online: 'bg-status-online',
  degraded: 'bg-status-degraded',
  error: 'bg-status-error',
  testing: 'bg-status-testing',
  unknown: 'bg-text-faint',
};
""",
    "state.mjs": """
export const state = {
  ws: null, _wsConnected: false, _lastWsMsg: 0, _backendDown: false,
  _wsRestarting: false, _modelMap: {}, _modelCaps: null, metrics: {},
  providerOrder: [], fetchedProviders: new Set(), _providerDataAt: {},
};
export const setMetrics = () => {};
export const adjustCount = () => {};
export const applyConfig = () => {};
export const beginConfigRequest = () => 1;
export const settleConfigRequest = () => {};
export const carryFullAuditResult = (_prev, fresh) => fresh;
export const applyArchivedProjection = () => [];
export const reconcileArchivedSummaries = () => [];
export const noteServerEvent = () => true;
export function storageGet(key) {
  try {
    const store = globalThis.localStorage;
    return store ? store.getItem(key) : null;
  } catch (e) { return null; }
}
export function storageSet(key, value) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.setItem(key, String(value));
    return true;
  } catch (e) { return false; }
}
export function storageRemove(key) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.removeItem(key);
    return true;
  } catch (e) { return false; }
}
""",
    "utils.mjs": """
export const isOK = (r) => !!r && r.success !== false;
export const logError = () => {};
export const logInfo = () => {};
export const logWarn = () => {};
export const logDebug = () => {};
export const cap = (s) => String(s ?? '');
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const stripEphemeral = (o) => o;
export const setWSStatusText = () => '';
""",
    "api.mjs": """
globalThis.__capsCalls = 0;
export function fetchModelInfoCapabilities() {
  globalThis.__capsCalls += 1;
  return Promise.resolve(globalThis.__caps);
}
export function api() { return Promise.resolve(null); }
export function fetchProviderMetrics() { return Promise.resolve(null); }
export function recoverBackend() {}
export function probeBackend() { return Promise.resolve(false); }
export function probeLiveness() { return Promise.resolve(false); }
export function trackFail() {}
export function setBackendUIHook() {}
export const requestedMetricsScope = () => 'full';
""",
    "dom.mjs": """
import { state } from './state.mjs';
export function mergeModelInfo(caps) {
  if (!caps) return;
  if (!state._modelCaps) state._modelCaps = {};
  Object.assign(state._modelCaps, caps);
  for (const [mk, fields] of Object.entries(caps)) {
    const existing = state._modelMap[mk];
    if (existing) Object.assign(existing, fields);
  }
}
export function refreshModelList() { return Promise.resolve(null); }
export function renderSchedule() {}
export function buildProviderSections() {}
export function modelKeys() { return new Set(); }
export function beginCapsRefresh() { return 1; }
""",
    "help.mjs": "export function renderHelpLegends() {}\n",
    "notifications.mjs": """
export function handleNotification() {}
export function refreshNotifHistory() {}
export function syncNotifSettingsUI() {}
""",
    "prefs.mjs": "export function syncWSPrefs() {}\n",
    "frame.mjs": "export function scheduleUI() {}\n",
    "chart.mjs": """
export function clearModelChartCache() {}
export function getCardView() { return 'speed'; }
""",
    "filter.mjs": """
export function refreshScoreRanges() {}
export function invalidateFilterCache() {}
""",
    "cache.mjs": "export function cacheSet() {}\n",
}


def _write_ws_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    source = _read("ws.js")
    for target in (
        "state", "utils", "format", "api", "dom", "help", "notifications", "prefs",
        "frame", "chart", "filter", "cache",
    ):
        source = source.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "ws.mjs").write_text(source, encoding="utf-8")


_PRELUDE = r"""
import assert from 'node:assert/strict';
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
  clear: () => store.clear(),
};
globalThis.location = { protocol: 'https:', host: 'example.test' };
globalThis.document = {
  addEventListener() {}, removeEventListener() {},
  getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
  createElement: () => ({ classList: { add() {}, remove() {} }, setAttribute() {} }),
  documentElement: { classList: { add() {}, remove() {}, toggle() {} } },
};
globalThis.window = {
  innerWidth: 1280, addEventListener() {}, removeEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
};
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.WebSocket = class {
  constructor(url) { this.url = url; }
  close() {}
};
const tick = () => new Promise(r => setImmediate(r));
"""


def test_a_probe_message_cannot_flip_a_declared_false_badge(tmp_path):
    _write_ws_harness(tmp_path)
    _run_plain_node(tmp_path, _PRELUDE + r"""
const S = await import('./stubs/state.mjs');
const W = await import('./ws.mjs');

// The declared-false projection the page already rendered, and the raw probe
// observation the server is about to broadcast.
S.state._modelMap['P::m'] = { id: 'P::m', supports_vision: false, supports_tools: true };
S.state._modelCaps = { 'P::m': { supports_vision: false, supports_tools: true } };
S.state.metrics['P::m'] = { testing_probe: true };
globalThis.__caps = { 'P::m': { supports_vision: false, supports_tools: true } };

W.connectWS();
const ws = S.state.ws;
assert.ok(ws, 'connectWS did not expose the socket');
ws.onmessage({ data: JSON.stringify({
  type: 'probe_result',
  model: 'P::m',
  result: { ts_epoch: 1, success: true, supports_vision: true, supports_tools: true },
}) });
await tick();
await tick();

assert.equal(globalThis.__capsCalls, 1,
  'a probe message did not refetch the effective /api/model-info projection');
assert.equal(S.state._modelCaps['P::m'].supports_vision, false,
  'the badge flipped on the raw probe message');
assert.equal(S.state._modelMap['P::m'].supports_vision, false,
  'the card entry flipped on the raw probe message');
assert.equal(S.state._modelMap['P::m'].supports_tools, true,
  'an undeclared capability was lost');
assert.equal(S.state.metrics['P::m'].last_probe_result.supports_vision, true,
  'the raw probe observation was not recorded on the metrics entry');
console.log('probe capability authority ok');
""")
