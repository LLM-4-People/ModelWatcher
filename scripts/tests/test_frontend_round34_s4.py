"""Round-34 S4 prevention tests: config request lifecycle, focus handoffs, and
the Time-ascending history tie-break.

Every executable case asserts the post-fix contract and fails on v1.2.9. The
Node cases run the shipped ``state.js``/``api.js`` and history owners with only
their browser leaves stubbed; the rendered cases drive the real page in Chromium
against ``_frontend_fixture``. The two-direction tie-break is compared with the
production ``backend.db.parse_sort`` order in SQLite.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3

from _frontend_fixture import CONFIG, Fixture, providers
from _frontend_harness import _BROWSER_STUB, run_node, write_real_module
from test_frontend_history_window import (
    _HISTORY_WINDOW_PRELUDE,
    _write_history_window_harness,
)

from backend import db


@contextlib.contextmanager
def _context(browser):
    context = browser.new_context(
        viewport={"width": 1280, "height": 900}, service_workers="block")
    try:
        yield context
    finally:
        context.close()


# ── Config lifecycle: real state.js + api.js under Node ────────────────────

def _write_config_harness(tmp_path):
    write_real_module("utils", tmp_path / "utils.mjs", redirects={})
    write_real_module("state", tmp_path / "state.mjs", redirects={
        "./utils.js": "./utils.mjs",
    })
    write_real_module("api", tmp_path / "api.mjs", redirects={
        "./state.js": "./state.mjs",
        "./utils.js": "./utils.mjs",
    })


_CONFIG_PRELUDE = _BROWSER_STUB + r"""
const S = await import('./state.mjs');
const A = await import('./api.mjs');
const CONFIG = { benchmark_interval_seconds: 3600, metric_labels: { tps: 'TPS' } };
const calls = [];
const queue = [];
const response = (status, body, etag = null) => ({
  status, ok: status >= 200 && status < 300,
  headers: { get: (name) => (name.toLowerCase() === 'etag' ? etag : null) },
  json: async () => body,
});
globalThis.fetch = async (url, opts = {}) => {
  calls.push({ url, headers: { ...(opts.headers || {}) } });
  return queue.shift();
};
"""


def test_round34_config_confirmation_is_scoped_to_the_newest_generation(tmp_path):
    """A newer request must retire the old confirmation; only its own accepted
    body (or a 304 for the filed validator) re-arms the recovery gate. A hung
    request is bounded so the tick can retry it."""
    _write_config_harness(tmp_path)
    run_node(tmp_path, _CONFIG_PRELUDE + r"""
const gen1 = S.beginConfigRequest(0);
assert.equal(S.applyConfig(CONFIG, { confirmed: true, gen: gen1 }), true);
assert.equal(S.state.configConfirmed, true);
assert.equal(S.state._configConfirmedGen, gen1);

const gen2 = S.beginConfigRequest(1000);
assert.equal(S.state.configConfirmed, false,
  'a newer request inherited the older generation confirmation');
assert.equal(S.applyConfig({ benchmark_interval_seconds: 111 }, { confirmed: true, gen: gen1 }), false,
  'a stale body was accepted by applyConfig');
assert.equal(S.state.benchmarkInterval, 3600, 'a stale body mutated the applied config');
assert.equal(S.state.configConfirmed, false, 'a stale body confirmed the newer generation');

assert.equal(S.configRequestInFlight(1001), true, 'the newest request is not tracked in flight');
assert.equal(S.configRequestInFlight(1000 + S.CONFIG_IN_FLIGHT_LIMIT_MS), false,
  'a hung config request is never bounded');
S.settleConfigRequest(gen2, true);
assert.equal(S.state.configConfirmed, true, 'a 304 did not confirm the newest generation');
assert.equal(S.state._configConfirmedGen, gen2,
  'the 304 confirmation did not name the newest request generation');
assert.equal(S.configRequestInFlight(1002), false, 'the settled request stayed in flight');
console.log('config lifecycle ok');
""")


def test_round34_rejected_config_body_files_no_validator(tmp_path):
    """The ETag is filed only after the acceptance hook applies the body, and a
    newer accepted body without an ETag clears the old validator. Otherwise a
    generation-rejected body poisons the next conditional request."""
    _write_config_harness(tmp_path)
    run_node(tmp_path, _CONFIG_PRELUDE + r"""
const gen1 = S.beginConfigRequest(0);
const gen2 = S.beginConfigRequest(1);       // a newer request owns the lifecycle
globalThis.__opts = { accept: (c) => S.applyConfig(c, { confirmed: true, gen: gen1 }) };
queue.push(response(200, CONFIG, '"cfg-1"'));
const rejected = await A.api('/api/config', globalThis.__opts);
assert.equal(rejected, null, 'the generation-rejected body was returned as accepted');
assert.equal(S._etags['/api/config'], undefined,
  'a generation-rejected body filed its validator');

globalThis.__opts = { accept: (c) => S.applyConfig(c, { confirmed: true, gen: gen2 }) };
queue.push(response(200, CONFIG, null));
const accepted = await A.api('/api/config', globalThis.__opts);
assert.equal(accepted, CONFIG, 'the newest accepted body was not returned');
assert.equal(calls[1].headers['If-None-Match'], undefined,
  'the next request reused the rejected body validator');
assert.equal(S._etags['/api/config'], undefined,
  'an accepted body without an ETag kept an older validator');
assert.equal(S.state.benchmarkInterval, 3600);

queue.push(response(200, CONFIG, '"cfg-2"'));
await A.api('/api/config', { accept: (c) => S.applyConfig(c, { confirmed: true, gen: gen2 }) });
assert.equal(S._etags['/api/config'], '"cfg-2"', 'the accepted body filed no validator');
const gen3 = S.beginConfigRequest(2);
queue.push(response(304, null, null));
const unchanged = await A.api('/api/config', {
  onNotModified: () => S.settleConfigRequest(gen3, true),
});
assert.equal(unchanged, null);
assert.equal(S.state.configConfirmed, true, 'the unchanged 304 did not re-confirm');
assert.equal(S.state._configConfirmedGen, gen3,
  'the unchanged 304 confirmed a generation other than the newest');
console.log('config etag acceptance ok');
""")


# ── Time ordering: the SQL owner and the shipped comparator ────────────────

def _tie_rows():
    return [
        {"row_id": 1, "ts_epoch": 1005, "tps": 10},
        {"row_id": 2, "ts_epoch": 1005, "tps": 10},
        {"row_id": 3, "ts_epoch": 1005, "tps": 10},
        {"row_id": 9, "ts_epoch": 1004, "tps": 10},
    ]


def _sqlite_tie_order(rows, sort):
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE r (id INTEGER PRIMARY KEY, ts_epoch REAL, tps REAL)")
        conn.executemany("INSERT INTO r VALUES (?, ?, ?)",
                         [(r["row_id"], r["ts_epoch"], r["tps"]) for r in rows])
        return [r[0] for r in conn.execute(
            f"SELECT id FROM r ORDER BY {db.parse_sort(sort)}").fetchall()]
    finally:
        conn.close()


def test_round34_equal_timestamp_ties_follow_the_sql_direction(tmp_path):
    """`parse_sort('time')` is `ts_epoch ASC, id ASC` and `-time` is
    `ts_epoch DESC, id DESC`; every metric sort keeps the descending id
    tie-break. The shipped comparator must match both directions, and a live
    row (no committed id) belongs where its newest id will land."""
    rows = _tie_rows()
    asc_sql = _sqlite_tie_order(rows, "time")
    desc_sql = _sqlite_tie_order(rows, "-time")
    metric_sql = _sqlite_tie_order(rows, "-tps")
    assert asc_sql == [9, 1, 2, 3], asc_sql
    assert desc_sql == [3, 2, 1, 9], desc_sql
    assert metric_sql == [3, 2, 1, 9], metric_sql

    write_real_module("history-rows", tmp_path / "history-rows.mjs", redirects={})
    output = run_node(tmp_path, r"""
import { compareRows } from './history-rows.mjs';
const rows = __ROWS__;
const asc = [...rows].sort(compareRows('ts_epoch', 1)).map(r => r.row_id);
const desc = [...rows].sort(compareRows('ts_epoch', -1)).map(r => r.row_id);
const metric = [...rows].sort(compareRows('tps', -1)).map(r => r.row_id);
const live = { ts_epoch: 1005, tps: 10 };
const liveAsc = [...rows, live].sort(compareRows('ts_epoch', 1))
  .map(r => r.row_id ?? 'live');
const liveDesc = [...rows, live].sort(compareRows('ts_epoch', -1))
  .map(r => r.row_id ?? 'live');
console.log(JSON.stringify({ asc, desc, metric, liveAsc, liveDesc }));
""".replace("__ROWS__", json.dumps(rows)))
    got = json.loads(output)
    assert got["asc"] == asc_sql, got
    assert got["desc"] == desc_sql, got
    assert got["metric"] == metric_sql, got
    assert got["liveAsc"][-1] == "live", got
    assert got["liveDesc"][0] == "live", got


_LOCAL_SORT_PRELUDE = _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + r"""
const store = new Map([['mw_table_cols', '1']]);
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
const headers = new Map();
for (const sort of ['time', 'ttft', 'tps', 'stalls', 'p99', 'batch', 'tail']) {
  const ind = { textContent: '' };
  const el = {
    dataset: { sort }, handlers: {},
    addEventListener(type, fn) { el.handlers[type] = fn; },
    setAttribute() {}, removeAttribute() {},
    querySelector: (sel) => (sel === '.sort-ind' ? ind : null),
    querySelectorAll: () => [],
  };
  headers.set(sort, el);
}
document.querySelectorAll = (sel) =>
  (sel === '#history-grid th[data-sort]' ? [...headers.values()] : []);
const row = (ts, id) => ({
  ts_epoch: ts, row_id: id, tps: 10, success: true, test_type: 'benchmark',
  timestamp: '1970-01-01T00:16:45.000Z',
});
const page = [row(1005, 1), row(1005, 2), row(1005, 3), row(1004, 9)];
"""


def test_round34_local_resort_and_failed_refetch_publish_time_asc_order(tmp_path):
    """The reachable client path: a Time-ascending sort locally re-sorts the
    cached page, then the pending refetch fails. The cached tie group must stay
    in server order."""
    _write_history_window_harness(tmp_path)
    output = run_node(tmp_path, _LOCAL_SORT_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: false, history: page });
await tick();
headers.get('p99').handlers.click();
reply(last(), { has_more: false, history: page });
await tick();
headers.get('time').handlers.click();      // time DESC
reply(last(), { has_more: false, history: page });
await tick();
headers.get('time').handlers.click();      // toggle to time ASC (held)
H._syncHistoryOrder();                     // column/storage event during the fetch
const beforeFail = H.getBenchmarkHistory().map(r => r.row_id);
last().resolve({ ok: false, status: 503, json: async () => null });
await tick();
const afterFail = H.getBenchmarkHistory().map(r => r.row_id);
console.log(JSON.stringify({ beforeFail, afterFail }));
""")
    got = json.loads(output)
    assert got["beforeFail"] == [9, 1, 2, 3], got
    assert got["afterFail"] == [9, 1, 2, 3], got


# ── Rendered config lifecycle ──────────────────────────────────────────────

def _config_bodies():
    old = dict(CONFIG)
    old["benchmark_interval_seconds"] = 3600
    old["metric_labels"] = dict(CONFIG["metric_labels"])
    new = dict(CONFIG)
    new["benchmark_interval_seconds"] = 111
    new["metric_labels"] = dict(CONFIG["metric_labels"], tps="TPS-NEW")
    return old, new


def _json_route(route, body, status=200, etag=None):
    headers = {"cache-control": "no-store"}
    if etag:
        headers["ETag"] = etag
    route.fulfill(status=status, content_type="application/json",
                  headers=headers, body=json.dumps(body))


def _config_state(page):
    return page.evaluate("""async () => {
      const s = await import('/frontend/js/state.js');
      return { interval: s.state.benchmarkInterval,
               tpsLabel: s.state.metricLabels.tps,
               confirmed: s.state.configConfirmed,
               confirmedGen: s.state._configConfirmedGen,
               requestGen: s.state._configRequestGen,
               inFlight: s.state._configInFlightGen };
    }""")


def _wait_config(page, predicate, timeout=20000):
    """Poll the real module state; an async `wait_for_function` predicate is a
    truthy Promise to Playwright, so the state owner is read from Python."""
    waited = 0
    last = None
    while waited < timeout:
        last = _config_state(page)
        if predicate(last):
            return last
        page.wait_for_timeout(100)
        waited += 100
    raise AssertionError(f"config state did not converge: {last}")


def _wait_confirmed(page):
    return _wait_config(page, lambda s: s["confirmed"] is True, timeout=15000)


def _cached_config_interval(page):
    return page.evaluate("""async () => {
      const c = await import('/frontend/js/cache.js');
      const body = await c.cacheGet('config');
      return body ? body.benchmark_interval_seconds : null;
    }""")


def _wait_cached_config(page, value, timeout=5000):
    waited = 0
    last = None
    while waited < timeout:
        last = _cached_config_interval(page)
        if last == value:
            return last
        page.wait_for_timeout(50)
        waited += 50
    raise AssertionError(f"the config cache never held {value}: {last}")


def test_round34_a_failed_ws_config_fetch_is_retried_and_applied(browser, base_url):
    old, new = _config_bodies()
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        calls = []

        def config_route(route):
            calls.append(route)
            if len(calls) == 1:
                _json_route(route, old)
            elif len(calls) == 2:
                _json_route(route, {"error": "config down"}, status=503)
            else:
                _json_route(route, new)

        page.route("**/api/config", config_route)
        fixture.goto(base_url)
        _wait_confirmed(page)
        fixture.ws({"type": "config_updated"})
        _wait_config(page, lambda s: s["requestGen"] == 2 and not s["confirmed"])
        # The 15 s recovery tick must issue a third request and apply its body.
        final = _wait_config(page, lambda s: s["interval"] == 111)
        assert len(calls) == 3, (
            f"the failed WS config generation was not retried: calls={len(calls)}")
        assert final["interval"] == 111 and final["tpsLabel"] == "TPS-NEW", (
            f"the recovery tick did not apply the newer config: {final}")
        assert final["confirmed"] is True, final
        assert final["confirmedGen"] == final["requestGen"], final


def test_round34_an_unchanged_config_304_reconfirms_the_newest_generation(browser, base_url):
    old, _new = _config_bodies()
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        calls = []

        def config_route(route):
            calls.append(route)
            if len(calls) == 1:
                _json_route(route, old, etag='"cfg-1"')
            elif len(calls) == 2:
                _json_route(route, {"error": "config down"}, status=503)
            else:
                assert route.request.headers.get("if-none-match") == '"cfg-1"', (
                    "the recovery request did not revalidate the accepted body: "
                    f"{route.request.headers}")
                route.fulfill(status=304, headers={"ETag": '"cfg-1"'}, body="")

        page.route("**/api/config", config_route)
        fixture.goto(base_url)
        _wait_confirmed(page)
        fixture.ws({"type": "config_updated"})
        _wait_config(page, lambda s: s["requestGen"] == 2 and not s["confirmed"])
        final = _wait_config(page, lambda s: s["requestGen"] == 3 and s["confirmed"])
        page.wait_for_timeout(500)
        assert len(calls) == 3, (
            f"an unchanged 304 did not settle the recovery request: calls={len(calls)}")
        assert final["interval"] == 3600 and final["tpsLabel"] == "TPS", final
        assert final["confirmedGen"] == final["requestGen"] == 3, final
        assert final["inFlight"] == 0, final


def test_round34_a_phase2_config_body_is_applied_before_a_ws_supersede(browser, base_url):
    """A Phase-2 body parsed while a WS `config_updated` starts a newer
    generation must not file its validator and then be rejected by the delayed
    `Promise.all` apply: the 304 for that validator would confirm a body the
    page never applied. The acceptance hook applies it while its generation
    still owns the lifecycle."""
    old, _new = _config_bodies()
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        config_calls = []
        provider_calls = []
        held_provider = []

        def config_route(route):
            config_calls.append(route)
            if len(config_calls) == 1:
                _json_route(route, old, etag='"cfg-1"')
            else:
                assert route.request.headers.get("if-none-match") == '"cfg-1"', (
                    "the Phase-2 accepted body did not file its validator: "
                    f"{route.request.headers}")
                route.fulfill(status=304, headers={"ETag": '"cfg-1"'}, body="")

        def provider_route(route):
            provider_calls.append(route)
            if len(provider_calls) == 1:
                held_provider.append(route)
            else:
                _json_route(route, providers())

        page.route("**/api/config", config_route)
        page.route("**/api/providers", provider_route)
        fixture.goto(base_url, wait_for_models=False)
        page.wait_for_function("() => (window.__sockets || []).length > 0", timeout=10000)
        waited = 0
        while len(config_calls) < 1 and waited < 5000:
            page.wait_for_timeout(50)
            waited += 50
        assert len(config_calls) == 1, "Phase 2 did not request the config"
        # The body must be applied while its generation still owns the
        # lifecycle, not after the delayed Promise.all (providers are held), and
        # the acceptance owner must have persisted it: a later 304 writes
        # neither a body nor a cache entry.
        _wait_config(page, lambda s: s["interval"] == 3600 and s["confirmed"],
                     timeout=5000)
        _wait_cached_config(page, 3600)
        fixture.ws({"type": "config_updated"})
        waited = 0
        while len(config_calls) < 2 and waited < 5000:
            page.wait_for_timeout(50)
            waited += 50
        assert len(config_calls) == 2, "the WS config request did not run"
        _json_route(held_provider.pop(0), providers())
        final = _wait_config(page, lambda s: s["confirmed"] and s["interval"] == 3600)
        assert final["confirmedGen"] == final["requestGen"], final
        assert _cached_config_interval(page) == 3600, (
            "the accepted Phase-2 body was not cached, or the 304 changed it")


def test_round34_a_slow_config_route_is_not_superseded_by_the_next_tick(browser, base_url):
    _old, new = _config_bodies()
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        calls = []
        held = []

        def config_route(route):
            calls.append(route)
            if len(calls) == 1:
                _json_route(route, {"error": "config down"}, status=503)
            elif len(calls) == 2:
                held.append(route)
            else:
                _json_route(route, new)

        page.route("**/api/config", config_route)
        fixture.goto(base_url)
        waited = 0
        while len(calls) < 2 and waited < 20000:
            page.wait_for_timeout(100)
            waited += 100
        assert len(calls) == 2 and len(held) == 1, (
            f"the recovery request was not held: calls={len(calls)}")
        # The next 15 s tick must skip while the slow-but-valid request is in
        # flight instead of starting a generation that supersedes it.
        page.wait_for_timeout(15500)
        assert len(calls) == 2, (
            "the recovery tick superseded an in-flight config request: "
            f"calls={len(calls)}")
        _json_route(held.pop(0), new)
        final = _wait_config(page, lambda s: s["interval"] == 111 and s["confirmed"],
                             timeout=5000)
        assert len(calls) == 2, final
        assert final["confirmedGen"] == final["requestGen"], final


# ── Focus handoffs across provider rebuilds ────────────────────────────────

_FOCUS_CARD = """() => {
  const card = [...document.querySelectorAll('.provider-content button.card-open')]
    .find(b => b.textContent.trim() === 'DeepSeek V3.2');
  card.focus();
  const section = card.closest('.provider-section');
  return { slug: section.dataset.providerSlug,
           key: card.getAttribute('data-focus-key'),
           focused: document.activeElement.textContent.trim() };
}"""

_PROVIDER_STATE = """(slug) => {
  const section = document.querySelector(
    `.provider-section[data-provider-slug="${slug}"]`);
  const content = document.getElementById(
    section.querySelector('.provider-toggle').getAttribute('aria-controls'));
  const active = document.activeElement;
  return { tag: active?.tagName, isBody: active === document.body,
           isToggle: active === section.querySelector('.provider-toggle'),
           focusKey: active?.getAttribute?.('data-focus-key') || null,
           controls: active?.getAttribute?.('aria-controls') || null,
           collapsed: content.classList.contains('collapsed'),
           expanded: section.querySelector('.provider-toggle').getAttribute('aria-expanded') };
}"""


def test_round34_cross_tab_provider_collapse_hands_focus_to_the_toggle(browser, base_url):
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        fixture.goto(base_url)
        page.wait_for_selector(".provider-toggle", timeout=10000)
        before = page.evaluate(_FOCUS_CARD)
        assert before["focused"] == "DeepSeek V3.2", before
        other = context.new_page()
        other.goto(base_url, wait_until="domcontentloaded")
        other.evaluate(
            "(slug) => localStorage.setItem('mw_collapsed', JSON.stringify([slug]))",
            before["slug"])
        page.wait_for_timeout(800)
        after = page.evaluate(_PROVIDER_STATE, before["slug"])
        assert after["collapsed"] is True and after["expanded"] == "false", after
        assert after["isBody"] is False, (
            f"the cross-tab collapse dropped focus to <body>: {after}")
        assert after["isToggle"] is True, (
            f"focus did not land on the provider disclosure control: {after}")
        assert after["controls"] == f"content-{before['slug']}", after


def test_round34_a_ws_registry_rebuild_keeps_focus_on_the_card(browser, base_url):
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        fixture.goto(base_url)
        page.wait_for_selector(".provider-toggle", timeout=10000)
        before = page.evaluate(_FOCUS_CARD)
        fixture.ws({"type": "config_updated"})
        page.wait_for_timeout(1800)
        after = page.evaluate(_PROVIDER_STATE, before["slug"])
        assert after["isBody"] is False, (
            f"the WS registry rebuild dropped focus to <body>: {after}")
        assert after["focusKey"] == before["key"], (
            f"the surviving card did not regain focus: {after} vs {before}")
        assert after["tag"] == "BUTTON", after

        # The same container rebuild must preserve a focused disclosure control,
        # not only a card: the toggle now carries its own stable focus key.
        page.evaluate(
            """(slug) => document.querySelector(
                 `.provider-section[data-provider-slug="${slug}"] .provider-toggle`).focus()""",
            before["slug"])
        fixture.ws({"type": "config_updated"})
        page.wait_for_timeout(1800)
        toggle = page.evaluate(_PROVIDER_STATE, before["slug"])
        assert toggle["isBody"] is False, (
            f"the WS registry rebuild dropped the provider toggle to <body>: {toggle}")
        assert toggle["isToggle"] is True, (
            f"the provider toggle did not regain focus: {toggle}")
