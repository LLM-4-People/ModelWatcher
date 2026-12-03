"""Round-9 A3 measurement/range regressions.

Each test encodes a defect reproduced on 73c2109:

- an exact +5.0 score move read ``stable`` for 10 of the 501 one-decimal
  50-100 pairs (``65.1 - 60.1 == 4.999999999999993``) while the published
  ``change`` printed +5.0, and the provider aggregate then flipped the same
  models to ``improving 5.0``;
- the health view published ``0.6666666666666666`` after the cross-type marker
  merge instead of the documented 3-dp rate;
- opening an archived / data-less model rewrote the global saved chart and
  history range to ``max``, so every later model opened All-time;
- the chart-custom comment claimed the absolute pair was restored verbatim
  while ``resolveRangeKey`` revalidates it (history custom keeps its pair);
- an all-time history table with zero rows said "No records in this window."
"""
import re
import time

import pytest
from _config_helpers import configured_module as _configured  # noqa: F401 - pytest fixture
from _frontend_harness import _read, _run_node, _write_history_harness
from test_frontend_ui_contract import (
    _DOM_PRELUDE,
    _run_plain_node,
    _write_dom_harness,
)

from backend.metrics import make_cache_entry
from backend.state import c, model_cache
from backend.stats import (
    _median_trend,
    _score_trend_entry,
    build_chart_response,
    build_history_response,
    build_summary_response,
    compute_trends,
    entry_trends,
    round_bucket_rate,
)

T0 = 1_700_000_000.0
SCORE_PAIRS = [(tenth / 10, tenth / 10 + 5.0) for tenth in range(500, 951)]
# The pairs whose double subtraction lands a few ulps BELOW the exact 5.0.
INEXACT_FIVE_POINT_PAIRS = [pair for pair in SCORE_PAIRS if pair[1] - pair[0] < 5.0]


def _record(ts, *, test_type="benchmark", available=True, degraded=False,
            consistency_score=80.0, ttft_ms=100.0, tps=50.0):
    return {
        "ts_epoch": float(ts),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": available,
        "success": available,
        "degraded": degraded,
        "tps": tps if available else None,
        "ttft_ms": ttft_ms if available else None,
        "stall_count": 0 if available else None,
        "raw_p99_itl_ms": 20.0 if available else None,
        "chunk_token_ratio": 1.5 if available else None,
        "effective_itl_tail_ratio": 2.0 if available else None,
        "consistency_score": consistency_score if available else None,
        "speed_score": 70.0 if available else None,
        "request_id": f"{test_type}-{ts}",
    }


def _score_records(baseline, recent):
    """Seven baseline benchmarks then three recent ones (the 75/25 split)."""
    return [_record(T0 + i, consistency_score=baseline if i < 7 else recent)
            for i in range(10)]


# ── A3-01: the direction must follow the change that is published ───────────

def test_every_exact_five_point_score_move_reads_improving():
    """All 451 one-decimal pairs, not just the handful the probe sampled."""
    wrong = []
    for baseline, recent in SCORE_PAIRS:
        trend = compute_trends(_score_records(baseline, recent))["consistency_score"]
        if trend["direction"] != "improving" or trend["change"] != 5.0:
            wrong.append((baseline, trend))
    assert not wrong, wrong


@pytest.mark.parametrize("baseline,recent", [(60.0, 65.0), (60.1, 65.1),
                                             (65.1, 70.1), (99.1, 104.1)])
def test_an_exact_five_point_reliability_move_reads_improving(baseline, recent):
    """R publishes one decimal, so its boundary tolerance is half that step."""
    trend = _score_trend_entry("reliability_score", baseline, recent, 3)
    assert trend == {
        "direction": "improving", "change": 5.0, "unit": "pts", "data_points": 3,
    }, trend


def test_a_four_point_six_move_stays_stable_at_model_and_provider():
    trend = compute_trends(_score_records(80.0, 84.6))["consistency_score"]
    assert trend["direction"] == "stable", trend
    assert trend["change"] == 4.6, trend

    aggregate = _median_trend([trend] * 3, signed=True, metric="consistency_score")
    assert aggregate["direction"] == "stable", aggregate
    assert aggregate["change"] == 4.6, aggregate
    assert aggregate["data_points"] == 9, aggregate


def test_the_provider_even_count_straddle_classifies_the_change_it_publishes():
    """An even model count splits the median between stable and +5.0.

    The median of 4.9 and 5.0 is 4.95, which the UI prints as +5.0. Three
    unanimous models never produce this value, so the raw-median-direction
    revision read "stable 5.0" while every model read improving. The provider
    must classify the same rounded number it publishes.
    """
    trends = [
        {"direction": "improving", "change": 4.9, "unit": "pts", "data_points": 3},
        {"direction": "improving", "change": 5.0, "unit": "pts", "data_points": 3},
    ]
    aggregate = _median_trend(trends, signed=True, metric="consistency_score")
    assert aggregate["change"] == 5.0, aggregate
    assert (aggregate["direction"] == "stable") == (
        abs(aggregate["change"]) < 5.0), aggregate
    assert aggregate["data_points"] == 6, aggregate


@pytest.mark.parametrize("baseline,recent", INEXACT_FIVE_POINT_PAIRS)
def test_the_provider_agrees_with_a_unanimous_five_point_model(baseline, recent):
    trend = compute_trends(_score_records(baseline, recent))["consistency_score"]
    aggregate = _median_trend([trend] * 3, signed=True, metric="consistency_score")
    assert aggregate["direction"] == trend["direction"], (trend, aggregate)
    assert aggregate["change"] == trend["change"] == 5.0, (trend, aggregate)


def test_the_provider_agrees_with_a_unanimous_reliability_model():
    model = _score_trend_entry("reliability_score", 65.1, 70.1, 3)
    aggregate = _median_trend([model] * 3, signed=False, metric="reliability_score")
    assert aggregate["direction"] == "improving", aggregate
    assert aggregate["change"] == 5.0, aggregate


# The published-number invariant, swept across the boundary on a 0.01 grid:
# a user must never see ``stable`` beside a threshold-sized magnitude, and the
# provider must classify the same number its models publish.
TREND_GRID = [round(4.90 + index * 0.01, 2) for index in range(21)]


@pytest.mark.parametrize("delta", TREND_GRID)
def test_score_trend_prints_and_classifies_the_same_rounded_change(delta):
    trend = compute_trends(_score_records(60.0, 60.0 + delta))["consistency_score"]
    assert (trend["direction"] == "stable") == (abs(trend["change"]) < 5.0), trend
    aggregate = _median_trend(
        [trend] * 3, signed=True, metric="consistency_score",
    )
    assert (aggregate["direction"] == "stable") == (abs(aggregate["change"]) < 5.0), aggregate
    assert aggregate["direction"] == trend["direction"], (trend, aggregate)
    assert aggregate["change"] == trend["change"], (trend, aggregate)


@pytest.mark.parametrize("delta", TREND_GRID)
def test_reliability_trend_prints_and_classifies_the_same_rounded_change(delta):
    trend = _score_trend_entry("reliability_score", 60.0, 60.0 + delta, 3)
    assert (trend["direction"] == "stable") == (trend["change"] < 5.0), trend
    aggregate = _median_trend(
        [trend] * 3, signed=False, metric="reliability_score",
    )
    assert (aggregate["direction"] == "stable") == (aggregate["change"] < 5.0), aggregate
    assert aggregate["direction"] == trend["direction"], (trend, aggregate)
    assert aggregate["change"] == trend["change"], (trend, aggregate)


@pytest.mark.parametrize("delta", TREND_GRID)
def test_availability_trend_prints_and_classifies_the_same_rounded_change(delta):
    trend = _score_trend_entry("available", 90.0, 90.0 + delta, 20)
    assert (trend["direction"] == "stable") == (trend["change"] < 5.0), trend
    aggregate = _median_trend([trend] * 3, signed=False, metric="available")
    assert (aggregate["direction"] == "stable") == (aggregate["change"] < 5.0), aggregate
    assert aggregate["direction"] == trend["direction"], (trend, aggregate)
    assert aggregate["change"] == trend["change"], (trend, aggregate)


def test_availability_trend_uses_the_same_published_rule_in_compute_trends():
    """90% baseline checks vs 95% recent checks is +5 pp, not a stable +5."""
    records = [_record(T0 + i) for i in range(54)]
    records += [_record(T0 + 54 + i, available=False) for i in range(6)]
    records += [_record(T0 + 60 + i) for i in range(19)]
    records += [_record(T0 + 79, available=False)]
    trend = compute_trends(records)["available"]
    assert trend == {
        "direction": "improving", "change": 5.0, "unit": "pp", "data_points": 20,
    }, trend


# ── A3-04: every published bucket rate is a 3-dp rate ───────────────────────

def test_health_bucket_rates_stay_at_three_decimals_after_the_marker_merge(fresh_db):
    """2 available + 1 failed health check + 1 benchmark failure in one cell."""
    key = "Round9::health_rates"
    for record in (
        _record(T0 + 20, test_type="health", ttft_ms=120.0),
        _record(T0 + 21, test_type="health", degraded=True, ttft_ms=130.0),
        _record(T0 + 30, test_type="health", ttft_ms=140.0),
        _record(T0 + 25, available=False),
    ):
        fresh_db.insert_result(key, record)
    fresh_db.commit()
    model_cache[key] = make_cache_entry(
        recent_history=[], first_ts_epoch=T0, last_health_epoch=T0 + 21,
        last_benchmark_epoch=T0 + 25, uptime_pct=100.0, _scores_version=1,
    )
    try:
        body = build_chart_response(key, T0, 1, "card", "health", "health")
        merged = next(bucket for bucket in body["buckets"] if bucket["count"] == 3)
        assert merged["failure_count"] == 1, merged
        assert merged["degraded_count"] == 1, merged
        assert merged["available_rate"] == round_bucket_rate(2 / 3) == 0.667, merged
        assert merged["degraded_rate"] == round_bucket_rate(1 / 3) == 0.333, merged
    finally:
        model_cache.pop(key, None)


# ── A3-03: a model-local range roll must not rewrite the global key ─────────

def test_opening_a_limited_range_model_keeps_the_saved_range_preference(tmp_path):
    """Saved 7d survives an archived model whose only eligible range is max."""
    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const S = await import('./stubs/state.mjs');
const ranges = [
  { key: '4h', seconds: 14400 }, { key: '12h', seconds: 43200 },
  { key: '7d', seconds: 604800 }, { key: 'max', seconds: null },
];
S.state.timeRanges = ranges;
const onlyMax = (r) => r.key === 'max';
const all = () => true;
localStorage.setItem('mw_chart_range', '7d');
localStorage.setItem('mw_hist_range', '7d');

// Exactly what openModal does for an archived model: revalidate the saved
// preference against this model's lists, then initialise the open.
const archivedChart = R.resolveRangeKey(localStorage.getItem('mw_chart_range'), ranges, onlyMax);
assert.equal(archivedChart, 'max');
R.initRangeStateForOpen(archivedChart, ranges, onlyMax, 'max');
assert.equal(R.getTimeRange(), 'max', 'this open must use the resolved window');
assert.equal(R.getHistSince(), null, 'this history table must open at All');
assert.equal(localStorage.getItem('mw_chart_range'), '7d',
  'an archived model rewrote the saved chart range');
assert.equal(localStorage.getItem('mw_hist_range'), '7d',
  'an archived model rewrote the saved history range');

// The next live model still opens the window the user picked.
const recentChart = R.resolveRangeKey(localStorage.getItem('mw_chart_range'), ranges, all);
assert.equal(recentChart, '7d');
const state = R.initRangeStateForOpen(recentChart, ranges, all, '7d');
assert.equal(R.getTimeRange(), '7d');
assert.ok(Math.abs(state.chartSince - (Date.now() / 1000 - 604800)) < 5);
assert.equal(localStorage.getItem('mw_chart_range'), '7d');
assert.equal(localStorage.getItem('mw_hist_range'), '7d');
console.log('saved range survives a limited model');
""")


def test_an_all_time_fallback_is_never_adopted_as_the_global_preference(tmp_path):
    """With nothing saved, one data-less open must not pin every later model."""
    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const S = await import('./stubs/state.mjs');
const ranges = [{ key: '7d', seconds: 604800 }, { key: 'max', seconds: null }];
S.state.timeRanges = ranges;
const onlyMax = (r) => r.key === 'max';

R.initRangeStateForOpen('max', ranges, onlyMax, 'max');
assert.equal(R.getTimeRange(), 'max');
assert.equal(localStorage.getItem('mw_chart_range'), null);
assert.equal(localStorage.getItem('mw_hist_range'), null);

// A live model still resolves its real default; only that is adopted.
R.initRangeStateForOpen('7d', ranges, () => true, '7d');
assert.equal(R.getTimeRange(), '7d');
assert.equal(localStorage.getItem('mw_chart_range'), '7d');
console.log('all-time fallback stayed per-open');
""")


def test_the_chart_custom_comment_states_the_agreed_revalidation_rule(tmp_path):
    """A3-05 is a comment/contract fix: chart custom rolls, history keeps its pair."""
    source = _read("modal-ranges.js")
    comment = " ".join(source.replace("//", " ").split())
    assert "A saved chart `custom` is revalidated through `resolveRangeKey`" in comment
    assert "only the history table restores its absolute pair verbatim" in comment
    assert "`custom` keeps its absolute pair verbatim" not in comment

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const S = await import('./stubs/state.mjs');
const ranges = [
  { key: '4h', seconds: 14400 }, { key: '7d', seconds: 604800 },
  { key: 'max', seconds: null },
];
S.state.timeRanges = ranges;
const all = () => true;
localStorage.setItem('mw_chart_range', 'custom');
localStorage.setItem('mw_chart_since', '1600000000');
localStorage.setItem('mw_chart_until', '1600003600');

// The agreed contract: a saved chart custom is revalidated, not replayed.
const key = R.resolveRangeKey(localStorage.getItem('mw_chart_range'), ranges, all);
assert.equal(key, '7d');
const state = R.initRangeStateForOpen(key, ranges, all, '7d');
assert.notEqual(state.chartSince, 1600000000);
assert.ok(Math.abs(state.chartSince - (Date.now() / 1000 - 604800)) < 5);
console.log('chart custom revalidation unchanged');
""")


# ── A6-1: an orphaned skeleton grid always has a future render ─────────────

def _provider_harness_prelude():
    return r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const A = await import('./stubs/api.mjs');
const U = await import('./stubs/utils.mjs');

// The shared prelude's localStorage discards writes; collapse state must persist.
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};

const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
S.state.models = [{ id: 'P::m1', provider: 'P', model_id: 'm1', name: 'M1' }];
S.state._modelMap = { 'P::m1': S.state.models[0] };
S.state.providerOrder = ['P'];
S.state.providerSummaries = {};
S.state.charts = {};
S.state._modelCaps = {};
const ps = U.slug('P');
const content = globalThis.__makeContent(`content-${ps}`);
// The collapse path counts the rendered cards before replacing them.
content._grid.querySelectorAll = () => [{}];
globalThis.__byId.set(`content-${ps}`, content);
const section = globalThis.__makeSection(ps, content);
globalThis.__byId.set(`section-${ps}`, section);
globalThis.__sections([section]);
"""


def test_a_304_on_expand_renders_the_cached_provider_cards(tmp_path):
    """api() maps 304 to null; the copy in state.metrics is the answer."""
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + _provider_harness_prelude() + r"""
S.state.metrics = { 'P::m1': { status: 'online' } };
S.state.fetchedProviders = new Set(['P']);
D.buildProviderSections();
const obs = globalThis.__observers[globalThis.__observers.length - 1];
assert.ok(!content._grid.dataset.deferred, 'fixture did not start with real cards');

// Collapse defers the cards and drops the provider from fetchedProviders.
D.toggleProvider(ps);
await new Promise((r) => setTimeout(r, 260));
assert.ok(!S.state.fetchedProviders.has('P'));
assert.equal(String(content._grid.dataset.deferred), '1');

// Expand after the data aged out: the conditional GET revalidates -> null.
S.state._providerDataAt['P'] = 0;
D.toggleProvider(ps);
assert.equal(A.calls.metrics.length, 1, 'the expanded provider was not fetched');
A.calls.metrics[0].resolve(null);
await tick(); await tick();

assert.ok(S.state.fetchedProviders.has('P'), 'a 304 must render the cached copy');
assert.ok(!('deferred' in content._grid.dataset), 'the grid stayed on skeletons');
assert.ok(content._grid.innerHTML.includes('card-'), 'no cards were rendered');

// A late observer callback must not issue a second request for the same data.
obs.cb([{ isIntersecting: true, target: section }]);
assert.equal(A.calls.metrics.length, 1, 'a rendered provider started a duplicate fetch');
console.log('304 cached render ok');
""")


def test_a_failed_expand_recovers_on_the_next_per_provider_pass(tmp_path):
    """A 500 with no cached copy leaves the grid deferred, not orphaned.

    The one-shot observer released the section. The per-provider pass every
    metrics/WS delivery runs is the reclaim owner: when data exists it renders
    through the same transition a successful fetch uses.
    """
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + _provider_harness_prelude() + r"""
S.state.metrics = {};
S.state.fetchedProviders = new Set();
D.buildProviderSections();
// The stub cannot parse the deferred grid markup buildProviderSections wrote.
content._grid.dataset.deferred = '1';
const obs = globalThis.__observers[globalThis.__observers.length - 1];
assert.equal(content._grid.dataset.deferred, '1', 'fixture did not start deferred');
assert.ok(obs.observed.includes(section), 'the deferred section was not observed');

obs.cb([{ isIntersecting: true, target: section }]);
assert.equal(A.calls.metrics.length, 1);
A.calls.metrics[0].resolve(null);              // a 500/network failure
await tick(); await tick();
assert.ok(!S.state.fetchedProviders.has('P'));
assert.equal(content._grid.dataset.deferred, '1', 'a failure must leave the grid deferred');

// The next delivery still has no data for this provider: no empty cards.
D.updateProviderCounts('P::m1');
assert.equal(content._grid.dataset.deferred, '1');

// A later poll delivers the metrics; the same per-provider pass renders.
S.state.metrics['P::m1'] = { status: 'online' };
D.updateProviderCounts('P::m1');
assert.ok(S.state.fetchedProviders.has('P'), 'the next poll did not reclaim the provider');
assert.ok(!('deferred' in content._grid.dataset), 'the grid stayed on skeletons after the poll');
assert.ok(content._grid.innerHTML.includes('card-'), 'no cards were rendered');

// Ownership moved to fetchedProviders: another intersection cannot refetch.
obs.cb([{ isIntersecting: true, target: section }]);
assert.equal(A.calls.metrics.length, 1, 'the reclaim started a duplicate fetch');
console.log('failed expand poll recovery ok');
""")


# ── A4-4: an archived card's description agrees with what it shows ─────────

def test_an_archived_card_description_says_archived_not_untested(tmp_path):
    """A long retained history must not announce as "not tested yet".

    The measurements stay in the modal history: the card description names the
    archive state only, never a retained number as if it were current. The
    fixture carries a retained degraded benchmark; the production archive
    projection (not a renderer gate) is what removes its presentation group.
    """
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const R = await import('./state-real.mjs');
const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);

const archived = { id: 'P::old', provider: 'P', model_id: 'old', name: 'Old',
                   archived: true, archived_by: 'auto' };
const untested = { id: 'P::new', provider: 'P', model_id: 'new', name: 'New' };
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [archived, untested] } });
// The production projection is the owner: run it over a retained degraded
// benchmark and hand the result to the renderer.
R.state.models = [archived];
R.state._modelMap = { 'P::old': archived };
R.state.metrics = {
  'P::old': { status: 'degraded', archived: true, archived_by: 'auto', uptime_pct: 99.5,
              health_error: 'HTTP 429', retry_attempt: 1, retry_total: 2,
              last_test: { success: true, tps: 120.6, ttft_ms: 123.4,
                           raw_p99_itl_ms: 30.0, degraded: true,
                           degraded_reason: 'critical_tier', critical_metrics: ['tps'] } },
};
R.applyArchivedProjection({ 'P::old': 'auto' });
S.state.metrics = {
  'P::old': R.state.metrics['P::old'],
  'P::new': { status: 'unknown' },
};
S.state._modelCaps = {};
S.state.fetchedProviders = new Set(['P']);
S.state._providerDataAt = { P: 1 };
D.buildProviderSections();

const html = container.innerHTML;
const cardOf = (safe) => {
  const start = html.indexOf(`id="card-${safe}"`);
  assert.ok(start >= 0, 'no card for ' + safe);
  return html.slice(start, html.indexOf('id="scores-', start));
};
const descOf = (safe) => {
  const m = new RegExp(`id="card-desc-${safe}"[^>]*>([^<]*)<`).exec(html);
  assert.ok(m, 'no description for ' + safe);
  return m[1];
};
const old = descOf('P__old');
const oldCard = cardOf('P__old');
assert.ok(old.includes('archived automatically'), 'the description hides the archive: ' + old);
assert.ok(!old.includes('not tested yet'), 'an archived model still reads untested: ' + old);
for (const stale of ['42.5', '123.4', '30.0', '99.5', 'TTFT', 'P99 ITL', '120.6', 't/s',
                     'Degraded', 'Critical metrics']) {
  assert.ok(!old.includes(stale),
            'the description presents a retained measurement as current: ' + stale + ' in ' + old);
}
assert.ok(!oldCard.includes('>Degraded<'), 'the archived card kept a Degraded badge');
assert.ok(!oldCard.includes('data-tip="degraded"'), 'the archived card kept a degraded tooltip');
assert.ok(!oldCard.includes('Critical metrics'), 'the archived card kept the critical-metric text');
assert.ok(!/Latest metrics/i.test(old), 'the description claims current metrics: ' + old);

const fresh = descOf('P__new');
assert.ok(fresh.includes('Status: not tested yet'), 'a never-tested live model lost its wording: ' + fresh);
console.log('archived card description ok');
""")


def test_all_time_with_zero_rows_does_not_invent_a_cause(tmp_path):
    """An empty All window must not claim a window gap or hide a failure.

    The client cannot tell "never tested" from "every row was pruned" (both
    leave `data_start_epoch` null), so the sentence may not invent a cause; and
    the note may only speak after the request settled.
    """
    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const S = await import('./stubs/state.mjs');
const F = await import('./stubs/format.mjs');
const ranges = [{ key: '7d', seconds: 604800 }, { key: 'max', seconds: null }];
S.state.timeRanges = ranges;
const all = () => true;
const note = {
  hidden: true, textContent: '', innerHTML: '', querySelector: () => null,
  querySelectorAll: () => [],
};
globalThis.document.getElementById = (id) => (id === 'hist-empty-note' ? note : null);

// All time, no rows: the data is gone, but why is not knowable from here.
R.setOpenModelKey('P::archived');
S.state.metrics['P::archived'] = { data_start_epoch: null };
R.initRangeStateForOpen('max', ranges, all, 'max');
R.setHistFetchStatus('done');
R._updateHistRangeLabel([]);
assert.equal(note.hidden, false);
assert.equal(note.textContent, F.NO_RECORDS_TEXT);
assert.equal(note.textContent, 'No test records are stored for this model.');

// Before the request settles the note says nothing: an unsent request is not
// an empty model.
R.setHistFetchStatus('pending');
R._updateHistRangeLabel([]);
assert.equal(note.hidden, true);

// A bounded window keeps the existing wording.
localStorage.setItem('mw_hist_range', '7d');
R.setOpenModelKey('P::recent');
S.state.metrics['P::recent'] = { data_start_epoch: Date.now() / 1000 };
R.initRangeStateForOpen('7d', ranges, all, '7d');
R.setHistFetchStatus('done');
R._updateHistRangeLabel([]);
assert.equal(note.hidden, false);
assert.equal(note.textContent, 'No records in this window.');
console.log('empty history wording ok');
""")


# ── A8-03: one metric-label vocabulary for every rendered surface ──────────
# backend/state.py METRIC_LABELS ships through /api/config; these modules must
# read it through metricLabel() instead of carrying a second copy.

_HARDCODED_METRIC_LABELS = (
    "Uptime", "TPS", "TTFT", "P99 ITL", "Stalls", "Batch", "Tail", "Jitter",
    "Batching", "Tail ratio", "Net jitter", "Chunk CV", "Max chunk", "TPOT",
    "Completion tokens", "Chunks observed", "Reasoning tokens", "Finish reason",
    "Hiccups", "Total latency", "Thinking duration", "Shrinkage",
    "Burst arrivals", "Frame batch", "First stall", "Last stall",
    "Stall clusters", "Stall ratio", "Request ID",
    "Consistency", "Speed", "Reliability",
)


@pytest.mark.parametrize("module", ["dom.js", "modal.js", "modal-history.js"])
def test_metric_labels_only_come_from_the_server_vocabulary(module):
    """A quoted metric label in these modules is a second source of truth."""
    source = _read(module)
    hits = [label for label in _HARDCODED_METRIC_LABELS
            if re.search(r"""['"`]""" + re.escape(label), source)]
    assert not hits, f"{module} hardcodes metric labels {hits}"


def test_card_metric_labels_follow_the_server_vocabulary(tmp_path):
    """Renaming a metric on the server must change the rendered card tile."""
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);

const model = { id: 'P::m', provider: 'P', model_id: 'm', name: 'M' };
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [model] } });
S.state.metricLabels = {
  ttft: 'First token', tps: 'Throughput',
  raw_p99_itl_ms: 'P99 tail', uptime: 'Availability',
};
S.state.metrics = {
  'P::m': { status: 'online', uptime_pct: 99.5,
            last_test: { success: true, tps: 42.5, ttft_ms: 123.4,
                         raw_p99_itl_ms: 30.0 } },
};
S.state._modelCaps = {};
S.state.fetchedProviders = new Set(['P']);
S.state._providerDataAt = { P: 1 };
D.buildProviderSections();

const html = container.innerHTML;
for (const label of ['First token', 'Throughput', 'P99 tail', 'Availability']) {
  assert.ok(html.includes(`data-metric-label="${label}"`),
            'the rendered card ignored ' + label + ': ' + html);
}
assert.ok(!html.includes('data-metric-label="TTFT"'),
          'the card kept its hardcoded TTFT label');
console.log('card metric labels ok');
""")


def test_history_headers_follow_the_server_vocabulary(tmp_path):
    """Renaming a metric on the server must change the rendered table header."""
    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const H = await import('./modal-history.mjs');
const S = await import('./stubs/state.mjs');
S.state.metricLabels = { ttft: 'First token', tps: 'Throughput' };
const html = H._headerHTML();
assert.ok(html.includes('>Throughput'), 'the TPS header ignored the vocabulary: ' + html);
assert.ok(html.includes('>First token'), 'the TTFT header ignored the vocabulary: ' + html);
assert.ok(!html.includes('>TPS'), 'the table kept its hardcoded TPS label: ' + html);
console.log('history metric labels ok');
""")


def test_entry_trends_and_the_provider_response_agree_end_to_end(fresh_db):
    """The live path a request takes, not just the private helpers.

    A transient stats.py revision called a removed helper and the running
    process logged NameError tracebacks while the helper-only tests stayed
    green. This builds real result rows, loads them into a real cache entry,
    recomputes through ``entry_trends``, and reads the provider aggregate back
    from ``build_summary_response``/``compute_provider_summaries``.
    """
    deltas = (4.90, 4.95, 5.00, 5.05, 5.10)
    base = time.time() - 300
    expected = []
    providers = []
    for index, delta in enumerate(deltas):
        provider = f"Round9E2E{index}"
        providers.append(provider)
        for model in range(3):
            key = f"{provider}::m{model}"
            for row in range(10):
                fresh_db.insert_result(key, _record(
                    base + row,
                    consistency_score=60.0 if row < 7 else 60.0 + delta,
                ))
            expected.append((key, provider))
    fresh_db.commit()

    loaded = fresh_db.load_all_recent_history(limit=50)
    keys = []
    try:
        for key, _ in expected:
            entry = make_cache_entry(
                recent_history=loaded.get(key, []), status="online",
                first_ts_epoch=base, last_benchmark_epoch=base + 9,
                _scores_version=1,
            )
            entry["trends"] = entry_trends(entry)
            model_cache[key] = entry
            keys.append(key)

        response = build_summary_response(providers)
        for provider in providers:
            provider_trend = response["providers"][provider]["trends"]["consistency_score"]
            assert (provider_trend["direction"] == "stable") == (
                abs(provider_trend["change"]) < 5.0), provider_trend
            for key, owner in expected:
                if owner != provider:
                    continue
                model_trend = response[key]["trends"]["consistency_score"]
                assert (model_trend["direction"] == "stable") == (
                    abs(model_trend["change"]) < 5.0), model_trend
                assert model_trend["direction"] == provider_trend["direction"], (
                    model_trend, provider_trend)
                assert model_trend["change"] == provider_trend["change"], (
                    model_trend, provider_trend)
    finally:
        for key in keys:
            model_cache.pop(key, None)


# ── One precision for a metric's print and its classification ───────────────
# Regression: the raw section printed burst_arrival_pct with `toFixed(0)`, so
# 49.94 rendered "50" while its tier colour was read from 49.9 (Bad). The value
# the reader sees and the value the threshold classifies must be the same.

def test_raw_performance_rows_print_at_the_classified_precision(tmp_path):
    modal = _read("modal.js")
    fmt = _read("format.js")
    assert "fmtMetricPercent('burst_arrival_pct', lt.burst_arrival_pct)" in modal
    assert "burst_arrival_pct.toFixed(0)" not in modal
    assert "export function fmtMetricPercent(metric, raw)" in fmt

    _run_node(tmp_path, r"""
const F = await import('./stubs/format.mjs');
const S = await import('./stubs/state.mjs');
S.state.colorThresholds = {
  tiers: [
    { label: 'Excellent', color: 'accent-400' },
    { label: 'Good', color: 'success-400' },
    { label: 'OK', color: 'warn-400' },
    { label: 'Bad', color: 'danger-400' },
    { label: 'Critical', color: 'danger-700' },
  ],
  burst_arrival_pct: { higher_is_better: false, thresholds: [5, 15, 30, 50, 0] },
};

const cases = [0, 4.94, 5, 14.99, 15, 29.96, 30, 49.94, 50, 99.9];
for (const v of cases) {
  const printed = Number(F.fmtMetricPercent('burst_arrival_pct', v));
  assert.equal(printed, F.displayValue('burst_arrival_pct', v),
    `printed ${printed} but classified ${F.displayValue('burst_arrival_pct', v)} at ${v}`);
  assert.equal(F._tierColor('burst_arrival_pct', printed), F._tierColor('burst_arrival_pct', v),
    `the printed value classifies differently at ${v}`);
}

// 49.94 is Bad; the old 0-dp print ("50") claimed Critical.
assert.equal(F.fmtMetricPercent('burst_arrival_pct', 49.94), '49.9');
assert.equal(F.fmtMetricPercent('burst_arrival_pct', 50), '50.0');
assert.equal(F.fmtMetricPercent('burst_arrival_pct', 49.94), F.fmtMetricPercent('burst_arrival_pct', 49.9),
  'a value a hair below the boundary printed as the boundary');
assert.notEqual(F._tierColor('burst_arrival_pct', 49.94), F._tierColor('burst_arrival_pct', 50),
  'the fixture no longer crosses a threshold at 50');

// Unexpected inputs do not print "NaN" or throw.
assert.equal(F.fmtMetricPercent('burst_arrival_pct', null), null);
assert.equal(F.fmtMetricPercent('burst_arrival_pct', 'not-a-number'), null);
console.log('metric percent precision ok');
""")


def test_history_page_size_is_capped_at_the_configured_query_limit(fresh_db):
    """The request's ``limit`` may not exceed ``metrics.history_query_limit``.

    Without the cap a client can ask the query for an unbounded page; the
    response's own ``has_more`` then describes a page the server never agreed
    to serve. The cap is a bound, not a default: the request here is larger
    than the config and the response is exactly the configured size.
    """
    from backend.config import reload_config

    reload_config()
    key = "History::cap"
    cap = c.history_query_limit
    t0 = 1_500_000.0
    for index in range(cap + 60):
        fresh_db.insert_result(key, _record(t0 + index))
    fresh_db.commit()
    model_cache[key] = make_cache_entry()
    try:
        body = build_history_response(key, limit=cap + 50)
    finally:
        model_cache.pop(key, None)

    assert "error" not in body, body
    assert len(body["history"]) == cap
    assert body["has_more"] is True
