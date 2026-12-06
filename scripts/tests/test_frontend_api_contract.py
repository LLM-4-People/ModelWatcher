"""Frontend/backend protocol guards: config, chart ranges, and history queries.

Every assertion protects a request or response contract: ``/api/config`` must
ship resolved time-range defaults, the client must not hardcode range keys, a
stale range response must not repaint the selected view, and history pagination
must keep its bounds and composite cursor.
"""
import json
import re

from _frontend_harness import (
    _BROWSER_STUB,
    _read,
    _run_node,
    _run_plain_node,
    _write_history_harness,
    brace_body,
)


def test_modal_default_ranges_come_from_config(tmp_path):
    """Regression: DEFAULT_CHART_RANGE/DEFAULT_HIST_RANGE were JS literals
    ('7d'/'24h' and '3d'/'4h'), so a reconfigured time_ranges list could name a
    key that does not exist."""
    for name in ("modal.js", "modal-ranges.js"):
        src = _read(name)
        for literal in ("'24h'", "'7d'", "'4h'", "'3d'"):
            assert literal not in src, f"{name} still hardcodes the range key {literal}"
        assert "DEFAULT_CHART_RANGE" not in src
        assert "DEFAULT_HIST_RANGE" not in src
    ranges = _read("modal-ranges.js")
    assert "export function defaultRangeKeys()" in ranges
    assert "state.timeRangeDefaults" in ranges
    modal = _read("modal.js")
    assert "defaultRangeKeys()" in modal
    assert "initRangeStateForOpen(rangeKey, ranges, isHistoryEligible, defaultHistRange)" in modal
    assert "state.timeRangeDefaults = cfg.time_range_defaults;" in _read("state.js")

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
window.innerWidth = 1280;
assert.deepEqual(R.defaultRangeKeys(), { chart: '7d', history: '7d' });
window.innerWidth = 390;
assert.deepEqual(R.defaultRangeKeys(), { chart: '1h', history: '1h' });
console.log('default ranges ok');
""")


def _fake_request():
    """Minimal Request for the pure handlers: `headers.getlist` is what the
    conditional-GET owner reads (Starlette's Headers has it, a dict does not)."""
    from types import SimpleNamespace

    headers = {"if-none-match": []}
    return SimpleNamespace(headers=SimpleNamespace(
        get=lambda name, default=None: headers.get(name.lower(), default),
        getlist=lambda name: headers.get(name.lower(), []),
    ))


def test_api_config_ships_resolved_time_range_defaults():
    """One resolver output names each initial range; every slot must exist."""
    from backend import routes
    from backend.config import reload_config

    reload_config()
    routes._config_cache["expires"] = 0
    cfg = json.loads(routes.get_config(_fake_request()).body)
    defaults = cfg["time_range_defaults"]
    assert set(defaults) == {"chart", "chart_mobile", "history", "history_mobile"}
    keys = [entry["key"] for entry in cfg["time_ranges"]]
    for slot, key in defaults.items():
        assert key in keys, f"{slot} default {key!r} is not a configured range"
    assert defaults == {
        "chart": "7d", "chart_mobile": "24h",
        "history": "3d", "history_mobile": "4h",
    }
    flags = {"default_chart", "default_chart_mobile", "default_history", "default_history_mobile"}
    for entry in cfg["time_ranges"]:
        assert not flags & set(entry), f"resolved flags leaked into the range entry: {entry}"


def test_card_views_exclude_the_health_view():
    """Card buckets are benchmark-only; a Health pill plotted benchmark TTFT."""
    chart = _read("chart.js")
    card_block = re.search(r"export const CARD_VIEWS = \[(.*?)\];", chart, re.S).group(1)
    assert "health" not in card_block
    assert "speed" in card_block
    modal_block = re.search(r"export const CHART_VIEWS = \[(.*?)\];", chart, re.S).group(1)
    assert "health" in modal_block


def test_a_range_change_invalidates_both_bucket_caches(tmp_path):
    """F12-4: a range change on the Health view left the benchmark buckets.

    `_fetchForRange` cleared `_healthBuckets` for every fetch but nothing cleared
    the benchmark list (`_modalBuckets` in modal.js, written only through
    setModalBucketsFn and cleared only on open/close). The view pill treats a
    non-empty list as current, so after `Health -> 7d -> Speed` the chart painted
    the old 1h benchmark series under the 7d pill and issued no request. Both
    caches are now invalidated by the one range owner, in both directions, and a
    same-window view switch still reuses them.
    """
    ranges = _read("modal-ranges.js")
    fetch_block = brace_body(ranges, ranges.index("export function _fetchForRange("))
    assert "_healthBuckets = null;" in fetch_block
    assert "_modalBucketsFn([]);" in fetch_block, (
        "the range owner does not invalidate the benchmark bucket cache"
    )

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const CH = await import('./stubs/chart.mjs');
const S = await import('./stubs/state.mjs');
const reply = (i, buckets) => pending[i].resolve({ buckets });
const all = () => true;
let modalBuckets = [];
R.setModalBucketsFn(b => { modalBuckets = b; });
R.setOpenModelKey('P::m');

// Open on Speed: the 1h benchmark series is fetched and cached by modal.js.
localStorage.setItem('mw_chart_view', 'speed');
R.initRangeStateForOpen('1h', S.state.timeRanges, all, '7d');
R._fetchForRange('P::m', '1h');
reply(0, [{ ts: 100, count: 1 }, { ts: 200, count: 1 }]);
await tick(); await tick();
assert.deepEqual(modalBuckets, [{ ts: 100, count: 1 }, { ts: 200, count: 1 }]);

// Switch to Health (modal.js writes the view first, then fetches because the
// health cache is empty), and change the range FROM the Health view.
localStorage.setItem('mw_chart_view', 'health');
R._fetchHealthForRange('P::m', 1000);
reply(1, [{ ts: 100, count: 1 }, { ts: 300, count: 1 }]);
await tick(); await tick();

// Same-window view switch still reuses the cache: reading the health buckets
// for the window they were fetched under issues no request.
const beforeReuse = pending.length;
assert.deepEqual(R.getHealthBuckets(), [{ ts: 100, count: 1 }, { ts: 300, count: 1 }]);
assert.equal(pending.length, beforeReuse, 'reading the cached health buckets issued a request');

R._applyChartRange('7d');
const rangeSeq = pending.length;
assert.equal(pending[rangeSeq - 1].args[5], 'health', 'the range change left the selected view');
assert.deepEqual(modalBuckets, [], 'the old window benchmark buckets survived the range change');
reply(rangeSeq - 1, [{ ts: 900, count: 1 }, { ts: 950, count: 1 }]);
await tick(); await tick();

// Back to Speed: modal.js fetches because the benchmark list is empty, and the
// request carries the NEW window, not the one the discarded buckets came from.
const before = pending.length;
if (modalBuckets.length) {
  CH.updateChartView('modal-chart', modalBuckets, true, 'speed', 'P::m');
} else {
  localStorage.setItem('mw_chart_view', 'speed');
  R._fetchForRange('P::m', R.getTimeRange());
}
assert.equal(pending.length, before + 1, 'the speed view reused a bucket list from the old window');
const req = pending[before].args;
assert.equal(req[5], 'speed', 'the benchmark refetch did not ask for the speed view');
// The window is recomputed per fetch (`Date.now()`), so compare the range it
// resolves to rather than a float captured a moment earlier.
const sevenDays = S.state.timeRanges.find(r => r.key === '7d').seconds;
assert.ok(Math.abs(req[1] - (Date.now() / 1000 - sevenDays)) < 5,
  'the benchmark refetch did not carry the 7d window: ' + req[1]);
assert.ok(req[1] > 1000, 'the benchmark refetch kept the old window start: ' + req[1]);
reply(before, [{ ts: 900, count: 1 }, { ts: 940, count: 1 }]);
await tick(); await tick();
assert.deepEqual(globalThis.__chart.datasets, [{ ts: 900, count: 1 }, { ts: 940, count: 1 }]);
assert.equal(R.getTimeRange(), '7d');

// The inverse: a range change made on a benchmark view invalidates the health
// cache too, so switching to Health refetches instead of repainting it.
localStorage.setItem('mw_chart_view', 'speed');
R._applyChartRange('1h');
reply(pending.length - 1, [{ ts: 10, count: 1 }, { ts: 20, count: 1 }]);
await tick(); await tick();
assert.equal(R.getHealthBuckets(), null, 'the health buckets survived a benchmark range change');
localStorage.setItem('mw_chart_view', 'health');
if (R.getHealthBuckets() === null) R._fetchHealthForRange('P::m', R.getChartSince());
const healthReq = pending[pending.length - 1];
assert.equal(healthReq.args[4], 'health', 'the health refetch asked for another test type');
const oneHour = S.state.timeRanges.find(r => r.key === '1h').seconds;
assert.ok(Math.abs(healthReq.args[1] - (Date.now() / 1000 - oneHour)) < 5,
  'the health refetch did not carry the 1h window: ' + healthReq.args[1]);
reply(pending.length - 1, [{ ts: 10, count: 1 }, { ts: 30, count: 1 }]);
await tick(); await tick();
assert.equal(globalThis.__chart._view, 'health');
console.log('range/view bucket caches ok');
""")


def test_stale_range_response_cannot_repaint_the_selected_view(tmp_path):
    """Regression: a speed fetch in flight repainted the health chart and left
    the Health pill highlighted with TPS/TTFT datasets."""
    ranges = _read("modal-ranges.js")
    assert "export function beginFetch()" in ranges
    assert ranges.count("const seq = beginFetch();") == 2
    assert "export function isFetchCurrent(seq, view)" in ranges
    assert "!isFetchCurrent(seq, requestedView)" in ranges
    assert "!isFetchCurrent(seq, 'health')" in ranges
    assert "curView" not in ranges and "targetView" not in ranges
    reset_block = re.search(r"export function resetRangeState\(\) \{(.*?)\n\}", ranges, re.S).group(1)
    assert "_fetchSeq = " not in reset_block, "_fetchSeq must never be reset"

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
R.setOpenModelKey('Prov::m');
localStorage.setItem('mw_chart_view', 'speed');
R._fetchForRange('Prov::m', '7d', 'speed');
localStorage.setItem('mw_chart_view', 'health');
R._fetchHealthForRange('Prov::m', null);
assert.equal(pending.length, 2, 'both fetches should be in flight');
pending[1].resolve({ buckets: [{ key: 'ttft-health' }, { key: 'failure' }, { key: 'degraded' }] });
await tick();
assert.equal(globalThis.__chart._view, 'health');
const health = [...globalThis.__chart.datasets];
pending[0].resolve({ buckets: [{ key: 'tps' }, { key: 'ttft' }] });
await tick();
assert.equal(globalThis.__chart._view, 'health', 'stale speed response repainted the chart');
assert.deepEqual(globalThis.__chart.datasets, health, 'stale datasets replaced the health view');
assert.ok(PILLS.every(p => !p.classList.contains('loading')), 'a settled fetch left a pill loading');
console.log('stale view ok');
""")


def test_max_history_range_is_not_pinned_to_the_data_extent(tmp_path):
    """Regression: the oldest returned row was written into `_histSince` (and
    persisted), so "Max" became a bounded query after the first render."""
    ranges = _read("modal-ranges.js")
    assert "_histDataStart = earliest;" in ranges
    assert "_histSince = earliest" not in ranges
    assert "_lsSetOrRemove('mw_hist_since', _histSince);\n      }" not in ranges.replace("  ", "")

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
R.setOpenModelKey('m');
assert.equal(R.getHistSince(), null);
R._updateHistRangeLabel([{ ts_epoch: 991 }, { ts_epoch: 1200 }]);
assert.equal(R.getHistSince(), null, 'data extent leaked into the range filter');
assert.equal(localStorage.getItem('mw_hist_since'), null, 'the extent was persisted');
// No range was selected yet (this open did not resolve one), so the label must
// not claim an All-time window; it says there is no selectable range.
assert.equal(LABEL.textContent, R.NO_RANGE_TEXT, LABEL.textContent);
assert.equal(R.getHistSince(), null, 'the next request would carry a since');
R._applyHistRange('7d');
assert.ok(R.getHistSince() > 0, 'a bounded range must set since');
R._applyHistRange('max');
assert.equal(R.getHistSince(), null, 're-selecting Max must clear the filter');
assert.equal(LABEL.textContent, 'All time', LABEL.textContent);
assert.equal(localStorage.getItem('mw_hist_since'), null);
console.log('history extent ok');
""")


def test_range_loading_clears_when_a_fetch_is_superseded(tmp_path):
    """Regression: the superseding fetch bumped the sequence and returned early
    while the backend was down, so no exit path cleared the loading class."""
    ranges = _read("modal-ranges.js")
    assert "isRangeLoading" not in ranges, "a test-only loading helper is back"
    assert "function _syncRangeLoading()" in ranges

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
R.setOpenModelKey('m');
localStorage.setItem('mw_chart_view', 'speed');
R._fetchForRange('m', '7d', 'speed');
R._fetchForRange('m', '1h', 'speed');
assert.equal(pending.length, 2);
assert.ok(PILLS.every(p => p.classList.contains('loading')), 'an in-flight fetch is not visible on the range pills');
pending[1].reject(new Error('backend down'));
await tick();
assert.ok(PILLS.every(p => p.classList.contains('loading')), 'the remaining fetch lost its visible loading state');
pending[0].resolve({ buckets: [] });
await tick();
assert.ok(PILLS.every(p => !p.classList.contains('loading')), 'a pill kept the loading class');
console.log('loading ok');
""")


def test_history_load_more_sends_the_live_range_and_trusts_server_has_more(tmp_path):
    """(a) the page URL carries the active range, (b) `_hasMore` comes only from
    the response, (c) appending a page does not change the next page's bounds."""
    source = _read("modal-history.js")
    assignments = re.findall(r"_(?:hasMoreBenchmark|hasMoreHealth)\s*=\s*([^;]+);", source)
    assert assignments
    for expr in assignments:
        assert expr.strip() in {"false", "data.has_more || false"}, expr
    assert "if (!nonDefaultSort && getHistSince() != null)" not in source
    load_more = re.search(r"export function _loadMoreHistory\(\) \{.*?\n\}", source, re.S).group(0)
    # The page carries the live window once, and the cursor tag is compared
    # against that same captured pair (a second read could drift from it).
    assert "const since = getHistSince();" in load_more
    assert "const until = getHistUntil();" in load_more
    assert "fetchHistory(modelId, before, HISTORY_PAGE_SIZE, testType, since, until, null, beforeId)" in load_more
    assert ", null, null, null)" not in load_more

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve) => globalThis.__fetches.push({ url, resolve }));
const tick = () => new Promise((r) => setImmediate(r));
const H = await import('./modal-history.mjs');
const R = await import('./stubs/modal-ranges.mjs');
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const params = (f) => new URL(f.url, 'https://example.test').searchParams;
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });
const rows = (...ts) => ts.map((t) => ({ ts_epoch: t, success: true }));
const sent = () => H.getBenchmarkHistory().map((r) => r.ts_epoch);

H.setOpenModelKey('P::m');
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
let f = last();
assert.equal(params(f).get('model'), 'P::m');
assert.equal(params(f).get('type'), 'history');
assert.equal(params(f).get('test_type'), 'benchmark');
assert.equal(params(f).get('since'), '1000', 'initial fetch lost since');
assert.equal(params(f).get('until'), null);
reply(f, { has_more: true, history: rows(1005, 1004) });
await tick();
assert.ok(H._loadMoreHTML('tr').includes('Load more'), 'server has_more=true must show pagination');

H._loadMoreHistory();
f = last();
assert.equal(params(f).get('before'), '1004', 'cursor must be the oldest loaded row');
assert.equal(params(f).get('since'), '1000', 'load-more URL dropped the selected since');
assert.equal(params(f).get('until'), null);
reply(f, { has_more: true, history: rows(1003, 1002) });
await tick();
assert.deepEqual(sent(), [1005, 1004, 1003, 1002]);

H._loadMoreHistory();
f = last();
assert.equal(params(f).get('before'), '1002', 'cursor did not follow the appended page');
assert.equal(params(f).get('since'), '1000', 'appending changed the next page range');
reply(f, { has_more: false, history: rows(1001) });
await tick();
assert.deepEqual(sent(), [1005, 1004, 1003, 1002, 1001], 'partially filled last page');
assert.equal(H._loadMoreHTML('tr'), '', 'a partial page with has_more=false must end pagination');
let settled = globalThis.__fetches.length;
H._loadMoreHistory();
assert.equal(globalThis.__fetches.length, settled, 'paginated past the range end');

// A range with exactly one page must not offer Load more even though since is set.
R.__setRange(1004, null);
H._fetchInitialHistory('P::m');
f = last();
assert.equal(params(f).get('since'), '1004');
reply(f, { has_more: false, history: rows(1005, 1004) });
await tick();
assert.equal(H._loadMoreHTML('tr'), '', 'server has_more=false must clear a previously true value');

// until set with no since: both pages keep until and keep sending no since.
R.__setRange(null, 1004);
H._fetchInitialHistory('P::m');
f = last();
assert.equal(params(f).get('since'), null);
assert.equal(params(f).get('until'), '1004');
reply(f, { has_more: true, history: rows(1004, 1003) });
await tick();
H._loadMoreHistory();
f = last();
assert.equal(params(f).get('since'), null);
assert.equal(params(f).get('until'), '1004', 'load-more dropped until');
reply(f, { has_more: false, history: rows(1002) });
await tick();
assert.deepEqual(sent(), [1004, 1003, 1002]);

// Range switch while a page is in flight: the sequence guard drops the stale page.
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
reply(last(), { has_more: true, history: rows(1005, 1004) });
await tick();
H._loadMoreHistory();
const stale = last();
R.__setRange(1004, null);
H._fetchInitialHistory('P::m');
const fresh = last();
reply(stale, { has_more: true, history: rows(1003, 1002) });
await tick();
// The window change drops both tabs' rows before the new page lands, so the
// only acceptable state here is empty — never the previous window's rows.
assert.deepEqual(sent(), [], 'a range change kept rendering the previous window\'s rows');
assert.equal(H._loadMoreHTML('tr'), '', 'a stale page re-enabled pagination');
reply(fresh, { has_more: false, history: rows(1005, 1004) });
await tick();
assert.deepEqual(sent(), [1005, 1004], 'the new range was not applied');
assert.equal(H._loadMoreHTML('tr'), '');
console.log('history pagination ok');
""")


def test_history_pagination_stays_inside_the_selected_range(fresh_db):
    """Regression proof against the real response builder.

    With rows 900..1005, `since=1004` is one exhausted page. The old client sent
    page 2 with `since=None` and got rows 1003/1002 (outside the range); keeping
    the bounds returns an empty page with has_more=false.
    """
    from backend.config import reload_config
    from backend.metrics import make_cache_entry
    from backend.state import model_cache
    from backend.stats import build_history_response

    reload_config()
    key = "Range::history"
    model_cache[key] = make_cache_entry()
    try:
        for ts in range(900, 1006):
            fresh_db.insert_result(key, {
                "ts_epoch": float(ts),
                "timestamp": f"2026-01-01T00:{ts // 60:02d}:{ts % 60:02d}Z",
                "test_type": "benchmark",
                "available": True,
                "success": True,
                "degraded": False,
                "tps": float(ts),
                "ttft_ms": 100.0,
            })
        fresh_db.commit()

        def page(before, since, until=None, limit=2):
            body = build_history_response(key, before, limit, "benchmark", since, until)
            assert isinstance(body, dict), body
            return [int(r["ts_epoch"]) for r in body["history"]], body["has_more"]

        def walk(since, until=None, limit=2):
            pages, before = [], None
            while True:
                rows, more = page(before, since, until, limit)
                pages.append(rows)
                if not more:
                    return pages
                assert rows, "has_more with an empty page"
                before = rows[-1]
                assert len(pages) < 200, "pagination never terminated"

        # Exactly one page, exhausted.
        assert page(None, 1004) == ([1005, 1004], False)

        # What the old client asked for: the range is dropped and page 2 escapes.
        escaped, escaped_more = page(1004, None)
        assert escaped[:2] == [1003, 1002] and escaped_more is True

        # The fixed request keeps the range: there is nothing left.
        assert page(1004, 1004) == ([], False)

        # Partially filled last page (5 rows in pages of 2).
        assert walk(1001) == [[1005, 1004], [1003, 1002], [1001]]

        # until set but since null: the walk starts at until and stops at 900.
        pages = walk(None, 1004)
        flat = [ts for p in pages for ts in p]
        assert flat[0] == 1004 and flat[-1] == 900
        assert 1005 not in flat
        assert all(ts <= 1004 for ts in flat)
    finally:
        model_cache.pop(key, None)


def test_a_failed_load_more_page_is_visible_and_retries_the_same_cursor(tmp_path):
    """Regression: `_loadMoreHistory`'s catch only logged, so a rejected next
    page left the rows and cursor in place but showed no error and no way to
    retry. The Retry must re-request the same (before, before_id), never replace
    the loaded pages with a fresh first page."""
    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve, reject) => {
  globalThis.__fetches.push({ url, resolve, reject });
});
const tick = () => new Promise((r) => setImmediate(r));
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const params = (f) => new URL(f.url, 'https://example.test').searchParams;
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });
let retryHandler = null;
document.querySelectorAll = (sel) => {
  if (sel === '.load-more-btn') {
    return [{ addEventListener: (type, handler) => { if (type === 'click') retryHandler = handler; } }];
  }
  return [];
};
document.querySelector = () => null;

const H = await import('./modal-history.mjs');
const R = await import('./stubs/modal-ranges.mjs');
const rows = [
  { ts_epoch: 1005, row_id: 15, success: true },
  { ts_epoch: 1004, row_id: 14, success: true },
];
H.setOpenModelKey('P::m');
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
let f = last();
assert.equal(params(f).get('before'), null);
reply(f, { has_more: true, history: rows });
await tick();
assert.deepEqual(H.getBenchmarkHistory().map((r) => r.ts_epoch), [1005, 1004]);

// Page 2 rejects: the rows and cursor survive, and the failure is visible.
H._loadMoreHistory();
f = last();
assert.equal(params(f).get('before'), '1004');
assert.equal(params(f).get('before_id'), '14');
f.reject(new Error('network down'));
await tick();
assert.deepEqual(H.getBenchmarkHistory().map((r) => r.ts_epoch), [1005, 1004],
  'a failed page dropped the loaded rows');
const failedHtml = H._loadMoreHTML('tr');
assert.ok(failedHtml.includes('Could not load more.'), 'the failure is silent: ' + failedHtml);
assert.ok(failedHtml.includes('Retry'), 'the failure has no Retry control: ' + failedHtml);

// The Retry is the same load-more owner: one request, same cursor, no first page.
const sent = globalThis.__fetches.length;
assert.ok(retryHandler, 'the Retry control has no click handler');
retryHandler();
assert.equal(globalThis.__fetches.length, sent + 1, 'Retry did not send exactly one request');
f = last();
assert.equal(params(f).get('before'), '1004', 'Retry changed the cursor');
assert.equal(params(f).get('before_id'), '14', 'Retry dropped the row-id cursor');
assert.equal(params(f).get('limit'), '50');
reply(f, { has_more: false, history: [{ ts_epoch: 1003, row_id: 13, success: true }] });
await tick();
assert.deepEqual(H.getBenchmarkHistory().map((r) => r.ts_epoch), [1005, 1004, 1003],
  'a successful retry did not append the page');
assert.ok(!H._loadMoreHTML('tr').includes('Could not load more.'),
  'a successful retry left the failure note visible');
console.log('load more failure ok');
""")


def test_a_failed_load_more_page_does_not_rearm_the_intersection_observer(tmp_path):
    """ND-1: the failure render must not restart automatic pagination.

    A browser delivers an initial `isIntersecting:true` entry to a newly
    observed sentinel. `_loadMoreDidFail` re-renders the note, and the old
    `_bindLoadMore` created a fresh observer each time; its callback re-requested
    the same cursor without user action. The Retry control is the only way back.
    """
    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve, reject) => {
  globalThis.__fetches.push({ url, resolve, reject });
});
const tick = () => new Promise((r) => setImmediate(r));
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const params = (f) => new URL(f.url, 'https://example.test').searchParams;
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });

// A real observer-shaped target: reading the grid finds the sentinel inside a
// modelled scroll container, and a fresh observe delivers one intersecting entry.
const modalScroll = { scrollTop: 0 };
const sentinel = {};
let retryHandler = null;
const retryButton = {
  addEventListener: (type, handler) => { if (type === 'click') retryHandler = handler; },
};
const baseQueryAll = document.querySelectorAll;
document.getElementById = (id) => (id === 'modal-scroll' ? modalScroll : null);
document.querySelector = (sel) => (sel === '#history-grid .load-more-row' ? sentinel : null);
document.querySelectorAll = (sel) => {
  if (sel === '.load-more-btn') return [retryButton];
  return baseQueryAll ? baseQueryAll(sel) : [];
};
let observations = 0;
let deliveries = 0;
globalThis.IntersectionObserver = class {
  constructor(callback, options) { this.callback = callback; this.options = options; this.disconnected = false; }
  observe(target) {
    observations += 1;
    if (deliveries >= 12) return;
    deliveries += 1;
    queueMicrotask(() => { if (!this.disconnected) this.callback([{ isIntersecting: true, target }]); });
  }
  disconnect() { this.disconnected = true; }
};

const H = await import('./modal-history.mjs');
const R = await import('./stubs/modal-ranges.mjs');
H.setOpenModelKey('P::m');
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
let f = last();
reply(f, { has_more: true, history: [
  { ts_epoch: 1005, row_id: 15, success: true },
  { ts_epoch: 1004, row_id: 14, success: true },
] });
for (let i = 0; i < 8; i++) await tick();

// The initial intersecting sentinel auto-pages once, as before this fix.
assert.equal(globalThis.__fetches.length, 2, 'the sentinel did not auto-page the first page');
f = last();
assert.equal(params(f).get('before'), '1004');
assert.equal(params(f).get('before_id'), '14');

// Page 2 fails. The note renders, but no fresh observer may auto-request it.
f.reject(new Error('network down'));
for (let i = 0; i < 10; i++) await tick();
assert.equal(globalThis.__fetches.length, 2,
  'a failed page re-armed the observer and auto-retried the same cursor');
assert.deepEqual(H.getBenchmarkHistory().map((r) => r.ts_epoch), [1005, 1004],
  'a failed page dropped the loaded rows');
const failedHtml = H._loadMoreHTML('tr');
assert.ok(failedHtml.includes('Could not load more.'), 'the failure is not visible: ' + failedHtml);
assert.ok(failedHtml.includes('Retry'), 'the failure has no Retry control: ' + failedHtml);

// Retry is the explicit path back; it sends the same cursor exactly once.
const sent = globalThis.__fetches.length;
assert.ok(retryHandler, 'the Retry control has no click handler');
retryHandler();
assert.equal(globalThis.__fetches.length, sent + 1, 'Retry did not send exactly one request');
f = last();
assert.equal(params(f).get('before'), '1004', 'Retry changed the cursor');
assert.equal(params(f).get('before_id'), '14', 'Retry dropped the row-id cursor');
reply(f, { has_more: false, history: [{ ts_epoch: 1003, row_id: 13, success: true }] });
for (let i = 0; i < 6; i++) await tick();
assert.deepEqual(H.getBenchmarkHistory().map((r) => r.ts_epoch), [1005, 1004, 1003],
  'a successful Retry did not append the page');
assert.ok(!H._loadMoreHTML('tr').includes('Could not load more.'),
  'a successful Retry left the failure note visible');
console.log('load more observer rearm ok');
""")



def test_history_tab_switch_reorders_or_refetches_and_sends_the_composite_cursor(tmp_path):
    modal = _read("modal.js")
    history = _read("modal-history.js")
    assert "export function _syncHistoryOrder(tab = _historyTab)" in history
    assert "_rowsSort[tab] = sort;" in history
    assert "_rowsWindow[tab] = windowTag;" in history
    assert "if (_rowsWindow[tab] !== histWindowTag()) return true;" in history
    # Painting Load more and accepting its click are one predicate; a sort or
    # window mismatch invalidates the cursor for both.
    assert "export function _historyCursorUsable(tab = _historyTab)" in history
    assert "return _rowsSort[tab] === _sortParam();" in history
    assert "if (!_historyCursorUsable(tab)) return;" in history
    assert "if (!_historyCursorUsable(tab)) return '';" in history
    assert "field: 'ts_epoch'" in history
    assert "if (_syncHistoryOrder()) _fetchInitialHistory(openId);" in modal
    assert "_syncHistoryOrder('benchmark')" in modal
    assert "_syncHistoryOrder('health')" in modal

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve) => globalThis.__fetches.push({ url, resolve }));
const tick = () => new Promise((r) => setImmediate(r));
const headers = new Map();
for (const sort of ['time', 'ttft', 'tps', 'stalls', 'p99', 'batch', 'tail']) {
  const ind = { textContent: '' };
  const el = {
    dataset: { sort }, handlers: {},
    addEventListener: (t, h) => { el.handlers[t] = h; },
    setAttribute() {}, removeAttribute() {},
    querySelector: (sel) => (sel === '.sort-ind' ? ind : null),
  };
  headers.set(sort, el);
}
document.querySelectorAll = (sel) => (sel === '#history-grid th[data-sort]' ? [...headers.values()] : []);
const H = await import('./modal-history.mjs');
const R = await import('./stubs/modal-ranges.mjs');
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const params = (f) => new URL(f.url, 'https://example.test').searchParams;
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });
const ts = () => H.getBenchmarkHistory().map((r) => r.ts_epoch);

H.setOpenModelKey('P::m');
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
let f = last();
assert.equal(params(f).get('sort'), '-time');
assert.equal(params(f).get('before'), null);
assert.equal(params(f).get('before_id'), null, 'the first page must not invent a cursor');
reply(f, { has_more: false, history: [
  { ts_epoch: 1005, row_id: 15, success: true },
  { ts_epoch: 1004, row_id: 14, success: true },
] });
await tick();

// Sort by TPS: the cached array is now in TPS order, not time order.
headers.get('tps').handlers.click();
f = last();
assert.equal(params(f).get('sort'), '-tps');
reply(f, { has_more: true, history: [
  { ts_epoch: 1004, row_id: 14, tps: 900, success: true },
  { ts_epoch: 1005, row_id: 15, tps: 10, success: true },
] });
await tick();
assert.deepEqual(ts(), [1004, 1005], 'TPS order is not time order');

// Tab round trip resets the requested sort to time/desc while the cache is
// still TPS-ordered. With has_more the set is incomplete: refetch, do not
// re-render TPS rows under a time indicator.
H._setHistoryTab('health');
H._setHistoryTab('benchmark');
assert.equal(H._syncHistoryOrder('benchmark'), true, 'an incomplete set must be refetched');
const queued = globalThis.__fetches.length;
H._fetchInitialHistory('P::m');
assert.equal(globalThis.__fetches.length, queued + 1);
f = last();
assert.equal(params(f).get('sort'), '-time', 'the reset sort was not requested');
assert.equal(params(f).get('before'), null);
reply(f, { has_more: true, history: [
  { ts_epoch: 1005, row_id: 15, success: true },
  { ts_epoch: 1004, row_id: 14, success: true },
] });
await tick();
assert.deepEqual(ts(), [1005, 1004]);
assert.ok(H._loadMoreHTML('tr').includes('Load more'));

// The cursor is the last row of the time-ordered page, with both halves.
H._loadMoreHistory();
f = last();
assert.equal(params(f).get('before'), '1004');
assert.equal(params(f).get('before_id'), '14');
reply(f, { has_more: true, history: [{ ts_epoch: 1003, success: true }] });
await tick();
assert.deepEqual(ts(), [1005, 1004, 1003]);

// A legacy page-2 row has no row_id: omit the id half, keep the timestamp.
H._loadMoreHistory();
f = last();
assert.equal(params(f).get('before'), '1003');
assert.equal(params(f).get('before_id'), null, 'a legacy row must not invent a row id');
reply(f, { has_more: false, history: [] });
await tick();

// Health tab uses the same composite cursor.
H._setHistoryTab('health');
H._fetchInitialHistory('P::m');
f = last();
assert.equal(params(f).get('test_type'), 'health');
reply(f, { has_more: true, history: [
  { ts_epoch: 1002, row_id: 12, success: true },
  { ts_epoch: 1001, row_id: 11, success: true },
] });
await tick();
H._loadMoreHistory();
f = last();
assert.equal(params(f).get('test_type'), 'health');
assert.equal(params(f).get('before'), '1001');
assert.equal(params(f).get('before_id'), '11');
reply(f, { has_more: false, history: [] });
await tick();

// A complete page (has_more false) is re-sorted locally instead of refetched.
H.resetHistoryState();
H.setOpenModelKey('P::m');
H._fetchInitialHistory('P::m');
reply(last(), { has_more: false, history: [
  { ts_epoch: 1005, row_id: 15, success: true },
  { ts_epoch: 1004, row_id: 14, success: true },
] });
await tick();
headers.get('tps').handlers.click();
assert.equal(params(last()).get('sort'), '-tps');
reply(last(), { has_more: false, history: [
  { ts_epoch: 1004, row_id: 14, tps: 900, success: true },
  { ts_epoch: 1005, row_id: 15, tps: 10, success: true },
] });
await tick();
assert.deepEqual(ts(), [1004, 1005]);
H._setHistoryTab('health');
H._setHistoryTab('benchmark');
const settled = globalThis.__fetches.length;
assert.equal(H._syncHistoryOrder('benchmark'), false, 'a complete set must not refetch');
assert.equal(globalThis.__fetches.length, settled, 'a complete set was refetched anyway');
assert.deepEqual(ts(), [1005, 1004], 'cached rows were not re-sorted into time/desc');
console.log('history sort + cursor ok');
""")


# ── 36: provider names are data, not URL grammar ────────────────────────────
# Regression: `fetchProviderMetrics` interpolated the comma-joined names into
# the query. `AT&T` became two parameters, `#` truncated the query, `+` decoded
# to a space, and `%xx` decoded as an escape; every poll for such a provider was
# wrong (and `detail_providers=X&Y` silently dropped `card_buckets`).

def test_every_fetch_helper_logs_a_non_2xx_status_once(tmp_path):
    """F12-5: six fetchers returned null on a non-2xx without a log line.

    `api()` reported the status; the dedicated fetchers did not, so the single
    failure the registry retry depends on (a 500 on /api/providers) left no
    evidence in the console or in a client-error report. One classifier now owns
    "a non-OK answer": it logs the endpoint and the status exactly once, and a
    304 stays the conditional-GET success it is (silent, and not a failure).
    """
    api = _read("api.js")
    # The registry answers with one explicit outcome (304 vs. failed) and owns
    # its own accounting, so it is the one fetcher that does not take
    # `_httpAnswer`'s return-null shape; the six data-path fetchers still do.
    assert api.count("return _httpAnswer(") == 6, "a fetcher still drops its status silently"
    assert "_httpAnswer(url, res, false)" in api, "the registry 500 is not logged through the one classifier"
    assert "_onApiResult(false); return null}" not in api
    assert "if (res.status === 304) { _onApiResult(true); return null; }" in api

    (tmp_path / "api.mjs").write_text(
        api.replace("'./state.js'", "'./stubs/state.mjs'")
           .replace("'./utils.js'", "'./stubs/utils.mjs'"),
        encoding="utf-8",
    )
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "state.mjs").write_text(
        "export const state = { _backendDown: false, _apiFailStreak: 0 };\nexport const _etags = {};\n"
        "export function storageGet(key) {\n  try {\n    const store = globalThis.localStorage;\n    return store ? store.getItem(key) : null;\n  } catch (e) { return null; }\n}\nexport function storageSet(key, value) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.setItem(key, String(value));\n    return true;\n  } catch (e) { return false; }\n}\nexport function storageRemove(key) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.removeItem(key);\n    return true;\n  } catch (e) { return false; }\n}\n",
        encoding="utf-8",
    )
    (stubs / "utils.mjs").write_text(
        "globalThis.logs = [];\n"
        "export const logError = (tag, err) => { globalThis.logs.push([String(tag), err && err.message]); };\n"
        "export const logDebug = () => {}; export const logWarn = () => {};\n"
        "export const logInfo = () => {};\n"
        "export const logTag = (...a) => a.filter(Boolean).join(' ');\n"
        # The production helper writes the status word and returns it; this
        # harness only needs the api.js call site to resolve, so the stub keeps
        # the same signature and return value without touching a DOM.
        "export const setWSStatusText = (el, key) => key;\n",
        encoding="utf-8",
    )
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const A = await import('./api.mjs');
const S = await import('./stubs/state.mjs');
const logs = globalThis.logs;
const reset = () => { logs.length = 0; S.state._apiFailStreak = 0; S.state._backendDown = false; };
const helpers = [
  ['fetchProviderMetrics', () => A.fetchProviderMetrics(['P'], {})],
  ['fetchModelInfoCapabilities', () => A.fetchModelInfoCapabilities()],
  ['fetchModelInfoDetail', () => A.fetchModelInfoDetail('P::m')],
  ['fetchChartData', () => A.fetchChartData('P::m', 1, 10)],
  ['fetchHistory', () => A.fetchHistory('P::m')],
];
for (const [name, call] of helpers) {
  reset();
  globalThis.fetch = async () => ({ ok: false, status: 500, headers: { get: () => null }, json: async () => ({}) });
  assert.equal(await call(), null, name + ' returned a body for a 500');
  assert.equal(logs.length, 1, name + ' dropped a 500 without logging');
  assert.match(logs[0][0], /500/, name + ' log line omits the status: ' + logs[0][0]);
  assert.match(logs[0][0], /\/api\//, name + ' log line omits the endpoint: ' + logs[0][0]);
  assert.equal(logs[0][1], 'HTTP 500');
  assert.equal(S.state._apiFailStreak, 1, name + ' did not feed the backend-wide streak');

  reset();
  globalThis.fetch = async () => { throw new Error('network down'); };
  assert.equal(await call(), null);
  assert.equal(logs.length, 1, name + ' dropped a transport error without logging');

  // 304 is the conditional-GET success, never a logged failure.
  reset();
  globalThis.fetch = async () => ({ ok: false, status: 304, headers: { get: () => null }, json: async () => ({}) });
  assert.equal(await call(), null);
  assert.equal(logs.length, 0, name + ' logged a 304 as a failure');
  assert.equal(S.state._apiFailStreak, 0, name + ' counted a 304 as a failure');
}

// The registry reports one outcome object (so a 304 can never look like a
// failure), logs a non-2xx exactly once, and owns its own failure accounting: a
// route-only 500 must not arm the offline banner the data path drives.
reset();
globalThis.fetch = async () => ({ ok: false, status: 500, headers: { get: () => null }, json: async () => ({}) });
const failed = await A.fetchProviders(null);
assert.deepEqual({ ...failed }, { ok: false, unchanged: false, providers: null });
assert.equal(logs.length, 1, 'fetchProviders dropped a 500 without logging');
assert.match(logs[0][0], /500/);
assert.match(logs[0][0], /\/api\/providers/);
assert.equal(S.state._apiFailStreak, 0, 'a registry-only 500 armed the backend-wide streak');

reset();
globalThis.fetch = async () => ({ ok: false, status: 304, headers: { get: () => null }, json: async () => ({}) });
const unchanged = await A.fetchProviders(null);
assert.equal(unchanged.ok, true, 'a 304 was reported as a registry failure');
assert.equal(unchanged.unchanged, true);
assert.equal(logs.length, 0, 'fetchProviders logged a 304 as a failure');

reset();
globalThis.fetch = async () => ({ ok: true, status: 200, headers: { get: () => null }, json: async () => ({ P: { models: [] } }) });
const fresh = await A.fetchProviders(null);
assert.equal(fresh.ok, true);
assert.equal(fresh.unchanged, false);
assert.deepEqual(fresh.providers, { P: { models: [] } }, 'a registry body did not reach the caller');

// The backend-down short circuit already logged the first failure: no repeat.
reset();
S.state._backendDown = true;
globalThis.fetch = async () => { throw new Error('must not be called'); };
assert.equal((await A.fetchProviders(null)).ok, false);
assert.equal(logs.length, 0, 'a short-circuited call logged again');
console.log('fetch helper logging ok');
""")


# ── One status classifier: a refusal is not an outage ──────────────────────
# Regression: `_httpAnswer` fed every non-304 status to `_onApiResult(false)`.
# Three real 4xx answers (a too-large window, a removed model) painted "Server
# unreachable" and suppressed every `api()` call for the recovery tick; a 503
# overload body was filed as a permanent refusal, so the modal suppressed Retry.

def test_status_classifier_separates_refusals_from_outages(tmp_path):
    api = _read("api.js")
    assert "export function classifyHttpStatus(status)" in api
    # Both the reachability owner and the refusal owner classify through it.
    http_answer = api[api.index("function _httpAnswer(path, res, account = true)"):]
    http_answer = http_answer[:http_answer.index("\n}\n") + 3]
    assert "classifyHttpStatus(res.status)" in http_answer
    assert "verdict.reachability" in http_answer
    assert "_onApiResult(!verdict.reachability)" in http_answer
    refusal = api[api.index("async function _refusalMessage(path, res)"):]
    refusal = refusal[:refusal.index("\n}\n") + 3]
    assert "classifyHttpStatus(res.status)" in refusal
    assert "retry: verdict.retry" in refusal

    (tmp_path / "api.mjs").write_text(
        api.replace("'./state.js'", "'./stubs/state.mjs'")
           .replace("'./utils.js'", "'./stubs/utils.mjs'"),
        encoding="utf-8",
    )
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "state.mjs").write_text(
        "export const state = { _backendDown: false, _apiFailStreak: 0 };\nexport const _etags = {};\n"
        "export function storageGet(key) {\n  try {\n    const store = globalThis.localStorage;\n    return store ? store.getItem(key) : null;\n  } catch (e) { return null; }\n}\nexport function storageSet(key, value) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.setItem(key, String(value));\n    return true;\n  } catch (e) { return false; }\n}\nexport function storageRemove(key) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.removeItem(key);\n    return true;\n  } catch (e) { return false; }\n}\n",
        encoding="utf-8",
    )
    (stubs / "utils.mjs").write_text(
        "export const logError = () => {}; export const logDebug = () => {};\n"
        "export const logWarn = () => {}; export const logInfo = () => {};\n"
        "export const logTag = (...a) => a.filter(Boolean).join(' ');\n",
        encoding="utf-8",
    )
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const A = await import('./api.mjs');
const S = await import('./stubs/state.mjs');
globalThis.document = { getElementById: () => null };
let calls = 0;
let respond = null;
globalThis.fetch = async () => { calls += 1; return respond(); };
const res = (status, body) => ({
  ok: status >= 200 && status < 300, status,
  headers: { get: () => null }, json: async () => body,
});
const reset = () => { S.state._apiFailStreak = 0; S.state._backendDown = false; };
const refused = (status) => () => res(status, { error: 'refused' });

// 400 x3 is the server's own answer: no reachability failure, and the next
// api() call still performs its fetch.
reset();
respond = refused(400);
for (let i = 0; i < 3; i++) assert.equal(await A.fetchChartData('P::m', 1, 10), null);
assert.equal(S.state._apiFailStreak, 0, 'three 400 refusals advanced the reachability streak');
assert.equal(S.state._backendDown, false, 'three 400 refusals painted a false outage');
let before = calls;
respond = () => res(200, { ok: true });
assert.deepEqual(await A.api('/api/config'), { ok: true });
assert.equal(calls, before + 1, 'a 400 refusal suppressed the next API call');

// 404 x3 through api() is a reachable server answering "not found".
reset();
respond = refused(404);
for (let i = 0; i < 3; i++) assert.equal(await A.api('/api/model-info?model=gone'), null);
assert.equal(S.state._apiFailStreak, 0, 'three 404 refusals advanced the reachability streak');
assert.equal(S.state._backendDown, false, 'three 404 refusals painted a false outage');
before = calls;
respond = () => res(200, { ok: true });
await A.api('/api/config');
assert.equal(calls, before + 1, 'a 404 refusal suppressed the next API call');

// 408/425/429 are 4xx but transient: no outage, and the refusal is retryable.
for (const status of [408, 425, 429]) {
  reset();
  respond = refused(status);
  for (let i = 0; i < 3; i++) await A.fetchChartData('P::m', 1, 10);
  assert.equal(S.state._apiFailStreak, 0, status + ' advanced the reachability streak');
  assert.equal(S.state._backendDown, false, status + ' painted a false outage');
  const r = A.requestRefusal('chart', 'P::m');
  assert.equal(r.retry, true, status + ' did not keep a Retry path');
  assert.equal(r.text, 'refused');
}
// A permanent 4xx keeps the reason but not a Retry.
reset();
respond = refused(400);
await A.fetchChartData('P::m', 1, 10);
assert.equal(A.requestRefusal('chart', 'P::m').retry, false,
  'a permanent 400 offered a retry that would be refused again');

// A 4xx is still a completed answer, so it resets the reachability streak. Two
// real 5xx, a 400, then a 5xx leaves the streak at 1, not 2: otherwise a stale
// count trips the breaker across a healthy server answer.
reset();
for (const status of [500, 500, 400, 500]) {
  respond = refused(status);
  await A.fetchChartData('P::m', 1, 10);
}
assert.equal(S.state._backendDown, false,
  'two 5xx split by a 400 tripped the breaker');
assert.equal(S.state._apiFailStreak, 1,
  'a 4xx did not reset the reachability streak');
// Two more 5xx are then three consecutive failures and trip it.
for (let i = 0; i < 2; i++) {
  respond = refused(500);
  await A.fetchChartData('P::m', 1, 10);
}
assert.equal(S.state._apiFailStreak, 3);
assert.equal(S.state._backendDown, true, 'three consecutive 5xx did not trip the breaker');
// The recovery tick clears the gate; the next 200 answer resets the streak.
S.state._backendDown = false;
respond = () => res(200, { ok: true });
assert.deepEqual(await A.api('/api/config'), { ok: true });
assert.equal(S.state._apiFailStreak, 0, 'a 200 did not reset the reachability streak');
assert.equal(S.state._backendDown, false);

// 500/503 are reachable-server failures: keep the breaker, present as retryable.
for (const status of [500, 503]) {
  reset();
  respond = refused(status);
  for (let i = 0; i < 3; i++) await A.fetchChartData('P::m', 1, 10);
  assert.equal(S.state._apiFailStreak, 3, status + ' did not advance the reachability streak');
  assert.equal(S.state._backendDown, true, status + ' did not trip the outage gate');
  assert.equal(A.requestRefusal('chart', 'P::m').retry, true, status + ' did not offer Retry');
}

// Transport rejection is the other unreachable case.
reset();
globalThis.fetch = async () => { throw new Error('network down'); };
for (let i = 0; i < 3; i++) await A.fetchChartData('P::m', 1, 10);
assert.equal(S.state._apiFailStreak, 3, 'transport failures stopped feeding the breaker');
assert.equal(S.state._backendDown, true, 'transport failures stopped painting the outage');

// A late older refusal cannot overwrite the newer request's reason: the slot is
// tagged with the request sequence, not only (kind, model).
reset();
let resolveOlder, resolveNewer;
globalThis.fetch = () => new Promise((resolve) => {
  if (!resolveOlder) resolveOlder = resolve; else resolveNewer = resolve;
});
const older = A.fetchChartData('P::m', 1, 10);
const newer = A.fetchChartData('P::m', 2, 10);
resolveNewer(res(400, { error: 'newer request' }));
await newer;
resolveOlder(res(400, { error: 'older request' }));
await older;
assert.equal(A.requestRefusal('chart', 'P::m').text, 'newer request',
  'a late older refusal overwrote the newer request reason');
console.log('status classification ok');
""")


def test_the_registry_revalidates_its_cached_entity(tmp_path):
    """R2-4-06: the 304 branch was unreachable, so `unchanged` was a decoder
    for a message nothing sent.

    Once `REGISTRY_UNCHANGED` became the proof that "the rendered copy is
    current", a fresh page still sent no `If-None-Match` and stored no ETag: the
    server could only ever answer 200, and `refreshModelList()`'s/`init()`'s
    unchanged branch could never run. The route caches exactly one entity (the
    unfiltered registry), so that shape now revalidates it like every other
    helper, while a filtered body — a different representation — must never
    carry the cached validator.
    """
    api = _read("api.js")
    assert "if (!qs && _etags[etagKey]) headers['If-None-Match'] = _etags[etagKey];" in api, (
        "the registry still never sends the conditional header it decodes"
    )
    helper = api[api.index("async function _acceptJson(res, etagKey"):]
    helper = helper[:helper.index("\n}") + 2]
    assert "const etag = res.headers.get('ETag');" in helper, (
        "the one accept owner no longer reads the validator"
    )
    assert "if (!etagKey) return body;" in helper, (
        "a body-only helper must not read ETag headers it will never file"
    )
    assert "if (etag) _etags[etagKey] = etag;" in helper, (
        "the accepted body's ETag is not stored for the next revalidation"
    )
    assert "providers: await _acceptJson(res, qs ? null : etagKey)" in api, (
        "the registry no longer files the validator through the accept owner"
    )
    assert "_etags[etagKey] = etag" not in api[:api.index("async function _acceptJson")], (
        "a helper files the validator before its body is accepted"
    )
    assert "if (res.status === 304) {" in api
    assert "if (qs) {" in api and "HTTP 304 for a filtered registry representation" in api, (
        "a 304 for the filtered registry still answers as a current unfiltered copy"
    )
    assert "return REGISTRY_UNCHANGED;" in api
    assert "_httpAnswer(url, res, false)" in api, "the registry 500 stopped using the one classifier"

    (tmp_path / "api.mjs").write_text(
        api.replace("'./state.js'", "'./stubs/state.mjs'")
           .replace("'./utils.js'", "'./stubs/utils.mjs'"),
        encoding="utf-8",
    )
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "state.mjs").write_text(
        "export const state = { _backendDown: false, _apiFailStreak: 0 };\nexport const _etags = {};\n"
        "export function storageGet(key) {\n  try {\n    const store = globalThis.localStorage;\n    return store ? store.getItem(key) : null;\n  } catch (e) { return null; }\n}\nexport function storageSet(key, value) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.setItem(key, String(value));\n    return true;\n  } catch (e) { return false; }\n}\nexport function storageRemove(key) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.removeItem(key);\n    return true;\n  } catch (e) { return false; }\n}\n",
        encoding="utf-8",
    )
    (stubs / "utils.mjs").write_text(
        "globalThis.logs = [];\n"
        "export const logError = (tag, err) => { globalThis.logs.push([String(tag), err && err.message]); };\n"
        "export const logDebug = () => {}; export const logWarn = () => {};\n"
        "export const logInfo = () => {};\n"
        "export const logTag = (...a) => a.filter(Boolean).join(' ');\n"
        "export const setWSStatusText = () => '';\n",
        encoding="utf-8",
    )
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const A = await import('./api.mjs');
const S = await import('./stubs/state.mjs');
const calls = [];
let respond = null;
globalThis.fetch = async (url, opts) => {
  calls.push({ url: String(url), headers: { ...(opts?.headers || {}) } });
  return respond();
};
const ok = (body, etag) => ({ ok: true, status: 200, headers: { get: (h) => (h === 'ETag' ? etag : null) }, json: async () => body });
const notModified = () => ({ ok: false, status: 304, headers: { get: () => null }, json: async () => ({}) });

// A 200 stores the entity's ETag; the first call had no validator to send.
respond = () => ok({ P: { models: [] } }, '"f116cb8c9b5352d1"');
const first = await A.fetchProviders(null);
assert.equal(first.ok, true);
assert.equal(first.unchanged, false);
assert.deepEqual(first.providers, { P: { models: [] } });
assert.equal(calls[0].headers['If-None-Match'], undefined,
  'the first call sent a validator it did not have: ' + JSON.stringify(calls[0].headers));
assert.equal(S._etags['/api/providers'], '"f116cb8c9b5352d1"',
  'the 200 ETag was not stored, so the next call cannot revalidate');

// The next call sends exactly that validator; a 304 is the success it decodes.
respond = () => notModified();
const unchanged = await A.fetchProviders(null);
assert.equal(calls[1].headers['If-None-Match'], '"f116cb8c9b5352d1"',
  'the registry revalidated with a different validator: ' + JSON.stringify(calls[1].headers));
assert.equal(unchanged.ok, true, 'a 304 was reported as a registry failure');
assert.equal(unchanged.unchanged, true);
assert.equal(unchanged.providers, null, 'a 304 fabricated a registry body');
assert.equal(globalThis.logs.length, 0, 'a 304 was logged as a failure');
assert.equal(S.state._apiFailStreak, 0, 'a 304 fed the backend-wide streak');
assert.equal(S.state._backendDown, false, 'a 304 armed the outage state');

// A filtered call is a different representation: no cached validator, and its
// own answer must not become the entity's ETag.
respond = () => ok({ P: { models: [] } }, '"filtered"');
const filtered = await A.fetchProviders(['P']);
assert.equal(calls[2].url, '/api/providers?providers=P');
assert.equal(filtered.ok, true);
assert.equal(calls[2].headers['If-None-Match'], undefined,
  'a filtered registry call sent the unfiltered entity validator');
assert.equal(S._etags['/api/providers'], '"f116cb8c9b5352d1"',
  'a filtered answer overwrote the entity ETag');

// A filtered request never sent a validator, so a 304 for it cannot mean
// "current": it is a failed registry fetch with one explicit log line, and it
// stays out of the backend-wide accounting.
globalThis.logs.length = 0;
respond = () => notModified();
const filtered304 = await A.fetchProviders(['P']);
assert.equal(calls[3].url, '/api/providers?providers=P');
assert.equal(calls[3].headers['If-None-Match'], undefined,
  'the filtered 304 case sent a validator it never had');
assert.equal(filtered304.ok, false, 'a filtered 304 was reported as current');
assert.equal(filtered304.unchanged, false, 'a filtered 304 was reported unchanged');
assert.equal(filtered304.providers, null);
assert.equal(globalThis.logs.length, 1,
  'a filtered 304 was not logged exactly once');
assert.match(globalThis.logs[0][0], /\/api\/providers/,
  'the filtered 304 log line omits the endpoint: ' + globalThis.logs[0][0]);
assert.equal(S.state._apiFailStreak, 0, 'a filtered 304 fed the backend-wide streak');

// A 500 is a registry failure, logged once, and it stays out of the
// backend-wide accounting (that is the data path's answer to give).
globalThis.logs.length = 0;
respond = () => ({ ok: false, status: 500, headers: { get: () => null }, json: async () => ({}) });
const failed = await A.fetchProviders(null);
assert.equal(failed.ok, false);
assert.equal(failed.unchanged, false);
assert.equal(globalThis.logs.length, 1, 'a registry 500 was not logged exactly once');
assert.match(globalThis.logs[0][0], /500/);
assert.equal(S.state._apiFailStreak, 0, 'a registry 500 armed the backend-wide streak');

// Nothing is requested while the backend is known to be down.
S.state._backendDown = true;
const before = calls.length;
assert.equal((await A.fetchProviders(null)).ok, false);
assert.equal(calls.length, before, 'a down backend still issued a registry request');
console.log('registry revalidation ok');
""")


def test_an_unread_or_failed_body_never_files_the_validator(tmp_path):
    """A4-1: a validator may only describe a body the page already accepted.

    Every ETag'd helper filed `res.headers.get('ETag')` before `res.json()`
    resolved (and `api()` even filed it from a non-2xx response). One truncated
    200 — a reset body, a proxy/hotspot HTML page — therefore pinned the route:
    the next conditional GET answered 304 and the helper reported "current"
    without ever applying the representation. `/api/providers` reported
    `unchanged` forever (disarming the 15 s retry) and `/api/model-info` froze
    the capability summary. The fix is one accept owner called after the body
    parses; these cases drive the real module with a fetch stub.
    """
    api = _read("api.js")
    helper_at = api.index("async function _acceptJson(res, etagKey")
    helper = api[helper_at:]
    helper = helper[:helper.index("\n}") + 2]
    assert "const body = await res.json();" in helper
    assert "if (accept && accept(body) === false) return null;" in helper, (
        "the accept owner no longer gates filing on the caller's acceptance"
    )
    assert helper.index("accept(body)") < helper.index("_etags[etagKey] = etag"), (
        "the accept owner files the validator before the caller accepts the body"
    )
    assert helper.index("await res.json()") < helper.index("_etags[etagKey] = etag"), (
        "the accept owner files the validator before the body resolves"
    )
    outside = api[:helper_at] + api[helper_at + len(helper):]
    assert "= etag" not in outside, (
        "a helper still writes a validator outside the accept owner"
    )

    (tmp_path / "api.mjs").write_text(
        api.replace("'./state.js'", "'./stubs/state.mjs'")
           .replace("'./utils.js'", "'./stubs/utils.mjs'"),
        encoding="utf-8",
    )
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "state.mjs").write_text(
        "export const state = { _backendDown: false, _apiFailStreak: 0 };\nexport const _etags = {};\n"
        "export function storageGet(key) {\n  try {\n    const store = globalThis.localStorage;\n    return store ? store.getItem(key) : null;\n  } catch (e) { return null; }\n}\nexport function storageSet(key, value) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.setItem(key, String(value));\n    return true;\n  } catch (e) { return false; }\n}\nexport function storageRemove(key) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.removeItem(key);\n    return true;\n  } catch (e) { return false; }\n}\n",
        encoding="utf-8",
    )
    (stubs / "utils.mjs").write_text(
        "globalThis.logs = [];\n"
        "export const logError = (tag, err) => { globalThis.logs.push([String(tag), err && err.message]); };\n"
        "export const logDebug = () => {}; export const logWarn = () => {};\n"
        "export const logInfo = () => {};\n"
        "export const logTag = (...a) => a.filter(Boolean).join(' ');\n"
        "export const setWSStatusText = () => '';\n",
        encoding="utf-8",
    )
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const A = await import('./api.mjs');
const S = await import('./stubs/state.mjs');
const calls = [];
let respond = null;
globalThis.fetch = async (url, opts) => {
  calls.push({ url: String(url), headers: { ...(opts?.headers || {}) } });
  return respond();
};
const ok = (body, etag) => ({
  ok: true, status: 200,
  headers: { get: (h) => (h === 'ETag' ? etag : null) },
  json: async () => body,
});
// 200 head, body lost: the exact shape of a reset stream. The validator is
// visible on the response object even though `json()` never returns a body.
const truncated = (etag) => ({
  ok: true, status: 200,
  headers: { get: (h) => (h === 'ETag' ? etag : null) },
  json: async () => { throw new TypeError('body stream lost'); },
});
const notModified = () => ({
  ok: false, status: 304, headers: { get: () => null }, json: async () => ({}),
});
const httpError = (status, etag) => ({
  ok: false, status,
  headers: { get: (h) => (h === 'ETag' ? etag : null) },
  json: async () => ({}),
});
const reset = () => {
  calls.length = 0;
  globalThis.logs.length = 0;
  S.state._backendDown = false;
  S.state._apiFailStreak = 0;
};
const lastSent = () => calls[calls.length - 1].headers['If-None-Match'];
// Crossing the backend-down threshold paints the banner/live region; this
// harness models those two lookups so the accounting transition itself is
// executable.
globalThis.document = { getElementById: () => null };

// ── api(): a failed body leaves no validator; the retry is unconditional ──
reset();
respond = () => truncated('"cfg-v1"');
assert.equal(await A.api('/api/config'), null, 'a lost body returned a body');
assert.equal(S._etags['/api/config'], undefined,
  'a validator was filed from a body that never parsed');
respond = () => ok({ benchmark_interval_seconds: 60 }, '"cfg-v2"');
assert.deepEqual(await A.api('/api/config'), { benchmark_interval_seconds: 60 },
  'the retry after a lost body did not receive the body');
assert.equal(calls[1].headers['If-None-Match'], undefined,
  'the retry after a lost body still sent the unaccepted validator');
assert.equal(S._etags['/api/config'], '"cfg-v2"', 'the accepted body did not file its validator');

// A genuine 304 keeps the accepted validator and returns the "current" null.
respond = () => notModified();
assert.equal(await A.api('/api/config'), null);
assert.equal(lastSent(), '"cfg-v2"', 'a genuine 304 stopped sending the accepted validator');
assert.equal(S._etags['/api/config'], '"cfg-v2"', 'a 304 rewrote the validator');

// ── a non-2xx answer carrying an ETag files nothing ────────────────────────
reset();
respond = () => httpError(502, '"err-v1"');
assert.equal(await A.api('/api/config-error'), null);
assert.equal(S._etags['/api/config-error'], undefined,
  'a 502 filed a validator for an error page');
assert.equal(globalThis.logs.length, 1, 'the 502 was not logged through _httpAnswer');
respond = () => ok({ ok: true }, '"err-v2"');
assert.deepEqual(await A.api('/api/config-error'), { ok: true });
assert.equal(calls[1].headers['If-None-Match'], undefined,
  'the request after a 502 sent the error page validator');
assert.equal(S._etags['/api/config-error'], '"err-v2"');

// ── fetchProviders(): a lost body is a failure, never `unchanged` ─────────
reset();
respond = () => truncated('"prov-v1"');
const lost = await A.fetchProviders(null);
assert.deepEqual({ ...lost }, { ok: false, unchanged: false, providers: null },
  'a lost registry body was reported as a current/unchanged registry');
assert.equal(S._etags['/api/providers'], undefined,
  'the registry filed a validator from a body that never parsed');
assert.equal(globalThis.logs.length, 1, 'the registry body failure was not logged');
respond = () => ok({ P: { models: [] } }, '"prov-v2"');
const fresh = await A.fetchProviders(null);
assert.equal(fresh.ok, true);
assert.equal(fresh.unchanged, false, 'the retry was reported as unchanged');
assert.deepEqual(fresh.providers, { P: { models: [] } }, 'the retry did not deliver the body');
assert.equal(calls[1].headers['If-None-Match'], undefined,
  'the registry retry sent the unaccepted validator');
assert.equal(S._etags['/api/providers'], '"prov-v2"');

// A genuine 304 still proves the rendered copy current and keeps the validator.
respond = () => notModified();
const unchanged = await A.fetchProviders(null);
assert.equal(unchanged.ok, true);
assert.equal(unchanged.unchanged, true);
assert.equal(unchanged.providers, null);
assert.equal(S._etags['/api/providers'], '"prov-v2"', 'a 304 rewrote the registry validator');

// A non-2xx registry answer is a failure and files nothing either.
reset();
respond = () => httpError(500, '"prov-err"');
const failed = await A.fetchProviders(null);
assert.deepEqual({ ...failed }, { ok: false, unchanged: false, providers: null });
assert.equal(S._etags['/api/providers'], '"prov-v2"',
  'a 500 overwrote the accepted registry validator');
assert.equal(calls[0].headers['If-None-Match'], '"prov-v2"',
  'the 500 request did not send the accepted validator');

// ── fetchProviderMetrics(): the same accept rule for its query key ────────
reset();
const metricsKey = '/api/metrics?providers=P';
respond = () => truncated('"metrics-v1"');
assert.equal(await A.fetchProviderMetrics(['P'], {}), null);
assert.equal(S._etags[metricsKey], undefined,
  'the metrics helper filed a validator from a body that never parsed');
respond = () => ok({ providers: {} }, '"metrics-v2"');
assert.deepEqual(await A.fetchProviderMetrics(['P'], {}), { providers: {} },
  'the metrics retry did not receive the body');
assert.equal(calls[1].headers['If-None-Match'], undefined,
  'the metrics retry sent the unaccepted validator');
assert.equal(S._etags[metricsKey], '"metrics-v2"');
respond = () => notModified();
assert.equal(await A.fetchProviderMetrics(['P'], {}), null);
assert.equal(S._etags[metricsKey], '"metrics-v2"', 'a metrics 304 rewrote the validator');

// ── fetchModelInfoCapabilities(): the same rule for the summary route ─────
reset();
respond = () => truncated('"mi-v1"');
assert.equal(await A.fetchModelInfoCapabilities(), null);
assert.equal(S._etags['/api/model-info'], undefined,
  'the capability helper filed a validator from a body that never parsed');
respond = () => ok({ models: {} }, '"mi-v2"');
assert.deepEqual(await A.fetchModelInfoCapabilities(), { models: {} },
  'the capability retry did not receive the body');
assert.equal(calls[1].headers['If-None-Match'], undefined,
  'the capability retry sent the unaccepted validator');
assert.equal(S._etags['/api/model-info'], '"mi-v2"');
respond = () => notModified();
assert.equal(await A.fetchModelInfoCapabilities(), null);
assert.equal(S._etags['/api/model-info'], '"mi-v2"', 'a model-info 304 rewrote the validator');

// ── the failure accounting follows the accepted body, not the status line ──
// A 200 whose body never arrives is a failure. Counting it as a success first
// reset the streak to 0 and the catch then counted the same request as the
// first failure, delaying the backend-down banner.
for (const [name, call, key] of [
  ['api()', () => A.api('/api/streak'), '/api/streak'],
  ['fetchProviderMetrics()', () => A.fetchProviderMetrics(['P'], {}), metricsKey],
  ['fetchModelInfoCapabilities()', () => A.fetchModelInfoCapabilities(), '/api/model-info'],
  ['fetchModelInfoDetail()', () => A.fetchModelInfoDetail('P::m'), null],
  ['fetchChartData()', () => A.fetchChartData('P::m', 1, 10), null],
  ['fetchHistory()', () => A.fetchHistory('P::m'), null],
]) {
  const noValidator = () => (key == null
    ? Object.keys(S._etags).length === 0
    : S._etags[key] === undefined);
  for (const k of Object.keys(S._etags)) delete S._etags[k];
  reset();
  S.state._apiFailStreak = 2;
  respond = () => truncated('"streak-v1"');
  assert.equal(await call(), null, name + ' returned a body for a lost body');
  assert.equal(S.state._apiFailStreak, 3,
    name + ' reset an existing failure streak before the body was accepted');
  assert.equal(S.state._backendDown, true,
    name + ' did not cross the backend-down threshold on the third real failure');
  assert.ok(noValidator(), name + ' filed a validator from the lost body');

  // A genuine 304 is a current-copy success and takes the streak to 0; it still
  // must not invent a validator.
  S.state._backendDown = false;
  S.state._apiFailStreak = 2;
  respond = () => notModified();
  assert.equal(await call(), null, name + ' returned a body for a 304');
  assert.equal(S.state._apiFailStreak, 0,
    name + ' did not count a 304 as a success');
  assert.ok(noValidator(), name + ' filed a validator from a 304');
}
console.log('validator acceptance ok');
""")


def test_provider_metrics_query_encodes_every_name(tmp_path):
    api = _read("api.js")
    assert "new URLSearchParams({ providers: providerNames.join(',') })" in api
    assert "params.set('detail_providers', options.detailProviders.join(','))" in api
    assert "_inFlightMetrics.get(qs)" in api and "_inFlightMetrics.set(qs, promise)" in api
    assert "_inFlightMetrics.delete(qs)" in api
    assert "`/api/metrics?${qs}`" in api
    assert "const etagKey = `/api/metrics?${qs}`;" in api

    (tmp_path / "api.mjs").write_text(
        api.replace("'./state.js'", "'./stubs/state.mjs'")
           .replace("'./utils.js'", "'./stubs/utils.mjs'"),
        encoding="utf-8",
    )
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "state.mjs").write_text(
        "export const state = { _backendDown: false, _apiFailStreak: 0 };\nexport const _etags = {};\n"
        "export function storageGet(key) {\n  try {\n    const store = globalThis.localStorage;\n    return store ? store.getItem(key) : null;\n  } catch (e) { return null; }\n}\nexport function storageSet(key, value) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.setItem(key, String(value));\n    return true;\n  } catch (e) { return false; }\n}\nexport function storageRemove(key) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.removeItem(key);\n    return true;\n  } catch (e) { return false; }\n}\n",
        encoding="utf-8",
    )
    (stubs / "utils.mjs").write_text(
        "export const logError = () => {}; export const logDebug = () => {};\n"
        "export const logWarn = () => {}; export const logInfo = () => {};\n"
        "export const logTag = (...a) => a.filter(Boolean).join(' ');\n"
        "export const setWSStatusText = () => '';\n",
        encoding="utf-8",
    )
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const urls = [];
globalThis.fetch = async (url) => {
  urls.push(String(url));
  return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ models: {} }) };
};
const A = await import('./api.mjs');
await A.fetchProviderMetrics(['AT&T', 'A#B', 'A+B', 'A%26B'], { detailProviders: ['D&D'], cardBuckets: true });
const parsed = new URL(urls[0], 'https://probe.invalid');
assert.equal(parsed.searchParams.get('providers'), 'AT&T,A#B,A+B,A%26B');
assert.equal(parsed.searchParams.get('detail_providers'), 'D&D');
assert.equal(parsed.searchParams.get('card_buckets'), '1');
assert.equal(parsed.searchParams.has('T'), false, 'a provider name leaked as a parameter');
assert.ok(urls[0].includes('providers=AT%26T%2CA%23B%2CA%2BB%2CA%2526B'), urls[0]);
console.log('encoded provider query ok');
""")


# ── Very-old / archived models: range revalidation, sticky max, notice ──────
# Regression: `initRangeStateForOpen` restored a saved absolute `since` without
# revalidating the named preset, so a saved `3d` over 200-day-old data returned
# an empty table that looked like "no history"; a saved `max` was rewritten to
# `3d`; the resolved chart key was not persisted, so a rolled window re-rolled
# on every open; and a zero-row window gave no hint that older records exist.

def test_history_range_presets_are_revalidated_and_max_is_sticky(tmp_path):
    ranges = _read("modal-ranges.js")
    assert "export function resolveRangeKey(savedKey, ranges, isEligible)" in ranges
    # `max` is not privileged: it is sticky only while the server's list for this
    # model includes it (the server omits it when there is nothing to plot).
    assert "if (eligible.some(r => r.key === savedKey)) return savedKey;" in ranges
    assert "if (savedKey === 'max') return 'max';" not in ranges
    assert "const key = resolveRangeKey(savedHistRange, ranges, isHistEligible);" in ranges
    assert "if (rangeKey !== 'custom') {" in ranges
    assert "storageSet(LS.CHART_RANGE, rangeKey);" in ranges
    assert "export function _histWindowNotice(dataStartEpoch, histSince)" in ranges
    assert "rangeKey: 'max'" in ranges
    assert "function _renderHistWindowNotice()" in ranges
    assert "_renderHistWindowNotice();" in ranges
    modal = _read("modal.js")
    assert 'id="hist-window-notice"' in modal, "the history header has no notice slot"
    assert "hist-show-all" in ranges, "the notice has no action button"

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const S = await import('./stubs/state.mjs');
const all = [
  { key: '4h', seconds: 14400 }, { key: '12h', seconds: 43200 },
  { key: '24h', seconds: 86400 }, { key: '3d', seconds: 259200 },
  { key: '7d', seconds: 604800 }, { key: '30d', seconds: 2592000 },
  { key: 'max', seconds: null },
];
S.state.timeRanges = all;
const eligible = (...keys) => (r) => keys.includes(r.key);

// Largest eligible <= saved, else smallest eligible above, else max.
assert.equal(R.resolveRangeKey('3d', all, eligible('3d', '30d')), '3d');
assert.equal(R.resolveRangeKey('3d', all, eligible('30d', 'max')), '30d');
assert.equal(R.resolveRangeKey('3d', all, eligible('4h', '12h')), '12h');
assert.equal(R.resolveRangeKey('3d', all, eligible('max')), 'max');
assert.equal(R.resolveRangeKey('4h', all, eligible('max')), 'max');
assert.equal(R.resolveRangeKey('90d', all, eligible('4h', '30d')), '30d', 'a saved range above the config rolls down');
// `max` is a selectable key like any other: sticky only when the server list
// included it, otherwise the saved duration rolls to the nearest eligible window.
assert.equal(R.resolveRangeKey('max', all, eligible('max', '4h')), 'max', 'an eligible max is sticky');
assert.equal(R.resolveRangeKey('max', all, eligible('4h')), '4h', 'an ineligible max must roll to a real window');
assert.equal(R.resolveRangeKey('3d', all, () => false), null, 'nothing eligible has no key at all');
assert.equal(R.resolveRangeKey('retired', all, eligible('4h', '30d')), '30d', 'an unknown key resolves like zero duration');

// A saved max stays max and persists no absolute window.
localStorage.clear();
localStorage.setItem('mw_hist_range', 'max');
localStorage.setItem('mw_hist_since', '123');
R.setOpenModelKey('P::m');
S.state.metrics['P::m'] = { data_start_epoch: 1 };
let s = R.initRangeStateForOpen('7d', all, eligible('3d', 'max'), '3d');
assert.equal(s.histRangeKey, 'max', 'saved max was rewritten: ' + s.histRangeKey);
assert.equal(s.histSince, null, 'saved max kept a frozen since');
assert.equal(localStorage.getItem('mw_hist_range'), 'max');
assert.equal(localStorage.getItem('mw_hist_since'), null);

// A saved named preset is recomputed at open time, not replayed verbatim.
localStorage.clear();
localStorage.setItem('mw_hist_range', '3d');
localStorage.setItem('mw_hist_since', '111');
s = R.initRangeStateForOpen('7d', all, eligible('3d'), '3d');
assert.equal(s.histRangeKey, '3d');
assert.ok(s.histSince > 111, 'the frozen absolute since was replayed');
assert.equal(localStorage.getItem('mw_hist_since'), String(s.histSince));

// A rolled chart key is what gets stored; the absolute pair is cleared.
localStorage.clear();
localStorage.setItem('mw_chart_since', '999');
R.initRangeStateForOpen('30d', all, eligible('3d'), '3d');
assert.equal(localStorage.getItem('mw_chart_range'), '30d');
assert.equal(localStorage.getItem('mw_chart_since'), null);
assert.equal(localStorage.getItem('mw_chart_until'), null);

// A custom pair is the one thing an absolute window means verbatim.
localStorage.clear();
localStorage.setItem('mw_hist_range', 'custom');
localStorage.setItem('mw_hist_since', '100');
localStorage.setItem('mw_hist_until', '200');
s = R.initRangeStateForOpen('7d', all, eligible('3d'), '3d');
assert.equal(s.histRangeKey, 'custom');
assert.equal(s.histSince, 100);
assert.equal(s.histUntil, 200);

// `max` is offered only when the server's list for this model includes it: the
// pill row is the server's answer, never a locally privileged key.
const pills = R._rangePillsHTML(all, '3d', ['3d', 'max'], 'range', 'Custom');
assert.ok(pills.includes('data-range="max"'), 'an eligible max pill is missing: ' + pills);
assert.ok(!/data-range="max"[^>]*disabled/.test(pills), 'the max pill is disabled');
const noEligible = R._rangePillsHTML(all, null, [], 'range', 'Custom');
assert.ok(!noEligible.includes('data-range="max"'), 'an ineligible max pill was rendered: ' + noEligible);
assert.ok(noEligible.includes(R.NO_RANGE_TEXT), 'the no-range state is not rendered: ' + noEligible);
assert.ok(noEligible.includes('data-range="custom"'), 'the calendar must stay available: ' + noEligible);

// The notice fires only when the window genuinely starts after the data.
assert.equal(R._histWindowNotice(100, null), null);
assert.equal(R._histWindowNotice(null, 500), null);
assert.equal(R._histWindowNotice(100, 50), null);
assert.deepEqual(R._histWindowNotice(100, 500), {
  text: 'Earlier records exist outside this window.',
  action: 'Show all time',
  rangeKey: 'max',
});
console.log('history range revalidation ok');
""")


# ── A5-4: a modal opened before /api/config must not rewrite preferences ────
# Regression: `initRangeStateForOpen` resolved and persisted with an empty range
# list, so a saved `7d`/`3d` became `max`/`max` and survived the config arrival;
# with no saved history key it wrote the literal string "undefined". The guard
# is the lowest persistence choke point, so every caller is covered.

def test_ranges_are_not_resolved_or_persisted_before_config_arrives(tmp_path):
    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const S = await import('./stubs/state.mjs');

const KEYS = ['mw_chart_range', 'mw_chart_since', 'mw_chart_until',
              'mw_hist_range', 'mw_hist_since', 'mw_hist_until'];
const snapshot = () => Object.fromEntries(KEYS.map(k => [k, localStorage.getItem(k)]));
const storage = snapshot();

// /api/config has not arrived: no range list, no defaults.
S.state.timeRanges = [];
S.state.timeRangeDefaults = {};
assert.deepEqual(R.defaultRangeKeys(), { chart: null, history: null },
  'an absent config produced undefined defaults');

// A saved chart 7d / history 3d must survive an open with no config.
localStorage.setItem('mw_chart_range', '7d');
localStorage.setItem('mw_hist_range', '3d');
localStorage.setItem('mw_hist_since', '111');
const before = snapshot();
const state = R.initRangeStateForOpen('max', [], () => true, null);
assert.deepEqual(snapshot(), before, 'an open before config rewrote the saved preferences');
assert.equal(state.histRangeKey, null);
assert.equal(state.histSince, null);
assert.equal(state.chartSince, null);
assert.equal(R.getTimeRange(), null);

// With nothing saved, the same open must not write "undefined"/"null" either.
localStorage.clear();
R.initRangeStateForOpen('max', [], () => true, null);
assert.deepEqual(snapshot(), Object.fromEntries(KEYS.map(k => [k, null])),
  'an empty-storage open wrote a sentinel: ' + JSON.stringify(snapshot()));

// Config arrives: reopening honours the saved preference and resolves against
// the configured list (the chart key is revalidated through the same rule).
localStorage.clear();
localStorage.setItem('mw_chart_range', '7d');
localStorage.setItem('mw_hist_range', '3d');
localStorage.setItem('mw_hist_since', '111');
S.state.timeRanges = [
  { key: '3d', seconds: 259200 }, { key: '7d', seconds: 604800 },
  { key: '30d', seconds: 2592000 }, { key: 'max', seconds: null },
];
S.state.timeRangeDefaults = { chart: '7d', chart_mobile: '3d', history: '3d', history_mobile: '3d' };
const reopened = R.initRangeStateForOpen('7d', S.state.timeRanges, () => true, '3d');
assert.equal(reopened.histRangeKey, '3d', 'the saved history preference was not restored');
assert.equal(localStorage.getItem('mw_hist_range'), '3d');
assert.ok(reopened.histSince > 111, 'the frozen absolute since was replayed');
assert.equal(localStorage.getItem('mw_chart_range'), '7d');

// Per-default slot table: the desktop/mobile split comes from one owner.
for (const [width, chart, history] of [[1280, '7d', '3d'], [390, '3d', '3d']]) {
  globalThis.window.innerWidth = width;
  assert.deepEqual(R.defaultRangeKeys(), { chart, history }, 'wrong defaults at ' + width + 'px');
}
assert.ok(!Object.values(snapshot()).some(v => v === 'undefined' || v === 'null'),
  'a sentinel string reached localStorage: ' + JSON.stringify(snapshot()));
console.log('no-config ranges ok');
""")


# ── F13: a refusal keeps the server's reason, not the retry copy ────────────
# `fetchChartData`/`fetchHistory` used to collapse every non-2xx into `null`, so
# a window over the server's hard row ceiling painted the generic "Could not
# load this chart" with a Retry that would be refused again, and the Max preset
# stayed advertised. The message now travels beside the null result.


def test_a_refused_chart_prints_the_server_reason_without_a_retry(tmp_path):
    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const S = await import('./stubs/state.mjs');

R.setOpenModelKey('P::m');
S.state._modelMap['P::m'] = { id: 'P::m', archived: false };
S.state.metrics['P::m'] = { data_start_epoch: 1000 };

globalThis.__requestRefusal = 'Time range too large (limit 250,000 rows); choose a narrower time range';
R._fetchForRange('P::m', null, 'speed');
pending[0].resolve(null);
await tick();
let ph = globalThis.__chartPlaceholder;
assert.equal(ph.interactive, false, 'a refusal offered a retry that would be refused again');
assert.equal(ph.phState, 'failed');
assert.ok(ph.html.includes('Time range too large (limit 250,000 rows); choose a narrower time range'),
  ph.html);
assert.ok(!ph.html.includes('Could not load this chart'),
  'the generic retry copy won over the server reason: ' + ph.html);
assert.ok(!ph.html.includes('Retry'), 'a refusal rendered a retry control: ' + ph.html);

// A transient refusal (a 5xx overload or 408/425/429) keeps its sentence and a
// Retry control: the same request may succeed when the server drains.
globalThis.__requestRefusal = {
  text: 'Too many whole-window reads in progress; retry shortly', retry: true,
};
R._fetchForRange('P::m', null, 'speed');
pending[1].resolve(null);
await tick();
ph = globalThis.__chartPlaceholder;
assert.equal(ph.interactive, true, 'a transient refusal suppressed Retry');
assert.ok(ph.html.includes('Too many whole-window reads in progress; retry shortly'), ph.html);
assert.ok(ph.html.includes('Retry'), 'a transient refusal rendered no Retry: ' + ph.html);

// The slot is cleared by the next request: a message-less failure is generic.
globalThis.__requestRefusal = null;
R._fetchForRange('P::m', null, 'speed');
pending[2].resolve(null);
await tick();
ph = globalThis.__chartPlaceholder;
assert.equal(ph.interactive, true);
assert.ok(ph.html.includes('Could not load this chart'), ph.html);
assert.ok(ph.html.includes('Retry'), ph.html);
console.log('chart refusal ok');
""")


def test_a_refused_history_page_prints_the_server_reason(tmp_path):
    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');

const note = {
  hidden: true, _text: '',
  get textContent() { return this._text; },
  set textContent(v) { this._text = v; },
  set innerHTML(v) { this._text = v; },
  querySelector() { return null; },
};
const baseGet = document.getElementById;
document.getElementById = (id) => (id === 'hist-empty-note' ? note : baseGet(id));

R.setOpenModelKey('P::m');
globalThis.__requestRefusal = 'Time range too large (limit 250,000 rows); choose a narrower time range';
R.setHistFetchStatus('failed');
R._updateHistRangeLabel([]);
assert.equal(note.hidden, false);
assert.equal(note.textContent,
  'Time range too large (limit 250,000 rows); choose a narrower time range');
assert.ok(!note.textContent.includes('Could not load history'),
  'the generic failure won over the server reason: ' + note.textContent);

// A transient refusal keeps the server sentence and a Retry control.
globalThis.__requestRefusal = {
  text: 'Too many whole-window reads in progress; retry shortly', retry: true,
};
R._updateHistRangeLabel([]);
assert.ok(note.textContent.includes('Too many whole-window reads in progress; retry shortly'),
  note.textContent);
assert.ok(note.textContent.includes('Retry'), 'a transient history refusal rendered no Retry: ' + note.textContent);

// With no message the generic failure and its retry remain.
globalThis.__requestRefusal = null;
R._updateHistRangeLabel([]);
assert.ok(note.textContent.includes('Could not load history.'), note.textContent);
console.log('history refusal ok');
""")
