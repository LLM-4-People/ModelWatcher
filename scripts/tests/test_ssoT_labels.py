"""Test: single source of truth for labels - state.py owns, /api/config exposes.

Catches bug family #9: _METRIC_LABELS drifted between backend ("P99 ITL")
and frontend ("P99 ITL (raw)") because they were maintained independently.

Catches bug family #10: _EVENT_LABELS (backend) vs _TYPE_LABELS (frontend)
were maintained independently with no contract test.

Catches bug family #11: status words had four owners, and the backend's
notification bodies said "Unknown" where every other surface says
"Not tested yet". The server owns the words (STATUS_LABELS) and ships them
through /api/config beside the event and metric vocabularies.
"""

from _frontend_harness import JS, run_node

from backend.state import CHART_VIEWS, EVENT_LABELS, METRIC_LABELS, STATUS_LABELS


def test_event_labels_is_complete():
    """EVENT_LABELS covers all notification event types."""
    expected = {
        "offline", "recovered", "recovered_offline", "recovered_degraded",
        "partially_recovered", "degraded", "degraded_tps", "recovered_tps",
        "degraded_ttft", "recovered_ttft", "provider_changed", "model_changed",
    }
    assert set(EVENT_LABELS.keys()) == expected


def test_metric_labels_is_complete():
    """METRIC_LABELS covers all metric keys used in critical_metrics + tooltips."""
    expected = {
        "tps", "ttft", "stall_count", "raw_p99_itl_ms", "raw_median_itl_ms",
        "raw_avg_itl_ms", "raw_max_itl_ms", "effective_median_itl_ms",
        "effective_avg_itl_ms", "effective_p99_itl_ms", "effective_itl_tail_ratio",
        "chunk_token_ratio", "chunk_token_max", "network_jitter_ms",
        "burst_arrival_pct", "burst_arrivals", "chunk_token_cv",
        "consistency_score", "speed_score", "reliability", "tpot_ms",
        "uptime", "completion_tokens", "token_count", "reasoning_tokens",
        "finish_reason", "hiccup_count", "total_latency_ms",
        "thinking_duration_ms", "shrinkage_factor", "frame_batch_pct",
        "stall_first_pct", "stall_last_pct", "stall_clusters", "stall_ratio",
        "request_id",
    }
    assert set(METRIC_LABELS.keys()) == expected


def test_event_labels_values_are_strings():
    """All label values are non-empty strings."""
    for key, val in EVENT_LABELS.items():
        assert isinstance(val, str) and val, f"EVENT_LABELS[{key}] is not a non-empty string"


def test_metric_labels_values_are_strings():
    """All label values are non-empty strings."""
    for key, val in METRIC_LABELS.items():
        assert isinstance(val, str) and val, f"METRIC_LABELS[{key}] is not a non-empty string"


def test_chart_views():
    """CHART_VIEWS has exactly the 4 chart view keys."""
    assert CHART_VIEWS == ("speed", "consistency", "scores", "health")


def test_status_labels_is_complete():
    """STATUS_LABELS covers exactly the statuses _status_projection can emit."""
    assert set(STATUS_LABELS.keys()) == {"online", "degraded", "error", "unknown"}
    assert STATUS_LABELS["error"] == "Offline"
    assert STATUS_LABELS["unknown"] == "Not tested yet"


def test_status_labels_values_are_strings():
    """All status words are non-empty strings."""
    for key, val in STATUS_LABELS.items():
        assert isinstance(val, str) and val, f"STATUS_LABELS[{key}] is not a non-empty string"


def test_notifications_py_uses_canonical_labels():
    """notifications.py imports from state.py, not defining its own."""
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[2] / "backend" / "notifications.py"
    text = src.read_text()
    assert "from backend.state import" in text
    assert "EVENT_LABELS" in text or "_EVENT_LABELS = EVENT_LABELS" in text
    assert "_METRIC_LABELS = METRIC_LABELS" in text or "METRIC_LABELS" in text
    assert "_EVENT_LABELS = {" not in text, "notifications.py should not define its own _EVENT_LABELS dict"


def test_notifications_does_not_define_status_words():
    """notifications.py aliases the shared map; a local dict is a second owner."""
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[2] / "backend" / "notifications.py"
    text = src.read_text()
    assert "_STATUS_LABELS = {" not in text, \
        "notifications.py should not define its own _STATUS_LABELS dict"
    assert "_STATUS_LABELS = STATUS_LABELS" in text
    assert "from backend.state import" in text


def test_status_transition_body_uses_the_shared_words():
    """A first-ever failure reads "Before: Not tested yet → Current: Offline"."""
    from backend.notifications import _build_notif_body
    for key, word in STATUS_LABELS.items():
        body = _build_notif_body(
            "offline", {"prev_status": key, "new_status": "error"}, [])
        assert body.startswith(f"Before: {word} → Current: Offline"), (key, body)
    first_failure = _build_notif_body(
        "offline", {"prev_status": "unknown", "new_status": "error"}, [])
    assert "Not tested yet" in first_failure
    assert "Unknown" not in first_failure


def test_status_labels_ship_through_api_config():
    """The frontend resolves status words from /api/config, not its own map."""
    from fastapi.testclient import TestClient

    from backend.main import app
    payload = TestClient(app).get("/api/config").json()
    assert payload["status_labels"] == STATUS_LABELS


def test_frontend_does_not_define_type_labels():
    """frontend notifications.js should not define _TYPE_LABELS dict."""
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[2] / "frontend" / "js" / "notifications.js"
    text = src.read_text()
    assert "const _TYPE_LABELS = {" not in text, \
        "frontend should not define _TYPE_LABELS (should use state.eventLabels from /api/config)"


def test_frontend_does_not_define_metric_labels():
    """frontend format.js should not define METRIC_LABELS dict."""
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[2] / "frontend" / "js" / "format.js"
    text = src.read_text()
    assert "const METRIC_LABELS = {" not in text, \
        "frontend should not define METRIC_LABELS (should use state.metricLabels from /api/config)"


# ── Render surfaces read the vocabulary, they do not restate it ─────────────
# The map checks above prove the server owns the words. They cannot prove a
# render surface reads that map: the card badges printed literal
# "Offline"/"Degraded"/"Archived", the modal error box printed "Error", and the
# chart marker legend printed "Degraded", so a configured vocabulary changed
# every surface except the three the user was looking at. These execute the
# shipped modules (only their leaf imports stubbed) with sentinel words
# installed, so a re-introduced literal fails on the words the page prints.

_STUBS = {
    "help.mjs": "export const updateStatusLegend = () => {};\n",
    "chart.mjs": """
export const observeChart = () => {};
export const unobserveChartsInContainer = () => {};
export const initPendingChartsInContainer = () => {};
export const disconnectLazyChartObserver = () => {};
export const CARD_VIEWS = [];
export const getCardView = () => 'speed';
export const switchCardView = () => {};
export const _fetchMetaClear = () => {};
export const chartPhHTML = () => '';
export const releaseCardChart = () => {};
export const _loadChartJS = async () => {};
export const initChart = () => false;
export const updateChartView = () => false;
export const CHART_VIEWS = {};
export const clearModelChartCache = () => {};
export const reportChartLoadFailure = () => {};
export const cancelPendingChart = () => {};
""",
    "api.mjs": """
export const fetchProviderMetrics = async () => null;
export const fetchProviders = async () => null;
export const fetchModelInfoCapabilities = async () => null;
export const requestedMetricsScope = () => 'full';
export const REGISTRY_FAILED = Object.freeze({ ok: false, unchanged: false, providers: null });
export const api = async () => null;
export const fetchModelInfoDetail = async () => null;
export const HISTORY_PAGE_SIZE = 20;
""",
    "tooltips.mjs": """
export const _tips = new Map();
export const registerTip = (id, html) => { _tips.set(id, html); };
export const registerTextTip = (id, text) => { _tips.set(id, text); };
export const clearTips = () => {};
export const showTip = () => {};
export const hideTip = () => {};
""",
    "filter.mjs": "export const applyFilter = () => {};\nexport const invalidateFilterCache = () => {};\n",
    "theme.mjs": """
export const chartColors = () => ({
  degraded: '#f00', failure: '#0f0', tps: '#0ff', ttft: '#a0f', uptime: '#fa0',
  tails: '#f0a', batching: '#0aa', scoreC: '#1', scoreS: '#2', scoreR: '#3',
});
""",
    "chart-plugins.mjs": """
export const _hexToRgba = () => 'rgba(0,0,0,0.2)';
export const normalizeCardValue = (v) => v;
export const normalizeCardScore = (v) => v;
export const metricHigherIsBetter = () => true;
""",
    "chart-palette.mjs": """
export const _lineColor = () => '#0ff';
export const _endpointDotColor = () => '#0ff';
""",
    "datepicker.mjs": """
export const toggleDatePicker = () => {};
export const isDatePickerOpen = () => false;
export const getDatePickerElement = () => null;
""",
    "modal-ranges.mjs": """
export const _sinceForRange = () => null;
export const _rangeLabel = () => '';
export const _updateRangeUI = () => {};
export const _rangePillsHTML = () => '';
export const _applyChartRange = () => {};
export const _applyHistRange = () => {};
export const _applyCustomRange = () => {};
export const _fetchForRange = () => {};
export const _fetchHealthForRange = () => {};
export const _updateChartViewUI = () => {};
export const _isRangeEligible = () => false;
export const _isHistoryRangeEligible = () => false;
export const setHistFetchFn = () => {};
export const setModalBucketsFn = () => {};
export const setModalInfoRepaintFn = () => {};
export const setOpenModelKey = () => {};
export const setHealthBuckets = () => {};
export const getHealthBuckets = () => [];
export const getHistSince = () => null;
export const getHistUntil = () => null;
export const getChartSince = () => null;
export const getChartUntil = () => null;
export const getTimeRange = () => '1h';
export const resetRangeState = () => {};
export const initRangeStateForOpen = () => {};
export const defaultRangeKeys = () => ({ chart: '1h', history: '1h' });
export const resolveRangeKey = (k) => k;
export const _updateHistRangeLabel = () => {};
export function setHistFocusHandoffFn() {}
export function modalChartFocusFallback() { return null; }
""",
    "modal-history.mjs": """
export const _historyRowsHTML = () => '';
export const _renderSortedData = () => '';
export const _bindSortHeaders = () => {};
export const _updateSortHeaders = () => {};
export const _fetchInitialHistory = () => {};
export const _bindAccordionToggles = () => {};
export const _bindDaySepClicks = () => {};
export const _measureTheadHeight = () => 0;
export const _showTier2 = false;
export const _headerHTML = () => '';
export const _accordionItems = () => [];
export const _activeHistory = () => [];
export const BENCH_COLS = [];
export const setOpenModelKey = () => {};
export const prependHistoryRecord = () => {};
export const paintTableColsControl = () => {};
export const setTier2Session = () => {};
export const clearTier2Session = () => {};
export const resetHistoryState = () => {};
export const resetHistoryForOpen = () => {};
export const _syncHistoryOrder = () => false;
export const getHistoryTab = () => 'benchmark';
export const _setHistoryTab = () => {};
export const getBenchmarkHistory = () => [];
export const getHealthTableRows = () => [];
""",
}

_LEAF = {"state": "state.mjs", "utils": "utils.mjs", "format": "format.mjs", "status": "status.mjs"}


def _redirect(source: str, mapping: dict[str, str]) -> str:
    for name, target in mapping.items():
        source = source.replace(f"'./{name}.js'", f"'./{target}'")
    assert "'.js'" not in source, f"unredirected import left in the harness copy: {mapping}"
    return source


def _write_render_harness(tmp_path) -> None:
    """The shipped render modules, with only their browser neighbours stubbed."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")

    def read(name: str) -> str:
        return (JS / name).read_text(encoding="utf-8")

    (tmp_path / "utils.mjs").write_text(read("utils.js"), encoding="utf-8")
    (tmp_path / "state.mjs").write_text(
        _redirect(read("state.js"), {"utils": "utils.mjs"}), encoding="utf-8")
    (tmp_path / "format.mjs").write_text(
        _redirect(read("format.js"), {"state": "state.mjs", "utils": "utils.mjs"}), encoding="utf-8")
    (tmp_path / "status.mjs").write_text(
        _redirect(read("status.js"), {"state": "state.mjs", "format": "format.mjs"}), encoding="utf-8")
    (tmp_path / "chart-scale.mjs").write_text(
        _redirect(read("chart-scale.js"), _LEAF), encoding="utf-8")
    stubbed = {name: f"stubs/{name}.mjs" for name in
               ("help", "chart", "api", "tooltips", "filter", "theme",
                "chart-plugins", "chart-palette", "datepicker", "modal-ranges", "modal-history")}
    (tmp_path / "dom.mjs").write_text(
        _redirect(read("dom.js"), {**_LEAF, **stubbed, "dom": "dom.mjs"}), encoding="utf-8")
    (tmp_path / "modal.mjs").write_text(
        _redirect(read("modal.js"), {**_LEAF, **stubbed, "dom": "dom.mjs"}), encoding="utf-8")
    (tmp_path / "chart-helpers.mjs").write_text(
        _redirect(read("chart-helpers.js"), {**_LEAF, **stubbed, "chart-scale": "chart-scale.mjs"}),
        encoding="utf-8")


_RENDER_PRELUDE = r"""
const el = () => ({
  style: {}, dataset: {}, className: '', innerHTML: '', textContent: '', isConnected: true,
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
  addEventListener() {}, appendChild() {}, remove() {}, insertBefore() {},
  querySelector: () => null, querySelectorAll: () => [], contains: () => false,
  getBoundingClientRect: () => ({ top: 0, left: 0, width: 0, height: 0, bottom: 0, right: 0 }),
  getContext: () => null,
});
globalThis.window = globalThis;
globalThis.innerWidth = 1280;
globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.requestAnimationFrame = (fn) => setTimeout(fn, 0);
globalThis.document = {
  documentElement: el(), body: el(),
  getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
  createElement: () => el(), addEventListener() {}, removeEventListener() {},
  visibilityState: 'visible',
};
"""


def test_render_surfaces_print_the_server_words(tmp_path):
    """A configured vocabulary changes the badge, the box, and the legend.

    The sentinels are deliberately unlike the shipped words, so a surface that
    keeps printing a literal cannot pass by coincidence.
    """
    _write_render_harness(tmp_path)
    run_node(tmp_path, _RENDER_PRELUDE + r"""
import assert from 'node:assert/strict';
const S = await import('./state.mjs');
const ST = await import('./status.mjs');
const U = await import('./utils.mjs');
const T = await import('./stubs/tooltips.mjs');
const DOM = await import('./dom.mjs');
const M = await import('./modal.mjs');
const H = await import('./chart-helpers.mjs');

S.state.statusLabels = { online: 'Up', degraded: 'Sluggish', error: 'Unreachable', unknown: 'Untested' };
ST.ARCHIVED_LABELS.archived = 'Retired';

// F2: the archived filter chip reads the same one owner as the badge.
const chips = ST.statusChips();
const archivedChip = chips.find((c) => c.key === 'archived');
assert.ok(archivedChip, 'the archived filter chip disappeared');
assert.equal(archivedChip.label, 'Retired', 'the archived chip kept its own word');

// F2: the provider and fleet count nouns are the archived vocabulary's word.
S.state.models = [
  { id: 'P::a', provider: 'P', name: 'A', archived: true },
  { id: 'P::b', provider: 'P', name: 'B', archived: true },
];
const providerCount = DOM.providerCountBadges(
  { online: 0, degraded: 0, error: 0, testing: 0 }, 0, 'p', 'P', true);
assert.ok(providerCount.includes('2 retired'), providerCount);
assert.ok(!providerCount.includes('archived'), providerCount);

const fleetEl = { innerHTML: '', attrs: {}, closest() { return null; },
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  setAttribute(k, v) { this.attrs[k] = String(v); },
  removeAttribute(k) { delete this.attrs[k]; } };
document.getElementById = (id) => (id === 'fleet-summary' ? fleetEl : null);
S.state._counts = { online: 0, degraded: 0, error: 0, testing: 0 };
DOM.updateFleetSummary();
const fleetText = fleetEl.innerHTML + ' ' + (fleetEl.attrs['aria-label'] || '');
assert.ok(fleetText.includes('2 retired'), fleetText);
assert.ok(!fleetText.includes('archived'), fleetText);

const entry = { id: 'P::a', provider: 'P', name: 'A', archived: false };
const failure = { success: false, error: 'boom', timestamp: '2026-01-01T00:00:00Z' };

const offline = DOM.cardBadges(failure, 'error', { status: 'error' }, entry);
assert.ok(offline.includes('Unreachable'), offline);
assert.ok(!offline.includes('>Offline<'), offline);

const degraded = DOM.cardBadges(
  { degraded: true, success: true, timestamp: '2026-01-01T00:00:00Z' },
  'degraded', { status: 'degraded' }, entry);
assert.ok(degraded.includes('Sluggish'), degraded);
assert.ok(!degraded.includes('>Degraded<'), degraded);

const archived = DOM.cardBadges(
  {}, 'unknown', { status: 'unknown', archived: true, data_start_epoch: 5 },
  { ...entry, archived: true });
assert.ok(archived.includes('Retired'), archived);
assert.ok(!archived.includes('>Archived<'), archived);

// The archived badge's tooltip is the last render surface outside the
// vocabulary: its status-noun sentence must use the same word as the badge.
const archivedTip = [...T._tips].find(([id]) => id.startsWith('arch-'))?.[1] || '';
assert.ok(archivedTip.includes('Retired models are not tested.'), archivedTip);
assert.ok(!archivedTip.includes('Archived models are not tested.'), archivedTip);
assert.ok(archivedTip.includes('Recorded test rows are kept'), archivedTip);

// The source explanations describe the `archived:` YAML mechanics, so they keep
// their own wording while the status-noun sentence follows the vocabulary.
const manualTip = U.archivedTip('manual', true, { word: 'Retired' });
assert.ok(manualTip.includes('Manually archived via models.yaml.'), manualTip);
assert.ok(manualTip.includes('Retired models are not tested.'), manualTip);
const autoTip = U.archivedTip('auto', true, {
  offlineSeconds: 7200, recheckSeconds: 300, word: 'Retired',
});
assert.ok(autoTip.includes('Auto-archived after 2h offline'), autoTip);
assert.ok(autoTip.includes('Rechecked every 5m'), autoTip);
assert.ok(autoTip.includes('Retired models are not tested.'), autoTip);

const errorBox = M._modalInfoHTML(entry, { status: 'error', last_test: failure });
assert.ok(errorBox.includes('Unreachable'), errorBox);
assert.ok(!errorBox.includes('>Offline<'), errorBox);
assert.ok(!errorBox.includes('>Error<'), errorBox);

const degradedBox = M._modalInfoHTML(entry, {
  status: 'degraded',
  last_test: { degraded: true, degraded_reason: 'insufficient_output', timestamp: '2026-01-01T00:00:00Z' },
});
assert.ok(degradedBox.includes('Sluggish'), degradedBox);
assert.ok(!degradedBox.includes('\u26a0 Degraded'), degradedBox);

const buckets = [{ ts: 1000, count: 1, degraded_count: 1, failure_count: 0, ttft: 100 }];
const marker = H._buildDatasets(buckets, true, 'health')
  .find((d) => d._isMarker && d._markerKind === 'degraded');
assert.ok(marker, 'the health degraded marker dataset is missing');
assert.equal(marker.label, 'Sluggish', 'the chart legend kept its own status word');
const tip = H.formatTooltipItem({
  dataset: marker, dataIndex: 0,
  chart: { _buckets: [{ ts: 1000, degraded_count: 1 }], _bucketed: true },
});
assert.ok(tip.includes('1 sluggish'), tip);
assert.ok(!tip.includes('1 degraded'), tip);
console.log('render vocabulary ok');
""")


def test_render_layer_has_no_hardcoded_status_words():
    """Narrow scan of the render modules (the classes above are separate).

    status.js owns the archived words in `ARCHIVED_LABELS` (a quoted map value,
    never a ``>Word<`` literal), and chart-helpers resolves the marker legend
    and tooltip noun through the same vocabulary; the scan covers every module
    that prints one of those words into markup.
    """
    for name in ("status.js", "dom.js", "chart-helpers.js", "modal.js"):
        text = (JS / name).read_text(encoding="utf-8")
        for literal in (">Offline<", ">Degraded<", ">Archived<", "\u26a0 Degraded"):
            assert literal not in text, (
                f"{name} prints {literal!r}; resolve the word through status.js instead")
