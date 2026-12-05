"""One status vocabulary: server words, frontend presentation, one predicate.

The server owns the words (`/api/config -> status_labels`); `status.js` owns
only the per-surface membership (dot, glyph, legend, counts, chip) and the
filter predicate. These guards fail if a module goes back to spelling its own
status list, or if the filter predicate drifts from the chip declaration.
"""
from __future__ import annotations

import re

from _frontend_harness import _read, _run_plain_node

STATUS_LABELS = {
    "online": "Online",
    "degraded": "Degraded",
    "error": "Offline",
    "unknown": "Not tested yet",
}


# ── Static ownership guards ─────────────────────────────────────────────────

def test_every_status_surface_imports_the_one_presentation_module():
    for name in ("dom.js", "help.js", "filter.js"):
        source = _read(name)
        assert "from './status.js'" in source, f"{name} does not import the status module"
        for stale in ("_STATUS_WORD", "_STATUS_ITEMS", "const STATUS_DEFS"):
            assert stale not in source, f"{name} kept a second status table: {stale}"
        assert "s === 'error' || s === 'unknown'" not in source, (
            f"{name} kept the implicit offline/unknown union"
        )
    assert "statusLabels" in _read("state.js"), "state.js does not store the server vocabulary"
    assert "cfg.status_labels" in _read("state.js"), "applyConfig drops status_labels"


def test_status_words_have_one_server_owner():
    status = _read("status.js")
    # The words ship from /api/config; the presentation module must not restate
    # them (archived registry words are the one frontend-owned vocabulary).
    for word in STATUS_LABELS.values():
        assert f"'{word}'" not in status, f"status.js owns the server word {word!r}"
    assert "state.statusLabels" in status, "status.js does not read the server vocabulary"
    assert "ARCHIVED_LABELS" in status
    assert "'Archived automatically'" in status, "the pinned archive word changed"

    # The CSS-class maps are the class owner, and their keys are exactly the
    # server keys plus the transient testing state.
    fmt = _read("format.js")
    for name in ("STATUS_TEXT", "STATUS_DOT"):
        block = re.search(rf"export const {name} = \{{(.*?)\}};", fmt, re.S)
        assert block, f"{name} is missing"
        keys = set(re.findall(r"^\s*([a-z_]+):", block.group(1), re.M))
        assert keys == set(STATUS_LABELS) | {"testing"}, f"{name} keys drifted: {sorted(keys)}"


# ── Real-module behavior ────────────────────────────────────────────────────

_STATUS_STUBS = {
    "state.mjs": """
export const state = {
  statusLabels: {
    online: 'Online', degraded: 'Degraded', error: 'Offline', unknown: 'Not tested yet',
  },
  models: [], metrics: {}, providerSummaries: {}, providerOrder: [],
  colorThresholds: {},
};
export const LS = { FILTERS: 'mw_filters' };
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
export const slug = (s) => String(s ?? '').replace(/[^a-zA-Z0-9]/g, '_');
export const esc = (v) => String(v ?? '');
export const logError = () => {};
export const logInfo = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const dotHTML = () => '<span class="dot"></span>';
export const setHTML = (el, html) => { if (el) el.innerHTML = html; };
export const setText = (el, text) => { if (el) el.textContent = text; };
export const withPreservedFocus = (root, render) => render();
export const restoreFocusIfInside = () => false;
""",
    "format.mjs": """
export const TIER_TEXT = {};
export const TIER_BG = {};
export const STATUS_DOT = {
  online: 'bg-status-online', degraded: 'bg-status-degraded', error: 'bg-status-error',
  testing: 'bg-status-testing', unknown: 'bg-text-faint',
};
export const scoreTiers = () => [];
export const fmtScoreValue = (v) => String(v);
export const displayScore = (v) => String(v);
export const SCORE_UNIT = 'pts';
// filter.js imports the registry wording for its empty state; the saved-filter
// contract only exercises status normalization, but the module must load with
// the same surface it imports in production.
export const REGISTRY_COPY = {
  none: 'No models configured',
  noneBody: 'Add a provider and its models to config/models.yaml; the server applies the file automatically.',
  noResults: (n) => `${n} ${n === 1 ? 'model' : 'models'} \u00b7 no results yet`,
  loading: 'Loading models\u2026',
  failedTitle: "Can't reach the server",
  failedBody: 'Retrying automatically\u2026',
  retry: 'Retry now',
  reload: 'Reload page',
};
""",
    "chart.mjs": "export const refreshVisibleCharts = () => {};\n",
}


def _write_status_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _STATUS_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    status = _read("status.js")
    status = status.replace("'./state.js'", "'./stubs/state.mjs'")
    status = status.replace("'./format.js'", "'./stubs/format.mjs'")
    (tmp_path / "status.mjs").write_text(status, encoding="utf-8")
    filt = _read("filter.js")
    filt = filt.replace("'./state.js'", "'./stubs/state.mjs'")
    filt = filt.replace("'./utils.js'", "'./stubs/utils.mjs'")
    filt = filt.replace("'./chart.js'", "'./stubs/chart.mjs'")
    filt = filt.replace("'./format.js'", "'./stubs/format.mjs'")
    filt = filt.replace("'./status.js'", "'./status.mjs'")
    (tmp_path / "filter.mjs").write_text(filt, encoding="utf-8")


_PRELUDE = r"""
import assert from 'node:assert/strict';
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
  clear: () => store.clear(),
};
const bar = { hidden: true, addEventListener() {} };
globalThis.document = {
  getElementById: (id) => (id === 'filter-bar' ? bar : null),
  querySelectorAll: () => [],
  querySelector: () => null,
  addEventListener() {}, removeEventListener() {},
  createElement: () => ({ classList: { add() {}, remove() {} }, setAttribute() {} }),
};
globalThis.window = { innerWidth: 1280, addEventListener() {}, removeEventListener() {} };
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.requestAnimationFrame = (cb) => cb();
"""


def test_chips_and_predicate_are_one_declaration(tmp_path):
    _write_status_harness(tmp_path)
    _run_plain_node(tmp_path, _PRELUDE + r"""
const St = await import('./status.mjs');
const S = await import('./stubs/state.mjs');

assert.deepEqual(St.statusChips().map(c => c.key),
  ['all', 'online', 'degraded', 'offline', 'unknown', 'archived'],
  'the chip keys changed');
const label = (key) => St.statusChips().find(c => c.key === key).label;
assert.equal(label('offline'), 'Offline', 'the error chip lost the server word');
assert.equal(label('unknown'), 'Not tested yet', 'the unknown chip lost the server word');
assert.equal(St.statusChips().find(c => c.key === 'all').label, 'All');

// Exactly one chip matches a non-archived model; Offline no longer includes a
// never-tested model, and the explicit Not tested chip does.
const cases = [['online', 'online'], ['degraded', 'degraded'], ['error', 'offline'], ['unknown', 'unknown']];
for (const [status, expected] of cases) {
  const matches = St.statusChips()
    .map(c => c.key)
    .filter(k => k !== 'all' && St.statusMatchesFilter(k, { id: 'P::m' }, { status }));
  assert.deepEqual(matches, [expected], status + ' matched ' + JSON.stringify(matches));
}
assert.equal(St.statusMatchesFilter('offline', { id: 'P::m' }, { status: 'unknown' }), false,
  'Offline still unions the never-tested state');
assert.equal(St.statusMatchesFilter('unknown', { id: 'P::m' }, { status: 'unknown' }), true,
  'Not tested does not select a never-tested model');

// Archived is orthogonal: it is the only chip an archived model matches.
const archived = { id: 'P::a', archived: true, archived_by: 'auto' };
const archMatches = St.statusChips().map(c => c.key)
  .filter(k => k !== 'all' && St.statusMatchesFilter(k, archived, { status: 'error' }));
assert.deepEqual(archMatches, ['archived'], 'an archived model matched a live status chip');
assert.equal(St.cardStatusKey(archived, 'error'), 'archivedAuto');
assert.equal(St.statusSentence('archivedAuto'), 'archived automatically');
assert.equal(St.cardStatusKey({ id: 'P::l' }, 'unknown'), 'unknown');
assert.equal(St.statusSentence('unknown'), 'not tested yet',
  'the pinned card sentence changed');

// The transient testing row owns its word: the fleet/provider accessible name
// is built from statusSentence, so a fall-through to the unknown word made the
// count read "2 not tested yet" while the visible chip said "2 testing".
assert.equal(St.statusSentence('testing'), 'testing',
  'the testing count must not read as the never-tested state');
for (const key of Object.keys(St.STATUS_VIEW)) {
  const view = St.STATUS_VIEW[key];
  if (!view.label) continue;
  assert.equal(St.statusSentence(key), view.label.toLowerCase(),
    'a labelled state reads a different word in prose: ' + key);
}

// Legend: every row resolves a word, and the fifth state exists. The legend
// renders statusViewLabel (the label the user reads), not the raw key.
assert.ok(St.STATUS_LEGEND.includes('unknown'), 'the legend still omits the never-tested state');
const legendLabels = St.STATUS_LEGEND.map(St.statusViewLabel);
for (const key of St.STATUS_LEGEND) {
  assert.ok(St.statusViewLabel(key), 'the legend row ' + key + ' has no word');
  assert.ok(St.STATUS_VIEW[key].dot, 'the legend row ' + key + ' has no dot');
}
assert.ok(legendLabels.includes('Not tested yet'), 'the legend lost the server word');
assert.ok(legendLabels.includes('Offline'), 'the legend lost the error word');
assert.equal(St.statusViewLabel('testing'), 'Testing',
  'the transient testing row lost its visible label');

// Before /api/config the fallback is the raw key, never a second map.
S.state.statusLabels = {};
assert.equal(St.statusLabel('unknown'), 'unknown');
assert.equal(St.statusLabel('error'), 'error');
assert.equal(St.statusLabel('archivedAuto'), 'Archived automatically');
console.log('status vocabulary ok');
""")


def test_saved_filter_normalizes_a_stale_status(tmp_path):
    _write_status_harness(tmp_path)
    _run_plain_node(tmp_path, _PRELUDE + r"""
const S = await import('./stubs/state.mjs');
const F = await import('./filter.mjs');
const St = await import('./status.mjs');

// A value from an older vocabulary must not leave an active filter that hides
// every model behind a chip no surface renders.
localStorage.setItem('mw_filters', JSON.stringify({ status: 'untested' }));
F.initFilter();
assert.equal(F.filter.status, 'all', 'a stale saved status survived load');
assert.equal(F.filterActive(), false, 'a stale saved status still hides the dashboard');
assert.ok(St.statusChips().some(c => c.key === F.filter.status), 'the active chip has no row');

// The surviving chip keys keep their meaning; `offline` is still addressable.
localStorage.setItem('mw_filters', JSON.stringify({ status: 'offline' }));
const F2 = await import('./filter.mjs?second-load');
F2.initFilter();
assert.equal(F2.filter.status, 'offline', 'a valid saved status was normalized away');
assert.equal(F2.filterActive(), true, 'a valid saved status did not filter');
assert.deepEqual(St.statusChips().map(c => c.key),
  ['all', 'online', 'degraded', 'offline', 'unknown', 'archived']);
console.log('saved status filter ok');
""")


def test_a_model_without_measurements_is_untested_not_undefined(tmp_path):
    """Regression: a registry model whose metrics entry had not arrived painted
    "Status: undefined" and offered no archive word, because `cardStatusKey`
    passed the missing status straight through."""
    _write_status_harness(tmp_path)
    _run_plain_node(tmp_path, _PRELUDE + r"""
const St = await import('./status.mjs');

const live = { id: 'P::m', provider: 'P', model_id: 'm', name: 'M' };
assert.equal(St.cardStatusKey(live, undefined), 'unknown');
assert.equal(St.cardStatusKey(live, null), 'unknown', 'a null status leaked through');
assert.equal(St.cardStatusKey(live, 'error'), 'error', 'a real status must survive');
assert.equal(St.statusSentence(St.cardStatusKey(live, undefined)), 'not tested yet',
  'a model with no measurement rendered a sentence without a word');

// Archived entries own their word regardless of the missing live status.
assert.equal(St.cardStatusKey({ archived: true, archived_by: 'auto' }, undefined), 'archivedAuto');
assert.equal(St.cardStatusKey({ archived: true, archived_by: 'manual' }, undefined), 'archivedManual');
assert.equal(St.cardStatusKey({ archived: true }, undefined), 'archived');

// Total label: no key may render the literal "undefined".
assert.equal(St.statusLabel('retired'), 'Not tested yet');
assert.equal(St.statusSentence('retired'), 'not tested yet');
assert.equal(St.statusLabel(undefined), 'Not tested yet');
assert.equal(St.statusLabel(null), 'Not tested yet');
console.log('missing status ok');
""")


def test_a_model_without_measurements_filters_as_untested_not_a_type_error(tmp_path):
    """`metrics` is optional: the registry arrives before the first metrics poll.

    A non-optional read throws a TypeError inside the filter predicate, which
    aborts the whole filter pass and hides every card instead of selecting the
    never-tested state.
    """
    _write_status_harness(tmp_path)
    _run_plain_node(tmp_path, _PRELUDE + r"""
const St = await import('./status.mjs');
const live = { id: 'P::m', provider: 'P', model_id: 'm', name: 'M' };

assert.equal(St.statusMatchesFilter('unknown', live), true,
  'a model without a metrics entry is not treated as never tested');
assert.equal(St.statusMatchesFilter('offline', live), false,
  'a model without a metrics entry matched Offline');
assert.equal(St.statusMatchesFilter('all', live), true);
assert.equal(St.statusMatchesFilter('archived', live), false);

// The same predicate with an explicitly undefined third argument.
assert.equal(St.statusMatchesFilter('unknown', live, undefined), true);
console.log('missing metrics filter ok');
""")
