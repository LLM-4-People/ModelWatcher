// Filter bar: search, status, score ranges, specs, and capabilities. Uses CSS
// hide/show (preserves chart instances) rather than DOM rebuild. Section
// visibility is derived from the data model, not DOM presence, so collapsed
// providers (skeleton placeholders) are handled correctly.
import { state, LS, storageGet, storageSet } from './state.js';
import { slug, esc, logError, logInfo, logTag, dotHTML, setHTML, setText, withPreservedFocus, restoreFocusIfInside } from './utils.js';
import { refreshVisibleCharts } from './chart.js';
import { TIER_TEXT, TIER_BG, scoreTiers, fmtScoreValue, displayScore, SCORE_UNIT, REGISTRY_COPY } from './format.js';
import { statusChips, statusMatchesFilter, normalizeStatusFilter } from './status.js';

// ── Filter state ──────────────────────────────────────────────────────────

export const filter = {
  search: '',             // lowercase search query
  status: 'all',          // one of statusChips() keys; 'all' until chosen
  consistencyRange: 'all', // 'all' | score-range key (a band's lower bound, e.g. '80')
  speedRange: 'all',
  reliabilityRange: 'all',
  context: 'all',         // 'all' | CONTEXT_DEFS key ('0-64k' | ... | 'gte1m')
  paramSize: 'all',       // 'all' | 'lt70' | '70-235' | '235-500' | 'gt500'
  caps: new Set(),        // empty = no filter; entries are capability keys
};

const SEARCH_DEBOUNCE_MS = 150;

// The status chips are built by status.js (`statusChips()`) because their
// labels arrive with /api/config after this module loads. Each chip key is
// static, so saved filters remain addressable.
// Score range options derive from state.colorThresholds.tiers through
// scoreTiers() - the same ordered list scoreColor() walks to pick a card's
// colour. They are built on first use, not at module load, because /api/config
// (the tier schema's owner) arrives after this module is imported: a snapshot
// here kept five chips while badges and chart bands followed 4 or 6 tiers.
// Buckets are half-open [min, max): the upper edge is the next tier's min, so a
// fractional score (e.g. 79.6) lands in exactly one bucket - the one whose
// colour it already shows. Inclusive integer bounds (`nextMin - 1`) left a gap:
// 79.6 matched neither 60-79 nor 80-100.
let _scoreDefs = null;
let _scoreDefByKey = null;

// The single public accessor: definitions are derived once per tier schema and
// every render/match path reads them through here.
export function scoreDefs() {
  if (_scoreDefs) return _scoreDefs;
  const tiers = scoreTiers();
  _scoreDefs = [
    { key: 'all', label: 'All', min: null, max: null, tierKey: null },
    ...tiers.map((t, i) => {
      const max = i > 0 ? tiers[i - 1].min : Infinity;
      const label = i === 0
        ? `\u2265${fmtScoreValue(t.min)} ${SCORE_UNIT}`
        : (i === tiers.length - 1
          ? `<${fmtScoreValue(max)} ${SCORE_UNIT}`
          : `${fmtScoreValue(t.min)}\u2013<${fmtScoreValue(max)} ${SCORE_UNIT}`);
      return { key: String(t.min), label, min: t.min, max, tierKey: t.key };
    }),
  ];
  _scoreDefByKey = new Map(_scoreDefs.map(d => [d.key, d]));
  return _scoreDefs;
}

function _scoreDef(key) {
  scoreDefs(); // also builds the by-key index on first use
  return _scoreDefByKey.get(key);
}

// Drop the cached definitions so the next read re-derives them from the current
// tier schema. Memoized option counts embed the range keys, so they go too.
export function invalidateScoreDefs() {
  _scoreDefs = null;
  _scoreDefByKey = null;
  _optionCountsCache.clear();
}

// A range key identifies a band by its lower bound. A key saved under a
// previous tier schema names no current band, so it is dropped instead of
// lingering as a filter chip that matches every model. Before /api/config lands
// there is no schema at all, so the saved selection is left untouched and
// re-validated when the tiers arrive.
function _pruneScoreRanges() {
  const defs = scoreDefs();
  if (defs.length < 2) return;
  const keys = new Set(defs.map(d => d.key));
  for (const m of SCORE_METRICS) {
    if (filter[m.key] !== 'all' && !keys.has(filter[m.key])) filter[m.key] = 'all';
  }
}

// The single bucket lookup shared by matching and (via tierKey) colour. Returns
// null for values outside the 0-100 contract so they never match a range filter.
export function scoreBucketFor(value) {
  if (value == null || typeof value !== 'number' || !Number.isFinite(value)) return null;
  // Classify the number the badge prints: a provider median of 79.95 renders
  // "80", so it must match the ≥80 chip, not the 60–<80 one.
  const shown = displayScore(value);
  if (shown == null) return null; // outside the 0-100 contract, or not a number
  for (const def of scoreDefs()) {
    if (def.min == null) continue;
    if (shown >= def.min && shown < def.max) return def;
  }
  return null;
}
const SCORE_METRICS = [
  { key: 'consistencyRange', label: 'Consistency', scoreKey: 'consistency', tabKey: 'consistency' },
  { key: 'speedRange',       label: 'Speed',       scoreKey: 'speed',       tabKey: 'speed' },
  { key: 'reliabilityRange', label: 'Reliability', scoreKey: 'reliability', tabKey: 'reliability' },
];
let _activeScoreTab = 0; // index into SCORE_METRICS
export const CONTEXT_DEFS = [
  { key: 'all',      label: 'All' },
  // Half-open [min, max) buckets from one owner, so a value lands in exactly one
  // bucket. The last bucket is unbounded and inclusive of its min: `> 1M` left
  // exactly 1,000,000 matching no bucket at all.
  { key: '0-64k',    label: '\u226464K',        min: 0,       max: 64000 },
  { key: '64k-262k', label: '64K\u2013262K',    min: 64000,   max: 262000 },
  { key: '262k-1m',  label: '262K\u20131M',     min: 262000,  max: 1000000 },
  { key: 'gte1m',    label: '\u22651M',         min: 1000000, max: null },
];
const PARAM_DEFS = [
  { key: 'all',      label: 'All' },
  { key: 'lt70',     label: '<70B' },
  { key: '70-235',   label: '70\u2013235B' },
  { key: '235-500',  label: '235\u2013500B' },
  { key: 'gt500',    label: '>500B' },
];
// Capability keys match capabilitiesBadge() in dom.js
const CAP_DEFS = [
  { key: 'supports_vision',            label: 'Vision' },
  { key: 'supports_tools',             label: 'Tools' },
  { key: 'thinking',                   label: 'Reasoning' },
  { key: 'supports_cache',             label: 'Cache' },
  { key: 'supports_structured_output', label: 'Structured Output' },
];

// ── Search haystacks (precomputed lowercase strings for instant search) ────

let _haystacks = null;
let _haystackCount = -1;

function _buildHaystacks() {
  _haystacks = {};
  for (const e of state.models) {
    _haystacks[e.id] = `${e.name} ${e.provider} ${e.model_id}`.toLowerCase();
  }
  _haystackCount = state.models.length;
}

function _haystack(entryId) {
  if (_haystacks === null || _haystackCount !== state.models.length) _buildHaystacks();
  return _haystacks[entryId];
}

// ── Predicates (pure, composable - dRY) ───────────────────────────────────

function _matchesSearch(entry) {
  if (!filter.search) return true;
  const h = _haystack(entry.id);
  if (!h) return true; // unknown model → show (better visible than hidden)
  return filter.search.split(/\s+/).filter(Boolean).every(t => h.includes(t));
}

function _matchesStatus(entry, metrics) {
  return statusMatchesFilter(filter.status, entry, metrics);
}

function _matchesScoreRange(metrics, scoreKey, rangeKey) {
  if (rangeKey === 'all') return true;
  const def = _scoreDef(rangeKey);
  if (!def || def.min == null) return true; // unknown legacy key - ignore, don't hide
  // Bucket identity is the predicate: scoreBucketFor() partitions the range, so
  // a value can satisfy at most one score option (and it is the colour's tier).
  return scoreBucketFor(metrics?.scores?.[scoreKey]) === def;
}

function _matchesScoreFilters(metrics, skipFilterKey = null) {
  for (const m of SCORE_METRICS) {
    if (m.key === skipFilterKey) continue;
    if (!_matchesScoreRange(metrics, m.scoreKey, filter[m.key])) return false;
  }
  return true;
}

function _matchesScore(metrics) {
  return _matchesScoreFilters(metrics);
}

function _parseParamB(s) {
  if (!s) return null;
  const m = String(s).match(/([\d.]+)\s*([bBmMkKtT]?)/);
  if (!m) return null;
  let n = parseFloat(m[1]);
  const u = m[2].toLowerCase();
  if (u === 't') n *= 1000;       // trillions → billions
  else if (u === 'm') n /= 1000;  // millions → billions
  else if (u === 'k') n /= 1e6;   // thousands → billions
  return n; // in billions
}

export function _matchesContextValue(entry, value) {
  if (value === 'all') return true;
  const ctx = entry.context_window;
  if (ctx == null) return false;
  const def = CONTEXT_DEFS.find(d => d.key === value);
  if (!def || def.min == null) return true;
  return ctx >= def.min && (def.max == null || ctx < def.max);
}

function _matchesParamValue(entry, value) {
  if (value === 'all') return true;
  const p = _parseParamB(entry.param_count);
  if (p == null) return false;
  if (value === 'lt70')    return p < 70;
  if (value === '70-235')  return p >= 70 && p < 235;
  if (value === '235-500') return p >= 235 && p < 500;
  if (value === 'gt500')   return p >= 500;
  return true;
}

function _matchesCapsSet(entry, caps) {
  for (const cap of caps) {
    if (!entry[cap]) return false;
  }
  return true;
}

function _matchesSpecs(entry) {
  return _matchesContextValue(entry, filter.context)
    && _matchesParamValue(entry, filter.paramSize)
    && _matchesCapsSet(entry, filter.caps);
}

function _entryMatches(entry) {
  const m = state.metrics[entry.id];
  return _matchesSearch(entry)
    && _matchesStatus(entry, m)
    && _matchesScore(m)
    && _matchesSpecs(entry);
}

// ── Public: is any filter active? ─────────────────────────────────────────

export function filterActive() {
  return filter.search !== ''
    || filter.status !== 'all'
    || filter.consistencyRange !== 'all'
    || filter.speedRange !== 'all'
    || filter.reliabilityRange !== 'all'
    || filter.context !== 'all'
    || filter.paramSize !== 'all'
    || filter.caps.size > 0;
}

// ── Core: apply filter to dOM (CSS hide/show - preserves charts) ──────────

// Track which provider sections had cards change from hidden→visible,
// so we only trigger chart init when filtering actually reveals cards
// (not on initial render where lazy loading handles it).
const _newlyVisibleProviders = new Set();

export function applyFilter() {
  const bar = document.getElementById('filter-bar');
  // Inert is the pre-init state (the bar reserves its box but is not yet
  // wired); `hidden` is gone precisely because it cannot reserve layout. The
  // optional call keeps the module's minimal-DOM harness (a plain object with
  // no attributes API) working, exactly as the old `.hidden` read did.
  if (!bar || bar.hasAttribute?.('inert')) return; // not initialized yet

  let visible = 0;
  const total = state.models.length;
  const sectionVisible = {};
  // Matches whose provider is collapsed (its cards are deferred, so the page
  // is not showing them even though the data model matches). The count names
  // them instead of reading "55 of 64" beside a handful of cards.
  let hiddenMatches = 0;
  const hiddenProviders = new Set();
  const collapsedCache = new Map();

  _newlyVisibleProviders.clear();

  // Section visibility and the visible-count are derived from the data model,
  // not from whether a card happens to be in the DOM. Collapsed providers defer
  // their cards (skeleton placeholders), so a DOM-only loop would skip their
  // entries entirely - hiding their sections even when the filter is cleared.
  for (const entry of state.models) {
    const match = _entryMatches(entry);
    if (match) {
      visible++;
      sectionVisible[entry.provider] = true;
      if (_isProviderCollapsed(entry.provider, collapsedCache)) {
        hiddenMatches++;
        hiddenProviders.add(entry.provider);
      }
    }
    const card = document.getElementById('card-' + slug(entry.id));
    if (!card) continue; // deferred/collapsed provider - section visibility already set above
    const wasHidden = card.hidden;
    // `hidden` is an attribute reflection: writing it dirties layout even when
    // the value is unchanged, and applyFilter runs on every WS flush.
    if (wasHidden !== !match) card.hidden = !match;
    if (match && wasHidden) _newlyVisibleProviders.add(entry.provider);
  }

  for (const provider of state.providerOrder) {
    const section = document.getElementById('section-' + slug(provider));
    if (!section) continue;
    const nextHidden = !sectionVisible[provider];
    if (section.hidden !== nextHidden) section.hidden = nextHidden;
  }

  // After visibility changes, trigger chart init for cards now near viewport.
  // Uses requestAnimationFrame internally so the browser can lay out newly-
  // unhidden cards before we read canvas dimensions. Only inits charts that
  // are actually near the viewport (not all pending charts in the container).
  if (_newlyVisibleProviders.size) refreshVisibleCharts();

  _updateCount(visible, total, hiddenMatches, hiddenProviders.size);
  _updateEmptyState(visible, total);
  _updateChips();
  _updateDisabledOptions();
}

// The presentation fact applyProviderCollapse owns is the content's class; a
// missing section (first paint, a provider not rendered yet) is not collapsed.
// Cached per provider because every matching model asks the same question.
function _isProviderCollapsed(provider, cache) {
  if (cache.has(provider)) return cache.get(provider);
  const section = document.getElementById('section-' + slug(provider));
  const content = section && typeof section.querySelector === 'function'
    ? section.querySelector('.provider-content')
    : null;
  const collapsed = !!(content && content.classList && content.classList.contains('collapsed'));
  cache.set(provider, collapsed);
  return collapsed;
}

// ── Persistence ───────────────────────────────────────────────────────────

function _save() {
  try {
    storageSet(LS.FILTERS, JSON.stringify({
      search: filter.search,
      status: filter.status,
      consistencyRange: filter.consistencyRange,
      speedRange: filter.speedRange,
      reliabilityRange: filter.reliabilityRange,
      context: filter.context,
      paramSize: filter.paramSize,
      caps: [...filter.caps],
    }));
  } catch (e) { logError(logTag('Filter', 'Err', 'Save'), e); }
}

function _load() {
  try {
    const raw = storageGet(LS.FILTERS);
    if (!raw) return;
    const s = JSON.parse(raw);
    filter.search    = s.search    || '';
    filter.status    = normalizeStatusFilter(s.status || 'all');
    // Migrate old minConsistency/minSpeed/minReliability (numbers) to range keys
    if (s.consistencyRange != null) filter.consistencyRange = s.consistencyRange;
    else if (s.minConsistency > 0) filter.consistencyRange = String(s.minConsistency);
    if (s.speedRange != null) filter.speedRange = s.speedRange;
    else if (s.minSpeed > 0) filter.speedRange = String(s.minSpeed);
    if (s.reliabilityRange != null) filter.reliabilityRange = s.reliabilityRange;
    else if (s.minReliability > 0) filter.reliabilityRange = String(s.minReliability);
    // Migrate old contextMin (number) to new context (string key)
    if (s.context != null) filter.context = s.context;
    else if (s.contextMin >= 1000000) filter.context = 'gte1m';
    else if (s.contextMin >= 200000) filter.context = 'all';
    filter.paramSize = s.paramSize || 'all';
    filter.caps      = new Set(s.caps || []);
  } catch (e) { logError(logTag('Filter', 'Err', 'Load'), e); }
}

// ── Render status + score buttons dynamically (DRY: classes from shared maps) ─

function _renderStatusOptions() {
  const container = document.getElementById('filter-status');
  if (!container) return;
  // The render replaces every button, including the one a keyboard user is on.
  // The status key is label-independent, so the same chip is refocused after
  // the server's words replace the raw keys (`error` -> `Offline`) as well as
  // when the label did not change at all.
  withPreservedFocus(container, () => {
    setHTML(container, statusChips().map(d => {
      const isActive = d.key === filter.status;
      return `<button type="button" data-status="${d.key}" data-focus-key="status:${d.key}"${isActive ? ' class="active"' : ''} aria-pressed="${isActive}">${dotHTML(d.dot)}${d.label}</button>`;
    }).join(''));
  });
}

// The context buttons are static markup in index.html, but CONTEXT_DEFS owns
// their labels and ranges. Rewriting the text on init keeps the visible label
// from drifting from the predicate that implements the bucket (it said ">1M"
// while the bucket also matches exactly 1M).
export function _renderContextOptions() {
  for (const d of CONTEXT_DEFS) {
    setText(document.querySelector(`#filter-ctx [data-ctx="${d.key}"]`), d.label);
  }
}

function _renderScoreSegments() {
  const panel = document.getElementById('filter-score-panel');
  if (!panel) return;
  // Metric tabs + single shared range selector (8 elements instead of 18).
  // The panel write replaces the tab that was just activated, so the render is
  // wrapped in the shared focus-preservation owner: the newly selected tab (or
  // the range button) carries a stable data-focus-key and regains focus.
  const tabs = SCORE_METRICS.map((m, i) => {
    const hasFilter = filter[m.key] !== 'all';
    const cls = [
      'filter-score-tab',
      i === _activeScoreTab ? 'active' : '',
      hasFilter ? 'has-filter' : '',
    ].filter(Boolean).join(' ');
    return `<button type="button" class="${cls}" data-score-tab="${i}" data-focus-key="score-tab:${i}" aria-pressed="${i === _activeScoreTab}" aria-label="${m.label}${hasFilter ? ', 1 filter active' : ''}">${m.label}</button>`;
  }).join('');
  const current = filter[SCORE_METRICS[_activeScoreTab].key];
  const rangeBtns = scoreDefs().map(d => {
    const isActive = d.key === current;
    const classes = [
      isActive ? 'active' : '',
      d.tierKey ? TIER_TEXT[d.tierKey] : (isActive ? 'text-text-primary' : 'text-text-muted'),
      isActive && d.tierKey ? TIER_BG[d.tierKey] : '',
    ].filter(Boolean).join(' ');
    return `<button type="button" data-score="${d.key}" data-focus-key="score-range:${d.key}" class="${classes}" aria-pressed="${isActive}">${d.label}</button>`;
  }).join('');
  withPreservedFocus(panel, () => {
    setHTML(panel,
      `<div class="filter-score-tabs" role="group" aria-label="Score metric">${tabs}</div>` +
      `<div id="filter-score-range" class="filter-seg" role="group" aria-label="Filter by ${SCORE_METRICS[_activeScoreTab].label.toLowerCase()} score">${rangeBtns}</div>`);
  }, (root) => (
    // A tier-schema change can remove the band the focused chip named (the
    // selection is pruned to `all`), so there is no same-key replacement. Land
    // on the first range control, or the search input when the panel has no
    // range buttons, instead of dropping focus to <body>.
    root.querySelector?.('#filter-score-range [data-score]')
    || document.getElementById('filter-search')
  ));
}

// ── UI sync: button active states from filter state ───────────────────────

function _syncUI() {
  const si = document.getElementById('filter-search');
  if (si && si.value !== filter.search) si.value = filter.search;

  // Status: toggle active on the matching button
  document.querySelectorAll('#filter-status [data-status]').forEach(btn => {
    const active = btn.dataset.status === filter.status;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', String(active));
  });

  // Score: sync tab has-filter dots + shared range selector
  document.querySelectorAll('.filter-score-tab').forEach((tab, i) => {
    tab.classList.toggle('has-filter', filter[SCORE_METRICS[i].key] !== 'all');
    tab.setAttribute('aria-pressed', String(i === _activeScoreTab));
  });
  const activeMetric = SCORE_METRICS[_activeScoreTab];
  document.querySelectorAll('#filter-score-range [data-score]').forEach(btn => {
    const isActive = btn.dataset.score === filter[activeMetric.key];
    const def = _scoreDef(btn.dataset.score);
    btn.classList.toggle('active', isActive);
    btn.setAttribute('aria-pressed', String(isActive));
    if (def?.tierKey) btn.classList.toggle(TIER_BG[def.tierKey], isActive);
  });

  _syncSeg('#filter-ctx [data-ctx]',    'ctx',  k => k === filter.context);
  _syncSeg('#filter-param [data-param]', 'param', k => k === filter.paramSize);

  document.querySelectorAll('#filter-caps [data-cap]').forEach(btn => {
    const on = filter.caps.has(btn.dataset.cap);
    btn.classList.toggle('on', on);
    btn.setAttribute('aria-pressed', String(on));
  });

  // Count active filters per dropdown and update badge + aria-label
  const statusCount = filter.status !== 'all' ? 1 : 0;
  const scoreCount = [filter.consistencyRange, filter.speedRange, filter.reliabilityRange].filter(v => v !== 'all').length;
  const specsCount = (filter.context !== 'all' ? 1 : 0) + (filter.paramSize !== 'all' ? 1 : 0) + filter.caps.size;

  _updateFilterBadge('filter-status-toggle', statusCount, 'Status');
  _updateFilterBadge('filter-score-toggle', scoreCount, 'Scores');
  _updateFilterBadge('filter-specs-toggle', specsCount, 'Specs');
}

function _updateFilterBadge(btnId, count, label) {
  const btn = document.getElementById(btnId);
  if (!btn) return;
  btn.classList.toggle('has-filter', count > 0);
  btn.setAttribute('aria-label', count > 0 ? `${label}, ${count} filter${count > 1 ? 's' : ''} active` : label);
  let badge = btn.querySelector('.filter-badge');
  if (count > 0) {
    if (!badge) {
      badge = document.createElement('span');
      badge.className = 'filter-badge';
      btn.appendChild(badge);
    }
    badge.textContent = count;
    badge.setAttribute('aria-hidden', 'true');
  } else if (badge) {
    badge.remove();
  }
}

function _syncSeg(selector, attr, isActive) {
  document.querySelectorAll(selector).forEach(btn => {
    const v = btn.dataset[attr];
    const active = isActive(v);
    btn.classList.toggle('active', active);
    btn.classList.toggle('text-text-primary', active);
    btn.classList.toggle('text-text-muted', !active);
    btn.setAttribute('aria-pressed', String(active));
  });
}

// ── UI: result count + active filter chips ────────────────────────────────

// One sentence for the visible count and the live announcement, so the two
// surfaces cannot drift. A collapsed provider defers its cards, so the count
// names the matches the page is not rendering instead of implying they are
// visible.
function _countText(visible, total, hiddenMatches = 0, hiddenProviders = 0) {
  const base = `${visible} of ${total} models`;
  if (!hiddenMatches) return base;
  return `${base} \u00b7 ${hiddenMatches} in ${hiddenProviders} collapsed provider${hiddenProviders === 1 ? '' : 's'}`;
}

function _updateCount(visible, total, hiddenMatches = 0, hiddenProviders = 0) {
  const el = document.getElementById('filter-count');
  const footer = document.getElementById('filter-footer');
  if (!el || !footer) return;
  const active = filterActive();
  const text = _countText(visible, total, hiddenMatches, hiddenProviders);
  setText(el, active ? text : '');
  footer.hidden = !active;
  // WCAG 4.1.3: the visible count lives in a footer that is hidden whenever no
  // filter is active, so it cannot be the live owner. This region is always
  // rendered; the shared write-if-changed setter keeps a poll that re-renders
  // the same result silent, and the cleared case announces the restored total
  // instead of going quiet on the last "0 of N models".
  const live = document.getElementById('filter-status-live');
  if (live && (active || live.textContent)) setText(live, text);
}

function _updateEmptyState(visible, total) {
  const el = document.getElementById('filter-empty');
  if (!el) return;
  // Three settled outcomes, read from the data the fetch actually returned:
  // while the registry is still loading the static skeleton is the state; a
  // failed load must never read as an empty configuration; an empty registry is
  // a real answer from the server. `state.registryLoad` is written where the
  // result is known (app.js's fetch, dom.applyProvidersData); this surface only
  // chooses the words.
  const load = state.registryLoad || 'loading';
  const none = total === 0;
  const failed = load === 'failed' && none;
  const show = load !== 'loading' && visible === 0 && (none || filterActive());
  if (!show) { el.hidden = true; return; }
  const title = document.getElementById('filter-empty-title');
  const body = document.getElementById('filter-empty-body');
  const clear = document.getElementById('filter-empty-clear');
  const reload = document.getElementById('filter-empty-reload');
  if (title) {
    title.textContent = failed ? REGISTRY_COPY.failedTitle
      : none ? REGISTRY_COPY.none
      : 'No models match these filters';
  }
  // A registry with no models is a configuration state, not a filtered one:
  // "clear a filter" was a dead end with nothing to clear. A failed load is
  // neither: it names the server and offers the retry, never the YAML advice.
  if (body) {
    body.textContent = failed ? REGISTRY_COPY.failedBody
      : none ? REGISTRY_COPY.noneBody
      : 'Try clearing a filter or broadening your search.';
  }
  if (clear) clear.hidden = failed || none || !filterActive();
  if (reload) {
    reload.hidden = !(failed || none);
    reload.textContent = failed ? REGISTRY_COPY.retry : REGISTRY_COPY.reload;
  }
  // Reveal only after the panel is complete: the message (and its action) is
  // set at reveal time instead of shipping pre-populated markup that is then
  // unhidden around text the reader already had.
  el.hidden = false;
}

function _updateChips() {
  const container = document.getElementById('filter-chips');
  if (!container) return;
  const chips = [];
  if (filter.search)         chips.push({ label: `"${filter.search}"`,  clear: 'search' });
  if (filter.status !== 'all') {
    const d = statusChips().find(s => s.key === filter.status);
    chips.push({ label: d?.label || filter.status, clear: 'status' });
  }
  for (const m of SCORE_METRICS) {
    if (filter[m.key] !== 'all') {
      const d = _scoreDef(filter[m.key]);
      chips.push({ label: `${m.label} ${d?.label || filter[m.key]}`, clear: m.key });
    }
  }
  if (filter.context !== 'all') {
    const d = CONTEXT_DEFS.find(c => c.key === filter.context);
    chips.push({ label: `Ctx ${d?.label || filter.context}`, clear: 'context' });
  }
  if (filter.paramSize !== 'all') {
    const d = PARAM_DEFS.find(p => p.key === filter.paramSize);
    chips.push({ label: `Params ${d?.label || filter.paramSize}`, clear: 'param' });
  }
  for (const cap of filter.caps) {
    const d = CAP_DEFS.find(c => c.key === cap);
    chips.push({ label: d?.label || cap, clear: `cap:${cap}` });
  }

  // The chip row is rebuilt only when its model changes. The old comparison
  // (`innerHTML !== html`) could never be equal: the browser serializes
  // `&times;`, `&quot;`, `&lt;`, `&gt;` to literal characters, so every
  // `applyFilter()` (including the 30 s check-line flush) replaced the row and
  // dropped keyboard focus to <body>. The signature is the model itself.
  const sig = JSON.stringify(chips);
  if (container.dataset.chipsSig === sig) {
    container.hidden = !chips.length;
    return;
  }
  container.dataset.chipsSig = sig;
  if (!chips.length) {
    container.hidden = true;
    withPreservedFocus(container, () => setHTML(container, ''));
    return;
  }
  container.hidden = false;
  // A label can be corrected by a later `/api/config` (the status word, a score
  // band's name); the chip's clear target is its stable identity, so the
  // rebuilt button regains focus instead of dropping the user to <body>.
  withPreservedFocus(container, () => setHTML(container, chips.map(c =>
    `<button type="button" class="filter-chip" data-clear="${c.clear}" data-focus-key="chip:${c.clear}" aria-label="Remove ${esc(c.label)} filter">${esc(c.label)}<span class="filter-chip-x" aria-hidden="true">&times;</span></button>`
  ).join('')));
}

// ── Per-dimension option counts (memoized) ────────────────────────────────
// Counting each option by re-running the whole predicate matrix costs
// O(options × models) per call - 21 × 100 with a single active dimension - and
// frame.js runs applyFilter on every WS flush. Instead, count one dimension's
// options in a single pass over the entries that satisfy the *other*
// dimensions, and memoize on (data version, dimension, other-dimension
// signature). The cache has one owner and is cleared by invalidateFilterCache().

const _OPTION_COUNTS_CACHE_MAX = 128;
const _optionCountsCache = new Map();
const _SCORE_METRIC_BY_FILTER_KEY = new Map(SCORE_METRICS.map(m => [m.key, m]));

let _dataSig = null;
let _dataVer = 0;

// Every field the predicates read. A change bumps the data version, so stale
// counts can never be reused after a metrics/registry update.
const _DATA_CAP_KEYS = CAP_DEFS.map(d => d.key);

function _dataSignature() {
  const parts = [];
  for (const e of state.models) {
    const m = state.metrics[e.id];
    const sc = m?.scores;
    parts.push(e.id, e.name, e.provider, e.model_id,
      e.archived ? 1 : 0, e.context_window ?? '', e.param_count ?? '');
    for (const k of _DATA_CAP_KEYS) parts.push(e[k] ? 1 : 0);
    parts.push(m?.status || '', sc?.consistency ?? '', sc?.speed ?? '', sc?.reliability ?? '');
  }
  return parts.join('\u0001');
}

function _dataVersion() {
  const sig = _dataSignature();
  if (sig !== _dataSig) { _dataSig = sig; _dataVer++; }
  return _dataVer;
}

function _otherDimsSignature(dimId) {
  const parts = [`search:${filter.search}`, `caps:${[...filter.caps].sort().join(',')}`];
  if (dimId !== 'status')    parts.push(`status:${filter.status}`);
  if (dimId !== 'context')   parts.push(`context:${filter.context}`);
  if (dimId !== 'paramSize') parts.push(`paramSize:${filter.paramSize}`);
  for (const m of SCORE_METRICS) {
    if (m.key !== dimId) parts.push(`${m.key}:${filter[m.key]}`);
  }
  return parts.join('\u0001');
}

function _dimensionOptions(dimId) {
  if (dimId === 'status')    return statusChips().map(d => d.key).filter(k => k !== 'all');
  if (dimId === 'context')   return CONTEXT_DEFS.map(d => d.key).filter(k => k !== 'all');
  if (dimId === 'paramSize') return PARAM_DEFS.map(d => d.key).filter(k => k !== 'all');
  if (dimId === 'caps')      return CAP_DEFS.map(d => d.key);
  return scoreDefs().map(d => d.key).filter(k => k !== 'all'); // score metric dimension
}

function _matchesExcept(entry, dimId) {
  const m = state.metrics[entry.id];
  if (!_matchesSearch(entry)) return false;
  if (dimId !== 'status' && !statusMatchesFilter(filter.status, entry, m)) return false;
  if (!_matchesScoreFilters(m, _SCORE_METRIC_BY_FILTER_KEY.has(dimId) ? dimId : null)) return false;
  if (dimId !== 'context' && !_matchesContextValue(entry, filter.context)) return false;
  if (dimId !== 'paramSize' && !_matchesParamValue(entry, filter.paramSize)) return false;
  if (dimId !== 'caps' && !_matchesCapsSet(entry, filter.caps)) return false;
  return true;
}

function _dimensionOptionMatches(dimId, entry, value) {
  if (dimId === 'status')    return statusMatchesFilter(value, entry, state.metrics[entry.id]);
  if (dimId === 'context')   return _matchesContextValue(entry, value);
  if (dimId === 'paramSize') return _matchesParamValue(entry, value);
  if (dimId === 'caps')      return !!entry[value];
  const metric = _SCORE_METRIC_BY_FILTER_KEY.get(dimId);
  return metric ? _matchesScoreRange(state.metrics[entry.id], metric.scoreKey, value) : true;
}

function _optionCounts(version, dimId) {
  const key = `${version}\u0000${dimId}\u0000${_otherDimsSignature(dimId)}`;
  const cached = _optionCountsCache.get(key);
  if (cached) return cached;
  const options = _dimensionOptions(dimId);
  const counts = new Map();
  for (const entry of state.models) {
    if (!_matchesExcept(entry, dimId)) continue;
    for (const value of options) {
      if (_dimensionOptionMatches(dimId, entry, value)) {
        counts.set(value, (counts.get(value) || 0) + 1);
      }
    }
  }
  if (_optionCountsCache.size >= _OPTION_COUNTS_CACHE_MAX) {
    _optionCountsCache.delete(_optionCountsCache.keys().next().value); // oldest entry
  }
  _optionCountsCache.set(key, counts);
  return counts;
}

// ── Grey out filter options that would show zero models ───────────────────

function _setBtnDisabled(btn, disabled) {
  if (!btn) return;
  // Re-renders are frequent; skip the class/attribute writes when unchanged.
  if (btn.dataset.filterDisabled === String(disabled)) return;
  btn.dataset.filterDisabled = String(disabled);
  btn.classList.toggle('filter-disabled', disabled);
  btn.setAttribute('aria-disabled', String(disabled));
}

function _updateDisabledOptions() {
  const version = _dataVersion();
  const byDim = new Map();
  const countFor = (dimId, value) => {
    let counts = byDim.get(dimId);
    if (!counts) { counts = _optionCounts(version, dimId); byDim.set(dimId, counts); }
    return counts.get(value) || 0;
  };

  // Status: skip "all" (always available) and current selection
  for (const d of statusChips()) {
    if (d.key === 'all' || d.key === filter.status) continue;
    _setBtnDisabled(
      document.querySelector(`#filter-status [data-status="${d.key}"]`),
      countFor('status', d.key) === 0
    );
  }

  // Score: check the active tab's range options
  const activeMetric = SCORE_METRICS[_activeScoreTab];
  for (const d of scoreDefs()) {
    if (d.key === 'all' || d.key === filter[activeMetric.key]) continue;
    _setBtnDisabled(
      document.querySelector(`#filter-score-range [data-score="${d.key}"]`),
      countFor(activeMetric.key, d.key) === 0
    );
  }

  // Context: skip "all" and current selection
  for (const d of CONTEXT_DEFS) {
    if (d.key === 'all' || d.key === filter.context) continue;
    _setBtnDisabled(
      document.querySelector(`#filter-ctx [data-ctx="${d.key}"]`),
      countFor('context', d.key) === 0
    );
  }

  // Params: skip "all" and current selection
  for (const d of PARAM_DEFS) {
    if (d.key === 'all' || d.key === filter.paramSize) continue;
    _setBtnDisabled(
      document.querySelector(`#filter-param [data-param="${d.key}"]`),
      countFor('paramSize', d.key) === 0
    );
  }

  // Capabilities: only check unselected ones (selected are always available)
  for (const d of CAP_DEFS) {
    if (filter.caps.has(d.key)) {
      _setBtnDisabled(document.querySelector(`#filter-caps [data-cap="${d.key}"]`), false);
      continue;
    }
    _setBtnDisabled(
      document.querySelector(`#filter-caps [data-cap="${d.key}"]`),
      countFor('caps', d.key) === 0
    );
  }
}

// ── Commit: sync UI + apply filter + persist (single call after any change) ─

function _commit() {
  _syncUI();
  applyFilter();
  _save();
}

// ── Focus landings after a control that removes itself ────────────────────
// Clear-all, the empty-state CTA and the footer button all hide themselves. The
// results region is the meaningful destination: it is the named, focusable
// container the skip link targets, not a card that may still be re-rendering.
function _focusResults() {
  const results = document.getElementById('provider-sections');
  const search = document.getElementById('filter-search');
  const hasModels = !!(results && results.querySelector('.provider-section'));
  const target = hasModels ? results : (search || results);
  if (target && typeof target.focus === 'function') target.focus();
}

function _clearAll() {
  filter.search = '';
  filter.status = 'all';
  filter.consistencyRange = 'all';
  filter.speedRange = 'all';
  filter.reliabilityRange = 'all';
  filter.context = 'all';
  filter.paramSize = 'all';
  filter.caps.clear();
  _commit();
  _focusResults();
  logInfo(logTag('Filter', '\u2192', 'Clear'));
}

function _clearChipType(type, chipEl = null) {
  const container = document.getElementById('filter-chips');
  const before = chipEl && container ? [...container.querySelectorAll('.filter-chip')] : [];
  const idx = chipEl ? before.indexOf(chipEl) : -1;
  if (type === 'search')       filter.search = '';
  else if (type === 'status')  filter.status = 'all';
  else if (type in filter)     filter[type] = 'all';  // score ranges + context + paramSize
  else if (type.startsWith('cap:')) filter.caps.delete(type.slice(4));
  _commit();
  if (idx < 0) return;
  // The activated chip is gone. Keep focus in the chip row (the next chip, else
  // the previous one); when that was the last filter, land on the results
  // region instead of dropping focus to <body>.
  const after = container ? [...container.querySelectorAll('.filter-chip')] : [];
  const next = after[idx] || after[idx - 1] || null;
  if (next && typeof next.focus === 'function') next.focus();
  else _focusResults();
}

// ── Shared panel toggle (used by score, status, and specs buttons) ─────────

const PANELS = [
  { panel: 'filter-status-panel', btn: 'filter-status-toggle' },
  { panel: 'filter-score-panel',  btn: 'filter-score-toggle' },
  { panel: 'filter-specs',        btn: 'filter-specs-toggle' },
];

function _setPanel(panelId, open) {
  const panel = document.getElementById(panelId);
  if (!panel) return;
  const def = PANELS.find(p => p.panel === panelId);
  const btn = def && document.getElementById(def.btn);
  panel.hidden = !open;
  if (btn) {
    btn.classList.toggle('active', open);
    btn.setAttribute('aria-expanded', String(open));
  }
}

function _togglePanel(panelId) {
  const panel = document.getElementById(panelId);
  if (panel) _setPanel(panelId, panel.hidden);
}

function _closeAllPanels({ restoreFocus = true } = {}) {
  for (const { panel, btn } of PANELS) {
    const el = document.getElementById(panel);
    if (!el || el.hidden) continue;
    const trigger = document.getElementById(btn);
    // Containment rule: Escape or a backdrop-like dismissal leaves focus inside
    // the panel, so the toggle it belongs to regains it. A click on an outside
    // control already moved focus there and that choice is kept.
    if (restoreFocus) restoreFocusIfInside(el, trigger);
    _setPanel(panel, false);
  }
}
function _anyPanelOpen() { return PANELS.some(({ panel }) => { const p = document.getElementById(panel); return p && !p.hidden; }); }

// ── Event wiring ──────────────────────────────────────────────────────────

function _wireEvents() {
  const bar = document.getElementById('filter-bar');
  if (!bar) return;

  // Search input - debounced
  const searchInput = document.getElementById('filter-search');
  if (searchInput) {
    let timer = 0;
    searchInput.addEventListener('input', () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        filter.search = searchInput.value.trim().toLowerCase();
        _commit();
      }, SEARCH_DEBOUNCE_MS);
    });
    searchInput.addEventListener('keydown', e => {
      // Escape closes an open dropdown first; only clears the search when no panel is open.
      if (e.key === 'Escape' && filter.search && !_anyPanelOpen()) {
        e.preventDefault();
        filter.search = '';
        searchInput.value = '';
        _commit();
      }
    });
  }

  // Click delegation for all filter controls.
  // Stop propagation so the document-level outside-click handler (below) never
  // treats an inside-click as outside - critical because some handlers (e.g.
  // score tab switching) replace panel.innerHTML, which detaches e.target
  // mid-bubble and would make bar.contains(e.target) return false.
  bar.addEventListener('click', e => {
    e.stopPropagation();
    // A chip painted as unavailable for the current selection stays focusable
    // (ARIA permits focus on disabled controls) but is inert on every activation
    // path: Enter and Space on a <button> dispatch this same click, so one guard
    // here covers pointer, keyboard, and assistive technology.
    if (e.target.closest('[aria-disabled="true"]')) return;
    if (e.target.closest('#filter-status-toggle')) {
      _togglePanel('filter-status-panel');
      return;
    }
    if (e.target.closest('#filter-specs-toggle')) {
      _togglePanel('filter-specs');
      return;
    }
    if (e.target.closest('#filter-score-toggle')) {
      _togglePanel('filter-score-panel');
      return;
    }
    if (e.target.closest('#filter-clear')) { _clearAll(); return; }

    const chip = e.target.closest('[data-clear]');
    if (chip) { _clearChipType(chip.dataset.clear, chip); return; }

    const statusBtn = e.target.closest('[data-status]');
    if (statusBtn) { filter.status = statusBtn.dataset.status; _commit(); return; }

    // Score tab switching
    const tabBtn = e.target.closest('[data-score-tab]');
    if (tabBtn) {
      _activeScoreTab = Number(tabBtn.dataset.scoreTab);
      _renderScoreSegments();
      _syncUI();
      _updateDisabledOptions();
      return;
    }

    // Score range button - applies to the active tab's metric
    const scoreBtn = e.target.closest('[data-score]');
    if (scoreBtn) {
      const metric = SCORE_METRICS[_activeScoreTab];
      filter[metric.key] = scoreBtn.dataset.score;
      _commit();
      return;
    }

    const ctxBtn = e.target.closest('[data-ctx]');
    if (ctxBtn) { filter.context = ctxBtn.dataset.ctx; _commit(); return; }

    const paramBtn = e.target.closest('[data-param]');
    if (paramBtn) { filter.paramSize = paramBtn.dataset.param; _commit(); return; }

    const capBtn = e.target.closest('[data-cap]');
    if (capBtn) {
      const cap = capBtn.dataset.cap;
      if (filter.caps.has(cap)) filter.caps.delete(cap);
      else filter.caps.add(cap);
      _commit();
      return;
    }
  });

  // Close open dropdowns when clicking outside the filter bar.
  document.addEventListener('click', e => {
    if (!bar.contains(e.target)) _closeAllPanels();
  });
  // Escape closes any open dropdown panel (the search input handles its own
  // Escape only when no panel is open, so the first Escape closes a panel).
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && _anyPanelOpen()) {
      _closeAllPanels();
      e.preventDefault();
    }
  });
}

// ── Public: initialize filter bar (idempotent) ────────────────────────────

let _initialized = false;

export function initFilter() {
  if (_initialized) return;
  const bar = document.getElementById('filter-bar');
  if (!bar) return;
  _initialized = true;
  _load();
  // A persisted range key from another tier schema names no current band.
  _pruneScoreRanges();
  _renderStatusOptions();
  _renderContextOptions();
  _renderScoreSegments();
  _syncUI();
  _wireEvents();
  // The empty-state panel is a sibling of the filter bar, so its button cannot be
  // reached by the bar's delegated click handler.
  document.getElementById('filter-empty-clear')?.addEventListener('click', _clearAll);
  // The bar reserved its final box from first paint; revealing it is a paint
  // state change only, so no layout shift follows. `hidden` could not be used:
  // its UA display:none collapses the box and an author rule cannot beat it.
  bar.classList?.remove('filter-bar-pending');
  bar.removeAttribute?.('inert');
  bar.removeAttribute?.('aria-hidden');
  applyFilter();
  logInfo(logTag('Filter', '\u2192', 'Init'));
}

// Public: adopt a new tier schema. applyConfig() cannot call into this module
// (state.js must not depend on the UI), so the two config paths (app.js startup
// and ws.js config_updated) call this right after applyConfig() lands the new
// color_thresholds. The range buttons are re-rendered because their labels,
// keys, colours, and disabled states all derive from the new bands.
export function refreshScoreRanges() {
  invalidateScoreDefs();
  _pruneScoreRanges();
  // Status chip words arrive with the same /api/config answer as the tier
  // schema (`status_labels`), and both config paths call this hook. Without the
  // re-render a later config applied over a page that started cold kept the raw
  // keys ("online", "error", …) as chip text for the session. `_renderStatusOptions`
  // reads `filter.status`, so the active selection survives the rebuild.
  _renderStatusOptions();
  _renderScoreSegments();
  _syncUI();
  applyFilter();
}

// Keep the option enablement in step with live data even while no filter is
// active. `frame.js` only runs the full hide/show pass when a filter exists;
// without this the Offline/Archived chips stayed disabled after a result moved
// a model into a state that made them relevant, and the click guard made them
// inert until the user clicked All. Counts are the same memoized path
// `applyFilter()` uses; this is not a second scan.
export function refreshFilterOptions() {
  _updateDisabledOptions();
}

// Invalidate derived caches when the model list changes (called from dom.js).
// This clears the search haystacks and the memoized option counts; the counts
// also key on the data version, so a metrics update invalidates them without
// another path. A tier-schema change clears the counts from
// invalidateScoreDefs(), because the range keys are part of their cache key.
export function invalidateFilterCache() {
  _haystacks = null;
  _optionCountsCache.clear();
}
