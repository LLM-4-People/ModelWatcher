"""Round-12 design fix D: card ring, Help scrim, narrow layout, CLS, toast layer.

Each test encodes a defect confirmed on the live dashboard (Playwright against
the live API, tree frontend served by request interception):

* the card name button sits inside the card's ``overflow:hidden`` shell, so its
  outside focus ring painted only an L/underline (top/left clipped at 320 and
  1440; pixel bands top/left 0, bottom 111, right 46 px before the fix);
* desktop Help declared ``aria-modal`` and locked the body but its scrim was
  ``display:none``, so a click aimed at a card behind it closed Help and opened
  the model modal;
* the fleet summary was one non-wrapping flex line, 337.6 px of text in a
  320 px page (document scrollWidth 342);
* the Specs Context/Params segments scrolled horizontally with a hidden
  scrollbar, leaving the last option half-clipped (``≥1M`` 28.4 of 52.8 px
  visible, ``>500B`` 35.5 of 63 px);
* the header meta grew 47 -> 71 -> 105 px and the hidden filter bar was
  revealed later, for CLS 0.1667 / 0.1503 / 0.0916 / 0.0561 at
  320/390/768/1440;
* a toast (z 55) painted over the modal (z 50) close button (44 x 23 px
  overlap at 1440), so clicking Close dismissed the toast and left the modal.

The executable fleet check uses the shared DOM harness; the remaining checks
are source contracts because their behaviour needs a real layout engine. The
Playwright measurements that prove the rendered result are reported with the
fix and are not run by pytest (they need the live API).
"""
from __future__ import annotations

import re

from _frontend_harness import ROOT, _read, brace_body
from test_frontend_ui_contract import (
    _DOM_PRELUDE,
    _run_plain_node,
    _write_card_metric_harness,
)

INDEX = ROOT / "frontend" / "index.html"


def _index() -> str:
    return INDEX.read_text(encoding="utf-8")


def _rules():
    import test_design_tokens as design

    return list(design._style_rules(_index()))


def _selector_parts(selector: str) -> list[str]:
    return [" ".join(part.split()) for part in selector.split(",") if part.strip()]


def _rule_for(selector_token: str):
    return [
        (context, selector, body)
        for context, selector, body in _rules()
        if selector_token in _selector_parts(selector)
    ]


# ── M2: the card shell owns an inset keyboard ring ──────────────────────────


def test_card_focus_ring_is_an_inset_shell_ring_not_a_clipped_button_ring():
    shell = [
        (context, selector, body)
        for context, selector, body in _rules()
        if "[data-model-key]:has(.card-open:focus-visible)" in _selector_parts(selector)
    ]
    assert shell, "the card shell no longer owns the keyboard ring"
    _context, _selector, body = shell[0]
    assert re.search(r"outline:\s*2px solid var\(--color-focus-ring\)", body), body
    assert re.search(r"outline-offset:\s*-2px", body), (
        "an outside ring on the card shell would be clipped by the viewport/card; "
        "keep it inset"
    )
    assert re.search(r"border-radius:\s*12px", body), body

    outside = [
        (context, selector, body)
        for context, selector, body in _rules()
        if ".help-tab:focus-visible" in _selector_parts(selector)
        and "[data-tip]:focus-visible" in _selector_parts(selector)
    ]
    assert outside, "the shared outside-ring declaration is missing"
    for _context, selector, _body in outside:
        assert ".card-open:focus-visible" not in _selector_parts(selector), (
            "the clipped outside ring on the card button came back; the shell owns it"
        )

    # Modern browsers suppress the UA ring on the button; only a browser
    # without :has() falls back to an inset ring on the button itself.
    button_rules = [
        (context, body)
        for context, selector, body in _rules()
        if ".card-open:focus-visible" in _selector_parts(selector)
    ]
    assert any(re.search(r"outline:\s*none", body) for _c, body in button_rules), (
        "the button would paint the UA auto ring inside the shell ring"
    )
    fallback = [
        (context, body) for context, body in button_rules
        if any("not selector(:has(*))" in frame for frame in context)
    ]
    assert fallback, "no progressive fallback for browsers without :has()"
    assert re.search(r"outline:\s*2px solid var\(--color-focus-ring\)", fallback[0][1])
    assert re.search(r"outline-offset:\s*-2px", fallback[0][1])


# ── M4: the Help scrim is a modal scrim on every viewport ───────────────────


def test_help_scrim_is_present_and_consumes_outside_clicks_on_every_viewport():
    help_js = _read("help.js")
    start = help_js.index("function _applyHelpScrimMode(")
    body = brace_body(help_js, help_js.index("{", start))
    assert "isMobileViewport" not in body, (
        "the desktop dialog still hides its scrim while declaring aria-modal"
    )
    assert "classList.add('open')" in body, body
    assert "backdrop.addEventListener('click', closeHelpPanel)" in help_js, (
        "the scrim no longer consumes outside clicks by closing Help"
    )
    index = _index()
    assert 'id="help-backdrop"' in index
    assert re.search(r"#help-backdrop\.open\s*\{\s*display:\s*block;?\s*\}", index), (
        "the scrim has no visible open state"
    )
    open_body = brace_body(help_js, help_js.index("{", help_js.index("function openHelpPanel(")))
    assert "panel.setAttribute('aria-modal', 'true')" in open_body
    assert "setBodyLock(_HELP_LOCK_OWNER, true)" in open_body
    assert "_applyHelpScrimMode()" in open_body


# ── M6: fleet counts wrap at group boundaries, label keeps every count ──────


def test_fleet_summary_wraps_groups_and_keeps_every_count_in_the_name(tmp_path):
    summary_rules = _rule_for("#fleet-summary")
    assert summary_rules, "#fleet-summary lost its style rule"
    assert any("flex-wrap: wrap" in body for _c, _s, body in summary_rules), (
        "the fleet line is still one non-wrapping flex row"
    )
    count_rules = _rule_for(".fleet-count")
    assert count_rules and any("white-space: nowrap" in body for _c, _s, body in count_rules), (
        "a count group can still break between its number and its word"
    )
    assert any("display: inline-flex" in body for _c, _s, body in count_rules), (
        "the group loses the glyph/label/separator gap when it becomes a flex item"
    )

    _write_card_metric_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');

const attrs = {};
const el = globalThis.__makeEl({ id: 'fleet-summary' });
el.setAttribute = (k, v) => { attrs[k] = String(v); };
el.getAttribute = (k) => (k in attrs ? attrs[k] : null);
globalThis.__byId.set('fleet-summary', el);

S.state._counts = { online: 9, degraded: 2, error: 1, testing: 1 };
S.state.models = [{ archived: true }, { archived: true }, { archived: true }];
D.updateFleetSummary();

const html = el.innerHTML;
const groups = html.match(/class="fleet-count"/g) || [];
assert.equal(groups.length, 5, 'expected online/degraded/offline/testing/archived groups: ' + html);
assert.equal((html.match(/\u00b7/g) || []).length, 4, 'one separator per boundary, not per count: ' + html);
assert.equal((html.match(/aria-hidden="true">\u00b7<\/span><\/span>/g) || []).length, 4,
  'a separator escaped its count group, so it can wrap alone: ' + html);
assert.equal(attrs['aria-label'],
  '9 online, 2 degraded, 1 offline, 1 testing, 3 archived',
  'the accessible name lost a count: ' + attrs['aria-label']);
for (const word of ['9 online', '2 degraded', '1 offline', '1 testing', '3 archived']) {
  assert.ok(html.includes(word), 'a visible segment is missing: ' + word + ' in ' + html);
}
console.log('fleet groups ok');
""")


# ── M7: Specs segments wrap instead of clipping the last option ─────────────


def test_specs_segments_wrap_at_compact_widths():
    mobile = [
        (context, selector, body)
        for context, selector, body in _rules()
        if any("max-width: 639px" in frame for frame in context)
        and ".filter-seg" in _selector_parts(selector)
    ]
    assert mobile, "the compact segmented-control rule is missing"
    body = mobile[0][2]
    assert "flex-wrap: wrap" in body, (
        "the last Context/Params option can still be clipped by a hidden scroll track"
    )
    assert "overflow: visible" in body, (
        "the segmented track still clips its focus ring and its last option"
    )
    index = _index()
    for option in ("&ge;1M", "&gt;500B", "262K&ndash;1M", "235&ndash;500B"):
        assert option in index, f"a Specs option disappeared: {option}"
    # The base rule may keep no-scrollbar styling, but the compact override must
    # actually stop overflow; a later base rule cannot undo it.
    assert ".filter-seg::-webkit-scrollbar" in index


# ── M8: first paint reserves the header meta and the filter bar ─────────────


def test_initial_layout_reserves_the_header_meta_and_filter_bar():
    bar = re.search(r'<div id="filter-bar"[^>]*>', _index()).group(0)
    assert "hidden" not in bar.split(), f"the filter bar uses the collapsing hidden attribute: {bar}"
    assert 'aria-hidden="true"' in bar, bar
    assert re.search(r"\binert\b", bar), bar
    assert "filter-bar-pending" in bar, bar

    pending = _rule_for(".filter-bar-pending")
    assert pending and any("visibility: hidden" in body for _c, _s, body in pending), (
        "the pre-init bar does not keep its box while invisible"
    )

    meta = [
        (context, body)
        for context, selector, body in _rules()
        if ".header-meta" in _selector_parts(selector)
        and "min-height" in body
    ]
    assert meta, "the header meta has no reserved height"
    heights = {re.search(r"min-height:\s*(\d+)px", body).group(1) for _c, body in meta}
    assert heights == {"60", "42"}, f"unexpected meta reservations: {heights}"
    contexts = " ".join(" ".join(c) for c, _b in meta)
    assert "min-width: 640px" in contexts, contexts
    assert "min-width: 360px" not in contexts, (
        "a second layout breakpoint was introduced for the meta reservation"
    )

    filt = _read("filter.js")
    init = brace_body(filt, filt.index("{", filt.index("export function initFilter(")))
    assert "classList?.remove('filter-bar-pending')" in init
    assert "removeAttribute?.('inert')" in init
    assert "removeAttribute?.('aria-hidden')" in init
    apply = brace_body(filt, filt.index("{", filt.index("export function applyFilter(")))
    assert "hasAttribute?.('inert')" in apply, (
        "applyFilter would run against a not-yet-wired inert bar"
    )


# ── L3: an open modal keeps the toast layer below its close button ──────────


def test_open_modal_stacks_the_toast_container_below_itself():
    rules = [
        (selector, body)
        for _context, selector, body in _rules()
        if "#toast-container" in selector
    ]
    base = [body for selector, body in rules if _selector_parts(selector) == ["#toast-container"]]
    assert base and re.search(r"z-index:\s*55", base[0]), "the toast base layer changed"
    below = [
        body for selector, body in rules
        if "#modal:not(.hidden) ~ #toast-container" in _selector_parts(selector)
    ]
    assert below, "no rule lowers the toast layer while the detail modal is open"
    match = re.search(r"z-index:\s*(\d+)", below[0])
    assert match and int(match.group(1)) < 50, (
        "the toast still paints above the z-50 modal close button"
    )
    modal = re.search(r'<div id="modal"[^>]*class="([^"]*)"', _index()).group(1)
    assert "z-50" in modal, modal
