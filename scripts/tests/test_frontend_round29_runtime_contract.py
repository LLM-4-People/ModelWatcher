"""Round-29 scope-4 runtime regressions (S4-1..S4-5).

Each case executes the shipped modules under Node with only their browser leaves
stubbed, and reproduces the runtime sequence the audit reported:

* S4-1 a newer stripped audit summary must refetch ``/api/audit`` (and retry a
  lagging answer) instead of leaving LAST AUDITS empty for the session.
* S4-2 a history tab switch paints the active tab's caption/columns/rows before
  the response and on failure, never the previous tab's table.
* S4-3 a hung liveness probe is bounded, and a probe for an old socket cannot
  close a newer one.
* S4-4 a superseded Load-more failure/success cannot unlock the current page or
  duplicate the cursor's rows.
* S4-5 a successful reconnect resets the failure streak; real consecutive
  failures still trip the breaker.
"""
from __future__ import annotations

from _frontend_harness import _BROWSER_STUB, _read, _run_plain_node, _write_history_harness
from test_frontend_history_window import (
    _HISTORY_WINDOW_PRELUDE,
    _write_history_window_harness,
)
from test_frontend_liveness import _write_api_ws_harness
from test_frontend_ui_contract import _write_modal_audit_harness

# ── S4-1: a stripped/newer audit summary owns a refetch ────────────────────

def _write_modal_audit_runtime_harness(tmp_path) -> None:
    """Real state/modal/dom audit surfaces with one controllable ``/api/audit``."""
    _write_modal_audit_harness(tmp_path)
    (tmp_path / "stubs" / "api.mjs").write_text(
        "export const calls = [];\n"
        "export const api = (url) => {\n"
        "  calls.push(url);\n"
        "  const queue = globalThis.__auditQueue;\n"
        "  if (queue && queue.length) return Promise.resolve(queue.shift());\n"
        "  if (globalThis.__auditResponse !== undefined) return Promise.resolve(globalThis.__auditResponse);\n"
        "  return new Promise((resolve) => { globalThis.__resolveAudit = resolve; });\n"
        "};\n"
        "export const fetchModelInfoDetail = () => Promise.resolve(null);\n"
        "export const HISTORY_PAGE_SIZE = 50;\n"
        "export const fetchModelInfoCapabilities = () => Promise.resolve(null);\n"
        "export const fetchProviderMetrics = () => Promise.resolve(null);\n"
        "export const fetchProviders = () => Promise.resolve(null);\n"
        "export const REGISTRY_FAILED = Object.freeze({ ok: false, unchanged: false, providers: null });\n"
        "export const requestedMetricsScope = () => 'full';\n",
        encoding="utf-8",
    )
    chart = (tmp_path / "stubs" / "chart.mjs").read_text(encoding="utf-8")
    (tmp_path / "stubs" / "chart.mjs").write_text(chart + """
export const CARD_VIEWS = [];
export const getCardView = () => 'speed';
export const switchCardView = () => {};
export const _fetchMetaClear = () => {};
export const releaseCardChart = () => {};
export const observeChart = () => {};
export const unobserveChartsInContainer = () => {};
export const initPendingChartsInContainer = () => {};
export const disconnectLazyChartObserver = () => {};
""", encoding="utf-8")
    tooltips = (tmp_path / "stubs" / "tooltips.mjs").read_text(encoding="utf-8")
    (tmp_path / "stubs" / "tooltips.mjs").write_text(
        tooltips + "\nexport const registerTip = () => {};\n", encoding="utf-8")
    (tmp_path / "help.mjs").write_text(
        "export const updateStatusLegend = () => {};\n", encoding="utf-8")
    (tmp_path / "filter.mjs").write_text(
        "export const applyFilter = (x) => x; export const invalidateFilterCache = () => {};\n",
        encoding="utf-8")
    dom = _read("dom.js")
    for target in ("format", "chart", "api", "tooltips"):
        dom = dom.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    dom = (dom.replace("'./state.js'", "'./state.mjs'")
              .replace("'./status.js'", "'./status.mjs'")
              .replace("'./help.js'", "'./help.mjs'")
              .replace("'./filter.js'", "'./filter.mjs'"))
    (tmp_path / "dom.mjs").write_text(dom, encoding="utf-8")
    # modal.js must repaint through the shipped check-line renderer, not the
    # plain-modal stub, or the test would assert a hand-written string.
    modal = (tmp_path / "modal.mjs").read_text(encoding="utf-8")
    (tmp_path / "modal.mjs").write_text(
        modal.replace("'./stubs/dom.mjs'", "'./dom.mjs'"), encoding="utf-8")


# Deterministic timers, a real check-line repaint target, and the shipped modules.
_AUDIT_PRELUDE = r"""
import assert from 'node:assert/strict';
const tick = () => new Promise((r) => setImmediate(r));
const settle = async (n = 8) => { for (let i = 0; i < n; i++) await tick(); };
const timers = new Map();
let nextTimer = 1;
globalThis.setTimeout = (fn, ms) => { timers.set(nextTimer, { fn, ms }); return nextTimer++; };
globalThis.clearTimeout = (id) => timers.delete(id);
globalThis.__timers = timers;
globalThis.__fireTimers = (ms) => {
  for (const [id, t] of [...timers]) {
    if (ms == null || t.ms === ms) { timers.delete(id); t.fn(); }
  }
};
globalThis.window = { innerWidth: 1280, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
const byId = new Map();
const makeEl = (id) => ({
  id, innerHTML: '', textContent: '', className: '', hidden: false, dataset: {},
  style: { setProperty() {} },
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  setAttribute() {}, removeAttribute() {}, addEventListener() {}, focus() {},
  querySelector: () => null, querySelectorAll: () => [],
});
globalThis.__el = (id) => {
  if (!byId.has(id)) byId.set(id, makeEl(id));
  return byId.get(id);
};
globalThis.document = {
  activeElement: null,
  addEventListener() {}, removeEventListener() {},
  getElementById: (id) => byId.get(id) ?? null,
  querySelector: () => null, querySelectorAll: () => [],
  createElement: () => makeEl('tmp'),
  body: { appendChild() {} },
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.HTMLElement = class HTMLElement {};
globalThis.IntersectionObserver = class { observe() {} disconnect() {} unobserve() {} };
globalThis.requestAnimationFrame = (cb) => { cb(0); return 1; };
globalThis.cancelAnimationFrame = () => {};

const S = await import('./state.mjs');
const M = await import('./modal.mjs');
const D = await import('./dom.mjs');
const A = await import('./stubs/api.mjs');
S.state.auditEnabled = true;
S.state.healthEnabled = false;
S.state.benchmarkInterval = 3600;
S.state.healthInterval = 300;
S.state.auditInterval = 3600;
const entry = { id: 'P::m', provider: 'P', name: 'M', model_id: 'm' };
S.state._modelMap['P::m'] = entry;
S.state.models = [entry];
S.state.providerLogos = {}; S.state.providerUrls = {}; S.state.providerTitles = {};
// Make the two audit surfaces real nodes: openModal writes #modal-chk and the
// /api/audit completion repaints #modal-info through `_repaintAudit`.
globalThis.__el('modal-info');
globalThis.__el('modal-chk');
const NOW = Math.floor(Date.now() / 1000);
const OLD = NOW - 7200;
const NEW = NOW - 60;
const suite = (name) => ({ suite: name, passed: 1, total: 1, pass_rate: 1,
  evals: [{ name: name + '/eval', passed: true }] });
const full = (epoch, name, passed = 1, total = 1) => ({
  ts_epoch: epoch, passed, total, pass_rate: total ? passed / total : 0,
  suites: [suite(name)],
});
const summary = (epoch, passed = 1, total = 1) => ({
  ts_epoch: epoch, passed, total, pass_rate: total ? passed / total : 0,
});
const info = () => globalThis.__el('modal-info').innerHTML;
const chk = () => globalThis.__el('modal-chk').innerHTML;
"""


def test_s4_1_a_newer_stripped_summary_refetches_and_restores_last_audits(tmp_path):
    _write_modal_audit_runtime_harness(tmp_path)
    _run_plain_node(tmp_path, _AUDIT_PRELUDE + r"""
// The modal opens on the full old run.
S.setMetrics({ 'P::m': { last_audit_epoch: OLD, last_audit_result: full(OLD, 'old') } });
globalThis.__auditResponse = { latest: full(OLD, 'old') };
M.openModal('P::m');
await settle();
assert.equal(A.calls.length, 1, 'the open did not fetch the full audit');
assert.ok(info().includes('LAST AUDITS'), 'the old full section did not render');
assert.ok(info().includes('old/eval'), 'the old evals did not render');

// An audit ran while the WS was down: the poll is a stripped summary at a newer
// epoch, and the state owner (correctly) drops the old run's suites.
S.setMetrics({ 'P::m': { last_audit_epoch: NEW, last_audit_result: summary(NEW, 1, 2) } });
let md = S.state.metrics['P::m'];
assert.equal(md.last_audit_result.suites, undefined, 'the old full record survived a newer run');
globalThis.__auditResponse = { latest: full(NEW, 'new', 1, 2) };
M.updateModalIfNeeded('P::m');
await settle();

assert.equal(A.calls.length, 2,
  'a newer stripped summary did not refetch /api/audit: ' + JSON.stringify(A.calls));
md = S.state.metrics['P::m'];
assert.equal(md.last_audit_result.ts_epoch, NEW);
assert.ok(md.last_audit_result.suites?.length, 'the full new record did not land');
assert.ok(info().includes('LAST AUDITS'), 'LAST AUDITS stayed empty after a normal audit: ' + info());
assert.ok(info().includes('new/eval'), 'the new evals did not render: ' + info());
assert.ok(!info().includes('old/eval'), 'the previous run stayed on screen');
assert.match(chk(), /Audit<\/span>/, 'the check line lost the Audit slot');
const age = /Audit<\/span>[\s\S]*?font-medium">([^<]*)</.exec(chk());
assert.ok(age, 'the check line has no audit age: ' + chk());
assert.notEqual(age[1], '-', 'the restored audit has no age: ' + chk());
assert.equal(chk(), D.modalCheckLineHTML(md),
  'the repainted check line disagrees with the shipped renderer');
console.log('newer stripped audit refetch ok');
""")


def test_s4_1_same_run_summary_and_explicit_null_do_not_refetch(tmp_path):
    _write_modal_audit_runtime_harness(tmp_path)
    _run_plain_node(tmp_path, _AUDIT_PRELUDE + r"""
S.setMetrics({ 'P::m': { last_audit_epoch: NEW, last_audit_result: full(NEW, 'current') } });
globalThis.__auditResponse = { latest: full(NEW, 'current') };
M.openModal('P::m');
await settle();
assert.equal(A.calls.length, 1);
assert.ok(info().includes('current/eval'));

// Same run, stripped summary: the state owner keeps the full record, so the
// modal must not poll /api/audit again for that epoch.
S.setMetrics({ 'P::m': { last_audit_epoch: NEW, last_audit_result: summary(NEW) } });
assert.ok(S.state.metrics['P::m'].last_audit_result.suites?.length,
  'the same-run summary lost the cached full record');
M.updateModalIfNeeded('P::m');
await settle();
assert.equal(A.calls.length, 1, 'a same-run summary polled /api/audit again: ' + JSON.stringify(A.calls));
assert.ok(info().includes('LAST AUDITS'));
assert.ok(info().includes('current/eval'));

// The server retention projection clears both slots: authoritative, no request.
S.setMetrics({ 'P::m': { last_audit_epoch: null, last_audit_result: null } });
M.updateModalIfNeeded('P::m');
await settle();
assert.equal(A.calls.length, 1, 'an explicit null audit triggered a fetch: ' + JSON.stringify(A.calls));
assert.ok(!info().includes('LAST AUDITS'), 'a purged audit still rendered LAST AUDITS');
assert.doesNotMatch(chk(), /Audit<\/span>/, 'a purged audit still has a check-line slot');
console.log('same-run and explicit-null audit gate ok');
""")


def test_s4_1_a_lagging_audit_answer_is_retried_and_never_shows_the_old_run(tmp_path):
    _write_modal_audit_runtime_harness(tmp_path)
    _run_plain_node(tmp_path, _AUDIT_PRELUDE + r"""
S.setMetrics({ 'P::m': { last_audit_epoch: OLD, last_audit_result: full(OLD, 'old') } });
globalThis.__auditResponse = { latest: full(OLD, 'old') };
M.openModal('P::m');
await settle();
assert.equal(A.calls.length, 1);

// The new run exists in the metrics state, but /api/audit still serves the
// previous run while the new row is being written.
S.setMetrics({ 'P::m': { last_audit_epoch: NEW, last_audit_result: summary(NEW, 1, 2) } });
globalThis.__auditResponse = { latest: full(OLD, 'old') };
M.updateModalIfNeeded('P::m');
await settle();
assert.equal(A.calls.length, 2, 'the open modal did not ask for the new run');
let md = S.state.metrics['P::m'];
assert.equal(md.last_audit_result.ts_epoch, NEW, 'an older /api/audit answer replaced the new run');
assert.equal(md.last_audit_result.suites, undefined, 'the old run was resurrected under the new epoch');
assert.ok(!info().includes('LAST AUDITS'),
  'the previous run was rendered under the new check-line age: ' + info());
assert.ok(!info().includes('old/eval'), 'the previous evals survived the epoch guard');
assert.ok(globalThis.__timers.size >= 1, 'a lagging /api/audit answer armed no retry');

// The write lands: the retry timer must fetch the same epoch and restore the
// section without closing/reopening the modal.
globalThis.__auditResponse = { latest: full(NEW, 'new', 1, 2) };
globalThis.__fireTimers(2000);
await settle();
assert.equal(A.calls.length, 3, 'the lagging answer was not retried');
md = S.state.metrics['P::m'];
assert.equal(md.last_audit_result.ts_epoch, NEW);
assert.ok(md.last_audit_result.suites?.length, 'the retried fetch did not install the full record');
assert.ok(info().includes('LAST AUDITS'), 'LAST AUDITS stayed empty after the retry: ' + info());
assert.ok(info().includes('new/eval'));
assert.ok(!info().includes('old/eval'), 'the retry rendered the previous run');

// Once the epoch is answered, a stable summary does not poll again.
M.updateModalIfNeeded('P::m');
await settle();
assert.equal(A.calls.length, 3, 'a satisfied epoch kept polling /api/audit');
console.log('lagging audit retry ok');
""")


# ── S4-2: the active history tab owns the table immediately ─────────────────

# The real modal-ranges harness supplies the shipped status/empty-note renderers.
_HISTORY_PAINT_PRELUDE = r"""
const __grid = { id: 'history-grid', innerHTML: '', hidden: false, textContent: '', title: '',
  querySelector: () => null, querySelectorAll: () => [] };
const __acc = { id: 'history-accordion', innerHTML: '', hidden: false, textContent: '', title: '',
  querySelector: () => null, querySelectorAll: () => [] };
const __modal = { id: 'modal', contains: () => false, querySelectorAll: () => [],
  classList: { contains: () => false, add() {}, remove() {}, toggle() {} } };
const __scroll = { id: 'modal-scroll', scrollTop: 0, isConnected: true, style: { setProperty() {} } };
for (const [id, el] of [['history-grid', __grid], ['history-accordion', __acc],
                        ['modal', __modal], ['modal-scroll', __scroll]]) {
  byId.set(id, el);
}
const grid = () => __grid.innerHTML;
const note = () => byId.get('hist-empty-note');
// The window harness records resolves only; a failure needs the reject path.
globalThis.fetch = (url) => new Promise((resolve, reject) => {
  globalThis.__fetches.push({ url, resolve, reject });
});
const benchRow = { ts_epoch: 2005, row_id: 25, success: true, tps: 987.6 };
const healthRow = { ts_epoch: 2004, row_id: 24, success: true, ttft_ms: 111 };
const row = (ts, id, tps) => ({ ts_epoch: ts, row_id: id, success: true, tps });
"""


def test_s4_2_a_tab_switch_paints_the_new_tab_before_the_response(tmp_path):
    _write_history_window_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + _HISTORY_PAINT_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [benchRow] });
await tick();
assert.match(grid(), /Benchmark history/, 'setup: the benchmark caption is missing');
assert.ok(grid().includes('987.6'), 'setup: the benchmark row did not render');
const queued = globalThis.__fetches.length;

// Click Health while the response is held. The active tab owns the caption,
// columns and rows before the request settles.
H._setHistoryTab('health');
assert.match(grid(), /Health history/,
  'the active tab did not repaint its caption before the response: ' + grid());
assert.ok(!grid().includes('987.6'), 'the previous tab\'s rows survived the switch: ' + grid());
if (H.getHealthTableRows() == null || H.getHealthTableRows().length === 0 || H._syncHistoryOrder('health')) {
  H._fetchInitialHistory('P::m');
}
assert.equal(globalThis.__fetches.length, queued + 1, 'the health tab did not start its request');
assert.match(grid(), /Health history/, 'the pending fetch repainted the old tab caption');
assert.ok(!grid().includes('987.6'), 'the pending fetch resurrected the benchmark rows');

reply(last(), { has_more: true, history: [healthRow] });
await tick();
assert.match(grid(), /Health history/);
assert.ok(!grid().includes('987.6'));
assert.ok(grid().includes('111'), 'the health response did not paint its row');

// Switching back reuses the benchmark cache without a request.
const afterHealth = globalThis.__fetches.length;
H._setHistoryTab('benchmark');
if (H.getBenchmarkHistory().length === 0 || H._syncHistoryOrder('benchmark')) {
  H._fetchInitialHistory('P::m');
}
assert.equal(globalThis.__fetches.length, afterHealth, 'a cached tab switch issued a request');
assert.match(grid(), /Benchmark history/);
assert.ok(grid().includes('987.6'), 'the cached benchmark row did not return');
console.log('tab switch paint ok');
""")


def test_s4_2_a_failed_tab_request_shows_its_error_not_the_old_table(tmp_path):
    _write_history_window_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + _HISTORY_PAINT_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [benchRow] });
await tick();
assert.ok(grid().includes('987.6'));

H._setHistoryTab('health');
H._fetchInitialHistory('P::m');
const healthReq = last();
assert.match(grid(), /Health history/, 'the health tab did not paint before the request');
assert.ok(!grid().includes('987.6'), 'the benchmark table stayed under the health tab');

// The health page fails. The table must keep the active tab's state (empty) and
// the failure note must carry the tab's error and Retry, never the old table.
healthReq.reject(new Error('network down'));
await tick();
assert.match(grid(), /Health history/,
  'a failed request reverted to the previous tab caption: ' + grid());
assert.ok(!grid().includes('987.6'), 'a failed request left the benchmark rows on screen');
assert.ok(grid().includes('Retry') || note().innerHTML.includes('Retry'),
  'the failed tab has no Retry control');
const noteHTML = note().innerHTML;
assert.ok(noteHTML.includes('Could not load history.'),
  'the failed tab did not show its error: ' + noteHTML);
assert.ok(noteHTML.includes('Retry'), 'the failed tab error has no Retry control');
console.log('failed tab error ok');
""")

# ── S4-3: the liveness probe is bounded and owned by its socket ─────────────

_PROBE_PRELUDE = r"""
import assert from 'node:assert/strict';
const tick = () => new Promise((r) => setImmediate(r));
const settle = async (n = 8) => { for (let i = 0; i < n; i++) await tick(); };
const timers = new Map();
let nextTimer = 1;
globalThis.setTimeout = (fn, ms) => { timers.set(nextTimer, { fn, ms }); return nextTimer++; };
globalThis.clearTimeout = (id) => timers.delete(id);
globalThis.__timers = timers;
globalThis.__fireTimers = (ms) => {
  for (const [id, t] of [...timers]) {
    if (ms == null || t.ms === ms) { timers.delete(id); t.fn(); }
  }
};
const intervals = [];
globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
globalThis.clearInterval = () => {};
globalThis.__lastInterval = () => intervals[intervals.length - 1];
const requests = [];
globalThis.fetch = (url, opts = {}) => new Promise((resolve, reject) => {
  if (url !== '/livez') return resolve({ status: 304, ok: true }); // reconnect config
  requests.push({ url, opts, resolve, reject });
  if (opts.signal) {
    const abort = () => reject(new DOMException('aborted', 'AbortError'));
    if (opts.signal.aborted) abort();
    else opts.signal.addEventListener('abort', abort);
  }
});
globalThis.__requests = requests;
const listeners = {};
globalThis.document = {
  visibilityState: 'visible',
  addEventListener: (type, handler) => { (listeners[type] ||= []).push(handler); },
  removeEventListener() {},
  getElementById: () => null,
  documentElement: { classList: { add() {}, remove() {} }, style: { setProperty() {} } },
  querySelector: () => null, querySelectorAll: () => [],
};
globalThis.__fireVisible = () => { for (const handler of listeners.visibilitychange || []) handler(); };
globalThis.window = {
  __STATIC_PREFIX__: '', __APP_NAME__: 'test', __LOG_LEVEL__: 3,
  innerWidth: 1280, addEventListener() {}, removeEventListener() {},
};
globalThis.location = { protocol: 'https:', host: 'stats.example' };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const sockets = [];
globalThis.WebSocket = class {
  constructor(url) { this.url = url; this.closed = null; sockets.push(this); }
  close(code, reason) { this.closed = { code, reason }; }
};
const W = await import('./ws.mjs');
const S = await import('./stubs/state.mjs');
const API = await import('./api.mjs');
const openSocket = () => {
  W.connectWS();
  const ws = sockets[sockets.length - 1];
  ws.onopen({});
  return ws;
};
const markStale = () => { S.state._lastWsMsg = Date.now() - 301000; };
"""


def test_s4_3_a_hung_liveness_probe_times_out_and_the_watchdog_retries(tmp_path):
    _write_api_ws_harness(tmp_path)
    _run_plain_node(tmp_path, _PROBE_PRELUDE + r"""
assert.ok(API.LIVENESS_TIMEOUT_MS > 0, 'the liveness probe has no bound');
assert.ok(API.LIVENESS_TIMEOUT_MS < 60000,
  'the probe bound must release before the next 60 s watchdog tick');
assert.equal(globalThis.__lastInterval(), undefined);

const wsA = openSocket();
assert.equal(globalThis.__lastInterval().ms, 60000, 'the stale check interval moved');
markStale();
globalThis.__lastInterval().fn();
await settle();
assert.equal(requests.length, 1, 'the stale tick did not probe liveness');
assert.equal(wsA.closed, null, 'the hung probe closed the socket before its bound');
assert.ok([...timers.values()].some((t) => t.ms === API.LIVENESS_TIMEOUT_MS),
  'the hung /livez created no timeout');

// While the promise is pending the latch still coalesces ticks; the bound is
// what releases it, not another tick.
globalThis.__lastInterval().fn();
await settle();
assert.equal(requests.length, 1, 'a pending probe stacked a second request');

globalThis.__fireTimers(API.LIVENESS_TIMEOUT_MS);
await settle();
assert.deepEqual(wsA.closed, { code: 4000, reason: 'stale' },
  'a hung /livez never closed the unreachable socket');

// The released latch lets a later socket probe again.
wsA.onclose({ code: 4000 });
const wsB = openSocket();
markStale();
globalThis.__lastInterval().fn();
await settle();
assert.equal(requests.length, 2, 'the stale watchdog stayed latched after the timeout');
assert.equal(wsB.closed, null, 'the retried probe closed a healthy replacement');
console.log('bounded liveness probe ok');
""")


def test_s4_3_a_probe_result_cannot_close_a_newer_socket(tmp_path):
    _write_api_ws_harness(tmp_path)
    _run_plain_node(tmp_path, _PROBE_PRELUDE + r"""
const wsA = openSocket();
markStale();
globalThis.__lastInterval().fn();
await settle();
assert.equal(requests.length, 1);

// A newer socket replaces A while A's probe is in flight.
const wsB = openSocket();
S.state._lastWsMsg = Date.now();
const bMark = S.state._lastWsMsg;
requests[0].resolve({ ok: false });   // A's probe says the process is gone
await settle();
assert.equal(wsB.closed, null,
  'a stale verdict from socket A closed the freshly opened socket B');
assert.equal(S.state.ws, wsB, 'the stale probe cleared the current socket');
assert.equal(S.state._wsConnected, true);

// A healthy verdict from a superseded probe must not move the new socket's
// watermark either (that would hide a real silence on B).
markStale();
globalThis.__lastInterval().fn();
await settle();
assert.equal(requests.length, 2);
const wsC = openSocket();
const cMark = S.state._lastWsMsg;
requests[1].resolve({ ok: true });
await settle();
assert.equal(S.state._lastWsMsg, cMark,
  'socket B\'s healthy probe moved the replacement socket C\'s watermark');
assert.equal(wsC.closed, null);
console.log('probe socket ownership ok');
""")


def test_s4_3_a_foreground_probe_cannot_close_a_newer_socket(tmp_path):
    _write_api_ws_harness(tmp_path)
    _run_plain_node(tmp_path, _PROBE_PRELUDE + r"""
const wsA = openSocket();
globalThis.__fireVisible();
await settle();
assert.equal(requests.length, 1, 'the foreground check did not probe liveness');

const wsB = openSocket();
requests[0].resolve({ ok: false });
await settle();
assert.equal(wsB.closed, null,
  'a foreground probe started for socket A closed the replacement socket B');
assert.equal(S.state.ws, wsB);

// The same path must still close the socket it actually probed.
globalThis.__fireVisible();
await settle();
assert.equal(requests.length, 2);
requests[1].resolve({ ok: false });
await settle();
assert.deepEqual(wsB.closed, { code: 4000, reason: 'stale' },
  'a current foreground probe no longer closed its own socket');
console.log('foreground probe ownership ok');
""")

# ── S4-4: a superseded page cannot unlock the current page ──────────────────

_LOAD_MORE_PRELUDE = r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve, reject) => {
  globalThis.__fetches.push({ url, resolve, reject });
});
const tick = () => new Promise((r) => setImmediate(r));
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const params = (f) => new URL(f.url, 'https://example.test').searchParams;
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });
const H = await import('./modal-history.mjs');
const R = await import('./stubs/modal-ranges.mjs');
const row = (ts, id) => ({ ts_epoch: ts, row_id: id, success: true, tps: 1 });
const ts = () => H.getBenchmarkHistory().map((r) => r.ts_epoch);
H.setOpenModelKey('P::m');
R.__setRange(1000, null);

// Generation 1: one benchmark page, then a page 2 whose response is held.
H._fetchInitialHistory('P::m');
reply(last(), { has_more: true, history: [row(1005, 15), row(1004, 14)] });
await tick();
H._loadMoreHistory();
const stalePage = last();
assert.equal(params(stalePage).get('before'), '1004');

// A new generation replaces the table and starts its own page 2.
H.resetHistoryForOpen();
H.setOpenModelKey('P::m');
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
reply(last(), { has_more: true, history: [row(2005, 25), row(2004, 24)] });
await tick();
H._loadMoreHistory();
const currentPage = last();
assert.equal(params(currentPage).get('before'), '2004',
  'the current page does not own the new cursor');
const beforeSettle = globalThis.__fetches.length;

const assertStillLocked = () => {
  H._loadMoreHistory();
  assert.equal(globalThis.__fetches.length, beforeSettle,
    'a superseded page unlocked the current page and issued a duplicate cursor');
};
"""


def test_s4_4_a_superseded_load_more_failure_cannot_unlock_the_current_page(tmp_path):
    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + _LOAD_MORE_PRELUDE + r"""
stalePage.reject(new Error('network down'));
await tick();
assert.deepEqual(ts(), [2005, 2004], 'the stale failure changed the current rows');
assertStillLocked();

reply(currentPage, { has_more: false, history: [row(2003, 23)] });
await tick();
assert.deepEqual(ts(), [2005, 2004, 2003], 'the current page did not append once');
assert.ok(!H._loadMoreHTML('tr').includes('Could not load more.'),
  'a superseded failure painted the current page as failed');
console.log('stale load-more failure lock ok');
""")


def test_s4_4_a_superseded_load_more_success_cannot_unlock_the_current_page(tmp_path):
    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + _LOAD_MORE_PRELUDE + r"""
reply(stalePage, { has_more: true, history: [row(1003, 13)] });
await tick();
assert.deepEqual(ts(), [2005, 2004], 'a superseded page appended its rows to the current table');
assertStillLocked();

// Even an overlapping boundary row cannot be appended twice: the cursor is a
// row identity, and the duplicate-cursor race used to show these rows twice.
reply(currentPage, { has_more: false, history: [row(2004, 24), row(2003, 23)] });
await tick();
assert.deepEqual(ts(), [2005, 2004, 2003],
  'the overlapping boundary row was duplicated: ' + JSON.stringify(ts()));
console.log('stale load-more success lock ok');
""")


# ── S4-5: a successful reconnect clears the failure streak ──────────────────

_RECONNECT_PRELUDE = r"""
import assert from 'node:assert/strict';
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};
globalThis.document = {
  documentElement: { classList: { add() {}, remove() {} }, style: { setProperty() {} } },
  addEventListener() {}, removeEventListener() {},
  getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
};
globalThis.window = {
  __STATIC_PREFIX__: '', __APP_NAME__: 'test', __LOG_LEVEL__: 3,
  innerWidth: 1280, addEventListener() {}, removeEventListener() {},
};
globalThis.location = { protocol: 'https:', host: 'stats.example' };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const sockets = [];
globalThis.WebSocket = class {
  constructor(url) { this.url = url; this.closed = null; sockets.push(this); }
  close(code, reason) { this.closed = { code, reason }; }
};
const W = await import('./ws.mjs');
const S = await import('./stubs/state.mjs');
const A = await import('./api.mjs');
"""


def test_s4_5_a_successful_reconnect_resets_the_failure_streak(tmp_path):
    _write_api_ws_harness(tmp_path)
    _run_plain_node(tmp_path, _RECONNECT_PRELUDE + r"""
W.connectWS();
for (let cycle = 0; cycle < 3; cycle++) {
  const ws = sockets[sockets.length - 1];
  ws.onopen({});
  assert.equal(S.state._apiFailStreak, 0,
    'a successful open did not reset the failure streak (cycle ' + cycle + ')');
  ws.onclose({ code: 1006 });
  assert.equal(S.state._apiFailStreak, 1,
    'a transport close did not advance the streak from the successful open');
  assert.equal(S.state._backendDown, false,
    'three closes separated by successful opens painted an outage');
  if (cycle < 2) W.connectWS();
}
console.log('reconnect streak reset ok');
""")


def test_s4_5_consecutive_failures_after_an_open_still_trip_the_breaker(tmp_path):
    _write_api_ws_harness(tmp_path)
    _run_plain_node(tmp_path, _RECONNECT_PRELUDE + r"""
W.connectWS();
sockets[0].onopen({});
assert.equal(S.state._apiFailStreak, 0);

globalThis.fetch = () => Promise.resolve({
  ok: false, status: 503, headers: { get: () => null },
  json: async () => ({ error: 'unavailable' }),
});
await A.api('/api/metrics');
await A.api('/api/metrics');
assert.equal(S.state._backendDown, false, 'the breaker tripped before three real failures');
assert.equal(S.state._apiFailStreak, 2);
await A.api('/api/metrics');
assert.equal(S.state._backendDown, true,
  'three consecutive HTTP failures after an open did not trip the breaker');
assert.ok(S.state._apiFailStreak >= 3);
console.log('consecutive failure breaker ok');
""")
