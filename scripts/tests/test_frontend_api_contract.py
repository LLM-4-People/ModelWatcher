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
assert.equal(LABEL.textContent, 'All time', LABEL.textContent);
assert.equal(R.getHistSince(), null, 'the next request would carry a since');
R._applyHistRange('7d');
assert.ok(R.getHistSince() > 0, 'a bounded range must set since');
R._applyHistRange('max');
assert.equal(R.getHistSince(), null, 're-selecting Max must clear the filter');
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
    assert "getHistSince(), getHistUntil()" in load_more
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
assert.deepEqual(sent(), [1005, 1004], 'a stale page appended rows from the old range');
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


def test_history_tab_switch_reorders_or_refetches_and_sends_the_composite_cursor(tmp_path):
    modal = _read("modal.js")
    history = _read("modal-history.js")
    assert "export function _syncHistoryOrder(tab = _historyTab)" in history
    assert "_rowsSort[isHealth ? 'health' : 'benchmark'] = sort;" in history
    assert "if (_rowsSort[tab] !== _sortParam()) return;" in history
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
        "export const state = { _backendDown: false, _apiFailStreak: 0 };\nexport const _etags = {};\n",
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
    assert "if (savedKey === 'max') return 'max';" in ranges
    assert "const key = resolveRangeKey(savedHistRange, ranges, isHistEligible);" in ranges
    assert "if (rangeKey !== 'custom') {" in ranges
    assert "localStorage.setItem(LS.CHART_RANGE, rangeKey);" in ranges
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
assert.equal(R.resolveRangeKey('max', all, eligible('4h')), 'max', 'max is semantic and always sticky');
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

// `max` is always offered and never disabled, even when no bounded window is
// eligible: it is the escape hatch the notice points at.
const pills = R._rangePillsHTML(all, '3d', [], 'range', 'Custom');
assert.ok(pills.includes('data-range="max"'), 'the max pill is missing: ' + pills);
assert.ok(!/data-range="max"[^>]*disabled/.test(pills), 'the max pill is disabled');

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
