"""Frontend layout constants, title typography, and focus contracts.

Each test names the drift it prevents:

* the 640 px compact breakpoint and the 268 px date popover had two owners (a
  JavaScript literal and hand-written CSS), so changing one left the other
  stale and nothing failed;
* ``.card-open { font: inherit }`` reset weight and size, so the card name
  rendered 16 px/400 while the design's title scale is 16 px/600;
* the history sort/day focus rings used a 3 px radius outside the documented
  shape scale;
* the help legend called the error status "Errors" while every other surface
  says "Offline";
* the mobile notification switch was 26 px tall against the product's 32 px
  touch-target promise;
* the help dialog could stay open with ``aria-modal="true"`` while focus fell
  to ``<body>`` on a desktop -> compact crossing, and the tier radiogroup lost
  keyboard focus when a settings refresh rebuilt it.

The layout values are declared once in ``frontend/index.html`` (``:root``) and
in ``DESIGN.md`` (the machine-readable ``rounded:``/``typography:`` blocks), so
this suite reads the owners instead of restating the values.
"""
from __future__ import annotations

import re
from pathlib import Path

from _frontend_harness import JS, _read, brace_body, run_node

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "frontend" / "index.html"
DESIGN = ROOT / "DESIGN.md"

JS_FILES = sorted(p.name for p in JS.glob("*.js"))


# ── Readers ──────────────────────────────────────────────────────────────────


def _index() -> str:
    return INDEX.read_text(encoding="utf-8")


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _strip_js_comments(src: str) -> str:
    # Only a `//` at a token boundary starts a comment, so a URL inside a string
    # is not mistaken for one.
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"(^|\s)//[^\n]*", r"\1", src, flags=re.M)


def _rule(css: str, selector: str) -> str:
    """The declaration body of the first literal ``selector { ... }`` rule."""
    start = css.index(selector)
    return brace_body(css, css.index("{", start))


def _js_function(src: str, name: str) -> str:
    start = src.index(f"function {name}(")
    return brace_body(src, src.index("{", src.index(")", start)))


def _root_props(css: str) -> dict[str, float]:
    root = _rule(css, ":root")
    return {
        name: float(value)
        for name, value in re.findall(r"(--[a-z-]+):\s*(\d+(?:\.\d+)?)px", root)
    }


def _media_widths(css: str) -> tuple[set[int], set[int]]:
    mins = {int(n) for n in re.findall(r"@media\s*\(min-width:\s*(\d+)px\)", css)}
    maxs = {int(n) for n in re.findall(r"@media\s*\(max-width:\s*(\d+)px\)", css)}
    return mins, maxs


def _design_rounded() -> dict[str, float]:
    block = re.search(r"^rounded:\n((?: {2}[a-z]+: \"\d+px\"\n)+)", DESIGN.read_text(encoding="utf-8"), re.M)
    assert block, "DESIGN.md lost its machine-readable rounded scale"
    return {name: float(px) for name, px in re.findall(r" {2}([a-z]+): \"(\d+)px\"", block.group(1))}


def _design_title() -> dict[str, float]:
    text = DESIGN.read_text(encoding="utf-8")
    block = re.search(r"^ {2}title:\n((?: {4}[A-Za-z]+: .*\n)+)", text, re.M)
    assert block, "DESIGN.md lost its title typography entry"
    values: dict[str, float] = {}
    for name, raw in re.findall(r" {4}([A-Za-z]+): (?:[\"']?)([\d.]+)", block.group(1)):
        values[name] = float(raw)
    return values


def _radius_px(token: str) -> float:
    token = token.strip()
    if token.endswith("px"):
        return float(token[:-2])
    if token.endswith("rem"):
        return float(token[:-3]) * 16
    if token.endswith("%"):
        return float(token[:-1])
    if re.fullmatch(r"\d+(?:\.\d+)?", token):
        return float(token)
    raise AssertionError(f"unhandled border-radius unit in index.html: {token!r}")


def _border_radii(css: str) -> set[float]:
    values: set[float] = set()
    for raw in re.findall(r"border-radius:\s*([^;}]+)", _strip_css_comments(css)):
        for part in raw.split():
            values.add(_radius_px(part))
    return values


def _css_px(rule: str, prop: str) -> float:
    match = re.search(rf"(?:^|[;\s]){re.escape(prop)}:\s*(\d+(?:\.\d+)?)px", rule)
    assert match, f"{prop} is not declared in {rule!r}"
    return float(match.group(1))


def _compact_block(css: str, marker: str) -> str:
    """The first `@media (max-width: <bp-1>px)` block whose body contains marker."""
    for match in re.finditer(r"@media \(max-width: (\d+)px\) \{", css):
        if int(match.group(1)) != 639:
            continue
        body = brace_body(css, match.end() - 1)
        if marker in body:
            return body
    raise AssertionError(f"no compact media block declares {marker!r}")


def _has_font_shorthand(rule: str) -> bool:
    # `font:` but not `font-family:` / `font-size:` / `font-weight:`.
    return bool(re.search(r"(?<![-\w])font\s*:", rule))


# ── One owner for the layout constants ──────────────────────────────────────


def test_layout_constants_are_declared_once_in_css():
    css = _index()
    props = _root_props(css)
    assert props.get("--bp-sm") == 640, "the compact breakpoint property moved or changed"
    assert props.get("--date-popover-w") == 268, "the popover width property moved or changed"
    assert css.count("--bp-sm:") == 1
    assert css.count("--date-popover-w:") == 1
    # The three card heights are one rhythm (60/41/33 px at 16 px root); a
    # second declaration or a changed value must fail here, not silently
    # reflow one card.
    for name, value in (
        ("--card-head-h", "3.75rem"),
        ("--card-scores-h", "2.5625rem"),
        ("--card-stats-value-h", "2.0625rem"),
    ):
        assert f"{name}: {value};" in css, f"{name} moved or changed"
        assert css.count(f"{name}:") == 1, f"{name} has a second owner"
    # Media queries cannot read var(), so the declaration of record documents
    # that this test, not the browser, is what keeps the literals honest.
    assert "Media queries cannot read" in css
    assert "test_frontend_layout_contract.py" in css


def test_compact_media_queries_follow_the_declared_breakpoint():
    css = _index()
    bp = int(_root_props(css)["--bp-sm"])
    input_css = (ROOT / "frontend" / "input.css").read_text(encoding="utf-8")
    sources = (css, input_css)
    mins: set[int] = set()
    maxs: set[int] = set()
    for source in sources:
        source_mins, source_maxs = _media_widths(source)
        mins |= source_mins
        maxs |= source_maxs
    # 420 reveals the provider score group and 480 caps the tooltip; neither is
    # a layout breakpoint. Any new width is a deliberate decision, not drift.
    assert mins == {420, bp}, f"unexpected min-width media queries: {sorted(mins)}"
    assert maxs == {480, bp - 1}, f"unexpected max-width media queries: {sorted(maxs)}"
    # input.css owns the one-column mobile grid and the hidden column toggle;
    # it must be read by this contract, not only index.html's inline block.
    assert _media_widths(input_css) == (set(), {bp - 1}), (
        "input.css grew a media width the layout contract does not pin")


def test_named_component_and_container_widths_stay_pinned():
    """The prose calls the root-relative tile steps and 420 px container pinned.

    The media numbers are already pinned by the set equality above; this pins
    what each named exception does, including the 420 px container query, so
    changing it to another width cannot pass as a "named exception".
    """
    css = _index()
    assert css.count("@container (max-width: 21.5rem)") == 1
    assert css.count("@container (max-width: 9rem)") == 1
    assert css.count("@container (max-width: 420px)") == 1
    narrow = re.search(
        r"@container \(max-width: 21\.5rem\) \{\s*\.card-stats \{(.*?)\}\s*\}",
        css, re.S)
    assert narrow and "repeat(2, minmax(0, 1fr))" in narrow.group(1), (
        "the 21.5rem container query no longer makes the tile grid 2x2")
    one_up = re.search(
        r"@container \(max-width: 9rem\) \{\s*\.card-stats \{(.*?)\}\s*\}",
        css, re.S)
    assert one_up and "minmax(0, 1fr)" in one_up.group(1), (
        "the 9rem container query no longer makes the tile grid one column")
    caps = re.search(
        r"@container \(max-width: 420px\) \{\s*\.badge-caps \{(.*?)\}\s*\}",
        css, re.S)
    assert caps and "display: none" in caps.group(1), (
        "the 420px container query no longer hides the secondary capability badge")
    score_sep = re.search(
        r"@media \(min-width: 420px\) \{ \.provider-score-sep \{([^}]*)\}",
        css)
    assert score_sep and "display: inline-block" in score_sep.group(1), (
        "the 420px media query no longer reveals the provider score separator")
    help_tip = re.search(
        r"@media \(max-width: 480px\) \{ #help-tip \{([^}]*)\}", css)
    assert help_tip and "max-width: calc(100vw - 16px)" in help_tip.group(1), (
        "the 480px media query no longer caps the help tooltip on a phone")


def test_javascript_reads_the_breakpoint_from_css():
    utils = _strip_js_comments(_read("utils.js"))
    assert "export const BP_SM = _cssPx('--bp-sm') ?? 640;" in utils
    assert "_MOBILE_MQ = `(max-width: ${BP_SM - 1}px)`" in utils
    for name in JS_FILES:
        if name == "utils.js":
            continue
        body = _strip_js_comments(_read(name))
        assert not re.search(r"\b(?:639|640)\b", body), f"{name} restates the compact breakpoint"


def test_score_items_are_atomic_flex_boxes(tmp_path):
    """A wrapped score row must never leave a value without its label.

    At 320 px with a 44 px inset the group is ~156 px wide. As five sibling
    flex items per score, `flex-wrap` broke between the `R` label and its
    `100pts`, so the next row started with an unlabelled value. Each score now
    owns one wrapper (label + value + trend + trailing rule); the group may
    wrap between scores only.
    """
    css = _strip_css_comments(_index())
    item = _exact_rule(css, ".score-item")
    for declaration in (
        "display: inline-flex",
        "align-items: baseline",
        "gap: 3px",
        "white-space: nowrap",
    ):
        assert declaration in item, f".score-item is missing `{declaration}`: {item}"

    dom = _read("dom.js")
    body = _js_function(dom, "_scoreGroupHTML")
    module = (
        "const _SEP = '<span class=\"score-sep\"></span>';\n"
        "const registerTip = () => {};\n"
        "const plainText = (v) => String(v).replace(/<[^>]+>/g, ' ')"
        ".replace(/\\s+/g, ' ').trim();\n"
        "const esc = (v) => String(v ?? '');\n"
        "export function _scoreGroupHTML(items, tipLines, tipId, headerLine, ariaText = '') {"
        + body
        + "}\n"
    )
    (tmp_path / "scores.mjs").write_text(module, encoding="utf-8")
    out = run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';
const D = await import('./scores.mjs');
const html = D._scoreGroupHTML(
  ['<span>C</span><span>76.1pts</span>', '<span>S</span><span>100pts</span>',
   '<span>R</span><span>100pts</span>'],
  ['C 76.1', 'S 100', 'R 100'], 'scores-x', '', 'Scores: C 76.1; S 100; R 100');
const count = (needle) => html.split(needle).length - 1;
assert.equal(count('class="score-item"'), 3, 'one atomic wrapper per score is missing: ' + html);
assert.equal(count('class="score-sep"'), 2, 'the separators disappeared: ' + html);
assert.equal(
  count('<span class="score-item">'), 3,
  'a separator or value escaped its score wrapper: ' + html);
for (const part of html.split('<span class="score-item">').slice(1)) {
  assert.match(part, /^<span[^>]*>[^<]*<\/span><span[^>]*>[^<]*<\/span>/, part);
  assert.match(part, /class="score-sep"|<\/span>$/, part);
}
assert.ok(html.includes('role="img"'), 'the score readout lost its image role');
assert.ok(html.includes('aria-label="Scores: C 76.1; S 100; R 100"'),
  'the compact accessible summary changed');
console.log('score item contract ok');
""",
        filename="score_items_contract.mjs",
    )
    assert "score item contract ok" in out


def test_date_popover_width_has_one_owner():
    css = _index()
    popover = _rule(css, ".date-range-popover {")
    assert "width: var(--date-popover-w)" in popover
    assert css.count("268") == 1, "a second 268 literal appeared in index.html"
    datepicker = _read("datepicker.js")
    assert "getPropertyValue('--date-popover-w')" in datepicker
    assert datepicker.count("268") == 1, "a second 268 literal appeared in datepicker.js"


# ── Card title typography ────────────────────────────────────────────────────


def test_card_title_has_one_weight_owner_at_the_design_title_scale():
    title = _design_title()
    assert title["fontSize"] == 16 and title["fontWeight"] == 600, title

    rule = _strip_css_comments(_rule(_index(), ".card-open"))
    assert not _has_font_shorthand(rule), (
        "the `font` shorthand resets font-weight and cancels the title weight"
    )
    assert "font-family: inherit" in rule
    assert "font-size: inherit" in rule

    dom = _read("dom.js")
    button = re.search(r'class="card-open([^"]*)"', dom)
    assert button, "the card name button is no longer built in dom.js"
    utility = 600 if "font-semibold" in button.group(1) else None
    declared = int(m.group(1)) if (m := re.search(r"font-weight:\s*(\d+)", rule)) else None
    owners = [w for w in (utility, declared) if w is not None]
    assert owners == [int(title["fontWeight"])], (
        "the card title weight needs exactly one owner equal to DESIGN's title weight; "
        f"found {owners}"
    )


def test_card_title_check_detects_the_font_shorthand():
    # Negative control: the shorthand detector must answer from the rule text,
    # not from the repository's current state.
    assert _has_font_shorthand("font: inherit; color: inherit")
    assert not _has_font_shorthand("font-family: inherit; font-size: inherit; font-weight: 600")


# ── Shape and focus-radius scale ────────────────────────────────────────────


def test_card_measure_block_keeps_one_rhythm_at_every_width():
    """A missing metadata or score line used to lift a card's statistics.

    The heading reserves the optional third line and the score strip reserves
    one line, so the tile row starts at the same y whether a model has context
    metadata/scores or not. The tile row owns equal tracks and becomes 2x2
    before a track is too narrow for the longest label, so values do not wrap
    a tier meter onto a second line on one card but not another. The chart is
    fixed, so equal measures mean an equal sparkline origin as well.
    """
    css = _strip_css_comments(_index())
    assert "--card-head-h: 3.75rem" in css
    assert "--card-scores-h: 2.5625rem" in css
    assert "--card-stats-value-h: 2.0625rem" in css
    assert "min-height: var(--card-head-h)" in _rule(css, ".card-head"), (
        "the card heading does not reserve the optional metadata line"
    )
    assert "min-height: var(--card-scores-h)" in _rule(css, ".card-scores"), (
        "the score strip does not reserve the score and 'Since' lines"
    )
    assert "min-height: var(--card-stats-value-h)" in _rule(
        css, ".card-stats > div > div:last-child"
    ), (
        "a tile does not reserve the value and tier-meter lines"
    )
    assert "grid-auto-rows: 1fr" in _rule(css, ".card-stats"), (
        "the tile rows are not equal tracks"
    )
    assert "display: flex" in _rule(css, ".card-stats .tier-meter"), (
        "the tier meter still rides inline with the value and can wrap"
    )
    narrow = re.search(r"@container \(max-width: 21\.5rem\) \{(.*?)\n  \}", css, re.S)
    assert narrow and "grid-template-columns: repeat(2, minmax(0, 1fr))" in narrow.group(1), (
        "the tile row does not become two equal columns before the label wraps"
    )
    one_up = re.search(r"@container \(max-width: 9rem\) \{(.*?)\n  \}", css, re.S)
    assert one_up and "grid-template-columns: minmax(0, 1fr)" in one_up.group(1), (
        "the narrowest card cannot fall to one full-width tile"
    )
    dom = _strip_js_comments(_read("dom.js"))
    assert 'class="card-head flex items-start justify-between shrink-0"' in dom
    assert 'class="card-scores flex justify-center mb-1 mt-1"' in dom
    assert 'class="card-stats grid grid-cols-4 gap-2 text-center"' in dom
    assert "scoresEl.className = 'card-scores flex justify-center mb-1 mt-1';" in dom, (
        "a live score update does not keep the reserved score line"
    )
    assert "scoresEl.className = sg ?" not in dom, (
        "the score wrapper still collapses its reserved line on an empty score"
    )


def test_card_tile_thresholds_scale_with_the_root_font_size():
    """A5-2: a literal 343 px tile breakpoint never fired under enlarged text.

    The value line is ``text-base`` (1rem) with rem padding and gaps, so at a
    24/32 px browser default font its nowrap run grows while a px container
    query does not: 8 of 40 tiles clipped at root 24 and all 32 at root 32
    (``146.6ms`` ellipsized to ``146…``). The tile comment already derives
    ``4 x 5rem + 3 x 0.5rem = 21.5rem``, so both tile steps must be expressed in
    rem, with the one-up step last so it wins at equal specificity. A px
    threshold on ``.card-stats`` is therefore drift, not a named exception.
    """
    raw = _index()
    assert "4 x 5rem + 3 x 0.5rem = 21.5rem" in raw, (
        "the tile comment lost the derivation of the root-relative threshold"
    )
    css = _strip_css_comments(raw)
    steps = re.findall(
        r"@container \(max-width: ([\d.]+)(px|rem)\) \{\s*\.card-stats \{", css)
    assert steps == [("21.5", "rem"), ("9", "rem")], (
        "the tile thresholds are not the two root-relative steps: " + repr(steps)
    )
    assert "@container (max-width: 343px)" not in css
    assert "21.5rem = 344px" not in raw, (
        "the px equivalence is back as a second owner")
    assert css.index("@container (max-width: 9rem)") > css.index(
        "@container (max-width: 21.5rem)"), (
        "the one-up step must follow the two-up step; at equal specificity the "
        "later rule wins, and reversing them leaves a narrow card two-up"
    )


def test_card_value_line_clips_instead_of_spilling_into_the_next_tile():
    """A value wider than its 80 px track must not overlap its neighbour.

    The measured fleet maxima fit (68 px t/s, 61 px ms, 60 px seconds), but a
    provider metric far beyond them must still keep the shared geometry: the
    value line ellipsizes inside its own track and the full number stays in
    the tile's accessible description. Without this rule the text overflowed
    horizontally into the gap and the next tile while the height stayed 33 px.
    """
    css = _strip_css_comments(_index())
    rule = _rule(css, ".card-stats > div > div:last-child")
    for declaration in (
        "max-width: 100%",
        "white-space: nowrap",
        "overflow: hidden",
        "text-overflow: ellipsis",
    ):
        assert declaration in rule, f"the value line does not clip ({declaration})"


def test_card_badge_slot_has_a_two_chip_maximum():
    """A stale status beside an archived chip used to make a third badge row.

    The heading reserves exactly two 24.5 px chip rows; a third row would push
    that card's measures down and break the shared rhythm. The archive word is
    authoritative (the server projects an archived status as ``unknown``), and
    capabilities remain in the name button's description.
    """
    dom = _strip_js_comments(_read("dom.js"))
    top = dom[dom.index("function topBadges"):dom.index("export { topBadges")]
    assert "if (archived) return archived + caps;" in top
    assert "if (statusBadge) return statusBadge + caps + archived;" not in top, (
        "a stale status can still add a third badge row above the measures"
    )


def test_border_radii_stay_on_the_design_scale():
    scale = set(_design_rounded().values()) | {0.0}
    # 50% is a circle (status dots, switch thumb), a shape rather than a radius.
    allowed = scale | {50.0}
    for value in _border_radii(_index()):
        assert value in allowed, (
            f"border-radius {value} does not belong to DESIGN's rounded scale "
            f"{sorted(scale)} or the 50% circle"
        )


def test_border_radius_scan_rejects_an_off_scale_value():
    # Negative control for the scanner itself (the 3 px focus ring this fixes).
    assert _border_radii(".x { border-radius: 3px; }") == {3.0}
    assert 3.0 not in set(_design_rounded().values()) | {0.0, 50.0}


def test_history_focus_rings_use_the_micro_radius():
    rule = _rule(_index(), ".hist-sort-btn:focus-visible")
    assert "border-radius: 4px" in rule
    assert _design_rounded()["micro"] == 4.0


def test_history_accordion_summary_tracks_can_shrink_and_reflow():
    """S5-1: `1.2fr …` tracks keep an auto minimum and grew the 200 % modal.

    The body must never scroll horizontally because five summary values cannot
    fit; each track starts at zero, each value clips in its own track, and the
    compact container steps reflow the values over three lines instead of
    shrinking them or falling to a five-line column.
    """
    history = _read("modal-history.js")
    assert "minmax(0, ${w}fr)" in history, "a summary track can keep an auto minimum"
    assert "--acc-cols:" in history, "the summary grid weights left the generated template"
    assert "acc-summary-bench" in history

    css = _strip_css_comments(_index())
    summary = _rule(css, ".acc-summary {")
    for declaration in (
        "grid-template-columns: var(--acc-cols)",
        "column-gap",
        "row-gap",
        "min-width: 0",
    ):
        assert declaration in summary, f".acc-summary is missing `{declaration}`: {summary}"
    value = _rule(css, ".acc-summary > span {")
    for declaration in (
        "min-width: 0",
        "overflow: hidden",
        "text-overflow: ellipsis",
        "white-space: nowrap",
    ):
        assert declaration in value, f"a summary value can spill: {declaration}"

    two_up = brace_body(css, css.index("{", css.index("@container (max-width: 14rem)")))
    assert "repeat(2, minmax(0, 1fr))" in two_up
    assert ".acc-summary-bench > span:nth-child(3)" in two_up, (
        "the TPS value cannot take a full compact row")
    assert "@container (max-width: 8rem)" not in css, (
        "the five-line one-column step is back")
    narrow = brace_body(css, css.index("{", css.index("@container (max-width: 6.5rem)")))
    assert "column-gap: 0" in narrow
    assert "padding-inline: .25rem" in narrow, (
        "the narrow row keeps 1rem padding instead of giving the tracks their width")
    assert ".acc-item > :first-child > svg" in narrow
    assert "width: .5rem" in narrow and "height: .5rem" in narrow, (
        "the chevron still reserves .75rem at the narrowest content width")


def test_history_state_glyphs_use_text_tokens_and_the_active_descendant():
    """S5-3: opacity dimmed the active arrow to look inactive (1.75:1).

    The active selector must be a descendant of the `<th aria-sort>` (the span
    lives inside the sort button), and every state glyph uses a text token at
    full opacity in both themes.
    """
    css = _strip_css_comments(_index())
    assert '[aria-sort="ascending"] .sort-ind' in css
    assert '[aria-sort="descending"] .sort-ind' in css
    assert "[aria-sort] > .sort-ind" not in css, (
        "the direct-child rule cannot match a span inside the sort button")
    for selector, token in (
        (".sort-ind {", "color: var(--color-text-muted)"),
        ('[aria-sort="descending"] .sort-ind {', "color: var(--color-text-secondary)"),
        (".hist-day .day-chevron {", "color: var(--color-text-muted)"),
        (".day-sep-acc .day-chevron {", "color: var(--color-text-muted)"),
    ):
        rule = _rule(css, selector)
        assert token in rule, f"{selector} does not use {token}: {rule}"
        assert "opacity" not in rule, f"{selector} still fades its text with opacity: {rule}"


def test_short_page_footer_frames_the_viewport():
    """S5-2: sticky only moves a footer; a short page left up to 395.8 px below it."""
    html = _index()
    css = _strip_css_comments(html)
    body = _rule(css, "body {")
    assert "display: flex" in body
    assert "flex-direction: column" in body
    assert "min-height: 100dvh" in body
    assert "min-height: 100vh" in body, "the dvh frame needs its viewport fallback"
    assert 'class="text-text-primary min-h-screen"' not in html, (
        "the 100vh utility still owns the body minimum")
    main = _rule(css, "main.content-shell {")
    assert "flex: 1 0 auto" in main, "main does not absorb the free space"
    assert "margin-top: auto" in _rule(css, "footer.float-bar {")


def test_compact_header_keeps_the_wordmark_root_relative_and_wraps_icons():
    """S5-5 / R32-S5-06: the compact wordmark must keep its full identity.

    A fixed 16 px h1 sat under 24 px metadata at a 32 px root. The title group's
    10.5rem basis still owns the action-cluster wrap, but the actual squeeze at
    root32 with horizontal insets is inside the title row: the h1 is a one-token
    nowrap string beside the rem-scaled socket dot. The tight header therefore
    lets the h1 wrap at the camel-case boundaries inserted at init and returns
    8 px of the dot's gutter; the base nowrap/ellipsis contract stays the owner
    at normal roots and desktop widths.
    """
    html = _index()
    css = _strip_css_comments(html)
    block = _compact_block(css, ".float-bar h1 {")
    h1 = _rule(block, ".float-bar h1 {")
    assert "font-size: 1rem" in h1, "the compact wordmark is not root-relative: " + h1
    assert "16px" not in h1, "the compact wordmark is still pinned to 16 px: " + h1
    assert "flex-wrap: wrap" in _rule(block, ".header-main {"), (
        "the icon cluster cannot move below the wordmark")
    title_group = _rule(css, ".header-main > div:first-child {")
    assert "flex: 1 1 10.5rem" in title_group, (
        "the title group's compact basis no longer matches the wordmark budget: "
        + title_group)
    base = _exact_rule(css, "#repo-link + a h1")
    for declaration in ("white-space: nowrap", "text-overflow: ellipsis",
                        "overflow: hidden"):
        assert declaration in base, (
            "the base header still needs its normal-width ellipsis: " + base)
    wrap = _exact_rule(css, "#repo-link + a h1.wordmark-wrap")
    assert "white-space: normal" in wrap, (
        "the measured wordmark cannot wrap: " + wrap)
    assert "overflow-wrap: break-word" in wrap, (
        "a one-token wordmark lost its whole-word break behavior: " + wrap)
    assert "text-overflow: clip" in wrap, (
        "the wrapped wordmark still paints an ellipsis: " + wrap)
    # R35-S5-03 / R35-S5-06: the 275 % root reserves the settled four-line
    # height and gives the two whole words the full header width, so the
    # Inter/fallback width difference cannot move the header and the camel
    # boundary is the only break.
    reserve = _rule(css, "html.header-wordmark-reserve #repo-link + a h1 {")
    assert "min-height: 4lh" in reserve, reserve
    assert "text-indent: 40px" in reserve, reserve
    assert "html.header-wordmark-reserve #repo-link { position: absolute" in css, (
        "the 275 % logo still consumes the wordmark's line width")
    assert "html.header-wordmark-reserve #ws-status { position: absolute" in css, (
        "the 275 % socket dot still consumes the wordmark's line width")
    assert "@container (max-width: 360px)" in css, (
        "the narrow 640 px desktop wordmark has no container reservation")
    assert "min-height: 3lh" in css, (
        "the 640 px desktop wordmark lost its settled line reservation")
    utils = _strip_js_comments(_read("utils.js"))
    assert "classList.toggle('wordmark-wrap', wrap)" in utils, (
        "the measured wordmark owner never applies the wrap state")
    dot = _rule(block, ".header-tight #ws-status {")
    assert "margin-left: 8px" in dot, (
        "the socket dot still reserves its full rem gutter at the tight root: " + dot)
    utils = _strip_js_comments(_read("utils.js"))
    assert "export function addCamelCaseBreaks" in utils, (
        "the wordmark has no camel-case break owner")
    app = _strip_js_comments(_read("app.js"))
    assert "addCamelCaseBreaks(document.querySelector?.('.header-home-link h1'))" in app, (
        "init does not install the wordmark break boundaries")
    assert 'class="header-schedule-group"' in html, "the schedule lost its nowrap group"
    assert ".header-meta.has-fleet #fleet-summary.has-schedule::before" in html, (
        "the separator is no longer owned by the fleet summary")
    group = _exact_rule(css, ".header-schedule-group")
    assert "display: inline-flex" in group and "align-items: center" in group


# ── One status vocabulary ───────────────────────────────────────────────────


def test_offline_is_the_one_label_for_the_error_status():
    # The words are server-owned (`/api/config -> status_labels`); the frontend
    # presentation module may not hold a second status-word map. The behavior of
    # statusLabel/statusChips is exercised in test_frontend_status.py.
    for name in ("dom.js", "help.js", "filter.js"):
        source = _read(name)
        assert "from './status.js'" in source, f"{name} does not use the shared status module"
        assert "_STATUS_WORD" not in source, f"{name} kept a second status-word map"
        assert "_STATUS_ITEMS" not in source, f"{name} kept a second legend list"
        assert "const STATUS_DEFS" not in source, f"{name} kept a second filter list"
        assert "s === 'error' || s === 'unknown'" not in source, (
            f"{name} kept the implicit offline/unknown union"
        )
    status = _strip_js_comments(_read("status.js"))
    assert "chip: 'offline'" in status, "the error status has no Offline chip key"
    assert "ARCHIVED_LABELS" in status
    assert "Not tested yet" not in status, "status.js must not own the server's words"
    assert "Offline" not in status, "status.js must not own the server's words"
    assert not re.search(r"^ {2}errors:", _read("utils.js"), re.M)
    for name in JS_FILES:
        body = _strip_js_comments(_read(name))
        assert not re.search(r"label: ['\"]Errors['\"]", body), f"{name} labels the state Errors"


# ── Mobile touch target ─────────────────────────────────────────────────────


def test_mobile_notification_switch_meets_the_touch_target():
    block = _compact_block(_index(), ".notif-toggle {")
    track = _rule(block, ".notif-toggle {")
    thumb = _rule(block, ".notif-toggle::after")
    width = _css_px(track, "width")
    height = _css_px(track, "height")
    thumb_h = _css_px(thumb, "height")
    thumb_top = _css_px(thumb, "top")
    assert height >= 32, f"the mobile switch is {height} px tall; PRODUCT promises 32"
    assert width == 44 and thumb_h == 20
    # Centred thumb: equal insets above and below, so nothing is clipped.
    assert thumb_top == height - thumb_h - thumb_top
    assert thumb_top > 0
    on_rule = _rule(block, ".notif-toggle.on::after")
    assert "translateX(20px)" in on_rule
    # 44 - 2 px left - 20 px thumb - 20 px travel = 2 px right inset.
    assert width - 2 - 20 - 20 == 2


# ── Dialog focus and dialog-trigger semantics ───────────────────────────────


def test_help_dialog_keeps_focus_inside_across_a_crossing():
    code = _strip_js_comments(_read("help.js"))
    assert "watchBreakpoint(() => _applyHelpScrimMode())" in code
    scrim = _js_function(code, "_applyHelpScrimMode")
    assert "_focusFirstControl(panel)" in scrim
    targets = _js_function(code, "_focusTargets")
    assert "getClientRects().length > 0" in targets, "a display:none control must not be a target"
    assert "closest('[inert]')" in targets, "a collapsed accordion control must not be a target"
    assert "_applyHelpScrimMode();" in _js_function(code, "openHelpPanel")
    assert "restoreDialogFocus(panel, btn" in code


def test_help_trigger_advertises_the_dialog_it_opens():
    button = re.search(r'<button id="help-btn"[^>]*>', _index()).group(0)
    assert 'aria-haspopup="dialog"' in button
    assert 'aria-expanded="false"' in button
    code = _strip_js_comments(_read("help.js"))
    assert "_setTriggerExpanded(true)" in _js_function(code, "openHelpPanel")
    assert "_setTriggerExpanded(false)" in _js_function(code, "closeHelpPanel")


def test_tier_picker_rebuild_preserves_keyboard_focus():
    src = _read("notifications.js")
    imports = re.search(r"import \{([^}]*)\} from './utils.js'", src, re.S)
    assert imports and "withPreservedFocus" in imports.group(1)
    picker = _js_function(src, "_renderTierPicker")
    assert "withPreservedFocus(container, () => setHTML(container, html))" in picker
    assert 'data-focus-key="tier:${settingKey}:${i}"' in picker


# ── Behavior: the shared focus-key helper and the JS constants ──────────────

_NODE_SOURCE = r"""
import assert from 'node:assert/strict';

// The minimum browser surface both modules touch at load time.
globalThis.document = {
  activeElement: null,
  addEventListener() {}, removeEventListener() {},
};
globalThis.window = { innerWidth: 1280 };

const U = await import('__UTILS_URL__');
const D = await import('__DATEPICKER_URL__');

// The CSS declarations are the owners; in a document-less run both modules take
// their documented fallback, and the fallback must agree with what is declared.
assert.equal(U.BP_SM, __BP__, 'BP_SM disagrees with --bp-sm');
assert.equal(D._DATE_POPOVER_W, __POPOVER_W__, '_DATE_POPOVER_W disagrees with --date-popover-w');

const chip = (key) => ({
  isConnected: true,
  closest: (sel) => (sel === '[data-focus-key]' ? { getAttribute: () => key } : null),
  getAttribute: (name) => (name === 'data-focus-key' ? key : null),
  focus() { document.activeElement = this; },
});

const first = chip('tier:tps:0');
const second = chip('tier:tps:1');
const root = {
  children: [first, second],
  contains: (el) => root.children.includes(el),
  querySelectorAll: () => root.children,
};

document.activeElement = first;
U.withPreservedFocus(root, () => {
  root.children = [chip('tier:tps:0'), chip('tier:tps:1')];
});
assert.equal(
  document.activeElement.getAttribute('data-focus-key'), 'tier:tps:0',
  'focus did not follow the keyed chip through the rebuild',
);
assert.notEqual(document.activeElement, first, 'the rebuild should have replaced the node');

const outside = chip('other');
document.activeElement = outside;
U.withPreservedFocus(root, () => { root.children = [chip('tier:tps:0')]; });
assert.equal(document.activeElement, outside, 'a scoped rebuild stole focus from outside');

// ── One viewport clamp for every anchored popover (round 12 D3) ────────────
// The date popover already owned this math; the notification popover did not,
// so a 500 px panel anchored at y=68 lost its bottom on a 375 px-tall
// landscape phone. Both now read this one pure rule.
for (const [vw, vh] of [[1440, 900], [812, 375], [375, 812], [320, 480]]) {
  for (const top of [0, 60, vh - 60]) {
    const rect = { top, bottom: top + 24, left: Math.max(0, vw - 140), width: 40, right: Math.max(40, vw - 100) };
    const placed = U.popoverPlacement(rect, { width: vw, height: vh }, 500);
    assert.ok(placed.top >= 8, `top ${placed.top} entered the viewport margin at ${vw}x${vh}`);
    assert.ok(
      placed.top + Math.min(500, placed.maxHeight) <= vh - 8 + 1e-9,
      `a panel still overflows at ${vw}x${vh}: top=${placed.top} maxHeight=${placed.maxHeight}`,
    );
    assert.ok(placed.maxHeight <= vh - placed.top - 8 + 1e-9, 'maxHeight exceeds the room below');
    assert.equal(placed.right, vw - rect.right, 'the right offset is not derived from the trigger');
  }
}
// A landscape phone takes the desktop branch: raise and shrink, never clip.
const landscape = U.popoverPlacement(
  { top: 36, bottom: 60, left: 700, width: 44, right: 744 },
  { width: 812, height: 375 },
  500,
);
assert.equal(landscape.top, 8, 'the landscape panel was not raised to the top margin');
assert.equal(landscape.maxHeight, 359, 'the landscape panel was not shrunk to the remaining room');
"""


def test_focus_key_restore_and_constants_execute_under_node(tmp_path: Path):
    props = _root_props(_index())
    source = (
        _NODE_SOURCE
        .replace("__UTILS_URL__", (JS / "utils.js").resolve().as_uri())
        .replace("__DATEPICKER_URL__", (JS / "datepicker.js").resolve().as_uri())
        .replace("__BP__", str(int(props["--bp-sm"])))
        .replace("__POPOVER_W__", str(int(props["--date-popover-w"])))
    )
    run_node(tmp_path, source, filename="layout_contract.mjs")


# ── Round 10 R4-4: the brand mark is square at the narrowest width ──────────

def test_header_logo_keeps_its_square_box_at_the_narrowest_width():
    """The shrinking flex item is the <a>, not the <img>.

    At 320 px the link absorbed the row's overflow; preflight's
    `img { max-width: 100% }` then clamped the bitmap to the shrunken link while
    `h-8` kept its height, so a 48x48 source rendered 27.125x32. The mark's box
    is fixed and the title link is the item that shrinks.
    """
    html = _index()
    repo = _rule(html, "#repo-link {")
    assert re.search(r"flex:\s*0 0 auto", repo) or re.search(r"flex-shrink:\s*0", repo), (
        "the brand link can still absorb the row's overflow: " + repo
    )
    title = _rule(html, "#repo-link + a {")
    assert "min-width: 0" in title, "the title link cannot shrink below its content: " + title
    title_h1 = _rule(html, "#repo-link + a h1 {")
    for declaration in ("overflow: hidden", "text-overflow: ellipsis", "white-space: nowrap"):
        assert declaration in title_h1, f"the title cannot ellipsize: {declaration}"

    img = re.search(r"<img[^>]*class=\"app-logo[^\"]*\"[^>]*>", html)
    assert img, "the header logo is missing"
    tag = img.group(0)
    width = re.search(r'\bwidth="(\d+)"', tag)
    height = re.search(r'\bheight="(\d+)"', tag)
    assert width and height and width.group(1) == height.group(1), (
        "the logo's intrinsic box is not square: " + tag
    )
    # The rendered box is owned in px, not by the rem `w-8`/`h-8` utilities:
    # at a 32 px root those grew the box to 64 CSS px while the largest
    # simplified source (icon-96 at 2x) supplies only 48 CSS px.
    logo = _rule(html, ".app-logo {")
    assert re.search(r"width:\s*32px", logo) and re.search(r"height:\s*32px", logo), (
        "the header mark is not pinned to a 32 px box: " + logo
    )
    assert "w-8" not in tag and "h-8" not in tag, (
        "a rem width utility still owns the mark's box: " + tag
    )

    home = re.search(r'<a href="/"[^>]*>', html)
    assert home and "header-home-link" in home.group(0), (
        "the header home link is not addressable by the shared focus rule"
    )


def test_compact_header_first_child_can_shrink_a_long_app_name():
    """F3: the compact title group had an automatic min-content floor.

    At 320 px, `app.name: "Tst - ModelWatcher"` measured `scrollWidth` 343
    (23 px overflow): the title link ellipsizes, but its flex ancestor
    (`header-main`'s first child) kept `min-width: auto`, so the row's
    minimum width was the full title. The base compact rule owns
    `min-width: 0`; the desktop grid only places the same child (its
    `minmax(0, 1fr)` column already supplies the floor).
    """
    html = _strip_css_comments(_index())
    blocks = re.findall(r"\.header-main > div:first-child\s*\{([^}]*)\}", html)
    assert len(blocks) == 2, (
        "the compact and desktop header rows must each place the title group: " + html
    )
    compact, desktop = blocks
    assert "min-width: 0" in compact, (
        "the compact title group cannot shrink below its content, so a long app name overflows: " + compact
    )
    assert "min-width" not in desktop, (
        "the desktop rule restates the base shrink floor: " + desktop
    )
    assert "grid-area: title" in desktop, "the desktop title group lost its grid placement"
    title = _rule(_index(), "#repo-link + a h1 {")
    assert "text-overflow: ellipsis" in title, "the shrinking title lost its ellipsis"


# ── Round 11: audit findings at their layout/semantics owners ───────────────

def test_modal_pill_rows_wrap_instead_of_clipping():
    """P1-1 / S5-2: a nowrap row inside #modal-scroll (overflow-x: clip) hid pills.

    The wrap owner started on the two range rows; the chart-view and history
    test-type rows still clipped a focusable pill at 320/root32/insets44. All
    four rows now share `modal-pill-row`, and each pill is atomic so a row
    wraps before a label is squeezed.
    """
    modal = _strip_js_comments(_read("modal.js"))
    for label in ("Chart time range", "Chart view", "History test type", "History time range"):
        row = re.search(r'<div class="[^"]*modal-pill-row[^"]*"[^>]*aria-label="' + label + r'"', modal)
        assert row, f"the {label} row lost its wrapping class"
    css = _rule(_index(), ".modal-pill-row {")
    assert "flex-wrap: wrap" in css, "pill rows still clip: " + css
    assert "row-gap" in css, "wrapped pills need a row gap: " + css
    pills = _rule(_index(), ".modal-pill-row > .chart-view-pill {")
    assert "flex-shrink: 0" in pills, "a pill can still shrink into its neighbour: " + pills
    assert "white-space: nowrap" in pills, "a pill label can still wrap mid-label: " + pills


def test_header_logo_ships_a_2x_source_and_no_extra_frame():
    """P2-3: 48px upscaled 1.33x on retina, and a second radius on the asset.

    The 2x candidate is the 96 px simplified drawing, not the 192 px full dial:
    BRAND.md uses the simplified drawing at 96 px and below and the full dial
    only at 192/512 px, and the header renders at 32 CSS px (64 device px at
    DPR2). Never drop the 2x descriptor; use the simplified retina source.
    """
    html = _index()
    tag = re.search(r'<img[^>]*class="app-logo[^"]*"[^>]*>', html).group(0)
    assert "srcset=" in tag and "icon-48.png 1x" in tag and "icon-96.png 2x" in tag
    assert "icon-192.png" not in tag, "the retina header still ships the full dial"
    assert "shrink-0" in tag, "the mark can still be squeezed by the header row"
    assert "rounded-lg" not in tag, "the asset owns its tile radius; the markup adds a second"

    routes = (ROOT / "backend" / "routes.py").read_text(encoding="utf-8")
    assert "_srcset_replacer" in routes and 'r\'(srcset=")([^"]+)"\'' in routes, (
        "srcset URLs would ship without the per-file ?v= hash and stay 30-day-cached"
    )

    # Size/DPR contract: the box is 32 CSS px at any root, so the physical
    # requirement is 32*DPR. The 1x file must cover DPR1 (48 >= 32) and the 2x
    # simplified file must cover DPR3 (96 >= 96); the browser picks it at
    # DPR>=2. Do not "fix" this by reverting the 2x descriptor to icon-192:
    # that file is the full dial, and BRAND.md reserves it for 192/512.
    from PIL import Image

    frontend = ROOT / "frontend"
    for name, expected, descriptor in (
        ("icon-48.png", 48, 1),
        ("icon-96.png", 96, 2),
    ):
        with Image.open(frontend / name) as source:
            assert source.size == (expected, expected), (
                f"{name} is not the declared {expected}px square: {source.size}"
            )
        physical = expected
        assert physical >= 32 * 3 if descriptor == 2 else physical >= 32, (
            f"{name} cannot serve a 32 CSS px box at its target DPR"
        )


def test_header_meta_separator_is_sized_like_the_text_it_separates():
    """P3-2 / S5-6: the fleet-owned pseudo-item must match the 12px meta text."""
    css = _exact_rule(_index(), ".header-meta.has-fleet #fleet-summary.has-schedule::before")
    assert re.search(r"font-size:\s*12px", css), "the separator kept its 16px size: " + css
    assert re.search(r"line-height:\s*1rem", css), "the separator kept its 24px line box: " + css


# The compact toast tray is bounded by the two measured chrome bars, not by a
# guessed height: `--footer-h` is a border-box measurement and already includes
# `--safe-bottom`, so the anchor adds only its 8 px gap, and the cap subtracts
# both measured bars plus 8 px at each end. One owner for both tests.
_TOAST_BOTTOM = (
    r"bottom:\s*calc\(max\(2rem,\s*var\(--footer-h,\s*4rem\)\)"
    r"\s*\+\s*8px\)"
)
_TOAST_MAX_HEIGHT = (
    r"max-height:\s*calc\(100dvh\s*-\s*var\(--header-h,\s*6\.5rem\)"
    r"\s*-\s*max\(2rem,\s*var\(--footer-h,\s*4rem\)\)\s*-\s*16px\)"
)
# R35-S5-04: the measured chrome owner marks the sub-half-toast case; the
# overlay rule is the only owner that floors the tray and re-anchors it.
_TOAST_OVERLAY = (
    r"#toast-container\.toast-tray-overlay\s*\{[^}]*"
    r"top:\s*calc\(max\(70px,\s*var\(--header-h,\s*70px\)\)\s*\+\s*8px\)"
    r"[^}]*max-height:\s*max\(96px,"
)


def test_mobile_toast_clears_the_footer_and_the_home_indicator():
    """P2-7 / A5-4 / R32-S5-01: the bottom toast cleared neither measured bar.

    At 320/390 with a 34px inset it overlapped the footer by 43px; even with no
    inset it covered the link's top 4px. The mobile rule must place the layer
    above the measured footer without counting the inset twice (the footer
    measurement already contains it); a landscape notch also sits over the fixed
    tray's side edge, so both edges use `max(16px, var(--safe-*))` and the
    compact rule must release the inherited `calc(100vw - 32px)` width (with
    both insets moving the box inwards, a fixed width overflowed the right
    edge by 62px in the measured 568x320 case).
    """
    html = _index()
    mobile = [
        body for body in re.findall(r"#toast-container\s*\{([^}]*)\}", html)
        if "bottom:" in body
    ]
    assert mobile, "the mobile toast placement rule is gone"
    assert any(re.search(_TOAST_BOTTOM, body) for body in mobile), (
        "the mobile toast does not clear the measured footer exactly once: "
        + str(mobile))
    assert all("--safe-bottom" not in body for body in mobile), (
        "the compact toast counts the footer's safe-bottom inset twice: " + str(mobile))
    assert any(re.search(_TOAST_MAX_HEIGHT, body) for body in mobile), (
        "the compact tray cap does not subtract both measured chrome bars: "
        + str(mobile))
    assert re.search(_TOAST_OVERLAY, html), (
        "the sub-half-toast overlay rule is missing or lost its 96 px floor")
    assert any(
        re.search(r"left:\s*max\(16px,\s*var\(--safe-left\)\)", body)
        and re.search(r"right:\s*max\(16px,\s*var\(--safe-right\)\)", body)
        and re.search(r"\bwidth:\s*auto\b", body)
        for body in mobile
    ), "the compact toast still sits in a landscape side inset: " + str(mobile)
    desktop = [
        body for body in re.findall(r"#toast-container\s*\{([^}]*)\}", html)
        if re.search(r"top:\s*calc\(max\(70px,\s*var\(--header-h,\s*70px\)\) \+ 8px\)", body)
    ]
    assert desktop and all("bottom:" not in body for body in desktop), (
        "the desktop toast rule was moved off its measured top anchor: " + str(desktop)
    )
    assert any(
        re.search(r"right:\s*max\(16px,\s*var\(--safe-right\)\)", body)
        for body in desktop
    ), "the desktop toast tray ignores the landscape right inset: " + str(desktop)


def test_toast_tray_is_viewport_bounded_and_scrollable():
    """P3 / R32-S5-01: 3-4 long toasts grew past the viewport and covered Help.

    The tray had no height bound: at 568x320 two long toasts put its top at
    20.44 px, three at -106.8 px and four at -234.12 px, over the header's Help
    button. Desktop is bounded below its inset-aware 70 px anchor; the compact
    bottom sheet is bounded by the measured header and footer (not half the
    viewport, which reached the header once the measured footer and insets
    consumed the lower half). The stack scrolls instead, while the gaps stay
    click-through.

    The verifier then found two safe-area gaps in the desktop anchor: with a
    24 px top inset the header shifted so Help ended at y=88 while the tray
    still started at 70 (an 18 px overlap with an interactive control), and
    with a 21 px bottom inset the newest toast's border ended at 374.13 while
    the safe bottom was 369. The anchor now follows the top inset and the bound
    clears the larger of the 16 px edge gap and the bottom inset; at both
    insets 0 the geometry is the old 70 px / 16 px.
    """
    html = _index()
    desktop = [
        body for body in re.findall(r"#toast-container\s*\{([^}]*)\}", html)
        if re.search(r"top:\s*calc\(max\(70px,\s*var\(--header-h,\s*70px\)\) \+ 8px\)", body)
    ]
    assert desktop, "the desktop toast rule lost its measured top anchor"
    assert any(
        re.search(
            r"max-height:\s*calc\(100dvh - max\(70px,\s*var\(--header-h,\s*70px\)\)"
            r" - 8px - max\(2rem,\s*var\(--footer-h,\s*4rem\)\) - 8px\)",
            body,
        )
        and re.search(r"overflow-y:\s*auto", body)
        and re.search(r"overflow-x:\s*hidden", body)
        and re.search(r"overscroll-behavior:\s*contain", body)
        and re.search(r"pointer-events:\s*none", body)
        for body in desktop
    ), "the desktop tray does not clear both safe-area insets: " + str(desktop)
    assert any(re.search(r"width:\s*calc\(100vw - 32px\)", body) for body in desktop), (
        "the desktop tray width changed"
    )

    mobile = [body for body in re.findall(r"#toast-container\s*\{([^}]*)\}", html) if "bottom:" in body]
    assert mobile, "the mobile toast placement rule is gone"
    assert any(
        re.search(_TOAST_MAX_HEIGHT, body)
        and re.search(r"width:\s*auto", body)
        and re.search(r"max-width:\s*none", body)
        for body in mobile
    ), "the compact tray is not bounded between the measured header and footer: " + str(mobile)
    assert any(re.search(_TOAST_BOTTOM, body) for body in mobile), (
        "the compact tray no longer clears the measured footer exactly once: " + str(mobile))

    # The container is click-through; only a toast takes pointer events, so the
    # band between toasts cannot capture a click aimed at the page.
    toast = _rule(html, ".toast {")
    assert re.search(r"pointer-events:\s*auto", toast), "a toast no longer takes pointer events"
    dismiss = re.findall(r"\.toast-dismiss\s*\{([^}]*)\}", html)
    assert any(
        re.search(r"min-width:\s*24px", body) and re.search(r"min-height:\s*24px", body)
        for body in dismiss
    ), "the toast dismiss target is no longer 24x24"


def test_header_meta_is_one_labelled_line():
    """P3-2: the schedule wrapped and orphaned the fleet count at 320."""
    html = _index()
    css = _rule(html, ".header-meta {")
    assert "gap:" in css and "margin-top" in css
    assert ".header-meta.has-fleet #fleet-summary.has-schedule::before" in html, (
        "the separator lost its fleet-owned pseudo-item")
    dom = _strip_js_comments(_read("dom.js"))
    assert "\\u23f1" not in dom, "the platform color emoji is back in the schedule"
    assert "_CLOCK_SVG" in dom and "<svg" in dom


def test_fleet_summary_states_what_it_counts():
    """P2-8: a bare green '●4' over 60 archived cards said nothing."""
    dom = _strip_js_comments(_read("dom.js"))
    summary = _js_function(dom, "updateFleetSummary")
    assert "statusSentence('archived')" in summary, (
        "the fleet count must label its archived total through the one vocabulary"
    )
    assert "${archived} ${archivedWord}" in summary, "the fleet count still omits the archived total"
    assert "statusViewLabel(k).toLowerCase()" in dom, "the count still prints a bare number"
    assert "setHTML(el," in summary, "the polite live region is rewritten unconditionally"
    assert "el.innerHTML =" not in summary
    assert "_initialCollapsedProviders(grouped)" in dom, (
        "first paint still renders every all-archived provider expanded"
    )
    helper = re.search(r"function _initialCollapsedProviders\(grouped\) \{(.*?)\n\}", dom, re.S)
    assert helper and "storageGet(LS.COLLAPSED) != null" in helper.group(1), (
        "the first-visit rule must not override a saved collapse choice"
    )
    assert "_allArchived(grouped[p])" in helper.group(1)


def test_mobile_filter_status_chips_use_a_compact_grid():
    """P3-3: 4 + 1 wrapping left "Archived" alone and tripled the bar height."""
    html = _index()
    mobile = [body for body in re.findall(r"\.filter-status-opts\s*\{([^}]*)\}", html) if "grid" in body]
    assert mobile, "the status chips are not on a grid at the compact breakpoint"
    assert any("repeat(3, minmax(0, 1fr))" in body for body in mobile)
    search = [body for body in re.findall(r"\.filter-search\s*\{([^}]*)\}", html) if "36px" in body]
    assert search, "the mobile search height is not pinned to 36px"


def test_skip_link_target_clears_the_sticky_header():
    """P3-5 / S5-4: the target offset follows the measured sticky header."""
    html = _index()
    css = _rule(html, "html {")
    assert "scroll-padding-top: calc(var(--header-h, 6.5rem) + .5rem)" in css, (
        "the skip-link offset no longer follows the measured header: " + css)
    utils = _read("utils.js")
    assert "ResizeObserver" in utils and "--header-h" in utils, (
        "the header height has no measured owner")
    assert html.count("scroll-padding-top") == 1, (
        "a second static scroll offset drifted back in")


def test_zero_model_empty_state_offers_a_configuration_step():
    """P3-6: with no models the empty state still said "clear a filter"."""
    html = _index()
    assert 'id="filter-empty-body"' in html and 'id="filter-empty-reload"' in html
    assert "filter-empty-reload" in html and 'href=""' in html
    # The wording owner is format.js (the fleet summary prints the same
    # sentences); filter.js consumes it instead of keeping a second copy.
    fmt = _strip_js_comments(_read("format.js"))
    assert "config/models.yaml" in fmt, "the empty state does not name the configuration owner"
    js = _strip_js_comments(_read("filter.js"))
    assert "REGISTRY_COPY.noneBody" in js, "the empty state keeps a second copy of the YAML advice"
    assert "reload.hidden = !(failed || none)" in js, "the zero-model state hides its next step"


def test_footer_has_no_hardcoded_year_and_links_the_license():
    """P3-7: a hard-coded 2026 goes stale and 'MIT License' was not a link."""
    html = _index()
    assert "&copy; 2026" not in html and "© 2026" not in html
    footer = html.split("<footer", 1)[1].split("</footer>", 1)[0]
    assert "LICENSE" in footer and "MIT License</a>" in footer


def test_modal_is_named_by_its_heading_and_loads_with_a_loading_state():
    """P3-1: the dialog said "Model details"; a pending chart said "No data"."""
    html = _index()
    assert 'aria-labelledby="modal-title"' in html
    assert 'aria-label="Model details"' not in html
    modal = _read("modal.js")
    assert "chartPhHTML('modal-chart', 'Loading chart\\u2026')" in modal
    assert "chartPhHTML('modal-chart')" not in modal
    chart = _strip_js_comments(_read("chart.js"))
    assert "phEl.textContent === 'Loading chart\\u2026'" in chart
    # The resolved-empty wording is owned by format.js (one text for cards and
    # modals); a second literal here is the drift this gate prevents.
    assert "phEl.textContent = emptyChartText({})" in chart, "a resolved-empty modal still says 'Loading chart…'"
    assert "'No data'" not in chart


def test_history_and_tooltip_share_a_24_hour_clock():
    """P3-4: one event read "07:15" on the chart and "07:15 AM" in the table."""
    fmt = _strip_js_comments(_read("format.js"))
    assert "export function fmtClock" in fmt and "hour12: false" in fmt
    assert "export function fmtDateTime" in fmt
    history = _strip_js_comments(_read("modal-history.js"))
    assert "toLocaleTimeString" not in history, "the history table kept its own 12-hour formatter"
    assert history.count("fmtClock(h.timestamp)") == 2
    helpers = _read("chart-helpers.js")
    assert "fmtDateTime(bucket._ts * 1000)" in helpers, "the tooltip title kept the date-fns spelling"


def test_only_the_topmost_modal_traps_tab():
    """P3-9: the modal and the mobile sheet both trapped; the modal pulled focus out."""
    utils = _strip_js_comments(_read("utils.js"))
    assert "export function topModalDialog" in utils
    for name in ("modal.js", "notifications.js", "help.js"):
        code = _strip_js_comments(_read(name))
        assert re.search(r"topModalDialog\(\)\s*(?:!==|===)", code), (
            f"{name} can still trap while a higher dialog owns focus"
        )


def test_targeted_card_updates_keep_the_tier_meter_and_name():
    """A WS update used to replace the value div and drop the meter.

    `updateCardDOM` writes only the value node, so the meter must be re-synced
    and the cell's accessible name rebuilt with the new reading; otherwise the
    first render keeps its tier and later updates silently lose the cue.
    """
    dom = _strip_js_comments(_read("dom.js"))
    assert "syncMetricCell(el, metric, measured ? value : null)" in dom
    assert "_renderCardMetric(\n    document.getElementById(`tps-${safeId}`)" in dom
    fmt = _strip_js_comments(_read("format.js"))
    assert "export function syncMetricCell" in fmt
    assert "cell.setAttribute('aria-label'" in fmt
    assert "valueEl.insertAdjacentHTML('beforeend', meterHTML)" in fmt


# ── Round 12: one placement rule for both anchored overlays ────────────────

def test_popover_placement_has_one_owner():
    """D3: the date popover owned the math; the notification popover had none.

    Both overlays must read the shared pure rule; a private second copy is how
    the desktop popover ended up anchored with no vertical clamp.
    """
    datepicker = _read("datepicker.js")
    assert "popoverPlacement(rect, viewport, popHeight, {" in datepicker
    assert "gap: 6, margin: _DATE_POPOVER_PAD, flip: true," in datepicker
    assert "let top = rect.bottom + 6" not in datepicker, "the picker kept a private vertical rule"

    notif = _read("notifications.js")
    assert "popoverPlacement(r, { width: window.innerWidth, height: window.innerHeight }, naturalHeight)" in notif
    assert "panel.style.top = (r.bottom + 8) + 'px'" not in notif, (
        "the notification popover is still anchored with no viewport clamp"
    )
    assert "placed.maxHeight < naturalHeight ? placed.maxHeight + 'px' : ''" in notif, (
        "the popover does not cap its height to the room below the trigger"
    )
    assert "panel.style.maxHeight = ''" in notif, (
        "a closed or compact panel keeps a stale inline height cap"
    )


def test_help_copy_does_not_restate_configurable_thresholds():
    """D9: HELP said "500ms" and "3× median" while both live in app.yaml.

    A tuned threshold would make the only explanation of "Stalls" a lie. The
    copy now states the rule without a number, so no config change can
    contradict it.
    """
    src = _read("utils.js")
    block = re.search(r"export const HELP = \{(.*?)\n\};", src, re.S).group(1)
    assert not re.search(r"\d+\s?ms\b", block), "HELP restates a millisecond threshold as a constant"
    assert not re.search(r"\d+\s?\u00d7", block), "HELP restates a multiplier as a constant"
    stall = re.search(r"stall:\s*'([^']*)'", block).group(1)
    hiccups = re.search(r"hiccups:\s*'([^']*)'", block).group(1)
    assert "threshold" in stall.lower()
    assert "adaptive" in hiccups.lower()


def test_modal_uses_the_one_viewport_predicate():
    """D10: modal.js kept `innerWidth <= BP_SM`, so 640 px took the phone branch."""
    modal = _strip_js_comments(_read("modal.js"))
    assert "isMobileViewport()" in modal
    assert "!isMobileViewport()" in modal
    for name in JS_FILES:
        if name == "utils.js":
            continue  # the one owner reads the width inside isMobileViewport()
        body = _strip_js_comments(_read(name))
        assert not re.search(r"innerWidth\s*(?:<=|>=|<|>)\s*BP_SM", body), (
            f"{name} keeps a second viewport predicate"
        )


# ── Round 14: modal title clearance, tier-track affordance, tile gap ────────

def _exact_rule(css: str, selector: str) -> str:
    """The first rule whose selector is exactly ``selector`` (not a prefix).

    ``_rule`` uses ``str.index`` and would match ``.tier-seg`` inside the
    shared ``.tier-seg-opt`` touch-action list.
    """
    match = re.search(rf"(?m)^\s*{re.escape(selector)}\s*\{{", css)
    assert match, f"no `{selector}` rule"
    return brace_body(css, css.index("{", match.start()))


def _rule_in_media(css: str, selector: str, media: str) -> str:
    """The declaration body of ``selector`` inside the nearest matching @media."""
    for match in re.finditer(rf"(?m)^\s*{re.escape(selector)}\s*\{{", css):
        body = brace_body(css, css.index("{", match.start()))
        media_start = css.rfind("@media", 0, match.start())
        if media_start != -1 and media in css[media_start:match.start()]:
            return body
    raise AssertionError(f"no `{selector}` rule inside @media {media}")


def test_mobile_modal_title_reserves_the_close_button():
    """At 320 px a long title ran under the absolutely-positioned close button.

    Measured pre-fix: title content right 326.3 px, close left 268 px. The
    fixed 56 px reserve equalled the default-root close box (44 px) plus its
    4 px inset and 8 px gap, but the box and glyph are rem, so at a 24/32 px
    root the close grew to 66/88 px while the reserve did not. The reserve is
    now `calc(min(2.75rem, 44px) + 0.75rem)` with one owner
    (`--modal-close-reserve`). Compact applies it to the nowrap provider group
    only: the name owns the full row below the close instead of a 5-character
    ellipsis, and the close is capped at the 44 px touch target.
    """
    css = _strip_css_comments(_index())
    mobile = _rule_in_media(css, ".modal-header-title", "max-width: 639px")
    assert "padding-right: 0" in mobile, (
        "the compact title pads the whole box instead of only the close's row"
    )
    assert "overflow: hidden" in mobile, "a long title must clip inside its reservation"
    provider = _rule_in_media(css, "#modal-title .modal-provider-group", "max-width: 639px")
    assert "padding-right: var(--modal-close-reserve)" in provider, (
        "the compact provider row must reserve the close button's footprint"
    )
    name = _rule_in_media(css, "#modal-title .modal-title-name", "max-width: 639px")
    assert "flex: 1 1 100%" in name, (
        "the compact name does not get its own full-width row: " + name
    )
    base_name = _exact_rule(css, ".modal-title-name")
    assert "white-space: normal" in base_name and "max-height: 4.8lh" in base_name, (
        "the identity line is still a breakpoint-keyed one-line ellipsis: " + base_name
    )
    assert "white-space: nowrap" not in base_name, (
        "the 640 breakpoint reverts the identity line to nowrap: " + base_name
    )

    base = _exact_rule(css, ".modal-header-title")
    assert "padding-right" not in base, (
        "desktop reserves the close on the row; a second title reservation "
        "would shrink the desktop title twice"
    )

    panel = _exact_rule(css, "#modal-panel")
    assert "--modal-close-reserve: calc(2.75rem + 0.75rem)" in panel, (
        "the close reserve is not a single root-relative expression: " + panel
    )
    compact_panel = _rule_in_media(css, "#modal-panel", "max-width: 639px")
    assert "calc(min(2.75rem, 44px) + 0.75rem)" in compact_panel, (
        "the compact close reserve is not capped at the 44 px touch target"
    )
    row = re.search(
        r"@media \(min-width: 640px\) \{ \.modal-header-row \{([^}]*)\}", css
    )
    assert row and "padding: 0.75rem var(--modal-close-reserve) 0.75rem 1.5rem" in row.group(1), (
        "the desktop row does not consume the close reserve"
    )

    close = _exact_rule(css, "#modal-close")
    assert "right: 4px" in close
    assert "min-width: min(2.75rem, 44px)" in close
    assert "min-height: min(2.75rem, 44px)" in close
    markup = _index()
    button = re.search(r'<button id="modal-close"[^>]*>', markup)
    assert button and "min-w-11 min-h-11" in button.group(0), (
        "the close button no longer owns its 44 px hit box"
    )


def test_check_line_wraps_by_slot_without_changing_its_text(tmp_path):
    """S5-5 completion: the check chip itself must wrap at enlarged text.

    Rendered evidence (``chk-fix.json``, 22 cases with the Audit slot present):
    the pre-fix chip crossed the panel content edge by 6.7 px at 320/root20 and
    171.4 px at 320/root32. After wrapping each check in a slot, the worst
    ``chipOverRight`` is 0.0 px and ``slotsOutside`` is 0. This contract needs
    no browser: it parses the CSS owners and executes the real
    ``modalCheckLineHTML`` under Node with only its leaf helpers stubbed.
    """
    css = _strip_css_comments(_index())
    base = _exact_rule(css, ".badge-chip")
    assert "white-space: nowrap" in base, (
        "the chip base rule changed; the ID override no longer proves anything"
    )
    chip = _exact_rule(css, "#modal-chk .test-line")
    for declaration in (
        "flex-wrap: wrap",
        "max-width: 100%",
        "min-width: 0",
        "white-space: normal",
    ):
        assert declaration in chip, (
            f"the check chip is missing `{declaration}`: {chip}"
        )
    slot = _exact_rule(css, "#modal-chk .test-line .chk-slot")
    assert "display: inline-flex" in slot, (
        "a slot must be one flex item or its symbol/label/age can split: " + slot
    )
    assert "white-space: nowrap" in slot, (
        "a slot's own contents must stay on one line: " + slot
    )
    dom = _read("dom.js")
    start = dom.index("const _CHK_SYM")
    end = dom.index("export function updateTimeAgoLabels")
    module = (
        "export const state = { healthEnabled: true, auditEnabled: true,"
        " healthInterval: 300, benchmarkInterval: 3600, auditInterval: 43200 };\n"
        "const fmtSeconds = (s) => `${Math.round(s)}s`;\n"
        "const freshnessTextCls = () => 'text-tier-success';\n"
        "const esc = (v) => String(v ?? '');\n\n"
        + dom[start:end]
    )
    (tmp_path / "checkline.mjs").write_text(module, encoding="utf-8")
    out = run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';
const D = await import('./checkline.mjs');
const S = D.state;
const now = Date.now() / 1000;
const data = {
  health_success: true, health_ts_epoch: now - 300, health_success_epoch: now - 600,
  last_benchmark_epoch: now - 60, last_test: { success: true }, last_success_epoch: now - 60,
  last_audit_epoch: now - 3600, last_audit_result: { total: 10, pass_rate: 0.9 },
};
const count = (html, needle) => html.split(needle).length - 1;

let html = D.modalCheckLineHTML(data);
assert.equal(count(html, 'class="chk-slot"'), 3,
  'one wrapper per enabled check is missing: ' + html);
assert.equal(count(html, 'class="score-sep"'), 2,
  'the separators disappeared: ' + html);
assert.equal(
  count(html, '<span class="score-sep"></span></span><span class="chk-slot" role="img"'), 2,
  'a separator is bare between slots: ' + html);
const text = html.replace(/<[^>]+>/g, '');
const order = ['HealthHC', 'BenchBM', 'AuditAU'].map((s) => text.indexOf(s));
assert.ok(order.every((i) => i >= 0), 'a label disappeared: ' + text);
assert.deepEqual([...order].sort((a, b) => a - b), order,
  'the check order changed: ' + text);
const states = [];
for (const part of html.split('class="chk-slot"').slice(1)) {
  assert.match(part, /chk-label-full/, 'the full label disappeared: ' + part);
  assert.match(part, /chk-label-short/, 'the compact label disappeared: ' + part);
  const time = /font-medium">([^<]*)</.exec(part);
  assert.ok(time && time[1] && time[1] !== '-',
    'a slot lost its value: ' + part);
  const aria = /aria-label="([^"]+)"/.exec(part);
  assert.ok(aria, 'the slot has no accessible name: ' + part);
  assert.match(aria[1], /^(Health|Bench|Audit) \S.* ago, (OK|Degraded|Failed|Not tested)$/,
    'the accessible name lost its full label or state word: ' + aria[1]);
  states.push(aria[1]);
}
assert.match(states[0], /, OK$/, 'an OK health slot is not announced as OK: ' + states[0]);
assert.match(states[2], /, Degraded$/, 'a 90% audit slot is not announced as Degraded: ' + states[2]);

// Success and the never-tested dot share the ● glyph; the spoken state word
// must still distinguish them.
const unknownData = { ...data };
delete unknownData.health_success;
unknownData.health_ts_epoch = null;
html = D.modalCheckLineHTML(unknownData);
const unknownAria = /aria-label="([^"]+)"/.exec(html.split('class="chk-slot"')[1]);
assert.ok(unknownAria && /, Not tested$/.test(unknownAria[1]),
  'an untested health slot does not say "Not tested": ' + html);

// One wrapper per enabled check: health+bench, then bench only.
S.auditEnabled = false;
html = D.modalCheckLineHTML(data);
assert.equal(count(html, 'class="chk-slot"'), 2);
assert.equal(count(html, 'class="score-sep"'), 1);
assert.equal(
  count(html, '<span class="score-sep"></span></span><span class="chk-slot" role="img"'), 1);
S.healthEnabled = false;
html = D.modalCheckLineHTML(data);
assert.equal(count(html, 'class="chk-slot"'), 1);
assert.equal(count(html, 'class="score-sep"'), 0);
console.log('check line slot contract ok');
""",
        filename="checkline_contract.mjs",
    )
    assert "check line slot contract ok" in out


def test_tier_picker_has_a_visible_scroll_affordance():
    """Five tier chips scroll, but the track must say so.

    Pre-fix ``scrollbar-width: none`` and ``::-webkit-scrollbar { display: none }``
    hid the overflow at every width, so Bad/Critical sat 50 px past the edge
    with no cue; the picker also never scrolled the selected chip into view.
    """
    css = _strip_css_comments(_index())
    track = _exact_rule(css, ".tier-seg")
    assert "overflow-x: auto" in track, "the track must keep its horizontal scroll"
    assert "scrollbar-width: thin" in track
    assert "scrollbar-width: none" not in track
    assert "-ms-overflow-style: none" not in track
    assert "scrollbar-color: var(--color-scrollbar-thumb) transparent" in track

    webkit = _exact_rule(css, ".tier-seg::-webkit-scrollbar")
    assert "display: none" not in webkit, "WebKit must paint the 4 px scrollbar"
    assert "height: 4px" in webkit

    picker = _js_function(_read("notifications.js"), "_renderTierPicker")
    assert 'container.querySelector(\'[aria-checked="true"]\')' in picker, (
        "the picker must find the selected chip after the rebuild"
    )
    assert "container.scrollLeft" in picker, "the selected chip is not scrolled into view"
    assert "clientWidth" in picker and "offsetWidth" in picker, (
        "centering needs the track and chip widths"
    )


def test_design_tile_gap_prose_matches_the_shipped_grid():
    """DESIGN.md said "10/12 px tile gaps"; the shipped card is 10 px between
    cards (``gap-2.5``) and 8 px between tiles (``gap-2``). The prose now states
    the two owners and this test derives them from the markup."""
    design = DESIGN.read_text(encoding="utf-8")
    dom = _read("dom.js")
    card = re.search(r'class="card-stats[^"]*gap-([\d.]+)', dom)
    grid = re.search(r'class="model-grid grid gap-([\d.]+)', dom)
    assert card and grid, "the card/grid gap classes moved"
    # Tailwind's default spacing unit is 0.25rem (4 px per step).
    tile_gap = 4 * float(card.group(1))
    card_gap = 4 * float(grid.group(1))
    assert (card_gap, tile_gap) == (10.0, 8.0), (card_gap, tile_gap)
    assert f"{card_gap:g} px between cards, {tile_gap:g} px between tiles" in design
    assert "10/12 px tile gaps" not in design
