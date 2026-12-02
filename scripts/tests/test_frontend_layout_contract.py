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
    # Media queries cannot read var(), so the declaration of record documents
    # that this test, not the browser, is what keeps the literals honest.
    assert "Media queries cannot read" in css
    assert "test_frontend_layout_contract.py" in css


def test_compact_media_queries_follow_the_declared_breakpoint():
    css = _index()
    bp = int(_root_props(css)["--bp-sm"])
    mins, maxs = _media_widths(css)
    # 420 reveals the provider score group and 480 caps the tooltip; neither is
    # a layout breakpoint. Any new width is a deliberate decision, not drift.
    assert mins == {420, bp}, f"unexpected min-width media queries: {sorted(mins)}"
    assert maxs == {480, bp - 1}, f"unexpected max-width media queries: {sorted(maxs)}"


def test_javascript_reads_the_breakpoint_from_css():
    utils = _strip_js_comments(_read("utils.js"))
    assert "export const BP_SM = _cssPx('--bp-sm') ?? 640;" in utils
    assert "_MOBILE_MQ = `(max-width: ${BP_SM - 1}px)`" in utils
    for name in JS_FILES:
        if name == "utils.js":
            continue
        body = _strip_js_comments(_read(name))
        assert not re.search(r"\b(?:639|640)\b", body), f"{name} restates the compact breakpoint"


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
    assert "restoreFocusIfInside(panel, btn)" in code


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
    assert "w-8" in tag and "h-8" in tag, "the rendered box is no longer 32x32: " + tag

    home = re.search(r'<a href="/"[^>]*>', html)
    assert home and "header-home-link" in home.group(0), (
        "the header home link is not addressable by the shared focus rule"
    )


# ── Round 11: audit findings at their layout/semantics owners ───────────────

def test_history_range_rows_wrap_instead_of_clipping():
    """P1-1: a nowrap row inside #modal-scroll (overflow-x: clip) hid 4-5 pills.

    Both range rows share `_rangePillsHTML`, so both must wrap: the chart row
    clips identically once a model has enough eligible presets.
    """
    modal = _strip_js_comments(_read("modal.js"))
    for label in ("Chart time range", "History time range"):
        row = re.search(r'<div class="[^"]*modal-range-row[^"]*"[^>]*aria-label="' + label + r'"', modal)
        assert row, f"the {label} row lost its wrapping class"
    css = _rule(_index(), ".modal-range-row {")
    assert "flex-wrap: wrap" in css, "range rows still clip: " + css
    assert "row-gap" in css, "wrapped pills need a row gap: " + css


def test_header_logo_ships_a_2x_source_and_no_extra_frame():
    """P2-3: 48px upscaled 1.33x on retina, and a second radius on the asset."""
    html = _index()
    tag = re.search(r'<img[^>]*class="app-logo[^"]*"[^>]*>', html).group(0)
    assert "srcset=" in tag and "icon-48.png 1x" in tag and "icon-192.png 2x" in tag
    assert "shrink-0" in tag, "the mark can still be squeezed by the header row"
    assert "rounded-lg" not in tag, "the asset owns its tile radius; the markup adds a second"

    routes = (ROOT / "backend" / "routes.py").read_text(encoding="utf-8")
    assert "_srcset_replacer" in routes and 'r\'(srcset=")([^"]+)"\'' in routes, (
        "srcset URLs would ship without the per-file ?v= hash and stay 30-day-cached"
    )


def test_header_meta_is_one_labelled_line():
    """P3-2: the schedule wrapped and orphaned the fleet count at 320."""
    html = _index()
    css = _rule(html, ".header-meta {")
    assert "gap:" in css and "margin-top" in css
    assert "#schedule-info:not(:empty) + .header-meta-sep" in html
    dom = _strip_js_comments(_read("dom.js"))
    assert "\\u23f1" not in dom, "the platform color emoji is back in the schedule"
    assert "_CLOCK_SVG" in dom and "<svg" in dom


def test_fleet_summary_states_what_it_counts():
    """P2-8: a bare green '●4' over 60 archived cards said nothing."""
    dom = _strip_js_comments(_read("dom.js"))
    assert "} archived</span>" in dom, "the fleet count still omits the archived total"
    assert "statusViewLabel(k).toLowerCase()" in dom, "the count still prints a bare number"
    summary = _js_function(dom, "updateFleetSummary")
    assert "setHTML(el," in summary, "the polite live region is rewritten unconditionally"
    assert "el.innerHTML =" not in summary
    assert "_initialCollapsedProviders(grouped)" in dom, (
        "first paint still renders every all-archived provider expanded"
    )
    helper = re.search(r"function _initialCollapsedProviders\(grouped\) \{(.*?)\n\}", dom, re.S)
    assert helper and "localStorage.getItem(LS.COLLAPSED) != null" in helper.group(1), (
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
    """P3-5: activating Skip to models put the first heading under the header."""
    css = _rule(_index(), "#provider-sections {")
    assert "scroll-margin-top: 6.5rem" in css, "the skip-link target still lands under the header: " + css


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
