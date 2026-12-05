"""Round-32 S4 prevention tests (audit copy plus the recheck gaps).

Every case names the observed defect and asserts the correct contract, so the
file is expected to fail on the release tree and pass once the owner is fixed.
"""
from __future__ import annotations

import time

from _frontend_fixture import (
    _NOTIF_SEED,
    Fixture,
    _live,
    _new_fixture,
    _now,
    _open,
    _result,
    _wait_rows,
)
from _frontend_harness import _BROWSER_STUB, run_node
from test_frontend_history_window import (
    _HISTORY_WINDOW_PRELUDE,
    _write_history_window_harness,
)
from test_frontend_round30_s4_runtime import _HISTORY_SURFACES_PRELUDE

# ── Node contracts over the shipped history owner ──────────────────────────

_HISTORY_PRELUDE = (
    _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + _HISTORY_SURFACES_PRELUDE + r"""
const pageRow = (ts, id, tps = 100) => ({
  ts_epoch: ts, row_id: id, tps, success: true,
  timestamp: new Date(ts * 1000).toISOString(),
});
""")


def test_s4_r32_the_live_cap_never_evicts_a_loaded_page_row(tmp_path):
    """A batch of live rows trims the oldest *live* row, not a loaded page row."""
    _write_history_window_harness(tmp_path)
    run_node(tmp_path, _HISTORY_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: Array.from({ length: 50 }, (_, i) => pageRow(1000 - i, 1000 + i)) });
await tick();
for (let page = 0; page < 3; page++) {
  H._loadMoreHistory();
  reply(last(), { has_more: true, history: Array.from({ length: 50 }, (_, i) => pageRow(950 - page * 50 - i, 2000 + page * 50 + i)) });
  await tick();
}
// Hold the next page and deliver one scheduler round: 51 live results.
H._loadMoreHistory();
const held = last();
for (let i = 0; i < 51; i++) {
  H.prependHistoryRecord(pageRow(2001 + i, 5000 + i, 100 + i), false);
}
const ts = H.getBenchmarkHistory().map(r => r.ts_epoch);
assert.ok(ts.includes(802),
  'a loaded page row (802) was evicted by the live cap: tail=' + ts.slice(-6).join(','));
reply(held, { has_more: false, history: [pageRow(800, 6000)] });
await tick();
const after = H.getBenchmarkHistory().map(r => r.ts_epoch);
const i803 = after.indexOf(803);
assert.deepEqual(after.slice(i803, i803 + 3), [803, 802, 801],
  'the landed page left a hole where the evicted row was: ' + after.slice(i803, i803 + 4).join(','));
""")


def test_s4_r32_hiding_the_sorted_column_mid_fetch_cannot_publish_a_false_empty(tmp_path):
    """The effective sort changed; the in-flight page must be superseded."""
    _write_history_window_harness(tmp_path)
    run_node(tmp_path, _HISTORY_PRELUDE + r"""
const store = new Map([['mw_table_cols', '1']]);
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: Array.from({ length: 50 }, (_, i) => pageRow(1000 - i, 100 + i, 40 + i)) });
await tick();
headers.get('p99').handlers.click();
const held = last();
// The + Columns toggle hides the sorted tier-2 column while its page is held.
store.set('mw_table_cols', '0');
if (H._syncHistoryOrder()) H._fetchInitialHistory('P::m');
else H._renderSortedData(true);
reply(held, { has_more: true, history: Array.from({ length: 200 }, (_, i) => pageRow(2000 - i, 500 + i, 9)) });
await tick();
const rows = (grid().match(/data-history-key/g) || []).length;
const noteText = note().textContent || '';
assert.ok(!(rows === 0 && /No records in this window/.test(noteText)),
  'a 200-row answer was published as an empty Time table with a false empty note');
// And the effective sort must own a usable request, not a dead pending state.
assert.ok(rows > 0 || /Could not load history/.test(noteText),
  'the table is blank with no rows and no failure/retry: rows=' + rows + ' note=' + JSON.stringify(noteText));
""")


def test_s4_r32_a_buffered_live_row_missing_the_sorted_field_is_not_dropped(tmp_path):
    """The buffered merge places a NULL row last; it never drops it silently."""
    _write_history_window_harness(tmp_path)
    run_node(tmp_path, _HISTORY_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [pageRow(1005, 15, 40), pageRow(1004, 14, 41)] });
await tick();
headers.get('tps').handlers.click();
const held = last();
const before = globalThis.__fetches.length;
// A failed benchmark result has no tps; the server's NULL-last order is its place.
H.prependHistoryRecord({ ts_epoch: 1006, row_id: 16, success: false, tps: null,
  timestamp: new Date(1006 * 1000).toISOString() }, false);
reply(held, { has_more: true, history: [pageRow(1005, 15, 900), pageRow(1004, 14, 800)] });
await tick();
const row = H.getBenchmarkHistory().find(r => String(r.row_id) === '16');
const refetched = globalThis.__fetches.length > before + 1;
assert.ok(row || refetched,
  'the buffered live record was dropped without a refetch; cache=' +
  H.getBenchmarkHistory().map(r => r.row_id).join(','));
""")


# ── Rendered contracts ─────────────────────────────────────────────────────

def test_s4_r32_a_mobile_live_prepend_keeps_the_scrolled_accordion_row(browser, base_url):
    """The visible surface at <640 px is the accordion; anchor on it."""
    fixture = _new_fixture(browser, base_url, viewport={"width": 390, "height": 844},
                           history_pages=[{"count": 50, "has_more": True}])
    page = fixture.page
    try:
        _open(fixture)
        page.wait_for_function(
            "() => document.querySelectorAll('#history-accordion [data-acc-row]').length === 50",
            timeout=15000)

        def first_visible():
            return page.evaluate("""() => {
              const ms = document.getElementById('modal-scroll');
              const top = ms.getBoundingClientRect().top;
              const rows = [...document.querySelectorAll('#history-accordion [data-acc-row]')];
              const first = rows.find(r => r.getBoundingClientRect().bottom > top);
              return {
                key: first?.dataset?.accRowKey || '',
                offset: first ? first.getBoundingClientRect().top - top : null,
              };
            }""")

        def offset_of(key):
            return page.evaluate("""(key) => {
              const ms = document.getElementById('modal-scroll');
              const top = ms.getBoundingClientRect().top;
              const row = [...document.querySelectorAll('#history-accordion [data-acc-row]')]
                .find(r => r.dataset.accRowKey === key);
              return {
                found: !!row,
                key,
                offset: row ? row.getBoundingClientRect().top - top : null,
              };
            }""", key)

        page.evaluate("() => { document.getElementById('modal-scroll').scrollTop = 700; }")
        start = first_visible()
        assert start["key"], "the accordion rows carry no stable data-acc-row-key"
        fixture.ws(_result(_live(int(_now()), 9401, 7777)))
        page.wait_for_timeout(500)
        end = offset_of(start["key"])
        assert end["found"], f"the anchored row {start['key']} disappeared"
        assert abs((end["offset"] or 0) - (start["offset"] or 0)) <= 1.5, (start, end)
    finally:
        fixture.context.close()


_DENY_STORAGE = r"""
Object.defineProperty(window, 'localStorage', {
  configurable: true,
  get() { throw new DOMException('storage denied', 'SecurityError'); },
});
"""


def test_s4_r32_storage_denied_still_renders_the_dashboard(browser, base_url):
    """A storage SecurityError must degrade, never abort init before the fetch."""
    context = browser.new_context(viewport={"width": 1280, "height": 900},
                                  service_workers="block")
    page = context.new_page()
    fixture = Fixture(page, init_script=_DENY_STORAGE)
    try:
        fixture.goto(base_url, wait_for_models=False)
        page.wait_for_timeout(2500)
        cards = page.evaluate("document.querySelectorAll('[data-model-key]').length")
        assert cards > 0, "storage denial left the dashboard on the loading skeleton"
        assert fixture.errors == [], fixture.errors
    finally:
        context.close()


def test_s4_r32_a_history_retry_keeps_focus_inside_the_dialog(browser, base_url):
    fixture = _new_fixture(browser, base_url,
                           history_pages=[{"count": 50, "has_more": True},
                                          {"count": 50, "has_more": False}])
    page = fixture.page
    try:
        _open(fixture)
        _wait_rows(page, 50)
        fixture.hold_history = lambda p: p.get("sort") == "-tps"
        page.click('#history-grid th[data-sort="tps"]')
        page.wait_for_timeout(300)
        fixture.fulfill_held(503)
        page.wait_for_timeout(500)
        page.evaluate("document.querySelector('#hist-empty-note .hist-retry')?.focus()")
        assert page.evaluate(
            "() => document.activeElement?.classList?.contains('hist-retry')") is True
        fixture.hold_history = None
        page.click("#hist-empty-note .hist-retry")
        page.wait_for_timeout(700)
        focused = page.evaluate("""() => ({
          body: document.activeElement === document.body,
          modal: !!document.getElementById('modal')?.contains(document.activeElement),
          tag: document.activeElement?.tagName || '',
        })""")
        assert not focused["body"], "the history Retry dropped focus to <body>"
        assert focused["modal"], "focus left the open dialog: " + repr(focused)

        # A retry that fails again uses the same pending repaint and must keep
        # focus in the dialog too.
        fixture.hold_history = lambda p: p.get("sort") == "tps"
        page.click('#history-grid th[data-sort="tps"]')  # descending -> ascending
        page.wait_for_timeout(300)
        assert fixture.held, "the second failed sort request was not held"
        fixture.fulfill_held(503)
        page.wait_for_timeout(500)
        page.evaluate("document.querySelector('#hist-empty-note .hist-retry')?.focus()")
        fixture.hold_history = lambda p: p.get("sort") == "tps"
        page.click("#hist-empty-note .hist-retry")
        page.wait_for_timeout(300)
        assert fixture.held, "the failed retry was not held"
        fixture.fulfill_held(503)
        page.wait_for_timeout(500)
        focused = page.evaluate("""() => ({
          body: document.activeElement === document.body,
          modal: !!document.getElementById('modal')?.contains(document.activeElement),
        })""")
        assert not focused["body"], "the failed history Retry dropped focus to <body>"
        assert focused["modal"], "focus left the open dialog after a second failure: " + repr(focused)
    finally:
        fixture.context.close()


def test_s4_r32_a_chart_retry_keeps_focus_inside_the_dialog(browser, base_url):
    fixture = _new_fixture(browser, base_url)
    page = fixture.page
    try:
        _open(fixture)
        state = {"fail": False}
        orig = fixture._metrics

        def metrics(route, params):
            if params.get("type") == "modal" and state["fail"]:
                return fixture._json(route, {"error": "chart 503"}, 503)
            return orig(route, params)

        fixture._metrics = metrics
        state["fail"] = True
        page.click('#modal-body [data-range="1h"]')
        page.wait_for_selector('#chart-ph-modal-chart .chart-retry', timeout=10000)
        page.evaluate("document.querySelector('#chart-ph-modal-chart .chart-retry')?.focus()")
        state["fail"] = False
        page.evaluate("document.querySelector('#chart-ph-modal-chart .chart-retry')?.click()")
        page.wait_for_timeout(1200)
        focused = page.evaluate("""() => ({
          body: document.activeElement === document.body,
          modal: !!document.getElementById('modal')?.contains(document.activeElement),
          tag: document.activeElement?.tagName || '',
        })""")
        assert not focused["body"], "the chart Retry dropped focus to <body>"
        assert focused["modal"], "focus left the open dialog: " + repr(focused)

        # A second failure replaces the placeholder again; the helper must hand
        # focus off before that write as well.
        state["fail"] = True
        page.click('#modal-body [data-range="1d"]')
        page.wait_for_selector('#chart-ph-modal-chart .chart-retry', timeout=10000)
        page.evaluate("document.querySelector('#chart-ph-modal-chart .chart-retry')?.focus()")
        page.evaluate("document.querySelector('#chart-ph-modal-chart .chart-retry')?.click()")
        page.wait_for_timeout(900)
        focused = page.evaluate("""() => ({
          body: document.activeElement === document.body,
          modal: !!document.getElementById('modal')?.contains(document.activeElement),
        })""")
        assert not focused["body"], "the failed chart Retry dropped focus to <body>"
        assert focused["modal"], "focus left the open dialog after a second failure: " + repr(focused)
    finally:
        fixture.context.close()


def test_s4_r32_the_empty_state_cta_moves_focus_into_the_settings_view(browser, base_url):
    context = browser.new_context(viewport={"width": 1280, "height": 900},
                                  service_workers="block")
    page = context.new_page()
    fixture = Fixture(page, init_script=_NOTIF_SEED)
    try:
        fixture.goto(base_url)
        page.wait_for_timeout(700)
        page.click("#notify-btn")
        page.wait_for_selector("#notif-dropdown-list .notif-empty-cta", timeout=10000)
        page.wait_for_function(
            "() => document.activeElement?.classList?.contains('notif-close-btn')",
            timeout=5000)
        page.evaluate("document.querySelector('#notif-dropdown-list .notif-empty-cta').focus()")
        page.keyboard.press("Enter")
        page.wait_for_timeout(300)
        focused = page.evaluate("""() => ({
          body: document.activeElement === document.body,
          panel: !!document.getElementById('notif-panel')?.contains(document.activeElement),
          settings: document.getElementById('notif-view-settings')
            ?.classList.contains('notif-view-active'),
        })""")
        assert focused["settings"], "the CTA did not open the settings view"
        assert not focused["body"], "the empty-state CTA dropped focus to <body>"
        assert focused["panel"], "focus left the open notification panel: " + repr(focused)
    finally:
        context.close()


# ── Recheck gaps: the adjacent paths the eight cases left open ──────────────

_NULL_STORAGE = r"""
// Some embedded/privacy modes expose localStorage as null rather than throwing
// on access. The module accessor must treat it exactly like a denied store.
Object.defineProperty(window, 'localStorage', {
  configurable: true,
  get() { return null; },
});
"""


def test_s4_r32_null_storage_still_renders_the_dashboard(browser, base_url):
    """A null engine store is the same supported degradation as a denied one."""
    context = browser.new_context(viewport={"width": 1280, "height": 900},
                                  service_workers="block")
    page = context.new_page()
    fixture = Fixture(page, init_script=_NULL_STORAGE)
    try:
        fixture.goto(base_url, wait_for_models=False)
        page.wait_for_timeout(2500)
        state = page.evaluate("""() => ({
          cards: document.querySelectorAll('[data-model-key]').length,
          nullStore: window.localStorage === null,
        })""")
        assert state["nullStore"], "the null-storage engine state was not installed"
        assert state["cards"] > 0, "null storage left the dashboard on the loading skeleton"
        assert fixture.errors == [], fixture.errors
    finally:
        context.close()


def test_s4_r32_a_cross_tab_column_hide_cannot_publish_the_old_sort(browser, base_url):
    """N1: another tab's storage write must invalidate the in-flight sorted page."""
    context = browser.new_context(viewport={"width": 1280, "height": 900},
                                  service_workers="block")
    page = context.new_page()
    other = context.new_page()
    fixture = Fixture(page, history_pages=[{"count": 50, "has_more": True}])
    try:
        fixture.goto(base_url)
        # Tier-2 columns must be visible for the P99 header to exist at all.
        page.evaluate("localStorage.setItem('mw_table_cols', '1')")
        _open(fixture)
        _wait_rows(page, 50)

        fixture.hold_history = lambda p: p.get("sort") == "-p99"
        page.click('#history-grid th[data-sort="p99"]')
        page.wait_for_timeout(300)
        assert fixture.held, "the P99 sort request was not held"

        other.goto(base_url, wait_until="domcontentloaded")
        other.evaluate("localStorage.setItem('mw_table_cols', '0')")
        page.wait_for_timeout(700)
        assert fixture.history_calls[-1]["sort"] == "-time", (
            "the cross-tab column hide did not start the current sort's page: "
            + repr(fixture.history_calls[-1]))

        # The held page is the old sort's answer. Its rows are deliberately in
        # P99 order (ascending timestamps), so publishing it under Time desc is
        # visibly wrong.
        now = int(_now())
        stale = [
            {"row_id": f"91{i:03d}", "ts_epoch": now - 300 + i * 100,
             "timestamp": time.strftime(
                 "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 300 + i * 100)),
             "test_type": "benchmark", "success": True, "available": True,
             "tps": 30 - i * 10, "ttft_ms": 500, "raw_p99_itl_ms": 20,
             "stall_count": 0, "chunk_token_ratio": 1.1,
             "effective_itl_tail_ratio": 1.5, "network_jitter_ms": 1}
            for i in range(3)
        ]
        fixture.fulfill_held(200, {"has_more": False, "history": stale})
        page.wait_for_timeout(500)
        state = page.evaluate("""() => ({
          keys: [...document.querySelectorAll('#history-grid tbody tr[data-history-key]')]
            .map(tr => tr.dataset.historyKey),
          timeSort: document.querySelector('#history-grid th[data-sort="time"]')
            ?.getAttribute('aria-sort'),
          p99Header: !!document.querySelector('#history-grid th[data-sort="p99"]'),
        })""")
        assert not any(key.startswith("91") for key in state["keys"]), (
            "the old sort's rows were published after the cross-tab hide: " + repr(state))
        assert state["keys"], "the refetched Time page is blank: " + repr(state)
        assert state["timeSort"] == "descending", state
        assert state["p99Header"] is False, state
        assert not fixture.errors, fixture.errors
    finally:
        context.close()


def test_s4_r32_a_clean_health_accordion_row_keeps_the_mobile_anchor(browser, base_url):
    """Health rows have no detail/focus key; the anchor needs data-acc-row-key."""
    fixture = _new_fixture(browser, base_url, viewport={"width": 390, "height": 844},
                           history_pages=[{"count": 50, "has_more": True}])
    page = fixture.page
    try:
        _open(fixture)
        page.wait_for_function(
            "() => document.querySelectorAll('#history-accordion [data-acc-row]').length === 50",
            timeout=15000)
        page.click("#hist-tab-health")
        page.wait_for_timeout(500)
        page.wait_for_function(
            "() => document.querySelectorAll('#history-accordion [data-acc-row]').length === 50",
            timeout=15000)
        clean = page.evaluate("""() => {
          const rows = [...document.querySelectorAll('#history-accordion .acc-item')];
          const noFocus = rows.filter(r => !r.querySelector('[data-focus-key]'));
          return {
            rows: rows.length,
            clean: noFocus.length,
            key: noFocus[0]?.dataset?.accRowKey || '',
          };
        }""")
        assert clean["clean"] > 0, "the health fixture produced no clean (detail-free) row: " + repr(clean)
        assert clean["key"], "a clean health row carries no data-acc-row-key"

        def first_visible():
            return page.evaluate("""() => {
              const ms = document.getElementById('modal-scroll');
              const top = ms.getBoundingClientRect().top;
              const rows = [...document.querySelectorAll('#history-accordion [data-acc-row]')];
              const first = rows.find(r => r.getBoundingClientRect().bottom > top);
              return { key: first?.dataset?.accRowKey || '',
                       offset: first ? first.getBoundingClientRect().top - top : null };
            }""")

        def offset_of(key):
            return page.evaluate("""(key) => {
              const ms = document.getElementById('modal-scroll');
              const top = ms.getBoundingClientRect().top;
              const row = [...document.querySelectorAll('#history-accordion [data-acc-row]')]
                .find(r => r.dataset.accRowKey === key);
              return { found: !!row, key,
                       offset: row ? row.getBoundingClientRect().top - top : null };
            }""", key)

        page.evaluate("() => { document.getElementById('modal-scroll').scrollTop = 700; }")
        start = first_visible()
        assert start["key"], "the clean health accordion has no row identity to track"
        live = _live(int(_now()), 9402, 44)
        live["test_type"] = "health"
        fixture.ws(_result(live))
        page.wait_for_timeout(500)
        end = offset_of(start["key"])
        assert end["found"], f"the clean health row {start['key']} disappeared"
        assert abs((end["offset"] or 0) - (start["offset"] or 0)) <= 1.5, (start, end)
        assert not fixture.errors, fixture.errors
    finally:
        fixture.context.close()


def test_s4_r32_a_large_model_full_tps_page_keeps_a_null_tps_live_row(tmp_path):
    """A 200-row TPS page cannot contain a NULL row; the merge must place it."""
    _write_history_window_harness(tmp_path)
    run_node(tmp_path, _HISTORY_PRELUDE + r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [pageRow(1005, 15, 40)] });
await tick();
headers.get('tps').handlers.click();
const held = last();
const before = globalThis.__fetches.length;
// A failed benchmark has no tps. With 200 non-null rows in the TPS page, the
// server's NULL-last ordering means that page (LIMIT 200) cannot contain it.
H.prependHistoryRecord({ ts_epoch: 5000, row_id: 999, success: false, tps: null,
  timestamp: new Date(5000 * 1000).toISOString() }, false);
reply(held, { has_more: true,
  history: Array.from({ length: 200 }, (_, i) => pageRow(2000 - i, 5000 + i, 1000 - i)) });
await tick();
const rows = H.getBenchmarkHistory();
const row = rows.find(r => String(r.row_id) === '999');
assert.ok(row, 'the buffered NULL-TPS row was dropped by a full sorted page; ids=' +
  rows.slice(0, 3).map(r => r.row_id).join(',') + '...' + rows.slice(-3).map(r => r.row_id).join(','));
assert.equal(String(rows[rows.length - 1].row_id), '999',
  'the NULL-TPS row was not placed last: tail=' + rows.slice(-3).map(r => r.row_id).join(','));
assert.equal(globalThis.__fetches.length, before,
  'the merge guessed a refetch that a full sorted page cannot satisfy');
console.log('large-model NULL-TPS merge ok');
""")
