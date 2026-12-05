"""History-window contract: a cached page belongs to the window it was fetched under.

Regression coverage for F2: a range change used to refetch only the active tab,
so the other tab's cached rows and its load-more cursor (both from the previous
window) were rendered and paginated under the new label. These cases run the
real ``modal-history.js`` + ``modal-ranges.js`` + ``api.js`` with only their
browser leaves stubbed, so the range path, the tab-switch cache decision and the
pagination cursor are exercised as code rather than as string matches.
"""
import re
from pathlib import Path

from _frontend_harness import _BROWSER_STUB, _read, _run_plain_node

# The window-invalidation contract needs the REAL range owner: the finding is
# that a range change does not invalidate the other tab, and that decision lives
# in modal-ranges.js. Stubbing it (as _write_history_harness does for the
# pagination/cursor rules) would encode the expected invalidation in a second
# copy and could not catch a missing call in `_applyHistRange`.
_HISTORY_WINDOW_STUBS = {
    "state.mjs": """
export const state = {
  _backendDown: false, _apiFailStreak: 0,
  colorThresholds: { tiers: [], metrics: {} },
  metricLabels: {
    ttft: 'TTFT', tps: 'TPS', stall_count: 'Stalls',
    raw_p99_itl_ms: 'P99 ITL (raw)', chunk_token_ratio: 'Batching',
    effective_itl_tail_ratio: 'Tail ratio (eff.)', network_jitter_ms: 'Net jitter',
  },
  timeRanges: [
    { key: '1h', seconds: 3600 },
    { key: '7d', seconds: 604800 },
    { key: 'max', seconds: 0 },
  ],
  timeRangeDefaults: { chart: '7d', chart_mobile: '1h', history: '7d', history_mobile: '1h' },
  metrics: {}, _modelMap: {},
};
export const _etags = {};
export const LS = {
  TABLE_COLS: 'mw_table_cols',
  CHART_VIEW: 'mw_chart_view', CHART_RANGE: 'mw_chart_range',
  CHART_SINCE: 'mw_chart_since', CHART_UNTIL: 'mw_chart_until',
  HIST_RANGE: 'mw_hist_range', HIST_SINCE: 'mw_hist_since', HIST_UNTIL: 'mw_hist_until',
};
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
    "tooltips.mjs": """
export function registerTip() {}
export function registerTextTip() {}
export function clearTips() {}
""",
    "chart.mjs": """
export function _transformModalBuckets(b) { return b; }
export function _calculateBuckets() { return 10; }
export function initChart() {}
export function updateChartView() { return true; }
export function setChartPlaceholder() { return null; }
""",
}


def _write_history_window_harness(tmp_path: Path) -> None:
    """Real api.js + modal-history.js + modal-ranges.js + utils.js + format.js.

    Only the browser leaves are stubs, so a range change, a tab switch and a
    load-more run through the production decision owners end to end.
    """
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _HISTORY_WINDOW_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    # The helper surface stays production code: utils.js is a leaf with guarded
    # globals, and format.js owns the printed value/tier rules.
    (stubs / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    fmt = _read("format.js")
    fmt = fmt.replace("'./state.js'", "'./state.mjs'")
    fmt = fmt.replace("'./utils.js'", "'./utils.mjs'")
    (stubs / "format.mjs").write_text(fmt, encoding="utf-8")
    api = _read("api.js")
    api = api.replace("'./state.js'", "'./stubs/state.mjs'")
    api = api.replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "api.mjs").write_text(api, encoding="utf-8")
    ranges = _read("modal-ranges.js")
    for target in ("state", "utils", "chart", "format"):
        ranges = ranges.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    # The chart fetcher is the shared api.js instance, not a stub: the history
    # fetch recorder in the test sees both modules through the same module.
    ranges = ranges.replace("'./api.js'", "'./api.mjs'")
    ranges = ranges.replace("'./datepicker.js'", "'./datepicker.mjs'")
    (tmp_path / "modal-ranges.mjs").write_text(ranges, encoding="utf-8")
    picker = _read("datepicker.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "datepicker.mjs").write_text(picker, encoding="utf-8")
    history = _read("modal-history.js")
    for target in ("state", "utils", "format", "tooltips"):
        history = history.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    history = history.replace("'./api.js'", "'./api.mjs'")
    history = history.replace("'./modal-ranges.js'", "'./modal-ranges.mjs'")
    history = history.replace("'./history-rows.js'", "'./history-rows.mjs'")
    (tmp_path / "history-rows.mjs").write_text(_read("history-rows.js"), encoding="utf-8")
    (tmp_path / "modal-history.mjs").write_text(history, encoding="utf-8")


# ── F2: a history window is a filter over BOTH cached tabs ──────────────────
# Regression: `_applyHistRange` refetched only the active tab. The other tab's
# cached rows and its load-more cursor belonged to the previous window yet
# `_syncHistoryOrder` compared only the sort, so a tab switch painted rows the
# user had filtered out and then paginated them with the new bounds.

_HISTORY_WINDOW_PRELUDE = r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve) => globalThis.__fetches.push({ url, resolve }));
const tick = () => new Promise((r) => setImmediate(r));
const byId = new Map();
const slot = (id) => {
  if (!byId.has(id)) byId.set(id, { id, hidden: true, textContent: '', innerHTML: '', title: '', querySelector: () => null });
  return byId.get(id);
};
for (const id of ['hist-range-label', 'hist-window-notice', 'hist-empty-note']) slot(id);
document.getElementById = (id) => byId.get(id) ?? null;
const H = await import('./modal-history.mjs');
const R = await import('./modal-ranges.mjs');
R.setHistFetchFn(H._fetchInitialHistory);
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const params = (f) => new URL(f.url, 'https://example.test').searchParams;
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });
const bench = () => H.getBenchmarkHistory().map((r) => r.ts_epoch);
const health = () => (H.getHealthTableRows() || []).map((r) => r.ts_epoch);
const calls = () => globalThis.__fetches.map((f) => {
  const p = params(f);
  return { type: p.get('test_type'), since: p.get('since'), until: p.get('until'), before: p.get('before') };
});
// modal.js's tab handler, in behaviour: reset the sort, then let the history
// owner decide whether the cached payload is usable. A miss fetches; a hit
// re-renders without a request.
const openTab = (tab) => {
  H._setHistoryTab(tab);
  const rows = tab === 'health' ? H.getHealthTableRows() : H.getBenchmarkHistory();
  if (rows == null || rows.length === 0 || H._syncHistoryOrder(tab)) H._fetchInitialHistory('P::m');
};
"""


def _window_source_contract() -> None:
    """The tab switch must keep asking the history owner, not the label."""
    modal = _read("modal.js")
    history = _read("modal-history.js")
    ranges = _read("modal-ranges.js")
    assert "getBenchmarkHistory().length === 0 || _syncHistoryOrder('benchmark')" in modal
    assert "getHealthTableRows() === null || getHealthTableRows().length === 0 || _syncHistoryOrder('health')" in modal
    assert "export function histWindowTag(since = _histSince, until = _histUntil)" in ranges
    assert "setHistWindowResetFn" in ranges
    # One invalidation in the range path, covering every cached page.
    for block in ("_applyHistRange", "_applyCustomRange"):
        body = re.search(rf"export function {block}\(.*?\n\}}", ranges, re.S).group(0)
        assert "_resetHistoryWindow();" in body, f"{block} no longer invalidates the cached pages"
    assert history.count("setHistWindowResetFn(_resetHistoryWindow);") == 1


def test_history_window_has_one_tag_and_one_invalidation_owner():
    _window_source_contract()


def test_history_range_change_invalidates_both_tabs_and_paginates_the_new_window(tmp_path):
    _write_history_window_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + r"""
H.setOpenModelKey('P::m');

// 1h benchmark page, paged once (has_more true), and the health tab cached too.
R._applyHistRange('1h');
const oneHour = String(R.getHistSince());
let f = last();
assert.equal(params(f).get('test_type'), 'benchmark');
assert.equal(params(f).get('since'), oneHour);
reply(f, { has_more: true, history: [{ ts_epoch: 1005, row_id: 15, success: true }, { ts_epoch: 1002, row_id: 12, success: true }] });
await tick();
openTab('health');
f = last();
assert.equal(params(f).get('test_type'), 'health');
assert.equal(params(f).get('since'), oneHour);
reply(f, { has_more: true, history: [{ ts_epoch: 1005, row_id: 15, success: true }] });
await tick();
assert.deepEqual(health(), [1005]);

// A tab switch inside one window is a cache hit: no request, cached rows.
openTab('benchmark');
let queued = globalThis.__fetches.length;
assert.deepEqual(bench(), [1005, 1002], 'the 1h benchmark page was not reused');
assert.equal(globalThis.__fetches.length, queued, 'a same-window tab switch issued a request');

// The user changes the window while Benchmark is active.
R._applyHistRange('7d');
const sevenDays = String(R.getHistSince());
assert.notEqual(sevenDays, oneHour);
assert.equal(params(last()).get('since'), sevenDays, 'the active tab was not refetched');
assert.equal(calls().filter((c) => c.since === sevenDays).length, 1, 'one fetch per range change');
assert.equal(H.getHealthTableRows(), null, 'the other tab kept rows from the previous window');
reply(last(), { has_more: true, history: [{ ts_epoch: 2005, row_id: 25, success: true }, { ts_epoch: 2002, row_id: 22, success: true }] });
await tick();
assert.deepEqual(bench(), [2005, 2002]);

// Health was cached for 1h: the switch must FETCH the 7d window, never render
// the 1h rows under the new label.
queued = globalThis.__fetches.length;
openTab('health');
assert.equal(globalThis.__fetches.length, queued + 1, 'the stale health cache was rendered, not refetched');
f = last();
assert.equal(params(f).get('test_type'), 'health');
assert.equal(params(f).get('since'), sevenDays, 'health fetched a window other than the selected one');
assert.equal(params(f).get('before'), null, 'a tab switch must start at the newest page');
assert.deepEqual(health(), [], 'rows from the previous window were rendered');
H._loadMoreHistory();
assert.equal(globalThis.__fetches.length, queued + 1, "load more fired from the previous window's cursor");
reply(f, { has_more: true, history: [{ ts_epoch: 2005, row_id: 25, success: true }] });
await tick();
assert.deepEqual(health(), [2005], 'health rendered a row from the previous window');

// Back to Benchmark: its 7d page is current, so it is reused without a request.
openTab('benchmark');
assert.equal(globalThis.__fetches.length, queued + 1, 'the current benchmark page was refetched');
assert.deepEqual(bench(), [2005, 2002]);

// Load more continues the 7d page with the 7d bounds.
H._loadMoreHistory();
f = last();
assert.equal(globalThis.__fetches.length, queued + 2, 'load more did not fire for the new window');
assert.equal(params(f).get('before'), '2002', 'the cursor came from the previous window');
assert.equal(params(f).get('since'), sevenDays);
reply(f, { has_more: false, history: [{ ts_epoch: 2001, row_id: 21, success: true }] });
await tick();
assert.deepEqual(bench(), [2005, 2002, 2001]);

// The same invariant in the other direction: a range change while Health is
// active must invalidate the cached benchmark page.
openTab('health');
queued = globalThis.__fetches.length;
assert.equal(globalThis.__fetches.length, queued, 'the current health page was refetched');
R._applyHistRange('1h');
const oneHourAgain = String(R.getHistSince());
assert.equal(params(last()).get('since'), oneHourAgain);
assert.equal(H.getBenchmarkHistory().length, 0, 'the cached benchmark page survived the window change');
reply(last(), { has_more: true, history: [{ ts_epoch: 1005, row_id: 15, success: true }] });
await tick();
openTab('benchmark');
f = last();
assert.equal(params(f).get('test_type'), 'benchmark');
assert.equal(params(f).get('since'), oneHourAgain, 'the cached 7d page was painted under the 1h label');
assert.deepEqual(bench(), [], 'the previous window was still rendered');
reply(f, { has_more: true, history: [{ ts_epoch: 1005, row_id: 15, success: true }] });
await tick();
assert.deepEqual(bench(), [1005]);
H._loadMoreHistory();
f = last();
assert.equal(params(f).get('before'), '1005', "load more used the previous window's cursor");
assert.equal(params(f).get('since'), oneHourAgain);
console.log('history window invalidation ok');
""")


def test_history_tab_switch_without_a_range_change_reuses_the_cache(tmp_path):
    """The invalidation must not turn every tab switch into a request."""
    _write_history_window_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
const since = String(R.getHistSince());
reply(last(), { has_more: true, history: [{ ts_epoch: 2005, row_id: 25, success: true }] });
await tick();
openTab('health');
reply(last(), { has_more: true, history: [{ ts_epoch: 2004, row_id: 24, success: true }] });
await tick();
const queued = globalThis.__fetches.length;

openTab('benchmark');
openTab('health');
openTab('benchmark');
assert.equal(globalThis.__fetches.length, queued, 'a same-window tab switch issued a request');
assert.equal(globalThis.__fetches.filter((x) => params(x).get('since') === since).length, 2,
  'both windows were fetched exactly once');
assert.deepEqual(bench(), [2005]);
assert.deepEqual(health(), [2004]);
console.log('same-window tab cache ok');
""")


def test_history_load_more_after_a_range_change_uses_the_new_windows_cursor(tmp_path):
    _write_history_window_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('1h');
const oneHour = String(R.getHistSince());
reply(last(), { has_more: true, history: [{ ts_epoch: 1005, row_id: 15, success: true }, { ts_epoch: 1002, row_id: 12, success: true }] });
await tick();
assert.deepEqual(bench(), [1005, 1002]);

// The window changes before any new page is fetched: the old rows and their
// cursor must be gone, not merely hidden behind a pending request.
R._applyHistRange('7d');
const sevenDays = String(R.getHistSince());
assert.deepEqual(bench(), [], 'the previous window was still rendered');
assert.equal(H._loadMoreHTML('tr'), '', 'pagination survived the window change');
const queued = globalThis.__fetches.length;
H._loadMoreHistory();
assert.equal(globalThis.__fetches.length, queued, 'load more fired with no page for the new window');
reply(last(), { has_more: true, history: [{ ts_epoch: 2005, row_id: 25, success: true }, { ts_epoch: 2002, row_id: 22, success: true }] });
await tick();

H._loadMoreHistory();
const f = last();
const p = params(f);
assert.equal(p.get('before'), '2002', "the 1h page's cursor was reused");
assert.equal(p.get('before_id'), '22');
assert.equal(p.get('since'), sevenDays);
assert.notEqual(p.get('since'), oneHour);
reply(f, { has_more: false, history: [{ ts_epoch: 2001, row_id: 21, success: true }] });
await tick();
assert.deepEqual(bench(), [2005, 2002, 2001]);
console.log('new-window cursor ok');
""")


def test_history_empty_window_notice_survives_the_window_invalidation(tmp_path):
    """The invalidation must keep the "Earlier records exist" notice, not turn
    an old model's bounded window into a silent empty table."""
    _write_history_window_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + r"""
const S = await import('./stubs/state.mjs');
S.state.metrics['P::m'] = { data_start_epoch: 900 };
H.setOpenModelKey('P::m');
R._applyHistRange('1h');
reply(last(), { has_more: false, history: [] });
await tick();
const notice = byId.get('hist-window-notice');
assert.equal(notice.hidden, false, 'the empty window hid the earlier-records notice');
assert.ok(notice.innerHTML.includes('Earlier records exist outside this window.'), notice.innerHTML);
assert.equal(byId.get('hist-empty-note').hidden, true, 'the empty table note contradicted the notice');

// The notice is derived from the selected window, so a wider one clears it.
R._applyHistRange('max');
reply(last(), { has_more: false, history: [] });
await tick();
assert.equal(notice.hidden, true, 'All time still claimed earlier records exist');
console.log('empty window notice ok');
""")
