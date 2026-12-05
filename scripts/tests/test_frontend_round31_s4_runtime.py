"""Round-31 S4 runtime contracts for the shipped history and notification owners.

These execute the real ``modal-history.js`` over the real range owner with only
their browser leaves stubbed. They cover the findings that are decided in code:
the failed first-page repaint (S4-F2), live records buffered across a first page
(S4-F4), and the loaded-baseline/cursor cap (S4-F6). The focus-key and survivor
shapes are also pinned here; the rendered suite exercises them in a browser.
"""
from __future__ import annotations

from _frontend_harness import _BROWSER_STUB, _read, _run_plain_node
from test_frontend_history_window import (
    _HISTORY_WINDOW_PRELUDE,
    _write_history_window_harness,
)
from test_frontend_round30_s4_runtime import _HISTORY_SURFACES_PRELUDE

_ROW_HELPERS = r"""
const fail503 = (f) => f.resolve({
  ok: false, status: 503, json: async () => ({ error: 'history 503' }),
});
const pageRow = (ts, id, tps = 100) => ({
  ts_epoch: ts, row_id: id, tps, success: true,
  timestamp: new Date(ts * 1000).toISOString(),
});
const tsList = () => H.getBenchmarkHistory().map(r => r.ts_epoch);
const hasId = (id) => H.getBenchmarkHistory().some(r => String(r.row_id) === String(id));
"""


def _run_history(tmp_path, body):
    _write_history_window_harness(tmp_path)
    _run_plain_node(
        tmp_path,
        _BROWSER_STUB + _HISTORY_WINDOW_PRELUDE + _HISTORY_SURFACES_PRELUDE
        + _ROW_HELPERS + body,
    )


# ── S4-F2: a failed first page repaints its body, never a dead control ───────

def test_a_held_sort_refetch_paints_the_pending_body_and_no_dead_control(tmp_path):
    """A sort change resets has_more; the old page's Load more must not survive."""
    _run_history(tmp_path, r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [pageRow(1005, 15, 40), pageRow(1004, 14, 41)] });
await tick();
assert.ok(grid().includes('40.0'), 'setup: the first page did not render');

// A TPS click commits the new sort and starts its first page. The body is not
// allowed to keep the old time-ordered rows or the Load more the new cursor
// cannot use while the answer is held.
headers.get('tps').handlers.click();
const held = last();
assert.match(held.url, /sort=-tps/);
assert.ok(!grid().includes('40.0'), 'the pending sort refetch kept the old rows: ' + grid());
assert.equal(H._loadMoreHTML('tr'), '',
  'a Load more was painted while the reset cursor had no page');
assert.equal(headers.get('tps').attrs['aria-sort'], 'descending',
  'the committed sort was not on the visible header');
assert.equal(headers.get('time').attrs['aria-sort'], 'none');

// The 503 becomes `null` in fetchHistory, so this is the reproduced path: the
// `!data` branch must publish the failed state through the one renderer.
fail503(held);
await tick();
assert.ok(!grid().includes('40.0'), 'the failed refetch put the old sort back: ' + grid());
assert.match(note().innerHTML, /history 503/,
  'the failed refetch lost its error: ' + note().innerHTML);
assert.match(note().innerHTML, /Retry/, 'the failed refetch lost its Retry control');
assert.equal(H._loadMoreHTML('tr'), '', 'the failed refetch painted a dead Load more');
assert.equal(headers.get('tps').attrs['aria-sort'], 'descending',
  'a failed TPS refetch left the TPS header unsorted');
const beforeClick = globalThis.__fetches.length;
H._loadMoreHistory();
assert.equal(globalThis.__fetches.length, beforeClick,
  'clicking the failed sort\'s page issued a request');

// Retry re-enters the same first-page owner with the same committed sort.
H._fetchInitialHistory('P::m');
assert.match(last().url, /sort=-tps/);
reply(last(), { has_more: true, history: [pageRow(1006, 16, 9000), pageRow(1004, 14, 8000)] });
await tick();
assert.ok(grid().includes('9000.0'), 'the retry did not publish the TPS page: ' + grid());
assert.equal(headers.get('tps').attrs['aria-sort'], 'descending');
console.log('failed sort refetch repaint ok');
""")


def test_the_transport_failure_and_the_null_answer_share_one_handler(tmp_path):
    """Both failure exits must set failed and repaint, not only update a label."""
    history = _read("modal-history.js")
    assert "if (!data) {\n      _histFetchFailed(modelId, gen, seq);" in history
    assert "logTag('Modal', '\\u2190', 'Error', 'HistoryFetch'), e);\n    _histFetchFailed(modelId, gen, seq);" in history


# ── S4-F4: a live record inside the in-flight page's window is kept ─────────

def test_a_live_record_survives_a_range_reset_first_page(tmp_path):
    """The record is buffered by model+window+sort and merged in sort order."""
    _run_history(tmp_path, r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [pageRow(1005, 15, 40)] });
await tick();

// The range reset clears both caches; a record produced after the new page was
// built is inside the new window but cannot be in that page.
R._applyHistRange('1h');
let held = last();
const now = Math.floor(Date.now() / 1000);
H.prependHistoryRecord({ ...pageRow(now, 777, 7777) }, false);
assert.ok(!grid().includes('7777'), 'the buffered row was published before its page landed');
reply(held, { has_more: true, history: [pageRow(now - 60, 900, 40), pageRow(now - 120, 901, 41)] });
await tick();
assert.ok(grid().includes('7777.0'), 'the live record was dropped by the in-flight first page');
assert.deepEqual(tsList(), [now, now - 60, now - 120],
  'the merged row was not placed in -time order: ' + JSON.stringify(tsList()));

// The page can also contain the same row. The merge must dedupe by identity,
// not insert a second copy of the truth the page already has.
R._applyHistRange('7d');
held = last();
H.prependHistoryRecord({ ...pageRow(now + 1, 778, 7788) }, false);
reply(held, { has_more: true, history: [pageRow(now + 1, 778, 7788), pageRow(now - 60, 902, 40)] });
await tick();
assert.equal(H.getBenchmarkHistory().filter(r => String(r.row_id) === '778').length, 1,
  'the live row was merged twice');
assert.equal(tsList()[0], now + 1, 'the deduped row did not keep its -time position');
console.log('range-reset live record merge ok');
""")


def test_a_live_record_survives_a_sort_refetch_first_page(tmp_path):
    """The page owns the order, not the truth: the row joins in TPS order."""
    _run_history(tmp_path, r"""
H.setOpenModelKey('P::m');
R._applyHistRange('7d');
reply(last(), { has_more: true, history: [pageRow(1005, 15, 900), pageRow(1004, 14, 800)] });
await tick();

headers.get('tps').handlers.click();
const held = last();
assert.match(held.url, /sort=-tps/);
H.prependHistoryRecord({ ...pageRow(1003, 13, 700) }, false);
assert.ok(!grid().includes('700'), 'the buffered row was published under the stale sort');

reply(held, { has_more: true, history: [pageRow(1005, 15, 900), pageRow(1004, 14, 800)] });
await tick();
assert.ok(hasId('13'), 'the live record was dropped by the in-flight sort refetch');
assert.deepEqual(tsList(), [1005, 1004, 1003],
  'the merged row was appended at the bottom instead of TPS order: ' + JSON.stringify(tsList()));
console.log('sort-refetch live record merge ok');
""")


# ── S4-F6: the cap keeps loaded pages and the in-flight cursor ──────────────

def _load_200_rows():
    return r"""
async function load200() {
  H.setOpenModelKey('P::m');
  R._applyHistRange('7d');
  reply(last(), { has_more: true, history: Array.from({ length: 50 }, (_, i) => pageRow(1000 - i, 1000 + i)) });
  await tick();
  for (let page = 0; page < 3; page++) {
    H._loadMoreHistory();
    const f = last();
    reply(f, {
      has_more: true,
      history: Array.from({ length: 50 }, (_, i) => pageRow(950 - page * 50 - i, 2000 + page * 50 + i)),
    });
    await tick();
  }
  assert.equal(H.getBenchmarkHistory().length, 200, 'setup: the three pages did not append');
}
"""


def test_a_live_row_does_not_shrink_200_loaded_rows_or_the_next_page(tmp_path):
    """200 loaded + a live row + the next page: no shrink, no cursor gap."""
    _run_history(tmp_path, _load_200_rows() + r"""
await load200();
const oldestLoaded = H.getBenchmarkHistory()[H.getBenchmarkHistory().length - 1];
assert.equal(oldestLoaded.ts_epoch, 801);

// The shipped caller's cap; the history owner now derives the budget itself.
H.prependHistoryRecord({ ...pageRow(1005, 3005, 7777) }, false, 150);
assert.equal(H.getBenchmarkHistory().length, 201,
  'a live result trimmed pages the reader explicitly loaded');
assert.ok(hasId(String(oldestLoaded.row_id)),
  'the live result removed the oldest loaded row');

// Hold the next page and deliver another live row: the page's cursor row is
// the oldest loaded row and must survive until the page lands.
H._loadMoreHistory();
const held = last();
assert.equal(new URL(held.url, 'https://example.test').searchParams.get('before'), '801');
H.prependHistoryRecord({ ...pageRow(1006, 3006, 7778) }, false, 150);
assert.ok(hasId(String(oldestLoaded.row_id)),
  'the in-flight cursor row was trimmed before its page landed');

reply(held, {
  has_more: false,
  history: Array.from({ length: 50 }, (_, i) => pageRow(800 - i, 4000 + i)),
});
await tick();
assert.equal(H.getBenchmarkHistory().length, 252,
  'the next page did not append to the loaded baseline');
assert.ok(hasId(String(oldestLoaded.row_id)), 'the landed page left the cursor row absent');
const merged = tsList();
const cursorAt = merged.indexOf(801);
assert.ok(cursorAt >= 0, 'the cursor row is missing from the merged cache');
assert.deepEqual(merged.slice(cursorAt, cursorAt + 4), [801, 800, 799, 798],
  'the page boundary has a gap: ' + JSON.stringify(merged.slice(Math.max(0, cursorAt - 2), cursorAt + 4)));
assert.deepEqual(tsList(), [...tsList()].sort((a, b) => b - a),
  'the merged cache is not in -time order');
console.log('loaded baseline cap ok');
""")


def test_the_in_flight_cursor_row_survives_a_live_buffer_overflow(tmp_path):
    """Even past the live buffer, trimming skips the row the page is cursored on."""
    _run_history(tmp_path, _load_200_rows() + r"""
await load200();
H._loadMoreHistory();
const held = last();
const cursor = H.getBenchmarkHistory()[H.getBenchmarkHistory().length - 1];
assert.equal(cursor.ts_epoch, 801);
// 200 loaded rows + 51 live rows exceeds baseline (200) + one live page (50);
// the cap trims one row, and that row must not be the in-flight cursor.
for (let i = 0; i < 51; i++) {
  H.prependHistoryRecord({ ...pageRow(2001 + i, 5000 + i, 100 + i) }, false, 150);
}
assert.ok(hasId(String(cursor.row_id)),
  'the in-flight cursor row was trimmed by the live cap');
reply(held, { has_more: false, history: [pageRow(800, 6000)] });
await tick();
assert.ok(hasId(String(cursor.row_id)), 'the landed page left the cursor row absent');
assert.ok(hasId('6000'), 'the page did not append');
console.log('cursor pin cap ok');
""")


# ── Shapes owned by the focus and notification surfaces ─────────────────────

def test_the_rebuilt_controls_carry_stable_focus_keys():
    dom = _read("dom.js")
    modal = _read("modal.js")
    notes = _read("notifications.js")
    assert 'data-focus-key="prov:${esc(name)}"' in dom
    assert 'data-focus-key="prov:${esc(entry.provider)}"' in modal
    assert 'data-focus-key="${esc(toolKey)}"' in modal
    assert 'data-focus-key="audit-eval:${esc(errId)}"' in modal
    assert 'data-focus-key="notif:empty-cta"' in notes


def test_the_survivor_is_chosen_from_the_removed_controls_surface():
    history = _read("modal-history.js")
    utils = _read("utils.js")
    assert "function _renderedFocusTarget(el)" in history
    assert "return isRendered(el) ? el : null;" in history
    assert "export function isRendered(el)" in utils
    assert "export function focusIfRendered(el)" in utils
    assert "key === 'load:acc' || key.startsWith('row:acc:') || key.startsWith('day:acc:')" in history
    assert "return _lastAccordionRow(root) || _historyTabControl(root);" in history
    assert "return _tableTimeHeader(root) || _historyTabControl(root);" in history


def test_toast_removal_has_one_owner_that_moves_focus_first():
    notes = _read("notifications.js")
    assert "function dismissToast(el, { immediate = false } = {})" in notes
    assert "dismissToast(container.children[0], { immediate: true });" in notes
    assert "function _focusAfterToastRemoval(el)" in notes
    assert "_focusAfterToastRemoval(el);" in notes
    assert "el.nextElementSibling?.querySelector('.toast-dismiss')" in notes
