"""Round-33 S4 prevention tests: history identity/cursor/order/buffer, the
cross-tab preference owners, guarded storage, and config apply ordering.

Every executable case asserts the post-fix contract and fails on v1.2.8. The
Node cases run the shipped ``modal-history.js`` over the shipped range owner
with only browser leaves stubbed; the rendered cases drive the real page in
Chromium against ``_frontend_fixture``. Server-side cursor/NULL order comes from
the production ``backend.db`` predicate and sort owners against SQLite.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time

from _frontend_fixture import (
    CONFIG,
    Fixture,
    _live,
    _open,
    _result,
    _wait_rows,
)
from _frontend_harness import _BROWSER_STUB, run_node
from test_frontend_history_window import (
    _HISTORY_WINDOW_PRELUDE,
    _write_history_window_harness,
)

from backend import db

_BROWSER_PRELUDE = _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + r"""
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
const pageRow = (ts, id, tps = 100, extra = {}) => ({
  ts_epoch: ts, row_id: id, tps, success: true, test_type: 'benchmark',
  timestamp: new Date(ts * 1000).toISOString(), ...extra,
});
const liveRow = (ts, tps = 100, extra = {}) => ({
  ts_epoch: ts, tps, success: true, test_type: 'benchmark',
  timestamp: new Date(ts * 1000).toISOString(), ...extra,
});
"""


# ── S4-R33-1: one measurement identity, one composite cursor ───────────────

def test_round33_a_page_row_and_its_live_broadcast_are_one_measurement(tmp_path):
    _write_history_window_harness(tmp_path)
    run_node(tmp_path, _BROWSER_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [pageRow(1005, 5, 10)] });
await tick();
H.prependHistoryRecord(liveRow(1005, 10), false);
await tick();
const rows = H.getBenchmarkHistory();
assert.equal(rows.length, 1,
  'the same measurement appeared once as a page row and once as a live row: '
  + rows.map(r => `${r.ts_epoch}:${r.row_id ?? 'no-row-id'}`).join(','));
assert.equal(String(rows[0].row_id), '5', 'the cached row did not adopt the page row id');
""")


def test_round33_a_duplicate_live_tail_keeps_the_composite_cursor(tmp_path):
    _write_history_window_harness(tmp_path)
    run_node(tmp_path, _BROWSER_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [pageRow(1005, 5, 10)] });
await tick();
H.prependHistoryRecord(liveRow(1005, 10), false);
await tick();
H._loadMoreHistory();
const p = params(last());
assert.equal(p.get('before'), '1005', 'the cursor timestamp moved');
assert.equal(p.get('before_id'), '5',
  'the cursor row lost its row_id half; the next page would skip same-timestamp rows');
""")


def test_round33_a_same_timestamp_burst_keeps_the_composite_cursor(tmp_path):
    _write_history_window_harness(tmp_path)
    run_node(tmp_path, _BROWSER_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [
  pageRow(1005, 5, 10), pageRow(1005, 4, 11), pageRow(1005, 3, 12), pageRow(1005, 2, 13),
] });
await tick();
H.prependHistoryRecord(liveRow(1005, 13), false);   // the tail page row's live replay
await tick();
const rows = H.getBenchmarkHistory();
assert.equal(rows.length, 4, 'the live replay duplicated a same-timestamp page row');
H._loadMoreHistory();
const p = params(last());
assert.equal(p.get('before_id'), '2',
  'the duplicate tail erased the id half of the composite cursor');
""")


def test_round33_the_server_composite_cursor_returns_same_timestamp_rows():
    """Guard the predicate the client cursor must feed: without before_id the
    strict ts_epoch < before walk skips every lower id at the same timestamp."""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE rows (id INTEGER PRIMARY KEY, model_key TEXT,"
        " test_type TEXT, ts_epoch REAL, tps REAL)")
    for rid in range(1, 6):
        conn.execute("INSERT INTO rows VALUES (?, 'P::m', 'benchmark', 1005, 10)", (rid,))
    conn.execute("INSERT INTO rows VALUES (6, 'P::m', 'benchmark', 1004, 20)")

    def query(before_id):
        where, params, _lo, _hi = db._history_predicate(
            model_key="P::m", test_type="benchmark", since=None, until=None,
            before=1005, before_id=before_id, finals_only=False, ascending=False)
        return [r[0] for r in conn.execute(
            f"SELECT id FROM rows WHERE {where} ORDER BY {db.parse_sort('-time')}",
            params).fetchall()]

    assert query(None) == [6], "the timestamp-only cursor did not expose its gap"
    assert query(3) == [2, 1, 6], "the composite cursor skipped same-timestamp rows"

    conn2 = sqlite3.connect(":memory:")
    conn2.execute("CREATE TABLE r (id INTEGER PRIMARY KEY, ts_epoch REAL, tps REAL)")
    conn2.executemany("INSERT INTO r VALUES (?, ?, ?)",
                      [(7, 1007, None), (5, 1005, 10), (4, 1004, 20)])
    asc = conn2.execute(f"SELECT tps FROM r ORDER BY {db.parse_sort('tps')}").fetchall()
    desc = conn2.execute(f"SELECT tps FROM r ORDER BY {db.parse_sort('-tps')}").fetchall()
    assert asc[0][0] is None, "SQLite no longer puts NULL first in ASC"
    assert desc[-1][0] is None, "SQLite no longer puts NULL last in DESC"
    conn.close()
    conn2.close()


# ── S4-R33-2: NULL placement follows the requested direction ───────────────

def test_round33_metric_null_rows_follow_the_server_order_both_directions(tmp_path):
    _write_history_window_harness(tmp_path)
    run_node(tmp_path, _BROWSER_PRELUDE + r"""
const cases = [
  ['ttft', 'ttft_ms'], ['tps', 'tps'], ['stalls', 'stall_count'],
  ['p99', 'raw_p99_itl_ms'], ['batch', 'chunk_token_ratio'],
  ['tail', 'effective_itl_tail_ratio'],
];
for (const [sort, field] of cases) {
  H.resetHistoryForOpen();
  H.setOpenModelKey('P::m');
  H._fetchInitialHistory('P::m');
  reply(last(), { has_more: true, history: [
    pageRow(1005, 15, 10, { [field]: 10 }), pageRow(1004, 14, 20, { [field]: 20 }),
  ] });
  await tick();
  headers.get(sort).handlers.click();      // descending
  reply(last(), { has_more: true, history: [
    pageRow(1005, 15, 10, { [field]: 10 }), pageRow(1004, 14, 20, { [field]: 20 }),
  ] });
  await tick();
  H.prependHistoryRecord(liveRow(1007, 30, { [field]: null }), false);
  await tick();
  const desc = H.getBenchmarkHistory();
  assert.equal(desc[desc.length - 1].ts_epoch, 1007,
    `${sort} DESC put a NULL row before a value: `
    + desc.map(r => `${r.ts_epoch}:${r[field] ?? 'null'}`).join(' '));
  headers.get(sort).handlers.click();      // ascending
  reply(last(), { has_more: true, history: [
    pageRow(1005, 15, 10, { [field]: 10 }), pageRow(1004, 14, 20, { [field]: 20 }),
  ] });
  await tick();
  H.prependHistoryRecord(liveRow(1008, 30, { [field]: null }), false);
  await tick();
  const asc = H.getBenchmarkHistory();
  assert.equal(asc[0].ts_epoch, 1008,
    `${sort} ASC appended a NULL row after non-NULL rows: `
    + asc.map(r => `${r.ts_epoch}:${r[field] ?? 'null'}`).join(' '));
}
""")


# ── S4-R33-3: buffered live truth survives supersede and failure ───────────

def test_round33_a_superseded_page_carries_its_buffered_live_rows(tmp_path):
    _write_history_window_harness(tmp_path)
    run_node(tmp_path, _BROWSER_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [pageRow(1005, 15, 40), pageRow(1004, 14, 41)] });
await tick();
headers.get('p99').handlers.click();
H.prependHistoryRecord(liveRow(1006, 42), false);   // buffered for the held P99 page
store.set('mw_table_cols', '0');
assert.equal(H._syncHistoryOrder(), true, 'the cross-tab hide did not supersede the page');
H._fetchInitialHistory('P::m');
reply(last(), { has_more: true, history: [pageRow(1005, 15, 40), pageRow(1004, 14, 41)] });
await tick();
const ts = H.getBenchmarkHistory().map(r => r.ts_epoch);
assert.ok(ts.includes(1006), 'the buffered live row was dropped when the page was superseded: ' + ts);
assert.equal(ts.filter(t => t === 1006).length, 1, 'the carried live row was duplicated');
""")


def test_round33_a_failed_page_and_retry_keep_the_buffered_live_rows(tmp_path):
    _write_history_window_harness(tmp_path)
    run_node(tmp_path, _BROWSER_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [pageRow(1005, 15, 40), pageRow(1004, 14, 41)] });
await tick();
headers.get('tps').handlers.click();
const held = last();
H.prependHistoryRecord(liveRow(1006, 42), false);
held.resolve({ ok: false, status: 503, json: async () => null });
await tick();
assert.ok(H.getBenchmarkHistory().some(r => r.ts_epoch === 1006),
  'the failed page discarded truth it could not have contained');
H._fetchInitialHistory('P::m');                     // Retry; the page also contains it
reply(last(), { has_more: true, history: [
  pageRow(1006, 16, 42), pageRow(1005, 15, 40), pageRow(1004, 14, 41),
] });
await tick();
const rows = H.getBenchmarkHistory();
assert.equal(rows.filter(r => r.ts_epoch === 1006).length, 1,
  'the Retry page duplicated the buffered live row');
assert.equal(String(rows.find(r => r.ts_epoch === 1006).row_id), '16',
  'the Retry page did not adopt the server row id onto the buffered row');
""")


def test_round33_a_cross_tab_hide_keeps_a_buffered_live_row(browser, base_url):
    with _context(browser) as context:
        page = context.new_page()
        other = context.new_page()
        fixture = Fixture(page, history_pages=[{"count": 50, "has_more": True}])
        fixture.goto(base_url)
        page.evaluate("localStorage.setItem('mw_table_cols', '1')")
        _open(fixture)
        _wait_rows(page, 50)
        fixture.hold_history = lambda p: p.get("sort") == "-p99"
        page.click('#history-grid th[data-sort="p99"]')
        page.wait_for_timeout(400)
        assert fixture.held, "the P99 page was not held"
        record = _live(int(time.time()), 9405, 777)
        record.pop("row_id", None)          # the live wire record has no row_id
        fixture.ws(_result(record))
        page.wait_for_timeout(300)
        other.goto(base_url, wait_until="domcontentloaded")
        other.evaluate("localStorage.setItem('mw_table_cols', '0')")
        page.wait_for_timeout(1600)
        rows = page.evaluate("""async () => {
          const h = await import('/frontend/js/modal-history.js');
          return h.getBenchmarkHistory().map(r => ({ ts: r.ts_epoch, tps: r.tps }));
        }""")
        live = [r for r in rows if r["tps"] == 777]
        assert len(live) == 1, (
            "the cross-tab supersede dropped or duplicated the buffered live row: "
            f"count={len(rows)} live={live}")


# ── S4-R33-4/5: one columns painter and a coherent guarded-storage session ──

@contextlib.contextmanager
def _context(browser):
    context = browser.new_context(
        viewport={"width": 1280, "height": 900}, service_workers="block")
    try:
        yield context
    finally:
        context.close()


def _columns_state(page):
    return page.evaluate("""() => ({
      p99: !!document.querySelector('#history-grid th[data-sort="p99"]'),
      active: document.getElementById('toggle-cols')?.classList.contains('active'),
      pressed: document.getElementById('toggle-cols')?.getAttribute('aria-pressed'),
    })""")


def _quota_script(key):
    return """(key) => {
      const orig = Storage.prototype.setItem;
      window.__origSetItem = orig;
      Storage.prototype.setItem = function (k, v) {
        if (k === key) throw new DOMException('quota', 'QuotaExceededError');
        return orig.call(this, k, v);
      };
    }"""


def _open_history_tab(browser, base_url, *, show_tier2=True):
    context = browser.new_context(
        viewport={"width": 1280, "height": 900}, service_workers="block")
    page = context.new_page()
    fixture = Fixture(page, history_pages=[{"count": 50, "has_more": True}])
    fixture.goto(base_url)
    page.evaluate("(v) => localStorage.setItem('mw_table_cols', v)",
                  "1" if show_tier2 else "0")
    _open(fixture)
    _wait_rows(page, 50)
    return context, page, fixture


def test_round33_a_cross_tab_column_hide_repaints_the_columns_control(browser, base_url):
    context, page, _fixture = _open_history_tab(browser, base_url)
    try:
        other = context.new_page()
        other.goto(base_url, wait_until="domcontentloaded")
        other.evaluate("localStorage.setItem('mw_table_cols', '0')")
        page.wait_for_timeout(1200)
        hidden = _columns_state(page)
        assert hidden["p99"] is False, "the table kept the tier-2 column"
        assert hidden["active"] is False and hidden["pressed"] == "false", (
            "the + Columns control still claimed the tier-2 columns were shown "
            f"after another tab hid them: {hidden}")
        other.evaluate("localStorage.setItem('mw_table_cols', '1')")
        page.wait_for_timeout(1200)
        shown = _columns_state(page)
        assert shown["p99"] is True, "the inverse cross-tab show did not restore the column"
        assert shown["active"] is True and shown["pressed"] == "true", (
            f"the inverse cross-tab show left the control stale: {shown}")
    finally:
        context.close()


def test_round33_a_rejected_column_write_still_toggles_and_recovers(browser, base_url):
    context, page, _fixture = _open_history_tab(browser, base_url, show_tier2=False)
    try:
        page.evaluate(_quota_script("mw_table_cols"), "mw_table_cols")
        page.click("#toggle-cols")
        page.wait_for_timeout(500)
        failed = _columns_state(page)
        assert failed["p99"] is True and failed["active"] is True and failed["pressed"] == "true", (
            f"the rejected localStorage write left the columns hidden: {failed}")
        page.evaluate("() => { Storage.prototype.setItem = window.__origSetItem; }")
        page.click("#toggle-cols")
        page.wait_for_timeout(500)
        recovered = page.evaluate("""() => ({
          in_storage: localStorage.getItem('mw_table_cols'),
          ...({p99: !!document.querySelector('#history-grid th[data-sort="p99"]'),
               active: document.getElementById('toggle-cols').classList.contains('active'),
               pressed: document.getElementById('toggle-cols').getAttribute('aria-pressed')})
        })""")
        assert recovered == {"in_storage": "0", "p99": False, "active": False,
                             "pressed": "false"}, (
            f"the recovered write did not clear the session override: {recovered}")
        other = context.new_page()
        other.goto(base_url, wait_until="domcontentloaded")
        other.evaluate("localStorage.setItem('mw_table_cols', '1')")
        page.wait_for_timeout(1200)
        external = _columns_state(page)
        assert external["p99"] is True and external["active"] is True, (
            f"an external write was hidden by a stale local failure: {external}")
    finally:
        context.close()


def test_round33_a_rejected_provider_write_still_collapses_and_recovers(browser, base_url):
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        fixture.goto(base_url)
        page.wait_for_selector(".provider-toggle", timeout=10000)
        slug = page.evaluate(
            "() => document.querySelector('.provider-section').dataset.providerSlug")
        page.evaluate(_quota_script("mw_collapsed"), "mw_collapsed")
        page.evaluate("document.querySelector('.provider-toggle').click()")
        page.wait_for_timeout(500)
        collapsed = page.evaluate("""() => {
          const btn = document.querySelector('.provider-toggle');
          const content = document.getElementById(btn.getAttribute('aria-controls'));
          return { expanded: btn.getAttribute('aria-expanded'),
                   collapsed: content.classList.contains('collapsed') };
        }""")
        assert collapsed["expanded"] == "false" and collapsed["collapsed"] is True, (
            f"a rejected collapse write left the provider expanded: {collapsed}")
        page.evaluate("document.querySelector('.provider-toggle').click()")
        page.wait_for_timeout(300)
        expanded = page.evaluate("""() => {
          const btn = document.querySelector('.provider-toggle');
          const content = document.getElementById(btn.getAttribute('aria-controls'));
          return { expanded: btn.getAttribute('aria-expanded'),
                   collapsed: content.classList.contains('collapsed') };
        }""")
        assert expanded["expanded"] == "true" and expanded["collapsed"] is False, (
            f"the inverse click reread the old stored value: {expanded}")
        page.evaluate("() => { Storage.prototype.setItem = window.__origSetItem; }")
        page.evaluate("document.querySelector('.provider-toggle').click()")
        page.wait_for_timeout(300)
        recovered = page.evaluate("""() => ({
          stored: JSON.parse(localStorage.getItem('mw_collapsed') || '[]'),
          expanded: document.querySelector('.provider-toggle').getAttribute('aria-expanded'),
        })""")
        assert recovered["stored"] == [slug] and recovered["expanded"] == "false", (
            f"the recovered provider write did not persist: {recovered}")


def test_round33_a_rejected_theme_write_still_toggles_and_recovers(browser, base_url):
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        fixture.goto(base_url)
        before = page.evaluate("document.documentElement.classList.contains('dark')")
        page.evaluate(_quota_script("mw_theme"), "mw_theme")
        page.click("#theme-btn")
        page.wait_for_timeout(700)
        after = page.evaluate("document.documentElement.classList.contains('dark')")
        assert after is not before, (
            f"a rejected localStorage write left the theme toggle inert: {before} -> {after}")
        page.click("#theme-btn")
        page.wait_for_timeout(700)
        back = page.evaluate("document.documentElement.classList.contains('dark')")
        assert back is before, "the inverse theme click reread the old stored value"
        page.evaluate("() => { Storage.prototype.setItem = window.__origSetItem; }")
        page.click("#theme-btn")
        page.wait_for_timeout(700)
        recovered = page.evaluate("""() => ({
          dark: document.documentElement.classList.contains('dark'),
          stored: localStorage.getItem('mw_theme'),
        })""")
        assert recovered["dark"] is True and recovered["stored"] == "dark", (
            f"the recovered theme write did not persist: {recovered}")


# ── S4-R33-6: one monotonic config generation, one apply gate ──────────────

def _config_bodies():
    old = dict(CONFIG)
    old["benchmark_interval_seconds"] = 3600
    old["metric_labels"] = dict(CONFIG["metric_labels"])
    new = dict(CONFIG)
    new["benchmark_interval_seconds"] = 111
    new["metric_labels"] = dict(CONFIG["metric_labels"], tps="TPS-NEW")
    return old, new


def _json_route(route, body, status=200):
    route.fulfill(status=status, content_type="application/json",
                  headers={"cache-control": "no-store"}, body=json.dumps(body))


def _config_state(page):
    return page.evaluate("""async () => {
      const s = await import('/frontend/js/state.js');
      return { interval: s.state.benchmarkInterval,
               tpsLabel: s.state.metricLabels.tps,
               confirmed: s.state.configConfirmed };
    }""")


def test_round33_a_stale_phase2_config_cannot_overwrite_a_newer_ws_config(browser, base_url):
    old, new = _config_bodies()
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        state = {"held": [], "calls": 0}

        def config_route(route):
            state["calls"] += 1
            if state["calls"] == 1:
                state["held"].append(route)
                return
            _json_route(route, new)

        page.route("**/api/config", config_route)
        fixture.goto(base_url, wait_for_models=False)
        page.wait_for_function("() => (window.__sockets || []).length > 0", timeout=10000)
        page.wait_for_timeout(150)
        fixture.ws({"type": "config_updated"})
        page.wait_for_function(
            "async () => { const s = await import('/frontend/js/state.js');"
            " return s.state.benchmarkInterval === 111; }", timeout=10000)
        _json_route(state["held"].pop(0), old)
        page.wait_for_timeout(2500)
        final = _config_state(page)
        assert final["interval"] == 111 and final["tpsLabel"] == "TPS-NEW", (
            "the older initial config overwrote the WS-applied config: " + repr(final))


def test_round33_a_stale_phase2_config_cannot_confirm_after_a_failed_ws_fetch(browser, base_url):
    old, _new = _config_bodies()
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        state = {"held": [], "calls": 0}

        def config_route(route):
            state["calls"] += 1
            if state["calls"] == 1:
                state["held"].append(route)
                return
            _json_route(route, {"error": "config down"}, status=503)

        page.route("**/api/config", config_route)
        fixture.goto(base_url, wait_for_models=False)
        page.wait_for_function("() => (window.__sockets || []).length > 0", timeout=10000)
        page.wait_for_timeout(150)
        fixture.ws({"type": "config_updated"})
        page.wait_for_timeout(400)
        _json_route(state["held"].pop(0), old)
        page.wait_for_timeout(1500)
        final = _config_state(page)
        assert final["confirmed"] is False, (
            "a stale phase-2 body confirmed the config and disarmed the retry: " + repr(final))
        assert final["interval"] is None, (
            "a stale phase-2 body overwrote the failed newer request: " + repr(final))


def test_round33_a_config_burst_ends_at_the_newest_request_generation(browser, base_url):
    _old, new = _config_bodies()
    bodies = [dict(new, benchmark_interval_seconds=111),
              dict(new, benchmark_interval_seconds=222),
              dict(new, benchmark_interval_seconds=3600)]
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        held = []

        def config_route(route):
            held.append(route)

        page.route("**/api/config", config_route)
        fixture.goto(base_url, wait_for_models=False)
        page.wait_for_function("() => (window.__sockets || []).length > 0", timeout=10000)
        page.wait_for_timeout(150)
        fixture.ws({"type": "config_updated"})
        page.wait_for_timeout(250)
        fixture.ws({"type": "config_updated"})
        page.wait_for_timeout(350)
        assert len(held) == 3, f"expected the initial plus two WS config requests, got {len(held)}"
        _json_route(held[2], bodies[1])          # newest request answers first
        page.wait_for_function(
            "async () => { const s = await import('/frontend/js/state.js');"
            " return s.state.benchmarkInterval === 222; }", timeout=10000)
        _json_route(held[1], bodies[0])
        page.wait_for_timeout(250)
        _json_route(held[0], bodies[2])
        page.wait_for_timeout(500)
        final = _config_state(page)
        assert final["interval"] == 222, (
            "an older config response overwrote the newest applied generation: " + repr(final))


# ── Adjacent-A: cross-tab provider/theme writes apply live ─────────────────

def test_round33_a_cross_tab_provider_write_collapses_the_open_section(browser, base_url):
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        fixture.goto(base_url)
        page.wait_for_selector(".provider-toggle", timeout=10000)
        slug = page.evaluate(
            "() => document.querySelector('.provider-section').dataset.providerSlug")
        other = context.new_page()
        other.goto(base_url, wait_until="domcontentloaded")
        other.evaluate(
            "(slug) => localStorage.setItem('mw_collapsed', JSON.stringify([slug]))", slug)
        page.wait_for_timeout(1000)
        after = page.evaluate("""() => {
          const btn = document.querySelector('.provider-toggle');
          const content = document.getElementById(btn.getAttribute('aria-controls'));
          return { expanded: btn.getAttribute('aria-expanded'),
                   collapsed: content.classList.contains('collapsed') };
        }""")
        assert after["expanded"] == "false" and after["collapsed"] is True, (
            f"a cross-tab provider collapse was not applied live: {after}")


def test_round33_a_cross_tab_theme_write_applies_live(browser, base_url):
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        fixture.goto(base_url)
        before = page.evaluate("document.documentElement.classList.contains('dark')")
        other = context.new_page()
        other.goto(base_url, wait_until="domcontentloaded")
        other.evaluate(
            "localStorage.setItem('mw_theme', '%s')" % ("light" if before else "dark"))
        page.wait_for_timeout(900)
        after = page.evaluate("document.documentElement.classList.contains('dark')")
        assert after is not before, "a cross-tab theme write did not repaint the page"
