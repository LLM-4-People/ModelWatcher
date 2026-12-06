"""Round-30 scope-4 regressions (S4-1..S4-5) on the shipped modules.

S4-1 is a publish-path invariant: a cached page may only be rendered under the
sort it was fetched for, so a tab switch or a live prepend during a held refetch
cannot paint TPS rows under the Time header, and the Load more control is
painted and accepted by one cursor predicate. S4-2/S4-3 are one audit retry
owner keyed by (model, epoch): a failed fetch arms the bounded retry, a failed
retry re-arms it, and a retry for one model cannot gate another.
"""
from __future__ import annotations

from _frontend_harness import _BROWSER_STUB, _read, _run_plain_node
from test_frontend_history_window import (
    _HISTORY_WINDOW_PRELUDE,
    _write_history_window_harness,
)
from test_frontend_round29_runtime_contract import (
    _AUDIT_PRELUDE,
    _write_modal_audit_runtime_harness,
)


def _per_model_api(tmp_path) -> None:
    (tmp_path / "stubs" / "api.mjs").write_text(
        "export const calls = [];\n"
        "export const api = (url) => { calls.push(url); return globalThis.__api(url); };\n"
        "export const fetchModelInfoDetail = () => Promise.resolve(null);\n"
        "export const HISTORY_PAGE_SIZE = 50;\n"
        "export const fetchModelInfoCapabilities = () => Promise.resolve(null);\n"
        "export const fetchProviderMetrics = () => Promise.resolve(null);\n"
        "export const fetchProviders = () => Promise.resolve(null);\n"
        "export const requestedMetricsScope = () => 'full';\n"
        "export const REGISTRY_FAILED = Object.freeze({ ok: false, unchanged: false, providers: null });\n",
        encoding="utf-8",
    )


# ── S4-2: a failed audit fetch is retried, and a failed retry continues ──────

def test_a_failed_audit_fetch_arms_the_bounded_retry(tmp_path):
    """A 5xx/transport failure at the open must retry, not stay empty silently."""
    _write_modal_audit_runtime_harness(tmp_path)
    _per_model_api(tmp_path)
    _run_plain_node(tmp_path, _AUDIT_PRELUDE + r"""
S.setMetrics({ 'P::m': { last_audit_epoch: NEW, last_audit_result: summary(NEW) } });
globalThis.__api = () => Promise.resolve(null);   // one failed /api/audit answer
M.openModal('P::m');
await settle();
assert.equal(A.calls.length, 1, 'the open did not fetch /api/audit');
assert.ok(!info().includes('LAST AUDITS'), 'precondition: the failed fetch painted nothing');
assert.ok(globalThis.__timers.size >= 1,
  'a failed /api/audit answer armed no retry: the section stays empty until reopen');

// The route recovers; the retry paints the full record without user action.
globalThis.__api = () => Promise.resolve({ latest: full(NEW, 'new') });
globalThis.__fireTimers(2000);
await settle();
assert.equal(A.calls.length, 2, 'the failed fetch was not retried');
assert.ok(info().includes('LAST AUDITS'), 'LAST AUDITS stayed empty after recovery: ' + info());
assert.ok(info().includes('new/eval'));
console.log('failed audit fetch retry ok');
""")


def test_a_failed_retry_rearms_the_chain_and_the_chain_is_bounded(tmp_path):
    """A retry that fails must continue the same owner, but not forever."""
    _write_modal_audit_runtime_harness(tmp_path)
    _per_model_api(tmp_path)
    _run_plain_node(tmp_path, _AUDIT_PRELUDE + r"""
S.setMetrics({ 'P::m': { last_audit_epoch: NEW, last_audit_result: summary(NEW) } });
globalThis.__api = () => Promise.resolve(null);
M.openModal('P::m');
await settle();
assert.equal(A.calls.length, 1);

// Five bounded retries: 2, 4, 8, 16, 32 s. Each failed answer before the last
// re-arms the same owner instead of ending the chain or polling at the base
// delay again.
for (const ms of [2000, 4000, 8000, 16000]) {
  globalThis.__fireTimers(ms);
  await settle();
  assert.equal(globalThis.__timers.size, 1,
    'the failed retry at ' + ms + ' ms left ' + globalThis.__timers.size + ' timers');
  const [timer] = [...globalThis.__timers.values()];
  assert.equal(timer.ms, Math.min(ms * 2, 60000),
    'the failed retry did not continue the capped backoff at ' + ms + ' ms');
}
assert.equal(A.calls.length, 5, 'the chain did not make one request per attempt');

// The final failed answer arms nothing: five retries is the bound, and a live
// update is free to try again (the endpoint is no longer polled by a timer).
globalThis.__fireTimers(32000);
await settle();
assert.equal(globalThis.__timers.size, 0, 'the bounded chain kept polling after its last attempt');
assert.equal(A.calls.length, 6);
globalThis.__fireTimers(60000);
await settle();
assert.equal(globalThis.__timers.size, 0);
assert.equal(A.calls.length, 6, 'a stranded timer issued another request');
assert.ok(!info().includes('LAST AUDITS'));
console.log('bounded audit retry chain ok');
""")


# ── S4-3: the retry owner is (model, epoch), not a global epoch ─────────────

def test_a_retry_armed_for_one_model_does_not_gate_another(tmp_path):
    """M's armed retry must not suppress N's first audit at the same epoch."""
    _write_modal_audit_runtime_harness(tmp_path)
    _per_model_api(tmp_path)
    _run_plain_node(tmp_path, _AUDIT_PRELUDE + r"""
const entryB = { id: 'P::n', provider: 'P', name: 'N', model_id: 'n' };
S.state._modelMap['P::n'] = entryB;
S.state.models = [entryB];
S.state.metrics['P::n'] = { last_audit_epoch: null, last_audit_result: null };
S.state.metrics['P::m'] = { last_audit_epoch: NEW, last_audit_result: summary(NEW) };

let nCalls = 0;
globalThis.__api = (url) => {
  if (url.includes('P%3A%3Am')) return Promise.resolve({ latest: full(OLD, 'old') });
  nCalls += 1;
  return Promise.resolve(null);   // N has no epoch yet, so this arms no retry
};
M.openModal('P::m');            // arms the retry for (P::m, NEW)
await settle();
assert.equal(A.calls.length, 1);
assert.equal(globalThis.__timers.size, 1, 'M did not arm its retry');

M.openModal('P::n');            // its open fetch fails, but its epoch is null
await settle();
assert.equal(A.calls.length, 2, 'N did not issue its own open fetch');
assert.equal(globalThis.__timers.size, 1,
  'a failure with no epoch replaced M\'s retry owner');

// The first audit for N arrives at the same epoch M is waiting for. N owns no
// retry, so only M's (wrong-model) timer could suppress this fetch.
S.setMetrics({ 'P::n': { last_audit_epoch: NEW, last_audit_result: summary(NEW) } });
globalThis.__api = (url) => {
  if (url.includes('P%3A%3Am')) return Promise.resolve({ latest: full(OLD, 'old') });
  return Promise.resolve({ latest: full(NEW, 'n') });
};
M.updateModalIfNeeded('P::n');
await settle();
assert.equal(A.calls.length, 3,
  'the retry armed for P::m suppressed the P::n audit refetch at the same epoch');
assert.ok(info().includes('LAST AUDITS'), 'N never restored LAST AUDITS: ' + info());
assert.ok(info().includes('n/eval'), 'N did not paint the new record');
console.log('cross-model retry ownership ok');
""")


def test_a_failed_model_owns_the_same_epoch_update_not_the_other_model(tmp_path):
    """The combined S4-2/S4-3 shape: M's timer must not stand in for N's retry.

    N's open fetch fails at the same epoch, so N owns the retry. The live update
    at that epoch is gated by N's own owner (not by M's), and the timer that
    fires is N's: it fetches and paints N. On the release tree N never arms a
    retry, M's timer fires while N is open and does nothing, and N stays empty.
    """
    _write_modal_audit_runtime_harness(tmp_path)
    _per_model_api(tmp_path)
    _run_plain_node(tmp_path, _AUDIT_PRELUDE + r"""
const entryB = { id: 'P::n', provider: 'P', name: 'N', model_id: 'n' };
S.state._modelMap['P::n'] = entryB;
S.state.models = [entryB];
S.state.metrics['P::m'] = { last_audit_epoch: NEW, last_audit_result: summary(NEW) };
S.state.metrics['P::n'] = { last_audit_epoch: NEW, last_audit_result: summary(NEW) };

let nCalls = 0;
globalThis.__api = (url) => {
  if (url.includes('P%3A%3Am')) return Promise.resolve({ latest: full(OLD, 'old') });
  nCalls += 1;
  return Promise.resolve(null);            // N's open fetch fails at NEW
};
M.openModal('P::m');                       // arms M's lagging-record retry
await settle();
M.openModal('P::n');                       // N owns its own failed-fetch retry
await settle();
assert.equal(A.calls.length, 2);
assert.equal(globalThis.__timers.size, 1, 'N did not replace the owner with its own retry');

M.updateModalIfNeeded('P::n');             // same epoch: N's own owner gates it
await settle();
assert.equal(A.calls.length, 2, 'the live update bypassed the live retry owner');

// The route recovers; the timer that fires is N's and paints N's record.
globalThis.__api = (url) => {
  if (url.includes('P%3A%3Am')) return Promise.resolve({ latest: full(OLD, 'old') });
  return Promise.resolve({ latest: full(NEW, 'n') });
};
globalThis.__fireTimers(2000);
await settle();
assert.equal(A.calls.length, 3, 'the timer did not fetch the open model');
assert.ok(info().includes('LAST AUDITS'), 'N stayed empty after its retry: ' + info());
assert.ok(info().includes('n/eval'), 'the retry painted no N record');
console.log('same-epoch retry ownership ok');
""")


def test_the_retry_owner_is_one_record_with_both_keys():
    """The state and gate must name the model and the epoch, never epoch only."""
    modal = _read("modal.js")
    assert "let _auditRetry = null; // { modelId, epoch, timer, attempt } or null" in modal
    assert "if (_auditRetry && _auditRetry.modelId === modelId && _auditRetry.epoch === epoch) return;" in modal
    assert "if (_openModelKey === modelId\n        && state.metrics[modelId]?.last_audit_epoch === epoch) {" in modal
    assert "if (!data) { _armAuditRetry(modelId, targetEpoch, attempt); return; }" in modal


# ── S4-1: the publish gate and the one cursor predicate ─────────────────────

_HISTORY_SURFACES_PRELUDE = r"""
globalThis.__fetches = globalThis.__fetches || [];
// The window harness records resolves only; a failed refetch needs the reject
// path so the failure state is exercised, not just the pending state.
globalThis.fetch = (url) => new Promise((resolve, reject) => {
  globalThis.__fetches.push({ url, resolve, reject });
});
// The real history module over the real range owner; only the browser leaves
// are stubbed. `_HISTORY_WINDOW_PRELUDE` already created the history slots and
// the fetch recorder; add the two render surfaces and the sort headers.
for (const id of ['history-grid', 'history-accordion', 'modal', 'modal-scroll']) {
  if (!byId.has(id)) byId.set(id, {
    id, hidden: false, textContent: '', innerHTML: '', title: '',
    dataset: {}, style: { setProperty() {} }, isConnected: true,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    setAttribute() {}, removeAttribute() {}, addEventListener() {},
    querySelector: () => null, querySelectorAll: () => [],
  });
}
const headers = new Map();
for (const sort of ['time', 'ttft', 'tps', 'stalls', 'p99', 'batch', 'tail']) {
  const ind = { textContent: '' };
  const el = {
    dataset: { sort }, handlers: {}, attrs: {},
    addEventListener(type, fn) { el.handlers[type] = fn; },
    setAttribute(k, v) { el.attrs[k] = v; }, removeAttribute(k) { delete el.attrs[k]; },
    querySelector: (sel) => (sel === '.sort-ind' ? ind : null),
    querySelectorAll: () => [],
  };
  headers.set(sort, el);
}
document.querySelectorAll = (sel) =>
  (sel === '#history-grid th[data-sort]' ? [...headers.values()] : []);
const grid = () => byId.get('history-grid').innerHTML;
const note = () => byId.get('hist-empty-note');
const sortRow = (ts, id, tps) => ({ ts_epoch: ts, row_id: id, success: true, tps });
"""

_HISTORY_SORT_PRELUDE = _HISTORY_SURFACES_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [sortRow(1005, 15, 40), sortRow(1004, 14, 41)] });
await tick();
"""


def test_a_tab_switch_never_publishes_cached_rows_under_a_reset_sort(tmp_path):
    """S4-1: TPS rows under the Time header are the shipped-path P2."""
    _write_history_window_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + _HISTORY_SORT_PRELUDE + r"""
// Sort by TPS: the cached page is now ordered by TPS, not by time.
headers.get('tps').handlers.click();
let f = last();
assert.match(f.url, /sort=-tps/);
reply(f, { has_more: true, history: [sortRow(1004, 14, 9000), sortRow(1005, 15, 10)] });
await tick();
assert.ok(grid().includes('9000.0'), 'setup: the TPS page did not render');

// Leave and return: the tab switch resets the requested sort to time/desc.
H._setHistoryTab('health');
H._setHistoryTab('benchmark');
const pending = grid();
assert.match(pending, /Benchmark history/, 'the active tab caption did not paint');
assert.ok(!pending.includes('9000.0') && !pending.includes('9010.0'),
  'the TPS-ordered cache was published under the Time header: ' + pending);
assert.equal(H._syncHistoryOrder('benchmark'), true,
  'an incomplete page whose sort differs must be refetched');

// Hold the refetch. The table is its honest pending body: caption, Time
// descending, no rows, and no Load more the cursor cannot use.
const before = globalThis.__fetches.length;
H._fetchInitialHistory('P::m');
assert.equal(globalThis.__fetches.length, before + 1, 'the reset sort was not requested');
assert.match(last().url, /sort=-time/);
assert.ok(!grid().includes('9000.0'), 'the pending refetch resurrected the TPS rows');
assert.equal(H._loadMoreHTML('tr'), '',
  'a Load more was painted while the cursor still describes the previous sort');

// The refetch fails (503). The failure is honest: no stale rows, the error and
// Retry remain, and the dead Load more control is gone.
last().reject(new Error('history 503'));
await tick();
assert.match(note().innerHTML, /Could not load history\./,
  'the failed refetch lost its error: ' + note().innerHTML);
assert.match(note().innerHTML, /Retry/, 'the failed refetch lost its Retry control');
assert.ok(!grid().includes('9000.0'), 'the failed refetch kept the stale TPS rows');
assert.equal(H._loadMoreHTML('tr'), '',
  'the failed refetch painted a Load more the cursor cannot use');
const after = globalThis.__fetches.length;
H._loadMoreHistory();
assert.equal(globalThis.__fetches.length, after,
  'clicking the dead Load more issued a request');
console.log('tab switch publish gate ok');
""")


def test_a_live_prepend_during_a_held_refetch_does_not_publish_the_old_sort(tmp_path):
    """S4-1: the live path goes through the same publish point as the tab switch."""
    _write_history_window_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + _HISTORY_SORT_PRELUDE + r"""
headers.get('tps').handlers.click();
reply(last(), { has_more: true, history: [sortRow(1004, 14, 9000), sortRow(1005, 15, 10)] });
await tick();

H._setHistoryTab('health');
H._setHistoryTab('benchmark');
H._syncHistoryOrder('benchmark');
H._fetchInitialHistory('P::m');
const pending = last();
assert.ok(!grid().includes('9000.0'), 'setup: the held refetch published the old order');

// A live benchmark result arrives while the reset-sort first page is held. It
// is inserted into the TPS-ordered cache but must not be published under Time.
H.prependHistoryRecord({ ...sortRow(1006, 16, 9500), timestamp: new Date(1006 * 1000).toISOString() }, false, 150);
assert.ok(!grid().includes('9500.0'), 'the live row was published under the stale sort');
assert.ok(!grid().includes('9000.0'), 'the live prepend republished the TPS cache');
assert.equal(H._loadMoreHTML('tr'), '', 'the live prepend painted a dead Load more');

// The refetch owns the table and replaces the cache wholesale.
reply(pending, { has_more: true, history: [sortRow(1006, 16, 40), sortRow(1005, 15, 41)] });
await tick();
assert.ok(grid().includes('40.0'), 'the time-ordered first page did not land');
assert.ok(!grid().includes('9500.0'), 'the live TPS insertion survived the refetch');
console.log('live prepend publish gate ok');
""")


def test_a_complete_page_is_reordered_locally_instead_of_refetched(tmp_path):
    """The gate must not suppress a complete page `_syncHistoryOrder` re-sorts."""
    _write_history_window_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + _HISTORY_SORT_PRELUDE + r"""
headers.get('tps').handlers.click();
reply(last(), { has_more: false, history: [sortRow(1004, 14, 9000), sortRow(1005, 15, 10)] });
await tick();
assert.deepEqual(H.getBenchmarkHistory().map(r => r.ts_epoch), [1004, 1005]);

H._setHistoryTab('health');
H._setHistoryTab('benchmark');
const before = globalThis.__fetches.length;
assert.equal(H._syncHistoryOrder('benchmark'), false,
  'a complete page must be re-sorted, not refetched');
assert.equal(globalThis.__fetches.length, before, 'a complete page was refetched');
H._renderSortedData(false);
assert.deepEqual(H.getBenchmarkHistory().map(r => r.ts_epoch), [1005, 1004]);
assert.ok(grid().includes('Benchmark history'));
assert.ok(grid().includes('9000.0'), 'the locally re-sorted page was suppressed');
console.log('complete page local resort ok');
""")
