"""Round-12 card, layout, and filter accessibility contracts (design fix A).

Each test encodes a defect confirmed on the live dashboard, or the decision
that replaces it:

* ``[id^="card-"] { content-visibility: auto }`` also matched ``#card-desc-*``,
  the model-name button's accessible description. Chrome dropped the
  description and skipped every off-screen card from the accessibility tree
  (measured at 768x1024: 4 of 13 card buttons exposed, 0 described; 13 of 13
  exposed and 9 described after the rule was removed). Removing the rule was
  also cheaper: a 60-step full-grid scroll spent 1.15 s on the main thread
  with it and 0.59 s without, because it re-rendered each entering card;
* at 768 px a 348 px card column left the title 112 px beside a 212 px
  capabilities badge, truncating 3 of 13 titles;
* composite C/S/R scores were ``display: none`` below 420 px, so every phone
  lost the readout entirely;
* the provider region was labelled by the whole header, so its landmark name
  read as "Toggle Aster models Aster logo Aster 34.1 pts 1 online";
* the filter count claimed "55 of 64 models" beside the handful of cards a
  collapsed provider actually rendered;
* the footer licence link and the results region (the skip-link target) had
  no branded focus ring.
"""
from __future__ import annotations

import re

from _frontend_harness import ROOT, _read
from test_frontend_ui_contract import (
    _DOM_PRELUDE,
    _FILTER_PRELUDE,
    _run_plain_node,
    _write_card_metric_harness,
    _write_dom_harness,
    _write_filter_harness,
)

INDEX = ROOT / "frontend" / "index.html"


def _index() -> str:
    return INDEX.read_text(encoding="utf-8")


def _rules():
    import test_design_tokens as design

    return list(design._style_rules(_index()))


def _selector_parts(rule) -> set[str]:
    _context, selector, _body = rule
    return {" ".join(part.split()) for part in selector.split(",")}


# ── 1. The card subtree must stay in the accessibility tree ─────────────────


def test_card_subtree_never_uses_offscreen_containment():
    """HIGH/N1: the id-prefix rule also matched ``#card-desc-*``.

    ``[id^="card-"]`` selects the card *and* its description span, so
    ``content-visibility: auto`` removed the description from the name button
    and skipped every off-screen card's whole subtree. The screen-reader user
    could only reach the two-to-four cards near the viewport. The measured
    removal cost was negative, so no card/description selector may carry
    offscreen containment again; only the card's inline-size query container
    is allowed (the compact badge rule needs it).
    """
    def offscreen(body: str) -> bool:
        # Compare the declared value, not a lookahead after `\s*`: `\s*` can
        # backtrack to zero characters, so `(?!none\b)` would match the space
        # before `none` and call the neutralizer itself offscreen.
        for prop, neutral in (
            ("content-visibility", "visible"),
            ("contain-intrinsic-size", "none"),
        ):
            for match in re.finditer(rf"{prop}:\s*([^;]+)", body):
                if match.group(1).strip() != neutral:
                    return True
        return False

    containment = [
        (selector, body)
        for _context, selector, body in _rules()
        if offscreen(body)
    ]
    for selector, _body in containment:
        assert '[id^="card-"]' not in selector, (
            "an id-prefix containment rule matches #card-desc-* and prunes the "
            f"accessible description: {selector}"
        )
        assert "card-desc" not in selector, selector
        assert not re.search(r"\[id\^=['\"]card-", selector), selector

    # The deployed tailwind.min.css may still carry the rule input.css had
    # before c50aae5 moved it inline. The neutralizer must cover the card and
    # the description, and must not reuse the broad `card-` prefix.
    neutral = [
        (selector, body)
        for _context, selector, body in _rules()
        if '[data-model-key]' in selector and "content-visibility: visible" in body
    ]
    assert neutral, (
        "a stale compiled bundle's [id^=card-] offscreen rule is not neutralized"
    )
    for selector, body in neutral:
        assert '[id^="card-desc-"]' in selector, (
            "the neutralizer does not cover the description span the bundle's "
            "id-prefix rule matched"
        )
        assert '[id^="card-"]' not in selector, selector
        assert "contain: none" in body, body
        assert "contain-intrinsic-size: none" in body, body
    assert not any(
        selector.strip() == '[id^="card-"]' for selector, _body in containment
    ), "the broad id-prefix containment selector is back in the source"

    card = [body for _context, selector, body in _rules() if selector == "[data-model-key]"]
    assert card, "the card lost its container-type rule (the compact badge query needs it)"
    assert "container-type: inline-size" in card[0]
    assert "content-visibility" not in card[0], (
        "the card itself is skipped off-screen again, which hides its button"
    )


def test_card_name_button_owns_the_description_and_capabilities(tmp_path):
    """The description must be referenced, present, and outside the hidden tiles.

    The visual four-tile row is ``aria-hidden`` because the name button's
    description carries every reading. That contract is what lets the compact
    card drop the capability badge without losing the information.
    """
    _write_card_metric_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const entry = { id: 'P::m', provider: 'P', model_id: 'm', name: 'Model M',
                supports_tools: true, supports_vision: true };
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [entry] } });
S.state.metrics = { 'P::m': {
  status: 'online', uptime_pct: 99.5,
  last_test: { tps: 45.2, ttft_ms: 234, raw_p99_itl_ms: 33.3 },
} };
S.state.providerSummaries = { P: { counts: { online: 1, degraded: 0, error: 0, testing: 0 }, total: 1 } };
S.state.fetchedProviders = new Set(['P']);
S.state._providerDataAt = { P: 1 };
const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);
D.buildProviderSections();
const html = container.innerHTML;

const button = (html.match(/<button type="button" class="card-open[^"]*"[^>]*>/) || [])[0];
assert.ok(button, 'the model-name button is missing');
const descId = (button.match(/aria-describedby="([^"]+)"/) || [])[1];
assert.equal(descId, 'card-desc-P__m', 'the name button does not name its description');
const desc = new RegExp(`<span id="${descId}" class="visually-hidden">([^<]*)</span>`).exec(html);
assert.ok(desc, 'the referenced description element does not exist');

const text = desc[1];
assert.ok(text.includes('TTFT 234'), 'the description lost the TTFT reading: ' + text);
assert.ok(text.includes('TPS 45.2'), 'the description lost the TPS reading: ' + text);
assert.ok(text.includes('Capabilities: Vision, Tools'),
  'capabilities are not in the description, so the compact card would lose them: ' + text);

// The description is a sibling of the decorative tile row, never inside it.
const descAt = html.indexOf(`id="${descId}"`);
const tilesAt = html.indexOf('class="card-stats grid grid-cols-4');
assert.ok(descAt >= 0, 'the description element is missing from the card');
assert.ok(tilesAt > descAt,
  'the description must precede and sit outside the aria-hidden tile row');
console.log('card description relationship ok');
""")


def test_card_kpi_reflow_keeps_four_tiles_and_the_description_readings():
    """A5-2: enlarged text reflows the tile row; it must not lose a reading.

    The container steps change only the track count (21.5rem two-up, 9rem
    one-up), so the four tiles keep equal heights, row alignment and their
    stable ids at root 16/20/24/32. The visual row is ``aria-hidden``, so the
    name button's ``#card-desc-*`` span is the carrier: it still prints all
    four values with their tiers independently of the container query, which
    is why the fix is a track threshold rather than hiding or shrinking the
    value text.
    """
    dom = _read("dom.js")
    assert 'class="card-stats grid grid-cols-4 gap-2 text-center" aria-hidden="true"' in dom
    for tile in ("ttft-${safeId}", "tps-${safeId}", "p99-${safeId}", "up-${safeId}"):
        assert f"id: `{tile}`" in dom, f"the {tile} tile id moved"
    facts = dom[dom.index("function _cardMetricFacts"):dom.index("function offlineBadge")]
    for metric in ("'ttft'", "'tps'", "'raw_p99_itl_ms'", "'uptime'"):
        assert metric in facts, f"the card description lost {metric}"
    assert "metricLabel(metric)" in facts
    assert "tierWord(metric, value)" in facts
    # The value stays real, root-relative text: 1.4.4 requires it to resize,
    # and the rem tile thresholds are what make the row reflow with it.
    fmt = _read("format.js")
    assert "const valSizeCls = 'text-base';" in fmt
    assert 'aria-label="${esc(label)} ${esc(plainText(valueHTML))}' in fmt, (
        "the tile lost its full-value accessible label"
    )
    # ...and the tile row must therefore reflow with that root, at both the
    # two-up and one-up steps, or the visual reading is lost (A5-2). The layout
    # contract owns the unit/order contract; this pins the a11y consequence.
    steps = re.findall(
        r"@container \(max-width: ([\d.]+)(px|rem)\) \{\s*\.card-stats", _index())
    assert steps == [("21.5", "rem"), ("9", "rem")], (
        "the tile row no longer reflows at a root-relative threshold: " + repr(steps)
    )


# ── 6. The title, not the secondary badge, owns a narrow card ───────────────
def test_narrow_cards_yield_the_capability_badge_to_the_title():
    """MEDIUM: at 768 px the badge stack took 212 of 348 px.

    The capability badge is secondary: the name button's description already
    carries "Capabilities: …". A container query on the card's own inline size
    drops it on tablet/phone columns (348/300-370 px) while the 578 px
    single-column phone and the desktop columns keep it. A viewport query
    cannot express that: 640 px is one wide column, 768 px is two narrow ones.
    """
    card = [body for _context, selector, body in _rules() if selector == "[data-model-key]"]
    assert any("container-type: inline-size" in body for body in card), (
        "the card is not a query container, so a compact rule cannot follow its width"
    )


    def hides_caps(rule) -> bool:
        context, selector, body = rule
        return (
            ".badge-caps" in selector
            and "display: none" in body
            and any("@container" in at for at in context)
            and "max-width" in " ".join(context)
        )

    assert any(hides_caps(rule) for rule in _rules()), (
        "the capability badge still competes with the title on a narrow card"
    )
    dom = _read("dom.js")
    assert "Capabilities: ${caps.join(', ')}" in dom, (
        "the compact card would lose capabilities with no accessible description"
    )


# ── 7. Composite scores render at every card width ─────────────────────────


def test_composite_scores_render_at_every_card_width():
    """MEDIUM: `.score-group { display:none }` + a 420 px reveal.

    Every phone lost C/S/R. The group is now always inline-flex, may wrap its
    items on a very narrow card, and caps itself at its parent's width; the
    provider header row wraps instead of overflowing, because at 320 px the
    score group and the counts cannot share one line with the toggle.
    """
    score_rules = [rule for rule in _rules() if ".score-group" in rule[1]]
    assert score_rules, "the score-group rule disappeared"
    base = next(
        body for _context, selector, body in score_rules
        if selector.strip() == ".score-group"
    )
    assert "display: inline-flex" in base, "the score group is hidden by default again"
    for _context, selector, body in score_rules:
        assert "display: none" not in body, f"a score group is hidden: {selector}"
    assert "max-width: 100%" in base, "a wide score group can overflow its card"

    headers = [
        (context, body)
        for context, selector, body in _rules()
        if selector == ".provider-header" and "flex-wrap: wrap" in body
    ]
    assert headers, "the provider header cannot wrap its score group below the toggle"
    assert any(
        any("max-width" in at for at in context) for context, _body in headers
    ), "the header wrap is not scoped to the compact layout"


# ── 9. Landmark and link names ──────────────────────────────────────────────


def test_provider_region_is_named_by_a_name_only_heading(tmp_path):
    """LOW: the region name repeated the toggle, the logo and the counts.

    ``aria-labelledby`` pointed at the whole header. The region now points at
    the h2, whose text is "Aster models" (the word "models" is visually hidden
    so the heading stays just the brand), and the logo is decorative beside
    the provider text instead of announcing "Aster logo".
    """
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const entry = { id: 'Aster::glm', provider: 'Aster', model_id: 'glm', name: 'GLM' };
D.applyProvidersData({ Aster: { api_url: 'https://aster.test', models: [entry] } });
S.state.providerLogos = { Aster: 'data:image/png;base64,AA' };
S.state.providerUrls = { Aster: 'https://aster.test' };
S.state.metrics = { 'Aster::glm': { status: 'online' } };
S.state.providerSummaries = { Aster: {
  counts: { online: 1, degraded: 0, error: 0, testing: 0 }, total: 1,
} };
S.state.fetchedProviders = new Set(['Aster']);
S.state._providerDataAt = { Aster: 1 };
const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);
D.buildProviderSections();
const html = container.innerHTML;

const region = (html.match(/<div id="content-Aster"[^>]*>/) || [])[0];
assert.ok(region, 'the provider region is missing');
assert.match(region, /role="region"/);
assert.match(region, /aria-labelledby="pname-Aster"/,
  'the region is not named by the name-only heading: ' + region);
assert.doesNotMatch(region, /header-Aster/,
  'the region still names the whole header (toggle, logo, counts): ' + region);

const h2 = (html.match(/<h2 class="provider-heading" id="pname-Aster">([\s\S]*?)<\/h2>/) || [])[1];
assert.ok(h2, 'the provider heading lost its stable id');
const heading = h2.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
assert.equal(heading, 'Aster models', 'the landmark name is noisy: ' + heading);

const img = (h2.match(/<img[^>]*>/) || [])[0];
assert.ok(img, 'the provider logo is missing from the heading');
assert.match(img, /\balt=""/, 'the logo is still announced beside the provider text: ' + img);
assert.doesNotMatch(img, /Aster logo/);
const link = (h2.match(/<a\b[^>]*>([\s\S]*?)<\/a>/) || [])[1] || '';
assert.equal(link.replace(/<[^>]+>/g, '').trim(), 'Aster',
  'the provider link already repeats the provider name');
console.log('provider region naming ok');
""")


# ── 4. Truthful count beside collapsed providers ───────────────────────────


def test_filter_count_names_matches_hidden_in_collapsed_providers(tmp_path):
    """LOW: "55 of 64 models" beside six visible cards.

    All-archived providers are collapsed on first visit and their cards are
    deferred, so the data-model count includes matches the page is not
    rendering. The copy now says how many, without expanding anything or
    overriding the saved collapse choice.
    """
    _write_filter_harness(tmp_path)
    _run_plain_node(tmp_path, _FILTER_PRELUDE + r"""
const F = await import('./filter.mjs');
const S = await import('./stubs/state.mjs');
S.state.registryLoad = 'ready';
S.state.models = [
  { id: 'P::Alpha', provider: 'P', model_id: 'Alpha', name: 'Alpha' },
  { id: 'P::Gamma', provider: 'P', model_id: 'Gamma', name: 'Gamma' },
  { id: 'Q::Delta', provider: 'Q', model_id: 'Delta', name: 'Delta' },
];
const content = (collapsed) => {
  const el = makeEl();
  if (collapsed) el.classList.add('collapsed');
  return el;
};
const section = (collapsed) => makeEl({
  querySelector: (sel) => (sel === '.provider-content' ? content(collapsed) : null),
});
globalThis.__byId.set('section-P', section(true));
globalThis.__byId.set('section-Q', section(false));
F.initFilter();

F.filter.search = 'a';
F.applyFilter();
assert.equal(globalThis.__live().text,
  '3 of 3 models \u00b7 2 in 1 collapsed provider',
  'the count hid the matches a collapsed provider deferred');

// A second collapsed provider pluralises and counts its own matches.
globalThis.__byId.set('section-Q', section(true));
F.applyFilter();
assert.equal(globalThis.__live().text,
  '3 of 3 models \u00b7 3 in 2 collapsed providers');

// Expanding restores the plain sentence, and the provider was not touched.
globalThis.__byId.set('section-P', section(false));
globalThis.__byId.set('section-Q', section(false));
F.applyFilter();
assert.equal(globalThis.__live().text, '3 of 3 models');
console.log('collapsed-provider count ok');
""")


# ── 10. The modal is the compact view surface ──────────────────────────────


def test_card_view_pills_stay_desktop_only_because_the_modal_owns_mobile():
    """LOW: no card-view switch on phones because the modal exposes every view.

    The card sparkline is a glance surface; the modal is where view switching
    belongs on a phone. Pinning the decision keeps a later cleanup from hiding
    the modal pills too, which would leave no view control at 390 px.
    """
    html = _index()
    pills = re.search(r'<div id="chart-view-pills"[^>]*>', html).group(0)
    assert "sm-only" in pills, "the card view pills are no longer desktop-only"
    assert "The card view pills are desktop-only" in html, (
        "the card's compact decision is undocumented"
    )

    modal = _read("modal.js")
    assert "CHART_VIEWS.map(v =>" in modal, "the modal lost its view switch"
    assert "sm-only" not in modal, "the modal view pills are hidden on compact screens"
    views = re.search(r"export const CHART_VIEWS = \[(.*?)\n\];", _read("chart.js"), re.S).group(1)
    assert views.count("key:") == 4, "the modal no longer exposes all four chart views"


# ── 12. Two focus cues outside the branded ring ────────────────────────────


def test_footer_licence_and_results_region_join_the_focus_ring_contract():
    """LOW: the footer MIT link and the skip-link target used the UA ring."""
    rules = _rules()
    focused = set()
    for rule in rules:
        if ":focus-visible" in rule[1]:
            focused |= _selector_parts(rule)
    assert ".footer-link:focus-visible" in focused, (
        "the footer licence link falls outside the shared focus ring"
    )
    assert "#provider-sections:focus-visible" in focused, (
        "the results region (skip-link target) falls outside the shared focus ring"
    )
    region = next(
        body for _context, selector, body in rules
        if selector.strip() == "#provider-sections:focus-visible"
    )
    assert "outline-offset: -2px" in region, (
        "the full-page region needs the inset ring, not an outside outline: " + region
    )
