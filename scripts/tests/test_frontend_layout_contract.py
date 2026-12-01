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
import shutil
import subprocess
from pathlib import Path

from _frontend_harness import JS, _read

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


def _brace_body(src: str, open_brace: int) -> str:
    depth = 0
    for i in range(open_brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[open_brace + 1:i]
    raise AssertionError("unbalanced braces")


def _rule(css: str, selector: str) -> str:
    """The declaration body of the first literal ``selector { ... }`` rule."""
    start = css.index(selector)
    return _brace_body(css, css.index("{", start))


def _js_function(src: str, name: str) -> str:
    start = src.index(f"function {name}(")
    return _brace_body(src, src.index("{", src.index(")", start)))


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
        body = _brace_body(css, match.end() - 1)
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
    help_src = _read("help.js")
    assert re.search(r"\{ status: 'error', label: 'Offline' \}", help_src)
    assert "'errors'" not in help_src, "the glossary keeps a second name for the offline state"
    assert re.search(r"\{ key: 'offline',\s*label: 'Offline'", _read("filter.js"))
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
"""


def test_focus_key_restore_and_constants_execute_under_node(tmp_path: Path):
    node = shutil.which("node")
    assert node, "Node.js is required to execute the frontend module contract"
    props = _root_props(_index())
    source = (
        _NODE_SOURCE
        .replace("__UTILS_URL__", (JS / "utils.js").resolve().as_uri())
        .replace("__DATEPICKER_URL__", (JS / "datepicker.js").resolve().as_uri())
        .replace("__BP__", str(int(props["--bp-sm"])))
        .replace("__POPOVER_W__", str(int(props["--date-popover-w"])))
    )
    script = tmp_path / "layout_contract.mjs"
    script.write_text(source, encoding="utf-8")
    proc = subprocess.run([node, str(script)], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
