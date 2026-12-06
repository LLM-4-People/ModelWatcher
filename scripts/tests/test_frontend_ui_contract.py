"""DOM, accessibility, tooltip, and document-shell guards.

These cover behavior only a browser can exercise: stable element and tooltip
ids, focus containment and date-picker dismissal, filter labels and buckets,
live history row placement, and the served document's same-origin/CSP policy.
"""
import html
import json
import re

from _frontend_harness import (
    _BROWSER_STUB,
    JS,
    ROOT,
    _read,
    _run_node,
    _run_plain_node,
    _write_history_harness,
    _write_ranges_harness,
    assert_harness_module_surface,
    format_export_names,
    named_imports,
    run_node,
    write_real_module,
)
from _node_fixtures import node_fixture_module_type  # noqa: F401 - autouse fixture

from backend.state import EVENT_LABELS


def test_tooltip_ids_are_stable_per_model():
    """Regression: `++_tipIdCounter` was never declared, so every card threw.

    Stable ids also stop updateCardDOM from churning the bounded tooltip cache.
    """
    dom = _read("dom.js")
    assert "_tipIdCounter" not in dom
    for prefix in ("caps", "off", "deg"):
        assert f"{prefix}-${{slug(entry.id)}}" in dom


def test_clear_filters_button_has_a_reachable_handler():
    """Regression: the button sits outside #filter-bar, so delegation never fired."""
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'id="filter-empty-clear"' in index
    assert "getElementById('filter-empty-clear')?.addEventListener('click', _clearAll)" in _read("filter.js")


def test_date_picker_escape_runs_in_capture_phase():
    """Regression: the document-level Escape handler closed the whole modal first."""
    picker = _read("datepicker.js")
    assert "document.addEventListener('keydown', _datePickerEscHandler, true)" in picker
    assert "document.removeEventListener('keydown', _datePickerEscHandler, true)" in picker


def test_range_loading_state_is_visible_on_the_range_pills():
    """Regression: `isRangeLoading()` was exported for tests only, so production
    shipped a loading API with no visible consumer. The one surface is the pill
    class (`button.chart-view-pill.loading` in index.html), toggled by the single
    owner; the helper is gone rather than kept as a second state holder."""
    ranges = _read("modal-ranges.js")
    assert "isRangeLoading" not in ranges, "the test-only loading export came back"
    assert "function _syncRangeLoading()" in ranges
    assert "document.querySelectorAll('[data-range]')" in ranges
    assert "btn.classList.toggle('loading'" in ranges
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert ".chart-view-pill.loading {" in index, "the loading surface has no visible style"


def test_each_frontend_module_imports_a_dependency_once():
    """Regression: modal.js imported './api.js' twice (two module records for
    one dependency, and a second place to update)."""
    offenders = {}
    for path in sorted(JS.glob("*.js")):
        deps = re.findall(
            r"^import\b[^'\"]*?from\s+['\"](\.[^'\"]+)['\"]",
            path.read_text(encoding="utf-8"), re.M | re.S,
        )
        duplicates = sorted({d for d in deps if deps.count(d) > 1})
        if duplicates:
            offenders[path.name] = duplicates
    assert not offenders, f"more than one import statement for one dependency: {offenders}"
    assert _read("modal.js").count("from './api.js'") == 1


def test_document_assets_are_same_origin():
    """Regression: a jsdelivr font preload stayed behind after self-hosting Inter.

    `font-src 'self'` meant the fetch could never be used, but the preconnect and
    DNS lookup still leaked the visitor's IP to a third party.
    """
    for name in ("index.html", "sw.js", "manifest.json"):
        text = (ROOT / "frontend" / name).read_text(encoding="utf-8")
        # Anchor hrefs are navigation; <link> hrefs and every src load an asset.
        assets = re.findall(r'<link[^>]*\bhref="(https?://[^"]+)"', text)
        assets += re.findall(r'\bsrc="(https?://[^"]+)"', text)
        assert not assets, f"{name} loads third-party assets: {assets}"


def test_document_meta_tags_are_unique():
    """Duplicate og:image:width/height shipped after an OG edit."""
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    keys = re.findall(r'<meta (?:property|name)="([^"]+)"', index)
    duplicates = sorted({k for k in keys if keys.count(k) > 1})
    assert not duplicates, f"duplicate meta tags: {duplicates}"


def test_csp_trusts_only_the_origin():
    """The policy must not name an origin the app never loads."""
    source = (ROOT / "backend" / "middleware.py").read_text(encoding="utf-8")
    block = re.search(r"def _csp\(nonce: str\) -> str:\n    return \((.*?)\n    \)", source, re.S).group(1)
    assert "https://" not in block, block
    assert "script-src 'self' 'nonce-{nonce}'; " in block
    assert "font-src 'self'; " in block
    assert "object-src 'none'; " in block


def test_modal_focus_trap_covers_open_date_range_popover(tmp_path):
    """Regression: Tab inside the day grid was yanked back into #modal.

    The popover renders on <body> and is its own aria-modal dialog; the modal
    panel is inert while it is open, so the trap scopes to the popover instead
    of cycling through controls that cannot take focus.
    """
    utils = _read("utils.js")
    assert "export function trapTabIn(container, e, extraScopes = [])" in utils
    assert "const scopes = [container, ...extraScopes]" in utils
    assert "scopes.some(root => root.contains(active))" in utils
    assert "!container.contains(document.activeElement)" not in utils

    modal = _read("modal.js")
    assert "if (isDatePickerOpen()) { trapTabIn(getDatePickerElement(), e); return; }" in modal
    assert "trapTabIn(modal, e);" in modal
    assert re.search(r"topModalDialog\(\)\s*!==", modal), (
        "a higher aria-modal dialog still gets its focus pulled into the modal"
    )
    ranges_imports = re.search(r"import \{([^}]*)\} from './modal-ranges.js'", modal, re.S).group(1)
    assert "trapTabIn" not in ranges_imports, "trapTabIn lives in utils.js, not modal-ranges.js"
    assert "trapTabIn" in re.search(r"import \{([^}]*)\} from './utils.js'", modal, re.S).group(1)
    picker_imports = re.search(r"import \{([^}]*)\} from './datepicker.js'", modal, re.S).group(1)
    assert "isDatePickerOpen" in picker_imports and "getDatePickerElement" in picker_imports
    picker = _read("datepicker.js")
    assert "export function isDatePickerOpen()" in picker
    assert "export function getDatePickerElement()" in picker

    _run_node(tmp_path, r"""
const D = await import('./datepicker.mjs');
const base = '2026-03-15';
const d0 = new Date(2026, 2, 15);
assert.equal(D._dateNavTarget(base, 'ArrowLeft'), isoOf(new Date(2026, 2, 14)));
assert.equal(D._dateNavTarget(base, 'ArrowRight'), isoOf(new Date(2026, 2, 16)));
assert.equal(D._dateNavTarget(base, 'ArrowUp'), isoOf(new Date(2026, 2, 8)));
assert.equal(D._dateNavTarget(base, 'ArrowDown'), isoOf(new Date(2026, 2, 22)));
assert.equal(D._dateNavTarget(base, 'Home'), isoOf(new Date(2026, 2, 15 - d0.getDay())));
assert.equal(D._dateNavTarget(base, 'End'), isoOf(new Date(2026, 2, 15 + (6 - d0.getDay()))));
assert.equal(D._dateNavTarget('2026-03-31', 'ArrowRight'), '2026-04-01');
assert.equal(D._dateNavTarget(base, 'PageUp'), isoOf(new Date(2026, 1, 15)));
assert.equal(D._dateNavTarget(base, 'PageDown'), isoOf(new Date(2026, 3, 15)));
assert.equal(D._dateNavTarget('2026-03-31', 'PageUp'), '2026-02-28', 'PageUp overflowed into March');
console.log('nav ok');
""")


def test_trap_tab_uses_the_real_tab_order(tmp_path):
    """P3: a roving tab (`tabindex="-1"`) was treated as the first tab stop.

    The Help tabs are a roving tablist: the inactive tab keeps `tabindex="-1"`
    but still matches the `button` branch of the trap's selector. Shift+Tab
    from the active tab then compared against that inactive tab as `first`,
    fell through to the browser, and landed on the footer while the dialog
    stayed open. The collector must keep only elements in the real tab order.
    """
    utils = _read("utils.js")
    assert ".filter(el => el.tabIndex >= 0 && el.offsetParent !== null);" in utils, (
        "the focus trap still collects a roving tabindex=-1 control"
    )

    (tmp_path / "utils.mjs").write_text(utils, encoding="utf-8")
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.document = { activeElement: null };
const U = await import('./utils.mjs');

const make = (name, tabIndex = 0) => ({
  name, tabIndex, offsetParent: {}, isConnected: true,
  focus(opts) { this.focused = opts || true; globalThis.document.activeElement = this; },
  closest() { return null; },
});
const roving = make('roving', -1);   // inactive Help tab
const active = make('active');       // active Help tab
const last = make('last');           // last real control in the panel
const outside = make('outside');     // footer link, not in the container
const children = [roving, active, last];
const container = {
  offsetParent: {},
  querySelectorAll: () => children,
  contains: (node) => children.includes(node),
};
const tab = (shiftKey) => {
  const e = { key: 'Tab', shiftKey, prevented: false, preventDefault() { this.prevented = true; } };
  return { e, handled: U.trapTabIn(container, e) };
};

// Shift+Tab from the active (second) tab must wrap to the last real control,
// not treat the inactive roving tab as `first` and leak to the browser.
globalThis.document.activeElement = active;
let { e, handled } = tab(true);
assert.equal(handled, true, 'Shift+Tab from the active tab was not handled');
assert.equal(e.prevented, true, 'Shift+Tab was not prevented');
assert.equal(globalThis.document.activeElement, last,
  'Shift+Tab did not wrap to the last real control');
assert.equal(outside.focused, undefined, 'focus leaked outside the dialog');

// Tab from the last control wraps to the first control in the real tab order
// (the active tab), never to the tabindex=-1 roving tab.
globalThis.document.activeElement = last;
({ e, handled } = tab(false));
assert.equal(handled, true, 'Tab from the last control was not handled');
assert.equal(globalThis.document.activeElement, active,
  'Tab wrapped to a roving tabindex=-1 control instead of the first tab stop');
console.log('real tab order ok');
""")


# The popover is a second modal dialog layered above #modal. Reparenting it into
# the panel is not an option (overflow clip + backdrop-filter containing block),
# so the panel goes inert for as long as the calendar owns the interaction.
_POPOVER_HARNESS = r"""
import assert from 'node:assert/strict';
const focused = [];
const docListeners = {};
function mkNode(tag) {
  const attrs = new Map();
  const handlers = {};
  const fakes = new Map();
  const node = {
    tagName: tag, className: '', innerHTML: '', textContent: '', style: {}, offsetHeight: 120,
    hidden: false, children: [], parentNode: null, isConnected: true, offsetParent: {},
    setAttribute(k, v) { attrs.set(k, String(v)); },
    removeAttribute(k) { attrs.delete(k); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    hasAttribute(k) { return attrs.has(k); },
    appendChild(c) { node.children.push(c); c.parentNode = node; return c; },
    addEventListener(type, fn) { handlers[type] = fn; },
    removeEventListener() {},
    querySelector(sel) {
      if (['[data-cal-dir="-1"]', '[data-cal-dir="1"]', '.cal-grid', '.drp-apply', '.drp-clear'].includes(sel)) {
        if (!fakes.has(sel)) {
          const fake = { _click: null, _key: null, focus() {}, setAttribute() {},
            addEventListener(type, fn) { if (type === 'click') fake._click = fn; else fake._key = fn; } };
          fakes.set(sel, fake);
        }
        return fakes.get(sel);
      }
      return null;
    },
    querySelectorAll: () => [],
    contains: () => false,
    focus() { focused.push(node); },
    getBoundingClientRect: () => ({ top: 100, left: 100, width: 120, height: 24, bottom: 124, right: 220 }),
    getClientRects: () => [{ width: 1, height: 1 }],
    remove() { node.removed = true; },
    _fakes: fakes,
  };
  return node;
}
const body = mkNode('body');
const panel = mkNode('div'); panel.id = 'modal-panel';
const trigger = mkNode('button');
trigger.closest = (sel) => (sel === '#modal-panel' ? panel : null);
globalThis.document = {
  body, documentElement: mkNode('html'), activeElement: null,
  createElement: (t) => mkNode(t),
  getElementById: (id) => (id === 'modal-panel' ? panel : null),
  querySelector: () => null, querySelectorAll: () => [],
  addEventListener(type, fn) { docListeners[type] = fn; },
  removeEventListener() {},
};
globalThis.window = { innerWidth: 1280, innerHeight: 900, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }) };
globalThis.getComputedStyle = () => ({ getPropertyValue: (p) => (p === '--date-popover-w' ? '268px' : '') });
globalThis.requestAnimationFrame = (cb) => cb();

const R = await import('./datepicker.mjs');
let applied = 0;
let cleared = 0;
function openPopover() {
  R.openDatePicker({
    anchor: trigger,
    initial: { since: new Date(2026, 2, 10).getTime() / 1000 },
    onApply() { applied += 1; },
    onClear() { cleared += 1; },
  });
  const pop = R.getDatePickerElement();
  assert.ok(pop, 'the popover did not open');
  assert.equal(pop.parentNode, body, 'the popover was reparented into the modal');
  assert.equal(pop.getAttribute('role'), 'dialog');
  assert.equal(pop.getAttribute('aria-modal'), 'true', 'the popover is not a modal dialog');
  assert.ok(pop.getAttribute('aria-label'), 'the popover dialog has no accessible name');
  assert.equal(panel.hasAttribute('inert'), true, 'the modal panel is still focusable behind the picker');
  assert.equal(panel.getAttribute('aria-hidden'), 'true', 'the modal panel is still exposed to assistive tech');
  assert.equal(trigger.getAttribute('aria-expanded'), 'true');
  return pop;
}
function assertRestored(where) {
  assert.equal(R.isDatePickerOpen(), false, where + ': the popover stayed open');
  assert.equal(panel.hasAttribute('inert'), false, where + ': the modal panel stayed inert');
  assert.equal(panel.getAttribute('aria-hidden'), null, where + ': the modal panel stayed aria-hidden');
  assert.equal(trigger.getAttribute('aria-expanded'), 'false', where + ': the trigger still advertises an open dialog');
  assert.equal(focused[focused.length - 1], trigger, where + ': focus did not return to the trigger');
}

let pop = openPopover();
pop._fakes.get('.drp-apply')._click({ stopPropagation() {} });
assert.equal(applied, 1, 'Apply did not report the chosen window');
assertRestored('apply');

pop = openPopover();
pop._fakes.get('.drp-clear')._click({ stopPropagation() {} });
assert.equal(cleared, 1, 'Clear did not report the reset');
assertRestored('clear');

pop = openPopover();
let stopped = 0;
docListeners.keydown({ key: 'Escape', stopPropagation() { stopped += 1; } });
assert.equal(stopped, 1, 'Escape was not consumed by the picker');
assertRestored('escape');

pop = openPopover();
R.closeDatePicker();
assertRestored('close');
console.log('picker modal scope ok');
"""


def test_date_popover_is_a_modal_dialog_and_restores_the_modal_panel(tmp_path):
    """The calendar lived outside the aria-modal dialog's subtree.

    aria-modal tells assistive tech that everything outside the dialog is inert,
    so a second dialog appended to <body> was outside the exposed scope while
    the Tab trap routed focus into it. The popover now owns the interaction: it
    is a named modal dialog, the panel underneath is inert and hidden from the
    accessibility tree, and every close path restores both and returns focus.
    """
    picker = _read("datepicker.js")
    assert "pop.setAttribute('aria-modal', 'true')" in picker
    assert "function _enterModalScope(anchor)" in picker
    assert "function _leaveModalScope()" in picker
    assert "_enterModalScope(anchor);" in picker
    assert "beforeFocus: _leaveModalScope" in picker
    assert "document.body.appendChild(pop);" in picker, "the popover must stay out of the clipped panel"

    (tmp_path / "utils.mjs").write_text(r"""
export const esc = (v) => String(v ?? '');
export const isMobileViewport = () => false;
export const watchBreakpoint = () => () => {}; export const setDialogProjection = () => {}, clearDialogProjection = () => {};
export const restoreDialogFocus = (dialog, target, opts = {}) => { if (opts.beforeFocus) opts.beforeFocus(); if (target) target.focus(); return true; };
export const isFocusableClickTarget = () => false;
export const popoverPlacement = (rect, viewport, popHeight, opts) => ({ top: 120 });
export const _localDateISO = (val) => {
  const d = typeof val === 'number' ? new Date(val * 1000) : new Date(val);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
};
""", encoding="utf-8")
    src = _read("datepicker.js").replace("'./utils.js'", "'./utils.mjs'")
    (tmp_path / "datepicker.mjs").write_text(src, encoding="utf-8")
    run_node(tmp_path, _POPOVER_HARNESS)


def test_date_range_popover_restores_focus_and_expanded_state():
    """Regression: closing the popover dropped focus on <body>, and month
    navigation discarded the focused control because only a date was restored."""
    picker = _read("datepicker.js")
    assert "let _trigger = null;" in picker
    assert "_trigger = anchor;" in picker
    assert "anchor.setAttribute('aria-haspopup', 'dialog')" in picker
    assert "_setExpanded(anchor, true);" in picker
    assert "_setExpanded(trigger, false);" in picker
    assert 'data-tip="customDateRange" aria-haspopup="dialog" aria-expanded="false"' in _read("modal-ranges.js")
    assert "restoreDialogFocus(projectionEl, focusTarget, { beforeFocus: _leaveModalScope });" in picker
    assert "function renderFocusKey()" in picker
    assert "function restorePopoverFocus(key)" in picker
    assert "const restoreFocusKey = renderFocusKey();" in picker
    assert "restorePopoverFocus(restoreFocusKey);" in picker
    assert "focusedIso" not in picker
    # Modal teardown must not pull focus back into a dialog that is closing.
    assert "closeDatePicker({ restoreFocus: false });" in _read("modal-ranges.js")


def test_slug_is_injective_and_model_lookup_is_exact(tmp_path):
    """Regression: `Prov::gpt-4.1` and `Prov::gpt-4_1` produced one id, so
    getElementById and the modal lookup could select the wrong card."""
    dom = _read("dom.js")
    assert 'data-model-key="${esc(entry.id)}"' in dom
    modal = _read("modal.js")
    assert "state.models.find(m => m.id === key)" in modal
    assert "slug(m.id) === key" not in modal
    app = _read("app.js")
    assert "const modelKey = card.dataset.modelKey;" in app
    assert "if (modelKey) openModal(modelKey);" in app

    utils_url = (JS / "utils.js").resolve().as_uri()
    run_node(tmp_path, rf"""
import assert from 'node:assert/strict';
globalThis.document = {{ addEventListener() {{}} }};
globalThis.window = {{}};
Object.defineProperty(globalThis, 'navigator', {{ value: {{ maxTouchPoints: 0 }}, configurable: true }});
const {{ slug }} = await import({utils_url!r});
const a = slug('Prov::gpt-4.1');
const b = slug('Prov::gpt-4_1');
assert.notEqual(a, b, 'slug still collides for keys that sanitize alike');
assert.ok(a.startsWith('Prov__gpt-4_1-'), a);
assert.equal(slug('Prov::gpt-4.1'), a, 'slug is not deterministic');
assert.notEqual(slug('Prov'), slug('Prov '), 'whitespace-only difference collapsed');
console.log('slug ok');
""", filename="slug.mjs")


def test_status_group_is_a_named_image_without_becoming_a_focus_stop():
    """Regression: role="img" on a *focusable* group hid its children.

    A screen reader treats role=img as presentational, so a focusable control
    wrapped in it lost the text its focus revealed. The score group is a
    readout, not a control: it now carries role=img plus a plain-text summary
    so the raw child spans and arrow glyphs are not announced, and it must stay
    out of the tab order (the model-name button is the card's single stop).
    """
    dom = _read("dom.js")
    group = re.search(r'<span class="score-group"[^>]*>', dom)
    assert group, "the score group lost its markup"
    assert 'role="img"' in group.group(0)
    assert 'aria-label=' in group.group(0)
    assert "tabindex" not in group.group(0), "the score readout became a second card tab stop"


def test_registered_tooltips_escape_exactly_once():
    """Regression: `registerTip(id, esc(text))` + textContent rendered entities
    like `Meta&#39;s model &amp; &lt;beta&gt;`."""
    tips = _read("tooltips.js")
    assert "export function registerTip(id, html)" in tips
    assert "export function registerTextTip(id, text)" in tips
    assert "if (entry.kind === 'text') _tip.textContent = entry.value;" in tips
    assert "else _tip.innerHTML = entry.value;" in tips
    assert "<[a-zA-Z]" not in tips, "tooltips.js must not sniff HTML"
    for name in ("dom.js", "modal.js"):
        src = _read(name)
        assert not re.search(r"registerTip\([^;]*?\besc\(", src), f"{name} double-escapes a rich tip"
        assert not re.search(r"registerTextTip\([^;]*?\besc\(", src), f"{name} escapes a text tip"
    dom = _read("dom.js")
    assert "registerTextTip(id, title)" in dom
    assert "registerTextTip(tipId, tipText)" in dom
    assert "registerTextTip(`mi-${safeId}`, entry.description)" in dom
    # Rich tips keep their markup.
    assert "registerTip(tipId, tip)" in dom
    assert "registerTip(tipId, content)" in dom


def test_provider_tooltip_ids_are_stable():
    """Regression: a counter and Date.now() grew the bounded tip cache on every
    render until live card ids were evicted."""
    dom = _read("dom.js")
    modal = _read("modal.js")
    assert "_provTipSeq" not in dom
    assert "prov-${++" not in dom
    assert "prov-${Date.now()}" not in modal
    assert "const id = `prov-${slug(name)}`;" in dom
    assert "const id = `prov-${slug(entry.provider)}`;" in modal


def test_date_range_outside_click_dismissal_is_not_one_shot(tmp_path):
    """Regression: `{ once: true }` made the *first* document click consume the
    dismissal handler, so an inside click (status line, month label, empty cell)
    left the popover open to outside clicks until Escape/Apply/Clear."""
    picker = _read("datepicker.js")
    assert "export function _dateRangeOutsideClickCloses(popover, target, trigger)" in picker
    assert "document.addEventListener('click', _outsideClickHandler);" in picker
    assert "document.removeEventListener('click', _outsideClickHandler);" in picker
    assert "once: true" not in picker, "the dismissal listener must not be one-shot"

    _run_node(tmp_path, r"""
const D = await import('./datepicker.mjs');
const inside = { id: 'inside' };
const outside = { id: 'outside' };
const trigger = { id: 'trigger' };
const pop = { contains: (t) => t === inside };
assert.equal(D._dateRangeOutsideClickCloses(pop, inside, trigger), false, 'inside click closed it');
assert.equal(D._dateRangeOutsideClickCloses(pop, outside, trigger), true, 'outside click did not close it');
assert.equal(D._dateRangeOutsideClickCloses(pop, trigger, trigger), false, 'trigger click closed it');
assert.equal(D._dateRangeOutsideClickCloses(null, outside, trigger), false, 'no popover to close');
// Neither judgement consumes the rule: an inside click followed by an outside click closes.
const decisions = [inside, outside].map(t => D._dateRangeOutsideClickCloses(pop, t, trigger));
assert.deepEqual(decisions, [false, true]);
console.log('dismissal ok');
""")


def test_filter_context_labels_match_the_owner():
    """Regression: the static `>1M` label disagreed with CONTEXT_DEFS' `≥1M`.

    The last bucket is inclusive of 1M, so the markup claimed a different
    boundary than the filter applied until init rewrote the button text.
    """
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    block = re.search(r'<div id="filter-ctx".*?</div>', index, re.S).group(0)
    static = {
        key: html.unescape(re.sub(r"<[^>]+>", "", label)).strip()
        for key, label in re.findall(
            r'<button[^>]*data-ctx="([^"]+)"[^>]*>(.*?)</button>', block, re.S)
    }
    defs = re.search(r"export const CONTEXT_DEFS = \[(.*?)\n\];", _read("filter.js"), re.S).group(1)
    owner = {
        key: json.loads(f'"{label}"')
        for key, label in re.findall(
            r"\{\s*key:\s*'([^']+)'\s*,\s*label:\s*'((?:\\.|[^'\\])*)'", defs)
    }
    assert static == owner, f"filter labels drifted from CONTEXT_DEFS: {static} != {owner}"


def test_context_window_buckets_are_gapless_and_include_one_million(tmp_path):
    """Regression: the last bucket used `> 1000000`, so exactly 1,000,000 tokens
    matched no bucket and those models vanished from every context filter."""
    source = _read("filter.js")
    assert "ctx > 1000000" not in source
    assert "ctx >= def.min && (def.max == null || ctx < def.max)" in source
    assert "label: '\\u22651M'" in source
    # The visible buttons are static markup; init rewrites their text from
    # CONTEXT_DEFS so the label cannot disagree with the applied bucket.
    assert "  _renderContextOptions();\n  _renderScoreSegments();" in source

    filter_url = (JS / "filter.js").resolve().as_uri()
    _run_plain_node(tmp_path, _BROWSER_STUB + rf"""
const F = await import({filter_url!r});
const buckets = F.CONTEXT_DEFS.filter(d => d.key !== 'all');
for (const v of [0, 262143, 262144, 999999, 1000000, 1048576]) {{
  const hits = buckets.filter(b => F._matchesContextValue({{ context_window: v }}, b.key));
  assert.equal(hits.length, 1, `${{v}} matched ${{hits.length}} buckets: ${{hits.map(h => h.key)}}`);
}}
assert.equal(F._matchesContextValue({{ context_window: 1000000 }}, 'gte1m'), true);
assert.equal(F._matchesContextValue({{ context_window: 1000000 }}, '262k-1m'), false);
assert.equal(F._matchesContextValue({{ context_window: 999999 }}, '262k-1m'), true);
assert.equal(F._matchesContextValue({{ context_window: 1048576 }}, 'gte1m'), true);
assert.equal(F._matchesContextValue({{}}, 'gte1m'), false, 'missing context must not match');
assert.equal(F._matchesContextValue({{ context_window: 0 }}, 'all'), true);
const gte = buckets.find(b => b.key === 'gte1m');
assert.ok(gte.label.includes('\u22651M'), gte.label);
const labels = Object.fromEntries(
  F.CONTEXT_DEFS.map(d => [d.key, {{ textContent: d.key === 'gte1m' ? '>1M (stale)' : 'stale' }}]),
);
document.querySelector = (sel) => {{
  const m = sel.match(/\[data-ctx="([^"]+)"\]$/);
  return m ? (labels[m[1]] || null) : null;
}};
F._renderContextOptions();
assert.equal(labels.gte1m.textContent, '\u22651M');
assert.equal(labels['262k-1m'].textContent, '262K\u20131M');
assert.equal(labels.all.textContent, 'All');
console.log('context buckets ok');
""")


def test_tooltip_cache_is_lru_and_keeps_hot_ids(tmp_path):
    """Regression: Map insertion order never refreshed on re-registration, so a
    hot id stayed at the front and a burst of one-off `ok-*` ids evicted it."""
    source = _read("tooltips.js")
    assert "_tipHTML.delete(id);" in source
    assert "if (_tipHTML.has(id))" in source

    tips_url = (JS / "tooltips.js").resolve().as_uri()
    _run_plain_node(tmp_path, _BROWSER_STUB + rf"""
const T = await import({tips_url!r});
T.initTooltips();
let seq = 0;
let probeEl = null;
const hover = (id) => {{
  __tip.textContent = '';
  __tip.innerHTML = '';
  probeEl = {{
    id: 'p' + (++seq),
    isConnected: true,
    dataset: {{ tipId: id }},
    closest: (sel) => (sel === '[data-tip], [data-tip-id]' ? probeEl : null),
    getBoundingClientRect: () => ({{ bottom: 0, left: 0, width: 0, height: 0, top: 0 }}),
  }};
  __listeners.mouseover[0]({{ target: probeEl }});
  return __tip.textContent;
}};
T.registerTextTip('hot', 'v0');
for (let i = 0; i < 1999; i++) T.registerTextTip('cold' + i, 'c');
T.registerTextTip('hot', 'v1');          // must move hot to the newest position
T.registerTextTip('cold1999', 'c');      // over the cap: evict the oldest entry
assert.equal(hover('hot'), 'v1', 'hot id was evicted despite being re-registered');
assert.equal(hover('cold0'), '', 'the oldest cold id should have been evicted');
// A long churn of cold ids must not evict the id that keeps being refreshed.
for (let i = 0; i < 2100; i++) {{
  T.registerTextTip('hot', 'h' + i);
  T.registerTextTip('churn' + i, 'x');
}}
assert.equal(hover('hot'), 'h2099', 'hot id did not survive a churn of 2100 cold ids');
console.log('lru ok');
""")


# ── Frame batching keeps every modal payload ─────────────────────────────────
# Regression: `_d.modal` was a last-write-wins slot. Two results for the open
# model inside one frame (a health check and a benchmark) kept only the second,
# so the first history row never reached the table.

_FRAME_STUBS = {
    "state.mjs": "export const state = { charts: {} };\n"
        "export function storageGet(key) {\n  try {\n    const store = globalThis.localStorage;\n    return store ? store.getItem(key) : null;\n  } catch (e) { return null; }\n}\nexport function storageSet(key, value) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.setItem(key, String(value));\n    return true;\n  } catch (e) { return false; }\n}\nexport function storageRemove(key) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.removeItem(key);\n    return true;\n  } catch (e) { return false; }\n}\n",
    "utils.mjs": "export const slug = (s) => String(s);\n",
    "dom.mjs": """
export const updateFleetSummary = () => {};
export const updateProviderCounts = () => {};
export const updateCardDOM = () => {};
export const updateTimeAgoLabels = () => {};
""",
    "help.mjs": "export const updateStatusLegend = () => {};\n",
    "chart.mjs": "export const updateChartForModel = () => {};\n",
    "modal-loader.mjs": """
export const calls = [];
export function updateModalIfNeeded(id, opts = {}) {
  calls.push({ id, ...opts });
  if (opts.record) globalThis.__history.unshift(opts.record.ts_epoch);
}
""",
    "filter.mjs": """
export const applyFilter = () => {};
export const filterActive = () => false;
export const refreshFilterOptions = () => {};
""",
}


def test_frame_applies_every_modal_payload_in_arrival_order(tmp_path):
    """A frame keeps a list of modal payloads, one flush, both rows land."""
    frame = _read("frame.js")
    assert "_d.modal = modal" not in frame
    assert "modals: []" in frame
    assert "_d.modals.push(modal);" in frame
    assert "_d.modals = [];" in frame

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _FRAME_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = frame
    for target in ("state", "utils", "dom", "help", "chart", "modal-loader", "filter"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "frame.mjs").write_text(src, encoding="utf-8")

    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const frames = [];
globalThis.requestAnimationFrame = (cb) => { frames.push(cb); return frames.length; };
globalThis.document = { getElementById: () => null };
globalThis.__history = [];
const F = await import('./frame.mjs');
const M = await import('./stubs/modal-loader.mjs');
const flush = () => frames.shift()();
const records = () => M.calls.filter((c) => c.record).map((c) => c.record.ts_epoch);

F.scheduleUI({ models: ['P::m'], modal: { modelId: 'P::m', record: { ts_epoch: 10 }, testType: 'health' } });
F.scheduleUI({ models: ['P::m'], modal: { modelId: 'P::m', record: { ts_epoch: 11 }, testType: 'benchmark' } });
assert.equal(frames.length, 1, 'two schedules must coalesce into one RAF');
flush();
assert.deepEqual(records(), [10, 11], 'a record in the frame was dropped or reordered');
assert.deepEqual(globalThis.__history, [11, 10], 'both rows must land, newest first');

// The list is cleared per frame: the next result must not replay the old ones.
assert.equal(frames.length, 0);
F.scheduleUI({ modal: { modelId: 'P::m', record: { ts_epoch: 12 }, testType: 'benchmark' } });
assert.equal(frames.length, 1);
flush();
assert.deepEqual(records(), [10, 11, 12], 'the previous frame leaked into the next one');
assert.deepEqual(globalThis.__history, [12, 11, 10]);

// A metadata-only payload (audit/probe refresh) must not overwrite a record
// queued in the same frame, which the old slot did by last-write-wins.
F.scheduleUI({ modal: { modelId: 'P::m', record: { ts_epoch: 13 }, testType: 'benchmark' } });
F.scheduleUI({ modal: { modelId: 'P::m' } });
flush();
assert.deepEqual(records(), [10, 11, 12, 13], 'a refresh payload dropped the queued record');
assert.deepEqual(globalThis.__history, [13, 12, 11, 10]);
console.log('frame modal queue ok');
""")


# ── Live history rows obey the active sort, and sorted views never paginate ──
# Regression: `prependHistoryRecord` always unshifted, so under `-tps` a
# mid-range result jumped to the top while the header still claimed TPS order;
# the sorted view also offered Load more, whose cursor the backend now rejects.

def test_history_prepend_respects_sort_and_dedupes(tmp_path):
    source = _read("modal-history.js")
    rows = _read("history-rows.js")
    assert "function historyRowIdentity(h)" in rows
    assert "return h.row_id != null ? String(h.row_id) : rowIdentity(h);" in rows
    assert "rows.findIndex(r => cmp(r, record) > 0)" in rows
    assert "sameHistoryRow as _sameHistoryRow" in source
    assert "Sorted view shows the latest page" in source

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve) => globalThis.__fetches.push({ url, resolve }));
const tick = () => new Promise((r) => setImmediate(r));
const headers = new Map();
for (const sort of ['time', 'ttft', 'tps', 'stalls', 'p99', 'batch', 'tail']) {
  const ind = { textContent: '' };
  const el = {
    dataset: { sort }, handlers: {},
    addEventListener: (t, h) => { el.handlers[t] = h; },
    setAttribute() {}, removeAttribute() {},
    querySelector: (sel) => (sel === '.sort-ind' ? ind : null),
  };
  headers.set(sort, el);
}
document.querySelectorAll = (sel) => (sel === '#history-grid th[data-sort]' ? [...headers.values()] : []);
const H = await import('./modal-history.mjs');
const R = await import('./stubs/modal-ranges.mjs');
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const params = (f) => new URL(f.url, 'https://example.test').searchParams;
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });
const ts = () => H.getBenchmarkHistory().map((r) => r.ts_epoch);

H.setOpenModelKey('P::m');
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
reply(last(), { has_more: false, history: [
  { ts_epoch: 1005, row_id: 15, tps: 900, success: true },
  { ts_epoch: 1003, row_id: 13, tps: 500, success: true },
  { ts_epoch: 1001, row_id: 11, tps: 100, success: true },
] });
await tick();

headers.get('tps').handlers.click();
assert.equal(params(last()).get('sort'), '-tps');
reply(last(), { has_more: true, history: [
  { ts_epoch: 1005, row_id: 15, tps: 900, success: true },
  { ts_epoch: 1003, row_id: 13, tps: 500, success: true },
  { ts_epoch: 1001, row_id: 11, tps: 100, success: true },
] });
await tick();

// (1) A mid-range live row lands in TPS order, not at the top.
const fetched = globalThis.__fetches.length;
H.prependHistoryRecord({ ts_epoch: 1004, row_id: 14, tps: 700, success: true }, false, 150);
assert.deepEqual(ts(), [1005, 1004, 1003, 1001], 'a mid-range row was unshifted to the top');
assert.equal(globalThis.__fetches.length, fetched, 'placing a row by the active sort must not refetch');

// (2) A sorted view offers no cursor and says why.
assert.ok(!H._loadMoreHTML('tr').includes('Load more'), 'Load more is offered under a non-time sort');
assert.ok(H._loadMoreHTML('tr').includes('Sorted view shows the latest page'), 'the hidden control has no explanation');
H._loadMoreHistory();
assert.equal(globalThis.__fetches.length, fetched, 'a non-time sort sent a cursor');

// (3) Duplicate (ts_epoch, row_id) is not inserted again.
H.prependHistoryRecord({ ts_epoch: 1004, row_id: 14, tps: 700, success: true }, false, 150);
assert.deepEqual(ts(), [1005, 1004, 1003, 1001], 'duplicate (ts, row_id) inserted twice');

// A row without row_id has its own measurement identity: it is not silently
// merged into a different row that happens to share ts_epoch. Repeating the
// same measurement identity (including a different tps on the same timestamp)
// still dedupes, because `_rowIdentity` is the one identity rule.
H.prependHistoryRecord({ ts_epoch: 1003, tps: 500, success: true }, false, 150);
assert.deepEqual(ts(), [1005, 1004, 1003, 1003, 1001], 'a distinct row identity was dropped');
H.prependHistoryRecord({ ts_epoch: 1003, tps: 500, success: true }, false, 150);
assert.deepEqual(ts(), [1005, 1004, 1003, 1003, 1001], 'the same measurement identity inserted twice');
H.prependHistoryRecord({ ts_epoch: 1003, tps: 501, success: true }, false, 150);
assert.deepEqual(ts(), [1005, 1004, 1003, 1003, 1001], 'the measurement identity was not used for dedupe');

// A row without the TPS column is placed by the server's NULL-last policy: a
// refetch of the 200-row sorted page cannot be relied on to contain it.
const beforeInsert = globalThis.__fetches.length;
H.prependHistoryRecord({ ts_epoch: 1006, success: false }, false, 150);
assert.equal(globalThis.__fetches.length, beforeInsert, 'a NULL row guessed a refetch');
assert.deepEqual(ts(), [1005, 1004, 1003, 1003, 1001, 1006],
  'the NULL-TPS row was not placed last: ' + JSON.stringify(ts()));

// Switching back to a time sort restores Load more and the composite cursor.
headers.get('time').handlers.click();
assert.equal(params(last()).get('sort'), '-time');
reply(last(), { has_more: true, history: [
  { ts_epoch: 1005, row_id: 15, success: true },
  { ts_epoch: 1004, row_id: 14, success: true },
] });
await tick();
assert.ok(H._loadMoreHTML('tr').includes('Load more'), 'time sort did not restore pagination');
H._loadMoreHistory();
const more = last();
assert.equal(params(more).get('before'), '1004');
assert.equal(params(more).get('before_id'), '14');
reply(more, { has_more: false, history: [] });
await tick();
console.log('history prepend + sort cursor ok');
""")


# ── Date-range trigger is a toggle; the modal recovers a missing chart ───────
# Regression: opening the picker always closed first, so a second trigger
# click closed and re-opened in one event (aria-expanded true→false→true) and
# dropped a half-made selection. A click on the trigger's own SVG counted as
# outside, closing the popover it had just opened.

def test_date_range_trigger_toggles_and_never_reopens_in_one_click(tmp_path):
    picker = _read("datepicker.js")
    modal = _read("modal.js")
    assert "export function toggleDatePicker(options)" in picker
    assert "if (_popover && _trigger === options?.anchor) {" in picker
    assert "typeof trigger.contains === 'function' && trigger.contains(target)" in picker
    assert "_togglePicker(btn, dataStartEpoch, 'history', initialHistRange)" in modal
    assert "_togglePicker(btn, dataStartEpoch, 'chart', rangeKey)" in modal
    assert "toggleDatePicker({" in modal
    assert "openDatePicker(" not in modal, "the modal must not bypass the toggle owner"
    # The Apply callback writes through the range owner; the split's import list
    # must carry it, or the live click throws ReferenceError.
    ranges_imports = re.search(r"import \{([^}]*)\} from './modal-ranges.js'", modal, re.S).group(1)
    assert "_applyCustomRange" in ranges_imports

    _write_ranges_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const makeClassList = () => {
  const s = new Set();
  return { add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c), toggle: (c, on) => (on ? s.add(c) : s.delete(c)) };
};
const makeEl = () => {
  const attributes = {};
  const el = {
    className: '', innerHTML: '', isConnected: true, offsetHeight: 0, focused: false,
    dataset: {}, style: {}, classList: makeClassList(), attributes,
    setAttribute: (k, v) => { attributes[k] = String(v); },
    getAttribute: (k) => (k in attributes ? attributes[k] : null),
    removeAttribute: (k) => { delete attributes[k]; },
    addEventListener() {}, removeEventListener() {},
    appendChild(child) { child.isConnected = true; },
    querySelector: () => null,
    querySelectorAll: () => [],
    contains: () => false,
    getBoundingClientRect: () => ({ top: 0, left: 0, width: 120, height: 24, bottom: 24 }),
    focus() { this.focused = true; },
    remove() { this.isConnected = false; },
  };
  return el;
};
const listeners = {};
globalThis.document = {
  createElement: () => makeEl(),
  body: { appendChild() {} },
  addEventListener: (t, h) => { (listeners[t] ||= []).push(h); },
  removeEventListener: (t, h) => {
    const a = listeners[t] || [];
    const i = a.indexOf(h);
    if (i >= 0) a.splice(i, 1);
  },
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  activeElement: null,
};
globalThis.window = { innerWidth: 1280, innerHeight: 900 };
globalThis.__fetchChartData = () => Promise.resolve({ buckets: [] });

const D = await import('./datepicker.mjs');
const trigger = makeEl();
const child = makeEl();          // the trigger's own SVG <rect>
const inside = makeEl();
const outside = makeEl();
trigger.contains = (t) => t === child;
const opts = (anchor) => ({ anchor, initial: {}, onApply() {} });

// First click opens; aria-expanded tracks it.
D.toggleDatePicker(opts(trigger));
assert.equal(D.isDatePickerOpen(), true, 'the first trigger click did not open');
assert.equal(trigger.attributes['aria-expanded'], 'true');
assert.equal(trigger.attributes['aria-haspopup'], 'dialog');
const pop = D.getDatePickerElement();
assert.ok(pop, 'no popover was created');

// A click on the trigger subtree is inside; a real outside click closes.
assert.equal(D._dateRangeOutsideClickCloses(pop, child, trigger), false, 'the trigger SVG counted as outside');
assert.equal(D._dateRangeOutsideClickCloses(pop, outside, trigger), true);
pop.contains = (t) => t === inside;
await new Promise((r) => setTimeout(r, 0));
assert.equal(listeners.click.length, 1, 'the persistent outside-click listener was not armed');
listeners.click[0]({ target: child });
assert.equal(D.isDatePickerOpen(), true, 'a trigger-subtree click closed the popover');
listeners.click[0]({ target: outside });
assert.equal(D.isDatePickerOpen(), false, 'an outside click did not close it');
assert.equal(trigger.attributes['aria-expanded'], 'false', 'aria-expanded did not follow the close');

// A second trigger click closes instead of closing and re-opening.
trigger.focused = false;
D.toggleDatePicker(opts(trigger));
assert.equal(D.isDatePickerOpen(), true);
D.toggleDatePicker(opts(trigger));
assert.equal(D.isDatePickerOpen(), false, 'the trigger click re-opened the popover');
assert.equal(trigger.attributes['aria-expanded'], 'false');
assert.equal(trigger.focused, true, 'focus did not return to the trigger');

// Escape closes only the popover and stops before the modal's handler.
let stopped = false;
D.toggleDatePicker(opts(trigger));
D._datePickerEscHandler({ key: 'Escape', stopPropagation: () => { stopped = true; } });
assert.equal(D.isDatePickerOpen(), false);
assert.equal(trigger.attributes['aria-expanded'], 'false');
assert.equal(stopped, true, 'Escape would also close the whole modal');
assert.equal(trigger.attributes['aria-expanded'], 'false');

// A different trigger switches the popover rather than only closing it.
const other = makeEl();
D.toggleDatePicker(opts(other));
assert.equal(D.isDatePickerOpen(), true, 'a second trigger did not switch the popover');
assert.equal(other.attributes['aria-expanded'], 'true');
D.closeDatePicker();
assert.equal(other.attributes['aria-expanded'], 'false');
console.log('date range toggle ok');
""")


def test_modal_chart_reinitializes_once_the_loader_is_ready():
    """Regression: a fetch resolving before the date adapter left no chart.

    The replay moved into `initChart` (one pending request per canvas), so the
    modal no longer keeps a second, view-blind retry that only read
    `_modalBuckets` and could never build the health view.
    """
    chart = _read("chart.js")
    assert "_pendingBuilds" in chart
    assert "_loadChartJS().then" in chart
    assert ("_pendingBuilds.set(canvasId, {\n"
            "      canvasId, buckets, full, view, modelId, size,\n"
            "      gen: _canvasGen.get(canvasId) || 0,\n"
            "    });") in chart
    assert "promise.then(() => {" in chart and "_flushPendingBuilds();" in chart
    assert "promise.then(_flushPendingBuilds" not in chart, (
        "the replay must run after _vendorReady (both vendor scripts), not on the bare promise"
    )
    modal = _read("modal.js")
    assert "if (!state.charts['modal-chart'] && _modalBuckets.length > 1)" not in modal, (
        "modal.js still owns a second loader-ready replay"
    )
    assert "initChart('modal-chart', _modalBuckets, true, view, '', false);" not in modal
    # Dead import the linker flagged: the modal logs through the modules it
    # calls, not directly. (_applyCustomRange is now live: the date picker's
    # Apply callback owns that write.)
    assert "logError" not in modal


# ── Provider rebuild: charts, deferred sections, and registry pruning ───────
# Regression: `buildProviderSections()` destroyed every chart (including the open
# modal's `_full` chart and cleared the map), never re-armed the provider
# observer it had just disconnected (a provider added by a config reload kept its
# skeleton cards forever), wrote deferred cards into a container captured before
# its await, and left removed models in `state.metrics`/`_modelCaps`.

_DOM_STUBS = {
    "state.mjs": """
export const state = {
  models: [], metrics: {}, _modelMap: {}, providerOrder: [], providerSummaries: {},
  _serverProviderSummaries: new Set(),
  providerUrls: {}, providerLogos: {}, providerTitles: {},
  fetchedProviders: new Set(), _providerDataAt: {}, _modelCaps: null,
  charts: {}, timeRanges: [], timeRangeDefaults: {}, colorThresholds: {},
  statusLabels: {
    online: 'Online', degraded: 'Degraded', error: 'Offline', unknown: 'Not tested yet',
  },
  metricLabels: {
    ttft: 'TTFT', tps: 'TPS', raw_p99_itl_ms: 'P99 ITL (raw)',
    uptime: 'Uptime', stall_count: 'Stalls', chunk_token_ratio: 'Batching',
    effective_itl_tail_ratio: 'Tail ratio (eff.)', network_jitter_ms: 'Net jitter',
    consistency_score: 'Consistency', speed_score: 'Speed', reliability: 'Reliability',
  },
  healthInterval: 60, healthEnabled: true, benchmarkInterval: 3600,
  auditEnabled: false, auditInterval: 21600,
  _registryRequestSeq: 0, _registryAppliedSeq: 0,
  _capsRequestSeq: 0, _capsAppliedSeq: 0,
};
export const LS = { COLLAPSED: 'mw_collapsed' };
export function recalcCounts() {}
// The archive projection has its own executable harness (the real state.js);
// these DOM contracts never archive, so they only need the import to resolve.
export function applyArchivedProjection() { return []; }
export function reconcileArchivedSummaries() { return []; }
export function adoptRegistryArchives() { return []; }
export function setMetrics(metrics) {
  for (const [k, v] of Object.entries(metrics || {})) state.metrics[k] = v;
}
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
export const plainText = (v) => String(v ?? '').replace(/<[^>]+>/g, ' ').replace(/\\s+/g, ' ').trim();
export const topModalDialog = () => null;
export const isLargeTextRoot = () => false;
export const logError = () => {};
export const logDebug = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const chevronSVG = () => '';
export const setHTML = (el, html) => { if (el && el.innerHTML !== html) el.innerHTML = html; };
export const setClass = (el, cls) => { if (el && el.className !== cls) el.className = cls; };
export const setText = (el, v) => { if (el && el.textContent !== (v ?? '')) el.textContent = v ?? ''; };
// The archived-badge wording owner is production text (written as
// utils-real.mjs below), never a stub copy that could drift.
export { archivedHistoryLine, archivedTip, fmtSeconds, withPreservedFocus, isRendered, focusIfRendered } from '../utils-real.mjs';
""",
    "format.mjs": """
import { state } from './state.mjs';
const s = (v) => String(v ?? '');
// The empty-chart wording owner is production text (written as
// format-real.mjs below), never a stub copy that could drift.
export { emptyChartText, REGISTRY_COPY, tierWord } from './format-real.mjs';
export const metricLabel = (m) => state.metricLabels?.[m] || m;
export const tpsColor = () => ''; export const ttftColor = () => '';
export const uptimeColor = () => ''; export const p99ItlColor = () => '';
export const scoreColor = () => ''; export const trendArrow = () => '';
export const trendColor = () => ''; export const trendDelta = () => '';
export const fmtTps = s; export const fmtScore = s; export const fmtScoreValue = s; export const fmtTTFT = s;
export const fmtUptime = s; export const fmtSeconds = s; export const fmtMsCompact = s;
export const fmtLatency = s; export const fmtLatencyCompact = s; export const fmtNum = s;
export const timeAgo = () => ''; export const fmtContext = s; export const fmtCritical = (m, v, t) => t;
export const STATUS_TEXT = { online: '', degraded: '', error: '', testing: '', unknown: '' };
export const degradedDescHTML = () => ''; export const recordErrorText = () => '';
export const freshnessTextCls = () => ''; export const fmtEventTime = () => '';
export const fmtSince = () => ''; export const metricCellHTML = (o) => '<span data-metric-label="' + (o.label || '') + '">' + (o.valueHTML || '') + '</span>';
export const syncMetricCell = () => {};
export const STATUS_DOT = { online: 'bg-status-online', degraded: 'bg-status-degraded', error: 'bg-status-error', testing: 'bg-status-testing', unknown: 'bg-text-faint' };
""",
    "help.mjs": "export const updateStatusLegend = () => {};\n",
    "chart.mjs": """
export const events = [];
export const observeChart = (id, model) => events.push({ type: 'observe', id, model });
export const unobserveChartsInContainer = () => {};
export const initPendingChartsInContainer = () => {};
export const disconnectLazyChartObserver = () => {};
export const CARD_VIEWS = [];
export const getCardView = () => 'speed';
export const switchCardView = () => {};
export const _fetchMetaClear = () => {};
export const chartPhHTML = () => '';
export const releaseCardChart = (id, html) => events.push({ type: 'release', id, html });
""",
    "api.mjs": """
export const calls = { metrics: [], info: 0 };
export const REGISTRY_FAILED = Object.freeze({ ok: false, unchanged: false, providers: null });
export function fetchProviderMetrics(names) {
  return new Promise((resolve) => calls.metrics.push({ names, resolve }));
}
export function fetchModelInfoCapabilities() { calls.info++; return Promise.resolve(globalThis.__caps ?? null); }
// The request-shape owner is production code; a stub copy would let the lazy
// render pass the wrong scope and still pass every assertion here.
export { requestedMetricsScope } from '../api-real.mjs';
// The registry answer is data for the test: the harness decides failed/304/body.
export function fetchProviders(...a) {
  return globalThis.__fetchProviders
    ? globalThis.__fetchProviders(...a)
    : Promise.resolve({ ok: false, unchanged: false, providers: null });
}
""",
    "tooltips.mjs": """
export const tips = new Map();
export const registerTip = (id, html) => { tips.set(id, html); };
export const registerTextTip = () => {};
""",
    "filter.mjs": """
export const applyFilter = () => { globalThis.__applyFilterCalls = (globalThis.__applyFilterCalls || 0) + 1; };
export const invalidateFilterCache = () => {};
""",
}


def _write_shadow_modules(tmp_path, stubs) -> None:
    """Production modules whose user-visible wording must be the real text.

    The archived-badge tooltip (`utils.archivedTip`) and the empty-chart wording
    (`format.emptyChartText`) are owned by their production modules; a stub copy
    would let an assertion pass while the page prints different words.
    """
    (tmp_path / "utils-real.mjs").write_text(_read("utils.js"), encoding="utf-8")
    real_state = _read("state.js").replace("'./utils.js'", "'./utils-real.mjs'")
    (tmp_path / "state-real.mjs").write_text(real_state, encoding="utf-8")
    # The metrics-request scope is production code too: it decides whether a
    # provider summary may be pruned, so the DOM harness must execute it.
    real_api = _read("api.js").replace("'./state.js'", "'./state-real.mjs'") \
                              .replace("'./utils.js'", "'./utils-real.mjs'")
    (tmp_path / "api-real.mjs").write_text(real_api, encoding="utf-8")
    write_real_module("format", stubs / "format-real.mjs", redirects={
        "./state.js": "./state.mjs", "./utils.js": "./utils.mjs",
    })


def _write_dom_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _DOM_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    _write_shadow_modules(tmp_path, stubs)
    # status.js is a real presentation module (no DOM); it reads the server
    # vocabulary from state and the CSS classes from format, so it runs against
    # the same stubs the DOM module sees.
    write_real_module("status", tmp_path / "status.mjs", redirects={
        "./state.js": "./stubs/state.mjs", "./format.js": "./stubs/format.mjs",
    })
    src = _read("dom.js")
    for target in ("state", "utils", "format", "help", "chart", "api", "tooltips", "filter"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    src = src.replace("'./status.js'", "'./status.mjs'")
    (tmp_path / "dom.mjs").write_text(src, encoding="utf-8")


_DOM_PRELUDE = r"""
import assert from 'node:assert/strict';
const tick = () => new Promise((r) => setImmediate(r));
const makeClassList = () => {
  const s = new Set();
  return { add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c), toggle() {} };
};
const makeEl = (extra = {}) => ({
  className: '', innerHTML: '', isConnected: true, dataset: {}, style: {},
  classList: makeClassList(),
  setAttribute() {}, removeAttribute() {}, addEventListener() {}, remove() { this.isConnected = false; },
  querySelector: () => null, querySelectorAll: () => [], contains: () => false, closest: () => null,
  getBoundingClientRect: () => ({ top: 0, left: 0, width: 0, height: 0, bottom: 0 }),
  ...extra,
});
const makeContent = (id) => {
  const grid = makeEl({ dataset: {} });
  return makeEl({ id, querySelector: (sel) => (sel === '.grid' ? grid : null), _grid: grid });
};
const makeSection = (slugId, content) => makeEl({
  dataset: { providerSlug: slugId },
  closest(sel) { return sel === '.provider-section' ? this : null; },
  querySelector: (sel) => (sel === '.provider-content' ? content : null),
});
const byId = new Map();
let sections = [];
const observers = [];
globalThis.__sections = (list) => { sections = list; };
globalThis.__observers = observers;
globalThis.__byId = byId;
globalThis.IntersectionObserver = class {
  constructor(cb, opts) { this.cb = cb; this.opts = opts; this.observed = []; observers.push(this); }
  observe(el) { this.observed.push(el); }
  unobserve(el) { this.observed = this.observed.filter((x) => x !== el); }
  disconnect() { this.observed = []; }
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.window = { innerWidth: 1280, addEventListener() {}, removeEventListener() {} };
globalThis.document = {
  getElementById: (id) => byId.get(id) ?? null,
  querySelectorAll: (sel) => (sel === '.provider-section' ? sections : []),
  querySelector: () => null,
  createElement: () => makeEl(),
  addEventListener() {}, removeEventListener() {},
  body: { appendChild() {} },
  documentElement: { classList: makeClassList(), style: { setProperty() {} } },
  head: { appendChild() {} },
};
globalThis.__makeEl = makeEl;
globalThis.__makeContent = makeContent;
globalThis.__makeSection = makeSection;
"""


def _write_card_metric_harness(tmp_path) -> None:
    """The DOM harness with the real format.js (production tile markup/formatting).

    `_renderCardMetric` rewrites the value node and `_cardDescription` builds the
    accessible sentence; both must be the shipped functions, not a stub that
    could keep a stale behaviour looking correct.
    """
    _write_dom_harness(tmp_path)
    fmt = _read("format.js")
    fmt = fmt.replace("'./state.js'", "'./state.mjs'")
    fmt = fmt.replace("'./utils.js'", "'./utils.mjs'")
    (tmp_path / "stubs" / "format.mjs").write_text(fmt, encoding="utf-8")


def test_a_server_provider_summary_is_never_recomputed_from_the_registry(tmp_path):
    """F12-3b: the poll's own counts lost to a stale cached registry.

    `recalcCounts` recomputed every provider summary from `state.models`, so a
    page whose `/api/providers` failed (it keeps the cached registry) overwrote
    the counts the server had just sent: the header said `total: 2` immediately
    after the body said 1, and the retired model counted as online. A summary
    the payload carries is server-owned; only a provider the server omitted (an
    all-archived provider) is derived. Membership still changes only through a
    successful registry apply, which is what removes the retired card.
    """
    _write_card_metric_harness(tmp_path)
    real_state = _read("state.js").replace("'./utils.js'", "'../utils-real.mjs'")
    (tmp_path / "stubs" / "state.mjs").write_text(real_state, encoding="utf-8")
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');

// A stale cached registry: P::retired was removed from the config since.
const cached = { P: { api_url: 'https://p.test', models: [
  { id: 'P::live', provider: 'P', model_id: 'live', name: 'live' },
  { id: 'P::retired', provider: 'P', model_id: 'retired', name: 'retired' },
] } };
D.applyProvidersData(cached);
S.setMetrics({ providers: { P: { counts: { online: 2, degraded: 0, error: 0, testing: 0 }, total: 2 } },
  'P::live': { status: 'online', last_benchmark_epoch: 1000 },
  'P::retired': { status: 'online', last_benchmark_epoch: 1000 } });
assert.equal(S.state.providerSummaries.P.total, 2);

// Three polls: the body now describes only P::live and carries total 1.
for (let i = 0; i < 3; i++) {
  S.setMetrics({ providers: { P: { counts: { online: 1, degraded: 0, error: 0, testing: 0 }, total: 1 } },
    'P::live': { status: 'online', last_benchmark_epoch: 1001 + i } });
}
assert.equal(S.state.providerSummaries.P.total, 1,
  'the stale registry recomputed the summary the server sent');
assert.deepEqual(S.state.providerSummaries.P.counts, { online: 1, degraded: 0, error: 0, testing: 0 },
  'the header counts contradict the payload the page received');
// Membership is not the poll's to change: P::retired stays until the registry
// answers (a poll carries no such authority).
assert.equal('P::retired' in S.state.metrics, true, 'a metrics poll pruned registry membership');

// The retry lands a successful registry: now the retired model goes. The
// provider still exists, so its server-sent summary (and its ownership fact)
// still applies.
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [
  { id: 'P::live', provider: 'P', model_id: 'live', name: 'live' },
] } });
assert.equal('P::retired' in S.state.metrics, false, 'a removed model kept its metrics entry');
assert.equal(S.state._serverProviderSummaries.has('P'), true,
  'the ownership fact was dropped while its summary still applies');

// A provider the server omits (all models archived) is derived, not frozen:
// that is the one summary recalcCounts still owns. It also releases the
// ownership fact, because the next payload will not carry that provider.
S.state.models[0].archived = true;
S.recalcCounts();
assert.equal(S.state.providerSummaries.P.total, 0, 'an all-archived provider kept a live total');
assert.deepEqual(S.state.providerSummaries.P.counts, { online: 0, degraded: 0, error: 0, testing: 0 });
assert.equal(S.state._serverProviderSummaries.has('P'), false,
  'an all-archived provider kept claiming a server-sent summary');

// A registry that no longer has the provider drops the summary with it.
D.applyProvidersData({});
assert.equal('P' in S.state.providerSummaries, false, 'a removed provider kept its summary');
console.log('server provider summary ownership ok');
""")


def test_a_stale_poll_cannot_rewrite_a_newer_provider_header(tmp_path):
    """F1: the provider summaries were merged before entries were ordered.

    `setMetrics` did `Object.assign(state.providerSummaries, ps)` first, then
    classified model entries as stale. A late partial poll therefore restored
    the older per-provider counts/total behind newer cards: live proof showed
    an Aster header flip to "1 online, 1 degraded" while the card was Offline
    and the fleet said otherwise. The summaries are one envelope-wide fact and
    are accepted only under the same server watermark as the entries.
    """
    _write_card_metric_harness(tmp_path)
    real_state = _read("state.js").replace("'./utils.js'", "'../utils-real.mjs'")
    (tmp_path / "stubs" / "state.mjs").write_text(real_state, encoding="utf-8")
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });
const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
const b = { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' };
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [a, b] } });

// The newest server answer: the header and the cards agree.
S.setMetrics({ _snapshot_ts: 200,
  providers: { P: { counts: counts({ online: 1, degraded: 1 }), total: 2,
                    scores: { consistency: 70 } } },
  'P::a': { status: 'online', last_benchmark_epoch: 150 },
  'P::b': { status: 'degraded', last_benchmark_epoch: 150 } });
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1, degraded: 1 }));

// An older poll arrives late, carrying pre-result counts.
S.setMetrics({ _snapshot_ts: 100,
  providers: { P: { counts: counts({ online: 2 }), total: 2,
                    scores: { consistency: 40 } } },
  'P::a': { status: 'online', last_benchmark_epoch: 100 },
  'P::b': { status: 'online', last_benchmark_epoch: 100 } });
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ online: 1, degraded: 1 }),
  'a stale poll restored the older provider header');
assert.equal(S.state.providerSummaries.P.total, 2, 'a stale poll rewrote the provider total');
assert.deepEqual(S.state.providerSummaries.P.scores, { consistency: 70 },
  'a stale poll restored older provider score medians');
assert.equal(S.state.metrics['P::b'].status, 'degraded',
  'a stale poll rewrote the card status the header counts');
assert.deepEqual(S.state._counts, counts({ online: 1, degraded: 1 }),
  'the fleet and the provider header now disagree');
console.log('stale provider header rejected ok');
""")


def test_a_cleared_health_error_stops_printing_on_the_card(tmp_path):
    """F12-1 (reader half): the card/modal sentence is the string's only reader.

    The merge fix lives in state.js; this runs the real `dom.js::_statusMessage`
    over the real `setMetrics` to prove the sentence the user reads changes with
    the snapshot, instead of reporting a health failure the server no longer has
    (with that failed check's timestamp).
    """
    _write_card_metric_harness(tmp_path)
    real_state = _read("state.js").replace("'./utils.js'", "'../utils-real.mjs'")
    (tmp_path / "stubs" / "state.mjs").write_text(real_state, encoding="utf-8")
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const iso = (e) => new Date(e * 1000).toISOString();
S.state.metrics = {};
S.state.models = [{ id: 'P::m', provider: 'P', model_id: 'm', name: 'M' }];
S.state._modelMap = { 'P::m': S.state.models[0] };
const lt = { success: true, degraded: true, timestamp: iso(1000), tps: 5 };
S.setMetrics({ 'P::m': {
  status: 'error', health_error: 'Connection timed out',
  health_ts_epoch: 2000, health_success: false, last_benchmark_epoch: 1000, last_test: lt,
} });
let m = S.state.metrics['P::m'];
assert.equal(D._healthErrorIfNewer(m, m.last_test), 'Connection timed out');
assert.match(D._statusMessage(m, m.last_test), /Connection timed out/);

// The next health check succeeds: the server omits health_error entirely.
S.setMetrics({ 'P::m': {
  status: 'degraded', health_ts_epoch: 2100, health_success: true,
  last_benchmark_epoch: 1000, last_test: lt,
} });
m = S.state.metrics['P::m'];
assert.equal(D._healthErrorIfNewer(m, m.last_test), undefined,
  'the card still reports a health failure the server cleared');
assert.doesNotMatch(D._statusMessage(m, m.last_test), /Connection timed out/,
  'the status sentence still prints the cleared health error');
assert.equal(D._eventTimestamp(m, m.last_test), lt.timestamp,
  'the card kept the cleared health check\'s event time');
console.log('cleared health error leaves the card');
""")


def test_missing_card_metrics_keep_four_tiles_and_one_description(tmp_path):
    """D1/D6: a missing value must not collapse the row; facts live once.

    Pre-fix `updateCardDOM` hid every tile wrapper whose value was null, so the
    first poll turned the four em dashes into no row at all (measured 41 px ->
    0 px in Chromium). The design's rule is the opposite: the card keeps four
    tiles, prints `—`, and the model-name button's description is the single
    carrier of the readings (the visual row is aria-hidden).
    """
    dom = _read("dom.js")
    assert "wrapper.classList.add('hidden')" not in dom, (
        "the update path still collapses a tile whose value is missing"
    )
    assert "const ttftVal = _latestTTFT(data, lt, isE);" in dom, (
        "first render and update disagree on the TTFT source"
    )

    _write_card_metric_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');

const entry = { id: 'P::m', provider: 'P', model_id: 'm', name: 'M' };
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [entry] } });
S.state.metrics = { 'P::m': { status: 'unknown', last_test: {}, uptime_pct: null } };
S.state.providerSummaries = { P: { counts: { online: 0, degraded: 0, error: 0, testing: 0 }, total: 1 } };
S.state.fetchedProviders = new Set(['P']);
S.state._providerDataAt = { P: 1 };

const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);
const card = globalThis.__makeEl();
globalThis.__byId.set('card-P__m', card);
D.buildProviderSections();
const html = container.innerHTML;

// First render: four tiles, each an explicit em dash, all decorative.
const tile = (m) => (html.split(`id="${m}-P__m"`)[1] || '').match(/>([^<]*)</);
for (const m of ['ttft', 'tps', 'p99', 'up']) {
  assert.ok(tile(m), m + ' tile missing from first render');
  assert.equal(tile(m)[1], '&mdash;', m + ' did not paint an em dash');
}
assert.match(html, /class="card-stats grid grid-cols-4 gap-2 text-center" aria-hidden="true"/,
  'the visual tile row is not hidden from the accessibility tree');
const desc = (html.match(/id="card-desc-P__m"[^>]*>([^<]*)</) || [])[1] || '';
for (const label of ['TTFT', 'TPS', 'P99 ITL (raw)', 'Uptime']) {
  assert.ok(desc.includes(label + ' not measured'), 'description lost ' + label + ': ' + desc);
}

// The update path must agree with the first render: no wrapper is hidden.
const ids = ['ttft-P__m', 'tps-P__m', 'p99-P__m', 'up-P__m'];
const labels = { 'ttft-P__m': 'ttft', 'tps-P__m': 'tps', 'p99-P__m': 'raw_p99_itl_ms', 'up-P__m': 'uptime' };
const wrappers = {}; const values = {}; const labelEls = {};
for (const id of ids) {
  const wrapper = globalThis.__makeEl();
  labelEls[id] = { textContent: labels[id] };
  const cell = globalThis.__makeEl({
    querySelector: (sel) => (sel === '.tip-label' ? labelEls[id] : null),
  });
  const value = globalThis.__makeEl({
    parentElement: cell,
    closest: (sel) => (sel === '[data-tip]' ? cell : null),
    insertAdjacentHTML() {},
  });
  wrappers[id] = wrapper; values[id] = value;
  globalThis.__byId.set(id, value);
}
globalThis.__byId.set('badges-P__m', globalThis.__makeEl());
globalThis.__byId.set('scores-P__m', globalThis.__makeEl());
const descEl = globalThis.__makeEl();
globalThis.__byId.set('card-desc-P__m', descEl);
globalThis.__byId.set('testing-label-P__m', globalThis.__makeEl());
D.updateCardDOM('P::m');
for (const id of ids) {
  assert.equal(wrappers[id].classList.contains('hidden'), false, id + ' wrapper was hidden');
  assert.ok(values[id].innerHTML.includes('&mdash;'), id + ' lost its em dash: ' + values[id].innerHTML);
  assert.ok(values[id].className.includes('text-text-faint'), id + ' lost the missing-value class');
}
assert.match(descEl.textContent, /TTFT not measured/);

// A measured card carries the same four facts once, with tiers and units.
S.state.metrics['P::m'] = {
  status: 'online', uptime_pct: 99.5,
  last_test: { tps: 45.2, ttft_ms: 234, raw_p99_itl_ms: 33.3 },
};
D.updateCardDOM('P::m');
for (const fact of ['TTFT 234', 'TPS 45.2', 'P99 ITL (raw) 33.3', 'Uptime 99.5']) {
  assert.ok(descEl.textContent.includes(fact), 'description lost ' + fact + ': ' + descEl.textContent);
}

// A config answer that arrives after first paint must relabel the baked tiles:
// the cold-start retry repaints through updateCardDOM, and the P99 tile used to
// keep its raw key (the others only looked right because CSS uppercases them).
const baseLabels = S.state.metricLabels;
S.state.metricLabels = {
  ttft: 'Time to first token', tps: 'Tokens/s',
  raw_p99_itl_ms: 'P99 ITL (raw)', uptime: 'Uptime',
};
D.updateCardDOM('P::m');
assert.equal(labelEls['p99-P__m'].textContent, 'P99 ITL (raw)',
  'the P99 tile kept its raw key after config arrived');
assert.equal(labelEls['ttft-P__m'].textContent, 'Time to first token',
  'the TTFT tile kept its pre-config label');
assert.ok(descEl.textContent.includes('P99 ITL (raw) 33.3'),
  'the description and the tile label disagree');
S.state.metricLabels = baseLabels;

// R2-4-05: the TTFT tile is the NEWER of the last benchmark and the last health
// check (`_latestTTFT`), so the help copy must not say every card reading is
// benchmark-sourced. Assert the rule, not the sentence: the tile shows the
// health value, and the copy names the TTFT source and the newer-of rule.
S.state.metrics['P::m'] = {
  status: 'online', uptime_pct: 99.5,
  last_benchmark_epoch: 1000, health_ts_epoch: 2000,
  last_test: { tps: 45.2, ttft_ms: 555.5, raw_p99_itl_ms: 33.3 },
  health_ttft_ms: 111.1, health_success: true,
};
D.updateCardDOM('P::m');
assert.ok(descEl.textContent.includes('TTFT 111.1'),
  'the newer health TTFT is not the card reading: ' + descEl.textContent);
assert.ok(!descEl.textContent.includes('555.5'),
  'a stale benchmark TTFT outlived the newer health reading: ' + descEl.textContent);
const HELP = (await import('./utils-real.mjs')).HELP;
const onlineCopy = HELP.online.replace(/<[^>]+>/g, ' ');
assert.match(onlineCopy, /TTFT/, 'the online help does not name the TTFT tile: ' + onlineCopy);
assert.match(onlineCopy, /health/i, 'the online help does not name the health source: ' + onlineCopy);
assert.doesNotMatch(onlineCopy, /readings come from benchmark runs/,
  'the online help still claims every reading is benchmark-sourced: ' + onlineCopy);
console.log('card tiles/description ok');
""")


def test_fleet_summary_tells_the_truth_about_an_empty_registry_and_no_results(tmp_path):
    """D2/D11: "No models configured" with a full registry, and a chatty live region.

    `countByStatus` counts only online/degraded/error/testing, so a registry of
    never-tested models produced an empty sentence and the header blamed the
    YAML while every card was on screen. The same element is a polite live
    region, so an identical sentence must not be rewritten on every poll.
    """
    dom = _read("dom.js")
    summary = re.search(r"export function updateFleetSummary\(\) \{(.*?)\n\}", dom, re.S).group(1)
    assert "setHTML(el," in summary, "the live region is still rewritten with raw innerHTML"
    assert "el.innerHTML =" not in summary
    assert "const live = models.length - archived" in summary
    assert "REGISTRY_COPY.noResults(live)" in summary

    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');

let writes = 0;
const el = globalThis.__makeEl({ attrs: {} });
el.setAttribute = (k, v) => { el.attrs[k] = v; };
let html = '';
Object.defineProperty(el, 'innerHTML', {
  get: () => html,
  set: (v) => { writes += 1; html = v; },
});
globalThis.__byId.set('fleet-summary', el);
const visible = () => html.replace(/<[^>]+>/g, '').trim();

S.state.models = [{ id: 'P::a', provider: 'P' }, { id: 'P::b', provider: 'P' }];
S.state._counts = { online: 0, degraded: 0, error: 0, testing: 0 };
D.updateFleetSummary();
assert.ok(!/No models configured/.test(visible()), 'a configured registry was reported as empty: ' + visible());
assert.equal(visible(), '2 models \u00b7 no results yet');
assert.equal(el.attrs['aria-label'], visible(), 'visible text and accessible name disagree');
D.updateFleetSummary();
assert.equal(writes, 1, 'an unchanged sentence rewrote the live region');

// S5-4 (round 30): a mixed registry keeps the no-results sentence and names
// the archived set. The old `[base, suffix]` build returned only "1 archived";
// the 2 live, never-tested models disappeared from both visible and AX text.
S.state.models = [
  { id: 'P::a', provider: 'P' }, { id: 'P::b', provider: 'P' },
  { id: 'P::z', provider: 'P', archived: true },
];
S.state._counts = { online: 0, degraded: 0, error: 0, testing: 0 };
D.updateFleetSummary();
assert.equal(visible(), '2 models \u00b7 no results yet, 1 archived');
assert.equal(el.attrs['aria-label'], visible(), 'the mixed registry announces a different sentence');

// An all-archived registry has no live models to call "no results yet".
S.state.models = [
  { id: 'P::z', provider: 'P', archived: true },
  { id: 'P::y', provider: 'P', archived: true },
];
D.updateFleetSummary();
assert.equal(visible(), '2 archived');
assert.equal(el.attrs['aria-label'], visible());

S.state.registryLoad = 'ready'; S.state.models = [];
D.updateFleetSummary();
assert.equal(visible(), 'No models configured');
assert.equal(el.attrs['aria-label'], visible(), 'the empty registry still announces a different sentence');

S.state.models = [{ id: 'P::a', provider: 'P' }];
S.state._counts = { online: 1, degraded: 0, error: 0, testing: 0 };
D.updateFleetSummary();
assert.equal(visible(), '\u25cf1 online');
assert.equal(el.attrs['aria-label'], '1 online');
console.log('fleet summary ok');
""")


_FILTER_STUBS = {
    "state.mjs": """
export const state = {
  models: [], metrics: {}, providerOrder: [], providerSummaries: {},
  colorThresholds: {}, statusLabels: {}, registryLoad: 'loading',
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
// The real escaper, not an identity stub: the chip test must fail when a label
// is interpolated into an attribute unescaped.
export { esc } from '../utils-real.mjs';
export const slug = (s) => String(s ?? '').replace(/[^a-zA-Z0-9]/g, '_');
export const plainText = (v) => String(v ?? '').replace(/<[^>]+>/g, ' ').replace(/\\s+/g, ' ').trim();
export const fmtSeconds = (s) => String(s);
export const logError = () => {}; export const logInfo = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const dotHTML = () => '';
export const setHTML = (el, html) => { if (el && el.innerHTML !== html) el.innerHTML = html; };
export const setText = (el, v) => { if (el && el.textContent !== (v ?? '')) el.textContent = v ?? ''; };
export const withPreservedFocus = (root, render) => render();
export const restoreFocusIfInside = () => {};
export const restoreDialogFocus = (dialog, target, opts = {}) => { if (opts.beforeFocus) opts.beforeFocus(); if (target) target.focus(); return true; };
""",
    "chart.mjs": "export const refreshVisibleCharts = () => {};\n",
}


_FILTER_SET_HTML = 'export const setHTML = (el, html) => { if (el && el.innerHTML !== html) el.innerHTML = html; };'


def _write_filter_harness(tmp_path, *, set_html: str | None = None) -> None:
    """Real filter.js + real registry wording, with the DOM and leaves stubbed.

    `set_html` replaces the leaf setter so a test can model the browser's
    entity serialization or count node-replacing writes; production filter.js
    must work against the shared `utils.setHTML` either way.
    """
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (tmp_path / "utils-real.mjs").write_text(_read("utils.js"), encoding="utf-8")
    for name, body in _FILTER_STUBS.items():
        if name == "utils.mjs" and set_html is not None:
            assert _FILTER_SET_HTML in body
            body = body.replace(_FILTER_SET_HTML, set_html)
        (stubs / name).write_text(body, encoding="utf-8")
    fmt = _read("format.js").replace("'./state.js'", "'./state.mjs'").replace("'./utils.js'", "'./utils.mjs'")
    (stubs / "format.mjs").write_text(fmt, encoding="utf-8")
    status = _read("status.js").replace("'./state.js'", "'./stubs/state.mjs'").replace("'./format.js'", "'./stubs/format.mjs'")
    (tmp_path / "status.mjs").write_text(status, encoding="utf-8")
    src = _read("filter.js")
    for target in ("state", "utils", "chart", "format"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    src = src.replace("'./status.js'", "'./status.mjs'")
    (tmp_path / "filter.mjs").write_text(src, encoding="utf-8")


_FILTER_PRELUDE = r"""
import assert from 'node:assert/strict';
const makeClassList = () => {
  const s = new Set();
  return {
    add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c),
    toggle: (c, on) => { if (on === undefined) { s.has(c) ? s.delete(c) : s.add(c); } else if (on) s.add(c); else s.delete(c); },
  };
};
const makeEl = (extra = {}) => ({
  className: '', innerHTML: '', isConnected: true, hidden: false, dataset: {}, style: {}, textContent: '', value: '',
  classList: makeClassList(), attrs: {}, listeners: {},
  setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k]; }, removeAttribute() {},
  addEventListener(t, h) { (this.listeners[t] ||= []).push(h); }, remove() {},
  querySelector: () => null, querySelectorAll: () => [], contains: () => false,
  getBoundingClientRect: () => ({ top: 0, left: 0, width: 0, height: 0, bottom: 0 }), ...extra,
});
const byId = new Map();
for (const id of ['filter-empty', 'filter-empty-title', 'filter-empty-body', 'filter-empty-clear',
                  'filter-empty-reload', 'filter-count', 'filter-footer', 'filter-chips',
                  'filter-status', 'filter-score-panel']) {
  byId.set(id, makeEl());
}
// The live announcement owner: every assignment is counted so the test can
// prove an unchanged re-render writes nothing (a live region announces changes).
const liveEl = makeEl();
let liveValue = '';
let liveWrites = 0;
Object.defineProperty(liveEl, 'textContent', {
  get: () => liveValue,
  set: (v) => { liveValue = String(v ?? ''); liveWrites += 1; },
});
byId.set('filter-status-live', liveEl);
globalThis.__live = () => ({ text: liveValue, writes: liveWrites });
const bar = makeEl();
byId.set('filter-bar', bar);
globalThis.__bar = bar;
globalThis.__byId = byId;
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.window = { innerWidth: 1280, addEventListener() {}, removeEventListener() {} };
globalThis.document = {
  getElementById: (id) => byId.get(id) ?? null,
  querySelectorAll: () => [], querySelector: () => null, createElement: () => makeEl(),
  addEventListener() {}, removeEventListener() {},
  body: { appendChild() {} },
  documentElement: { classList: makeClassList(), style: { setProperty() {} } },
  head: { appendChild() {} },
};
"""


def test_empty_state_reports_the_registry_load_result(tmp_path):
    """D4: cold start, a failed load, and an empty config are three states.

    The old surface used the presence of `#skeleton` as "loading" and printed
    the config/models.yaml advice for every zero-model outcome, so an
    unreachable server sent the operator to edit YAML. The decision now reads
    `state.registryLoad`, written where the fetch result is known.
    """
    app = _read("app.js")
    phase_two = app[app.index("const [cfg, registry, capsData] = await Promise.all("):]
    phase_two = phase_two[:phase_two.index("const prevKeys = ")]
    assert "acceptRegistryAnswer(registry, registrySeq)" in phase_two, (
        "app.js does not hand the registry answer to the load-fact owner "
        "(a cache render included)"
    )
    assert "else if (!renderedFromCache)" not in app, (
        "the failed load is gated on the render again, so a warm cache hides it"
    )
    dom = _read("dom.js")
    assert "export function setRegistryLoad(status)" in dom
    assert "export function acceptRegistryAnswer(answer, seq, " in dom
    acceptance = dom[dom.index("export function acceptRegistryAnswer("):]
    acceptance = acceptance[:acceptance.index("\n}")]
    assert "setRegistryLoad('failed')" in acceptance, (
        "the registry acceptance owner does not record a failed answer"
    )
    assert "if (providers) setRegistryLoad('ready')" in dom, (
        "a successful registry response (including an empty one) must land as ready"
    )
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'aria-busy="true"' in index, "the registry region has no initial busy state"
    assert index.count('class="skeleton-card"') >= 4, "the static skeleton renders no cards"
    assert "Loading models" in index

    _write_filter_harness(tmp_path)
    _run_plain_node(tmp_path, _FILTER_PRELUDE + r"""
const F = await import('./filter.mjs');
const S = await import('./stubs/state.mjs');
F.initFilter();
const empty = globalThis.__byId.get('filter-empty');
const title = globalThis.__byId.get('filter-empty-title');
const body = globalThis.__byId.get('filter-empty-body');
const reload = globalThis.__byId.get('filter-empty-reload');

// Loading: the static skeleton is the state; the explanation stays hidden even
// if a stray skeleton element is still in the document.
S.state.registryLoad = 'loading';
globalThis.__byId.set('skeleton', { });
F.applyFilter();
assert.equal(empty.hidden, true, 'a loading registry showed a settled empty state');
assert.equal(title.textContent, '');

// Failed: name the server, offer the retry, never the YAML advice.
S.state.registryLoad = 'failed';
F.applyFilter();
assert.equal(empty.hidden, false);
assert.equal(title.textContent, "Can't reach the server");
assert.match(body.textContent, /Retrying automatically/);
assert.ok(!body.textContent.includes('config/models.yaml'), 'a failed load blamed the configuration: ' + body.textContent);
assert.equal(reload.hidden, false);
assert.equal(reload.textContent, 'Retry now');

// Empty registry: a real answer from the server; this is the configuration state.
S.state.registryLoad = 'ready';
S.state.models = [];
F.applyFilter();
assert.equal(title.textContent, 'No models configured');
assert.ok(body.textContent.includes('config/models.yaml'));
assert.equal(reload.textContent, 'Reload page');

// Ready with a filter that matches nothing: that is a filter state, not a
// registry state, and the clear action is the next step.
S.state.models = [{ id: 'P::a', provider: 'P', model_id: 'a', name: 'Alpha' }];
S.state.metrics = {};
F.filter.search = 'zzz-no-match';
F.applyFilter();
assert.equal(title.textContent, 'No models match these filters');
assert.equal(globalThis.__byId.get('filter-empty-clear').hidden, false);
assert.equal(reload.hidden, true);
console.log('registry load states ok');
""")


def test_filter_result_is_announced_by_one_permanent_live_region(tmp_path):
    """WCAG 4.1.3: filtering changed the visible count silently.

    `#filter-count` had no live semantics and sat in a footer hidden whenever no
    filter was active; `#filter-empty` was a role=status region that shipped
    hidden and pre-populated, so the message arrived inside a region that was
    being revealed. One always-rendered region now owns the announcement and
    writes only when the sentence changes.
    """
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    live = re.search(r'<div id="filter-status-live"[^>]*>', index)
    assert live, "the permanent filter live region is missing"
    for attr in ('role="status"', 'aria-live="polite"', 'aria-atomic="true"', 'visually-hidden'):
        assert attr in live.group(0), f"the filter live region lost {attr}"
    empty = re.search(r'<div id="filter-empty"[^>]*>', index).group(0)
    assert "role=" not in empty, "the visible empty panel is a second live region"
    assert re.search(r'id="filter-empty-title"[^>]*></div>', index), (
        "the empty panel still ships pre-populated text"
    )
    assert re.search(r'id="filter-empty-body"[^>]*></div>', index), (
        "the empty panel still ships pre-populated text"
    )
    filt = _read("filter.js")
    assert "function _countText(visible, total, hiddenMatches = 0, hiddenProviders = 0)" in filt
    assert "getElementById('filter-status-live')" in filt
    assert "if (live && (active || live.textContent)) setText(live, text);" in filt

    _write_filter_harness(tmp_path)
    _run_plain_node(tmp_path, _FILTER_PRELUDE + r"""
const F = await import('./filter.mjs');
const S = await import('./stubs/state.mjs');
S.state.registryLoad = 'ready';
S.state.models = [
  { id: 'P::a', provider: 'P', model_id: 'a', name: 'Alpha' },
  { id: 'P::b', provider: 'P', model_id: 'b', name: 'Beta' },
];
S.state.metrics = {};
F.initFilter();
assert.equal(globalThis.__live().writes, 0, 'the initial unfiltered list announced itself');

F.filter.search = 'alpha';
F.applyFilter();
assert.equal(globalThis.__live().text, '1 of 2 models');
assert.equal(globalThis.__byId.get('filter-count').textContent, '1 of 2 models');
const afterPartial = globalThis.__live().writes;
assert.equal(afterPartial, 1);

// The same result re-rendered by the next poll is not a new announcement.
F.applyFilter();
assert.equal(globalThis.__live().writes, afterPartial, 'an unchanged re-render re-announced');
assert.equal(globalThis.__live().text, '1 of 2 models');

F.filter.search = 'zzz-no-match';
F.applyFilter();
assert.equal(globalThis.__live().text, '0 of 2 models');
const empty = globalThis.__byId.get('filter-empty');
assert.equal(empty.hidden, false);
assert.equal(globalThis.__byId.get('filter-empty-title').textContent, 'No models match these filters');
assert.equal(globalThis.__byId.get('filter-empty-body').textContent,
  'Try clearing a filter or broadening your search.');

F.filter.search = '';
F.applyFilter();
assert.equal(globalThis.__live().text, '2 of 2 models', 'the cleared filter went silent');
assert.equal(empty.hidden, true);
console.log('filter announcement ok');
""")


def test_disabled_filter_chip_ignores_pointer_and_keyboard_activation(tmp_path):
    """D5: an `aria-disabled` chip was inert for the pointer but live for keys.

    A `<button>` activated from the keyboard dispatches the same `click` the
    pointer does, so the single guard in the delegated handler is the one owner
    of "this option is unavailable". The chip stays focusable (ARIA allows focus
    on a disabled control) and is never given the `disabled` property.
    """
    filt = _read("filter.js")
    assert "if (e.target.closest('[aria-disabled=\"true\"]')) return;" in filt
    assert "btn.setAttribute('aria-disabled', String(disabled))" in filt
    assert "btn.disabled" not in filt, "the chip was removed from the tab order instead of being kept focusable"

    _write_filter_harness(tmp_path)
    _run_plain_node(tmp_path, _FILTER_PRELUDE + r"""
const F = await import('./filter.mjs');
const S = await import('./stubs/state.mjs');
S.state.registryLoad = 'ready';
S.state.models = [{ id: 'P::a', provider: 'P', model_id: 'a', name: 'Alpha' }];
F.initFilter();
const clicks = globalThis.__bar.listeners.click || [];
assert.equal(clicks.length, 1, 'the filter bar has no single delegated click handler');

const chip = (disabled) => {
  const target = {
    dataset: { status: 'online' },
    closest: (sel) => {
      if (sel === '[aria-disabled="true"]') return disabled ? { ariaDisabled: 'true' } : null;
      if (sel === '[data-status]') return target;
      return null;
    },
  };
  return target;
};
const fire = (disabled) => clicks[0]({ target: chip(disabled), stopPropagation() {} });

fire(true);
assert.equal(F.filter.status, 'all', 'a disabled chip activated from the keyboard/pointer path');
fire(false);
assert.equal(F.filter.status, 'online', 'the same handler no longer activates an available chip');
console.log('disabled chip guard ok');
""")



def test_card_tiles_are_hidden_from_the_ax_tree_only_in_card_mode():
    """D6: the modal tile stays a focusable group with its own name."""
    fmt = _read("format.js")
    cell = re.search(r"export function metricCellHTML\(\{(.*?)\n\}", fmt, re.S).group(1)
    assert "const focus = isCard ? '' : ' role=\"group\" tabindex=\"0\"';" in cell
    assert "aria-hidden" not in cell, (
        "metricCellHTML hides modal tiles too; only the card row is decorative"
    )
    dom = _read("dom.js")
    assert re.search(r'grid grid-cols-4[^"]*" aria-hidden="true"', dom), (
        "the card tile row is not marked aria-hidden"
    )


# ── Round 12: the focus ring and reduced-motion pattern are complete ────────

def _index_style_rules():
    import test_design_tokens as design

    return list(design._style_rules((ROOT / "frontend" / "index.html").read_text(encoding="utf-8")))


def test_focus_ring_covers_every_js_emitted_control():
    """D7: the recovery CTAs and mobile accordion rows relied on the UA ring.

    The stale comment claimed the engine's ring was invisible; Chromium paints a
    2 px near-white ring at 16.12:1. The gap was inconsistency, not loss, and it
    sat exactly on the controls a keyboard user reaches after a failure. Every
    control JS emits must appear in one shared `:focus-visible` rule.
    """
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert "The UA `auto` ring" not in index, "the stale UA-ring rationale is still in the sheet"
    focused = {
        " ".join(part.split())
        for _context, selector, _body in _index_style_rules()
        if ":focus-visible" in selector
        for part in selector.split(",")
    }
    required = [
        ".notif-empty-cta", "[data-acc-toggle]", ".chart-view-pill", "[data-sort]",
        ".filter-chip", ".cal-day", ".cal-nav", ".acc-btn", ".help-tab",
        ".provider-link", ".card-open", "#modal-close", ".hist-sort-btn", ".day-sep-acc",
    ]
    missing = [sel for sel in required if f"{sel}:focus-visible" not in focused]
    assert not missing, f"controls with no shared focus ring: {missing}"


def test_help_accordion_ring_is_inset_and_follows_the_shared_rule():
    """P3: the full-bleed accordion ring painted 4 px outside the Help panel.

    `.acc-btn` spans the panel content box, so the shared 2 px ring + 2 px
    offset measured x=-4..394 at 390x844 and right=1028 at 1024x768. The scoped
    inset variant must come after the shared rule so equal specificity resolves
    to the ring that stays inside the button's own box.
    """
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    scoped = re.search(r"#help-panel \.acc-btn:focus-visible \{([^}]*)\}", html)
    assert scoped, "the Help accordion has no scoped focus-ring variant"
    assert "outline-offset: -2px" in scoped.group(1), (
        "the Help accordion ring is not inset: " + scoped.group(1)
    )
    shared = html.index(
        "outline: 2px solid var(--color-focus-ring);\n    outline-offset: 2px;"
    )
    assert html.index("#help-panel .acc-btn:focus-visible") > shared, (
        "the scoped inset rule must follow the shared outline rule"
    )
    # The close button sits inside the padded header, so it is not full-bleed
    # and keeps the shared outside ring.
    assert "#help-panel .help-close-btn" not in html


def test_transform_transitions_have_a_reduced_motion_guard():
    """D8: three chevrons rotated without the repository's reduced-motion guard."""
    rules = _index_style_rules()
    reduced = {
        " ".join(part.split())
        for context, selector, _body in rules
        if any("prefers-reduced-motion" in at_rule for at_rule in context)
        for part in selector.split(",")
    }
    offenders = []
    for context, selector, body in rules:
        if any("prefers-reduced-motion" in at_rule for at_rule in context):
            continue
        if not re.search(r"(?<![-\w])transition\s*:[^;]*\btransform\b", body):
            continue
        if any(" ".join(part.split()) not in reduced for part in selector.split(",")):
            offenders.append(selector)
    assert not offenders, f"transform transitions with no reduce guard: {offenders}"
    for selector in (".hist-day .day-chevron", ".day-sep-acc .day-chevron", ".filter-specs-chevron"):
        assert selector in reduced, f"{selector} is missing from the reduced-motion block"


# ── The schedule header never invents a backend interval ─────────────────────
# Regression: state.js seeded the four intervals with copies of app.yaml values
# and renderSchedule()/modalCheckLineHTML() re-defaulted with `|| 3600`, so a
# failed /api/config still asserted "Bench: 1h" — a number the server never had.

_SCHEDULE_STUBS = {
    **_DOM_STUBS,
    "utils.mjs": _DOM_STUBS["utils.mjs"] + "export const _EPHEMERAL = [];\n",
}


def test_schedule_header_renders_config_values_only(tmp_path):
    state_src = _read("state.js")
    dom_src = _read("dom.js")
    for field in ("health", "benchmark", "audit", "probe"):
        assert not re.search(rf"{field}Interval:\s*\d", state_src), \
            f"state.js seeds the backend's {field} interval"
        if field != "probe":
            assert not re.search(rf"state\.{field}Interval\s*\|\|", dom_src), \
                f"dom.js fabricates a {field} interval before /api/config lands"

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _SCHEDULE_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    _write_shadow_modules(tmp_path, stubs)
    (tmp_path / "state.mjs").write_text(
        state_src.replace("'./utils.js'", "'./stubs/utils.mjs'"), encoding="utf-8")
    status_src = _read("status.js")
    status_src = status_src.replace("'./state.js'", "'./state.mjs'")
    status_src = status_src.replace("'./format.js'", "'./stubs/format.mjs'")
    (tmp_path / "status.mjs").write_text(status_src, encoding="utf-8")
    dom_src = dom_src.replace("'./state.js'", "'./state.mjs'")
    dom_src = dom_src.replace("'./status.js'", "'./status.mjs'")
    for target in ("utils", "format", "help", "chart", "api", "tooltips", "filter"):
        dom_src = dom_src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "dom.mjs").write_text(dom_src, encoding="utf-8")

    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const el = { innerHTML: '' };
globalThis.window = { innerWidth: 1280 };
globalThis.document = {
  getElementById: (id) => (id === 'schedule-info' ? el : null),
  addEventListener() {},
};
const D = await import('./dom.mjs');
const S = await import('./state.mjs');

// Before /api/config the header must not claim any cadence.
S.state.benchmarkInterval = null;
S.state.healthInterval = null;
S.state.auditInterval = null;
D.renderSchedule();
// The inline clock SVG carries viewBox digits; only the visible text can claim
// a cadence.
const text = el.innerHTML.replace(/<svg[\s\S]*?<\/svg>/g, '');
assert.ok(!/\d/.test(text), `the header invented an interval with no config: ${text}`);
assert.ok(el.innerHTML.includes('Bench'), 'the bench slot must stay visible as unknown');

// After /api/config the claim is exactly the shipped value.
S.applyConfig({ benchmark_interval_seconds: 10800, health_interval_seconds: 60, health_enabled: true });
D.renderSchedule();
assert.ok(el.innerHTML.includes('Bench: 10800'), el.innerHTML);
assert.ok(el.innerHTML.includes('Health: 60'), el.innerHTML);
assert.ok(!/Bench: 1h|Bench: 3600/.test(el.innerHTML), `a fabricated 1h claim came back: ${el.innerHTML}`);
console.log('schedule header ok');
""")


def test_provider_rebuild_preserves_the_open_modal_chart(tmp_path):
    """A config reload rebuilt the sections while the modal was open and
    destroyed its `_full` chart with no path to re-create it."""
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const sectionEl = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', sectionEl);
globalThis.__sections([]);

const destroyed = [];
S.state.charts = {
  'modal-chart': { _full: true, destroy() { destroyed.push('modal-chart'); } },
  'chart-card': { _full: false, destroy() { destroyed.push('chart-card'); } },
};
D.buildProviderSections();
assert.deepEqual(destroyed, ['chart-card'], 'the rebuild destroyed the wrong charts: ' + destroyed);
assert.ok(S.state.charts['modal-chart'], 'the open modal chart was dropped from state.charts');
assert.equal('chart-card' in S.state.charts, false, 'a destroyed card chart stayed in state.charts');
console.log('modal chart survival ok');
""")


def test_provider_rebuild_reobserves_and_fetches_a_deferred_section(tmp_path):
    """`initScrollObserver` was only called once at init; a rebuild replaced the
    section elements, so a new provider stayed on skeleton cards. The deferred
    fetch also wrote into the container captured before its await."""
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const A = await import('./stubs/api.mjs');
const U = await import('./stubs/utils.mjs');

const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
S.state.models = [{ id: 'New::m1', provider: 'NewProv', model_id: 'm1', name: 'M1' }];
S.state.providerOrder = ['NewProv'];
S.state.metrics = {};
S.state._modelCaps = {};
S.state.fetchedProviders = new Set();

const ps = U.slug('NewProv');
const content = globalThis.__makeContent(`content-${ps}`);
globalThis.__byId.set(`content-${ps}`, content);
// The DOM this rebuild is about to create:
const builtSection = globalThis.__makeSection(ps, content);
globalThis.__sections([builtSection]);

D.buildProviderSections();
assert.ok(container.innerHTML.includes('skeleton-card'), 'the new provider did not render deferred cards');
const obs = globalThis.__observers[globalThis.__observers.length - 1];
assert.ok(obs, 'buildProviderSections did not re-arm the provider observer');
assert.equal(obs.observed.length, 1, 'the deferred provider section was not observed');

// Scroll it into view: it must issue a metrics request for that provider.
obs.cb([{ isIntersecting: true, target: builtSection }]);
assert.deepEqual(A.calls.metrics.map((c) => c.names), [['NewProv']],
  'no metrics fetch was issued for the deferred provider');

// A rebuild lands mid-fetch: the old container is detached and the cards must
// go to the new one.
const stale = content;
const fresh = globalThis.__makeContent(`content-${ps}`);
globalThis.__byId.set(`content-${ps}`, fresh);
A.calls.metrics[0].resolve({ 'New::m1': { status: 'online', last_test: { success: true } } });
await tick();

assert.ok(fresh._grid.innerHTML.includes('New::m1'), 'cards were not rendered into the current container');
assert.equal(stale._grid.innerHTML, '', 'cards were written into the detached container');
assert.ok(S.state.fetchedProviders.has('NewProv'), 'the provider was not marked fetched');
assert.ok(S.state._providerDataAt.NewProv, 'the provider data timestamp was not stored');
console.log('deferred provider fetch ok');
""")


def test_provider_registry_prune_drops_removed_models(tmp_path):
    """`setMetrics`/`applyProvidersData` only merged, so a model removed by a
    config change kept its metrics, capabilities, and fetch bookkeeping."""
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');

S.state.providerOrder = ['A', 'Gone'];
S.state.models = [];
S.state._modelMap = {};
S.state.metrics = { 'A::m1': { status: 'online' }, 'Gone::x': { status: 'online' } };
S.state._modelCaps = { 'A::m1': { supports_tools: true }, 'Gone::x': { supports_tools: true } };
S.state.fetchedProviders = new Set(['A', 'Gone']);
S.state._providerDataAt = { A: 1, Gone: 2 };

D.applyProvidersData({
  A: { api_url: 'https://a.test', models: [{ id: 'A::m1', provider: 'A', model_id: 'm1', name: 'M1' }] },
});

assert.deepEqual(Object.keys(S.state.metrics), ['A::m1'], 'removed metrics survived the registry rebuild');
assert.deepEqual(Object.keys(S.state._modelCaps), ['A::m1'], 'removed capabilities survived the rebuild');
assert.equal(S.state.fetchedProviders.has('Gone'), false, 'a removed provider stayed marked fetched');
assert.equal('Gone' in S.state._providerDataAt, false, 'a removed provider kept its fetch timestamp');
console.log('registry prune ok');
""")


# ── History sequence: monotonic, and an old open cannot repaint the table ───

def test_history_sequence_is_monotonic_across_modal_opens(tmp_path):
    """Regression: `resetHistoryState()` set `_histSeq = 0`, so the first request
    of a reopen reused the sequence of an in-flight request from the previous
    open; the stale page then overwrote the new rows, sort, and has_more."""
    history = _read("modal-history.js")
    reset_block = re.search(r"export function resetHistoryState\(\) \{(.*?)\n\}", history, re.S).group(1)
    assert "_histSeq = " not in reset_block, "resetHistoryState rewinds the monotonic history sequence"
    assert "if (_openModelKey !== modelId || _openGen !== gen || _histSeq !== seq) return;" in history, (
        "a superseded response must be dropped before it can claim anything"
    )
    assert "if (!data) {" in history and "setHistFetchStatus('failed');" in history, (
        "a 304/failed history response must be reported as a failure, not an empty model"
    )
    assert "export function resetHistoryForOpen() {\n  _openGen++;" in history

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = (url) => new Promise((resolve) => globalThis.__fetches.push({ url, resolve }));
const tick = () => new Promise((r) => setImmediate(r));
const H = await import('./modal-history.mjs');
const R = await import('./stubs/modal-ranges.mjs');
const last = () => globalThis.__fetches[globalThis.__fetches.length - 1];
const reply = (f, body) => f.resolve({ ok: true, json: async () => body });
const ts = () => H.getBenchmarkHistory().map((r) => r.ts_epoch);

// A close/reopen of the SAME model must never let the old request render, even
// when it resolves last (the reported 3 s vs 0.8 s ordering).
H.setOpenModelKey('P::m');
R.__setRange(1000, null);
H._fetchInitialHistory('P::m');
const stale = last();
H.resetHistoryState();          // closeModal
H.setOpenModelKey('P::m');
H.resetHistoryForOpen();        // openModal
R.__setRange(2000, null);
H._fetchInitialHistory('P::m');
const fresh = last();
assert.notEqual(stale, fresh);

reply(fresh, { has_more: false, history: [{ ts_epoch: 9001, success: true }] });
await tick();
assert.deepEqual(ts(), [9001]);

reply(stale, { has_more: true, history: [{ ts_epoch: 5001, success: true }, { ts_epoch: 5002, success: true }] });
await tick();
assert.deepEqual(ts(), [9001], 'a superseded response from the previous open repainted the table');
assert.equal(H._loadMoreHTML('tr'), '', 'the stale page re-enabled pagination');

// The sequence itself never decreases: a request started before a bare
// resetHistoryState() (same open generation) must still be superseded by the
// next one, which only holds if the counter kept rising.
H.setOpenModelKey('P::m');
H._fetchInitialHistory('P::m');
const beforeReset = last();
H.resetHistoryState();
H.setOpenModelKey('P::m');
H._fetchInitialHistory('P::m');
const afterReset = last();
reply(afterReset, { has_more: false, history: [{ ts_epoch: 7777, success: true }] });
await tick();
reply(beforeReset, { has_more: false, history: [{ ts_epoch: 6666, success: true }] });
await tick();
assert.deepEqual(ts(), [7777], 'the history sequence restarted and accepted an older request');
console.log('history sequence ok');
""")


# ── History OK tips: a record identity, never a render counter ─────────────
# Regression: `ok-${++_okTipSeq}` minted new ids for every render (initial,
# fetched, sort, load-more), churning the bounded tooltip registry until live
# tips were evicted. The identity now comes from the row itself.

def test_history_ok_tip_ids_are_record_identities(tmp_path):
    source = _read("modal-history.js")
    assert "_okTipSeq" not in source, "the render counter came back"
    assert "ok-${_rowIdentity(h)}" in source, "the OK tip is not keyed by the row identity"

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
const H = await import('./modal-history.mjs');
const T = await import('./stubs/tooltips.mjs');

const ts = '2026-11-30T20:44:30.123456+00:00';
const base = { timestamp: ts, ts_epoch: 1000.123456, test_type: 'benchmark',
               success: false, available: true };
const rows = [
  { ...base, request_id: 'req-a' },
  { ...base, request_id: 'req-b' },
  { ...base, request_id: 'req-a', retry_attempt: 1, retry_total: 2 },
  { ...base, request_id: null, retry_attempt: 2, retry_total: 2 },
  { ...base, request_id: null, retry_attempt: 3, retry_total: 3 },
];
const ids = (html) => [...html.matchAll(/data-tip-id="([^"]+)"/g)].map((m) => m[1]);

const first = ids(H._historyRowsHTML(rows));
assert.equal(first.length, rows.length, 'not every row rendered an OK tip: ' + first);
assert.equal(new Set(first).size, rows.length, 'row identities collided: ' + first.join(', '));
assert.ok(!first.some((id) => /^ok-\d+$/.test(id)), 'an id is still a bare render counter: ' + first);

// Same rows, second render: byte-identical ids.
assert.deepEqual(ids(H._historyRowsHTML(rows)), first, 'a re-render changed the ids');

// Reversed sort: ids follow the records, not their positions.
assert.deepEqual(ids(H._historyRowsHTML(rows.slice().reverse())), first.slice().reverse(),
  'reversing the sort changed the ids');

// Load-more appends: every existing id survives; the new row gets its own.
const extra = { ...base, timestamp: '2026-11-30T20:44:31.000001+00:00',
                ts_epoch: 1001.000001, request_id: 'req-c' };
const appended = ids(H._historyRowsHTML(rows.concat(extra)));
assert.deepEqual(appended.slice(0, rows.length), first, 'load-more changed an existing id');
assert.equal(new Set(appended).size, rows.length + 1, 'the appended row reused an id');

// Same timestamp, different request id / retry attempt: distinct keys.
assert.equal(first[0], 'ok-2026-11-30T20:44:30.123456+00:00|req-a||benchmark');
assert.equal(first[2], 'ok-2026-11-30T20:44:30.123456+00:00|req-a|1|benchmark');
assert.equal(appended[rows.length], 'ok-2026-11-30T20:44:31.000001+00:00|req-c||benchmark');

// Only the key changed; the tip content is untouched.
for (const id of first) assert.ok(T.tips.has(id), 'no tip registered for ' + id);
assert.ok(T.tips.get(first[0]).includes('Failed'), 'the OK tip content changed: ' + T.tips.get(first[0]));

// The accordion focus key uses the same fallback identity when a row has no
// row_id, so equal timestamps cannot collapse two rows' expansion state.
const accKeys = (html) => [...html.matchAll(/data-focus-key="row:acc:([^"]+)"/g)].map((m) => m[1]);
const accFirst = accKeys(H._accordionItems(rows));
assert.equal(accFirst.length, rows.length, 'not every accordion row got a focus key');
assert.equal(new Set(accFirst).size, rows.length, 'accordion focus keys collided');
assert.deepEqual(accKeys(H._accordionItems(rows)), accFirst, 'a re-render changed an accordion focus key');
assert.deepEqual(accKeys(H._accordionItems(rows.slice().reverse())), accFirst.slice().reverse(),
  'an accordion focus key depends on row position');
console.log('history ok tip ids ok');
""")


# ── The modal opens at the top of the new model's body ─────────────────────

def test_open_modal_resets_the_scroll_container():
    """Regression: `#modal-scroll` is static markup, so opening another model
    kept the previous offset (the new modal opened scrolled to the bottom)."""
    modal = _read("modal.js")
    assert "function _resetModalScroll()" in modal
    assert "const ms = document.getElementById('modal-scroll');\n  if (ms) ms.scrollTop = 0;" in modal
    assert modal.count("scrollTop = 0") == 1, "the scroll reset must have one owner"
    open_block = re.search(r"export function openModal\(key\) \{(.*?)\n\}", modal, re.S).group(1)
    assert open_block.count("_resetModalScroll();") == 2, \
        "openModal must reset the scroll after the body rebuild and after the deferred history slot"


# ── Closed surfaces leave the tab order and the accessibility tree ──────────
# Regression: `#help-panel` was hidden only by an off-screen transform, so while
# closed it still published `aria-modal="true"` and kept six controls tabbable;
# `collapsibleHTML` height-clipped closed accordions with no aria-hidden/inert,
# so screen readers read them as visible and their controls stayed reachable.

def _rule_bodies(selector: str) -> list[str]:
    import test_design_tokens as design

    return [
        body
        for _context, rule_selector, body in design._style_rules(
            (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        )
        if rule_selector == selector
    ]


_HELP_STUBS = {
    "format.mjs": """
export const tierScaleHTML = () => '';
export const FRESHNESS_TIERS = [];
export const TIER_DOT_BG = {};
export const STATUS_DOT = { online: '', degraded: '', error: '', testing: '', unknown: '' };
""",
    "state.mjs": """
export const state = { colorThresholds: null, statusLabels: {
  online: 'Online', degraded: 'Degraded', error: 'Offline', unknown: 'Not tested yet',
} };
export const _NOTIF_OPTS = [];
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
}

_HELP_PRELUDE = r"""
import assert from 'node:assert/strict';
const makeClassList = () => {
  const s = new Set();
  return {
    add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c),
    toggle: (c, on) => { if (on === undefined) { s.has(c) ? s.delete(c) : s.add(c); } else if (on) { s.add(c); } else { s.delete(c); } },
  };
};
const makeEl = (extra = {}) => ({
  dataset: {}, attributes: {}, hidden: false, style: {}, className: '', innerHTML: '',
  classList: makeClassList(), focused: false, offsetParent: {}, offsetWidth: 100,
  setAttribute(k, v) { this.attributes[k] = String(v); },
  getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
  removeAttribute(k) { delete this.attributes[k]; },
  addEventListener(t, h) { (this.handlers ||= {}); (this.handlers[t] ||= []).push(h); },
  removeEventListener() {},
  querySelector() { return null; },
  querySelectorAll() { return []; },
  focus() { this.focused = true; },
  getBoundingClientRect: () => ({ top: 0, left: 0, width: 0, height: 0, bottom: 0 }),
  ...extra,
});
const fire = (el, type, event = {}) => {
  const handlers = (el.handlers || {})[type] || [];
  assert.ok(handlers.length, `no ${type} handler was registered`);
  for (const h of handlers) h({ target: el, preventDefault() {}, stopPropagation() {}, ...event });
};
const panel = makeEl();
const closeBtn = makeEl();
const helpBtn = makeEl();
const backdrop = makeEl({ classList: makeClassList() });
const tabs = [
  makeEl({ dataset: { tab: 'legend' } }),
  makeEl({ dataset: { tab: 'glossary' } }),
];
tabs[0].setAttribute('aria-selected', 'true');
tabs[1].setAttribute('aria-selected', 'false');
const tabPanels = [
  makeEl({ id: 'help-tab-legend' }),
  makeEl({ id: 'help-tab-glossary' }),
  ];
tabPanels[1].hidden = true;
panel.querySelectorAll = (sel) => {
  if (sel === '.help-tab') return tabs;
  if (sel === '.help-tab-content') return tabPanels;
  return [];
};
panel.querySelector = (sel) => (sel === '.help-close-btn' ? closeBtn : null);
const byId = new Map([
  ['help-panel', panel], ['help-btn', helpBtn], ['help-backdrop', backdrop],
]);
globalThis.document = {
  addEventListener() {}, removeEventListener() {},
  getElementById: (id) => byId.get(id) ?? null,
  querySelector: () => null, querySelectorAll: () => [],
  body: { classList: makeClassList(), appendChild() {} },
  activeElement: null,
};
const helpMqHandlers = [];
globalThis.__setViewport = (w) => {
  globalThis.window.innerWidth = w;
  for (const h of helpMqHandlers) h({ matches: w < 640 });
};
globalThis.window = {
  innerWidth: 1280, addEventListener() {},
  matchMedia: () => ({
    get matches() { return globalThis.window.innerWidth < 640; },
    addEventListener(t, h) { if (t === 'change') helpMqHandlers.push(h); },
    removeEventListener() {},
  }),
};
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
"""


def _write_help_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _HELP_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    # utils.js is the real collapsible owner (a leaf module), so the accordion
    # semantics are exercised as code rather than as a string match.
    (tmp_path / "utils.js").write_text(_read("utils.js"), encoding="utf-8")
    status = _read("status.js")
    status = status.replace("'./state.js'", "'./stubs/state.mjs'")
    status = status.replace("'./format.js'", "'./stubs/format.mjs'")
    (tmp_path / "status.mjs").write_text(status, encoding="utf-8")
    src = _read("help.js")
    for target in ("format", "state"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    src = src.replace("'./status.js'", "'./status.mjs'")
    (tmp_path / "help.mjs").write_text(src, encoding="utf-8")


def test_help_panel_closed_state_removes_dialog_semantics_and_tab_stops(tmp_path):
    """The panel's DOM and visual state are owned by help.js; both must agree."""
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    panel_tag = re.search(r"<div id=\"help-panel\"[^>]*>", index).group(0)
    assert 'hidden' in panel_tag, "the closed panel must start hidden"
    assert 'inert' in panel_tag, "the closed panel must start inert"
    assert 'aria-hidden="true"' in panel_tag, "the closed panel must start aria-hidden"
    assert "aria-modal" not in panel_tag, "a closed panel must not publish aria-modal"
    assert _rule_bodies("#help-panel[hidden]"), "index.html must define #help-panel[hidden]"

    help_js = _read("help.js")
    assert "panel.setAttribute('aria-modal', 'true')" in help_js
    assert "panel.removeAttribute('inert')" in help_js
    assert "panel.removeAttribute('aria-hidden')" in help_js
    assert "panel.setAttribute('inert', '')" in help_js
    assert "panel.setAttribute('aria-hidden', 'true')" in help_js
    assert "panel.hidden = true;" in help_js
    assert "panel.addEventListener('transitionend', _onPanelTransitionEnd)" in help_js
    assert "setTimeout(_finishClose, _CLOSE_FALLBACK_MS)" in help_js

    _write_help_harness(tmp_path)
    _run_plain_node(tmp_path, _HELP_PRELUDE + r"""
const H = await import('./help.mjs');
H.initHelpPanel();
assert.equal(panel.hidden, false, 'the static markup hidden flag is the initial state');

// Closed -> opening removes every closed-state declaration before the slide.
H.closeHelpPanel();                       // no-op while closed: never opened yet
assert.equal(H.isHelpPanelOpen(), false);
fire(helpBtn, 'click');
assert.equal(H.isHelpPanelOpen(), true, 'the help button did not open the panel');
assert.equal(panel.hidden, false, 'open panel is still hidden');
assert.equal(panel.getAttribute('inert'), null, 'open panel is still inert');
assert.equal(panel.getAttribute('aria-hidden'), null, 'open panel is still aria-hidden');
assert.equal(panel.getAttribute('aria-modal'), 'true', 'open panel lost aria-modal');
assert.ok(panel.classList.contains('open'), 'the slide class was not applied');

// Open -> closing drops the dialog semantics and tab stops immediately, then
// removes the box once the slide is over.
fire(panel, 'click', { target: { closest: (sel) => (sel === '.help-close-btn' ? closeBtn : null) } });
assert.equal(H.isHelpPanelOpen(), false);
assert.equal(panel.getAttribute('aria-modal'), null, 'closed panel still publishes aria-modal');
assert.equal(panel.getAttribute('inert'), '', 'closed panel is not inert during/after close');
assert.equal(panel.getAttribute('aria-hidden'), 'true', 'closed panel is not aria-hidden');
assert.equal(panel.hidden, false, 'hidden must wait for the slide to finish');
await new Promise((r) => setTimeout(r, 360));
assert.equal(panel.hidden, true, 'the fallback timer did not remove the closed box');

// Reopening after the close restores everything.
fire(helpBtn, 'click');
assert.equal(panel.hidden, false);
assert.equal(panel.getAttribute('inert'), null);
assert.equal(panel.getAttribute('aria-hidden'), null);
assert.equal(panel.getAttribute('aria-modal'), 'true');
console.log('help panel lifecycle ok');
""")


_ACCORDION_STUB = r"""
const makeEl = (extra = {}) => ({
  dataset: {}, attributes: {},
  setAttribute(k, v) { this.attributes[k] = String(v); },
  getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; },
  removeAttribute(k) { delete this.attributes[k]; },
  ...extra,
});
"""


def test_collapsed_accordion_bodies_leave_the_accessibility_tree(tmp_path):
    """A 0fr grid clips the box but not the tab order or the a11y tree."""
    utils = _read("utils.js")
    assert 'aria-hidden="true" inert' in utils, "closed bodies must carry aria-hidden + inert"
    assert "body.removeAttribute('inert')" in utils
    assert "body.removeAttribute('aria-hidden')" in utils
    assert "body.setAttribute('inert', '')" in utils
    assert "body.setAttribute('aria-hidden', 'true')" in utils
    # help.js used to re-implement the collapse and only flip data-state.
    help_js = _read("help.js")
    toggle_block = re.search(r"function _toggleSection\(sectionId\) \{(.*?)\n\}", help_js, re.S).group(1)
    assert "toggleCollapsible(btn)" in toggle_block
    assert not re.search(r"\.dataset\.state\s*=(?!=)", toggle_block), (
        "help.js must not re-implement the collapse owner"
    )

    (tmp_path / "utils.js").write_text(utils, encoding="utf-8")
    _run_plain_node(tmp_path, _BROWSER_STUB + _ACCORDION_STUB + r"""
const U = await import('./utils.js');
const bodyTag = (html) => html.match(/<div class="acc-body"[^>]*>/)[0];
const closed = U.collapsibleHTML({ id: 'x', title: 'T', bodyHTML: '<a href="#x">go</a>', open: false });
assert.match(bodyTag(closed), /aria-hidden="true"/, closed);
assert.match(bodyTag(closed), /\binert\b/, 'a closed body must be inert');
const opened = U.collapsibleHTML({ id: 'x', title: 'T', bodyHTML: '<a href="#x">go</a>', open: true });
assert.ok(!/aria-hidden|inert/.test(bodyTag(opened)), 'an open body must stay exposed: ' + bodyTag(opened));
assert.match(bodyTag(opened), /data-state="open"/);

const body = makeEl({ dataset: { state: 'closed' } });
body.setAttribute('aria-hidden', 'true');
body.setAttribute('inert', '');
const btn = makeEl({ dataset: { state: 'closed' }, nextElementSibling: body });
assert.equal(U.toggleCollapsible(btn), true);
assert.equal(btn.getAttribute('aria-expanded'), 'true');
assert.equal(body.dataset.state, 'open');
assert.equal(body.getAttribute('inert'), null, 'opening left the body inert');
assert.equal(body.getAttribute('aria-hidden'), null, 'opening left the body aria-hidden');
assert.equal(U.toggleCollapsible(btn), false);
assert.equal(btn.getAttribute('aria-expanded'), 'false');
assert.equal(body.dataset.state, 'closed');
assert.equal(body.getAttribute('inert'), '', 'closing did not make the body inert');
assert.equal(body.getAttribute('aria-hidden'), 'true', 'closing left the body in the a11y tree');
console.log('accordion semantics ok');
""")


def _tag_attributes(tag: str) -> dict[str, str]:
    attrs = dict(re.findall(r'([\w:-]+)="([^"]*)"', tag))
    for boolean in ("hidden", "inert", "disabled"):
        if re.search(rf"\s{boolean}(?=[\s/>])", tag):
            attrs[boolean] = ""
    return attrs


def test_help_tabs_follow_the_tabs_pattern(tmp_path):
    """Regression: Legend/Glossary were class-only buttons with no selected state."""
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert re.search(r'<div class="help-tab-bar"[^>]*role="tablist"', index), "missing tablist"
    tab_tags = re.findall(r"<button[^>]*\bclass=\"help-tab[^\"]*\"[^>]*>", index)
    assert len(tab_tags) == 2, tab_tags
    tabs = [_tag_attributes(tag) for tag in tab_tags]
    for tab in tabs:
        assert tab.get("role") == "tab"
        assert tab.get("aria-controls") in ("help-tab-legend", "help-tab-glossary")
        assert tab.get("aria-selected") in ("true", "false")
        assert tab.get("tabindex") in ("0", "-1")
    assert [t["aria-selected"] for t in tabs] == ["true", "false"], "exactly one tab starts selected"

    panel_tags = re.findall(r'<div id="(help-tab-(?:legend|glossary))"[^>]*>', index)
    assert len(panel_tags) == 2
    controls = {t["aria-controls"] for t in tabs}
    panels: dict[str, dict[str, str]] = {}
    for panel_id in re.findall(r'id="(help-tab-(?:legend|glossary))"', index):
        tag = re.search(rf'<div id="{panel_id}"[^>]*>', index).group(0)
        panels[panel_id] = _tag_attributes(tag)
        assert panels[panel_id].get("role") == "tabpanel"
        assert panels[panel_id].get("aria-labelledby") in {t["id"] for t in tabs}
        assert panels[panel_id].get("tabindex") == "0"
    assert controls == set(panels), f"aria-controls does not resolve: {controls} vs {set(panels)}"
    assert [("hidden" in panels[p]) for p in ("help-tab-legend", "help-tab-glossary")] == [False, True]
    assert _rule_bodies(".help-tab-content[hidden]"), "a hidden tabpanel needs an explicit display rule"

    help_js = _read("help.js")
    assert "b.setAttribute('aria-selected', String(on))" in help_js
    assert "b.setAttribute('tabindex', on ? '0' : '-1')" in help_js
    assert "c.hidden = !on" in help_js
    assert "e.key === 'ArrowRight'" in help_js and "e.key === 'Home'" in help_js and "e.key === 'End'" in help_js

    _write_help_harness(tmp_path)
    _run_plain_node(tmp_path, _HELP_PRELUDE + r"""
const H = await import('./help.mjs');
H.initHelpPanel();
const selected = () => tabs.filter((t) => t.getAttribute('aria-selected') === 'true');
assert.equal(selected().length, 1);
assert.equal(tabs[0].getAttribute('tabindex'), '0');
assert.equal(tabs[1].getAttribute('tabindex'), '-1');

fire(tabs[1], 'click');
assert.deepEqual(selected(), [tabs[1]], 'the clicked tab is not the only selected one');
assert.equal(tabs[1].getAttribute('tabindex'), '0');
assert.equal(tabs[0].getAttribute('tabindex'), '-1');
assert.equal(tabPanels[1].hidden, false, 'the selected tabpanel is hidden');
assert.equal(tabPanels[0].hidden, true, 'the inactive tabpanel is still exposed');

let prevented = 0;
fire(tabs[1], 'keydown', { key: 'ArrowRight', preventDefault: () => { prevented++; } });
assert.equal(prevented, 1, 'ArrowRight was not handled');
assert.deepEqual(selected(), [tabs[0]], 'ArrowRight did not wrap to the first tab');
assert.equal(tabs[0].focused, true, 'the newly selected tab was not focused');

fire(tabs[0], 'keydown', { key: 'End', preventDefault() {} });
assert.deepEqual(selected(), [tabs[1]]);
fire(tabs[1], 'keydown', { key: 'Home', preventDefault() {} });
assert.deepEqual(selected(), [tabs[0]]);
fire(tabs[0], 'keydown', { key: 'ArrowLeft', preventDefault() {} });
assert.deepEqual(selected(), [tabs[1]], 'ArrowLeft did not wrap to the last tab');

fire(tabs[0], 'keydown', { key: 'Tab', preventDefault() {} });
assert.deepEqual(selected(), [tabs[1]], 'unhandled keys must not change the tab');
console.log('help tabs ok');
""")


def test_help_accordion_click_after_tab_switch_uses_the_dom_state(tmp_path):
    """Regression: `_switchTab()` nulled `_expandedSection` but left the section
    open, so the next click on the visibly-open header was a no-op (the first
    click only re-synced the private variable; a second click closed it)."""
    help_js = _read("help.js")
    toggle_block = re.search(r"function _toggleSection\(sectionId\) \{(.*?)\n\}", help_js, re.S).group(1)
    assert "clickedBtn?.dataset.state === 'open'" in toggle_block, (
        "the next state is still derived from the private _expandedSection"
    )
    assert "_expandedSection === sectionId" not in toggle_block

    _write_help_harness(tmp_path)
    _run_plain_node(tmp_path, _HELP_PRELUDE + r"""
const H = await import('./help.mjs');
H.initHelpPanel();

const body = makeEl({ dataset: {} });
const btn = makeEl({ dataset: { state: 'open' } });
btn.setAttribute('aria-expanded', 'true');
btn.nextElementSibling = body;
body.dataset.state = 'open';
const sec = makeEl({ dataset: { section: 'legend-status' } });
sec.querySelector = (sel) => (sel === '.acc-btn' ? btn : null);
btn.closest = (sel) => (sel === '.acc-section' ? sec : null);
panel.querySelectorAll = (sel) => {
  if (sel === '.acc-section') return [sec];
  if (sel === '.help-tab') return tabs;
  if (sel === '.help-tab-content') return tabPanels;
  return [];
};

// A user expands a legend section, visits Glossary, and returns: the DOM owns
// the open state while the private pointer was reset.
fire(tabs[1], 'click');
fire(tabs[0], 'click');
assert.equal(btn.dataset.state, 'open', 'setup: the legend section is visibly open');

const target = { closest: (sel) => (sel === '.acc-btn' ? btn : sel === '.acc-section' ? sec : null) };
fire(panel, 'click', { target });
assert.equal(btn.dataset.state, 'closed',
  'the first click after a tab switch was swallowed; the section is still open');
assert.equal(btn.getAttribute('aria-expanded'), 'false');
assert.equal(body.getAttribute('aria-hidden'), 'true',
  'the closed section did not leave the accessibility tree');

// A closed section opens on the first click, and the next click closes it.
fire(panel, 'click', { target });
assert.equal(btn.dataset.state, 'open', 'a closed section needed two clicks to open');
fire(panel, 'click', { target });
assert.equal(btn.dataset.state, 'closed', 'an open section needed two clicks to close');
console.log('help accordion switch ok');
""")


_MODAL_STUBS = {
    "state.mjs": """
export const state = {
  colorThresholds: {},
  statusLabels: { online: 'Online', degraded: 'Degraded', error: 'Offline', unknown: 'Not tested yet' },
  providerLogos: {}, providerUrls: {}, providerTitles: {}, metrics: {}, models: [],
  _modelCaps: null, charts: {},
};
export const LS = {};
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
export const plainText = (v) => String(v ?? '').replace(/<[^>]+>/g, ' ').replace(/\\s+/g, ' ').trim();
export const fmtSeconds = (s) => String(s);
export const HELP = { customDateRange: 'Select a custom date range.' };
export const logWarn = () => {}; export const logDebug = () => {}; export const logTag = (...a) => a.join(' ');
export const collapsibleHTML = () => ''; export const toggleCollapsible = () => true;
export const BP_SM = 640; export const kvRow = () => ''; export const kvSep = () => ''; export const kvGrids = () => '';
export const isMobileViewport = () => window.innerWidth < BP_SM;
export const watchBreakpoint = () => () => {};
export const setHTML = (el, html) => { if (el) el.innerHTML = html; };
export const setBodyLock = () => {};
export const trapTabIn = () => false;
export const topModalDialog = () => null;
export const setDialogProjection = () => {}, clearDialogProjection = () => {};
export const restoreDialogFocus = (dialog, target, opts = {}) => { if (opts.beforeFocus) opts.beforeFocus(); if (target) target.focus(); return true; };
export const withPreservedFocus = (root, render) => render();
""",
    "chart.mjs": """
export const _loadChartJS = () => Promise.resolve(); export const initChart = () => {}; export const updateChartView = () => {};
export const CHART_VIEWS = []; export const clearModelChartCache = () => {}; export const chartPhHTML = () => '';
export const reportChartLoadFailure = () => {}; export const cancelPendingChart = () => {};
""",
    "dom.mjs": """
export const cardBadges = () => ''; export const reliableIndicator = () => ''; export const modalCheckLineHTML = () => '';
export const providerName = (p) => '<span>' + p + '</span>'; export const _statusMessage = () => '';
export const _eventTimestamp = () => null; export const _healthErrorIfNewer = () => null;
export const statusDecorState = () => ''; export const applyStatusDecor = () => {};
""",
    "api.mjs": """
export const api = () => Promise.resolve(null); export const fetchModelInfoDetail = () => Promise.resolve(null);
export const HISTORY_PAGE_SIZE = 50;
""",
    "tooltips.mjs": "export const registerTextTip = () => {}; export const clearTips = () => {};\n",
    "modal-ranges.mjs": """
export const _sinceForRange = () => null; export const _rangeLabel = () => ''; export const _updateRangeUI = () => {};
export const _rangePillsHTML = () => ''; export const _applyChartRange = () => {}; export const _applyHistRange = () => {};
export const _applyCustomRange = () => {};
export const _fetchForRange = () => {}; export const _fetchHealthForRange = () => {}; export const _updateChartViewUI = () => {};
export const _isRangeEligible = () => true;
export const _isHistoryRangeEligible = () => true;
export const setHistFetchFn = () => {}; export const setModalBucketsFn = () => {}; export const setModalInfoRepaintFn = () => {};
export const setOpenModelKey = () => {}; export const setHealthBuckets = () => {};
export const getHealthBuckets = () => null; export const getHistSince = () => null; export const getHistUntil = () => null;
export const getChartSince = () => null; export const getChartUntil = () => null; export const getTimeRange = () => '1h';
export const resetRangeState = () => {}; export const initRangeStateForOpen = () => ({ histRangeKey: '1h' });
export const defaultRangeKeys = () => ({});
export const resolveRangeKey = (key) => key;
export const _updateHistRangeLabel = () => {};
export function setHistFocusHandoffFn() {}
export function modalChartFocusFallback() { return null; }
""",
    "datepicker.mjs": """
export const toggleDatePicker = () => {}; export const isDatePickerOpen = () => false;
export const getDatePickerElement = () => null;
""",
    "modal-history.mjs": """
export const _historyRowsHTML = () => ''; export const _renderSortedData = () => {}; export const _bindSortHeaders = () => {};
export const _updateSortHeaders = () => {}; export const _fetchInitialHistory = () => {}; export const _bindAccordionToggles = () => {};
export const _bindDaySepClicks = () => {}; export const _measureTheadHeight = () => {}; export const _showTier2 = () => {};
export const _headerHTML = () => ''; export const _accordionItems = () => ''; export const _activeHistory = () => [];
export const BENCH_COLS = []; export const setOpenModelKey = () => {}; export const prependHistoryRecord = () => {};
export const paintTableColsControl = () => {}; export const setTier2Session = () => {}; export const clearTier2Session = () => {};
export const resetHistoryState = () => {}; export const resetHistoryForOpen = () => {}; export const _syncHistoryOrder = () => {};
export const getHistoryTab = () => 'benchmark'; export const _setHistoryTab = () => {};
export const getBenchmarkHistory = () => []; export const getHealthTableRows = () => [];
""",
}

_MODAL_TARGETS = ("state", "utils", "format", "chart", "dom", "api", "tooltips", "modal-ranges", "datepicker", "modal-history")


def _write_modal_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _MODAL_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    write_real_module("format", stubs / "format.mjs", redirects={
        "./state.js": "./state.mjs", "./utils.js": "./utils.mjs",
    })
    write_real_module("status", tmp_path / "status.mjs", redirects={
        "./state.js": "./stubs/state.mjs", "./format.js": "./stubs/format.mjs",
    })
    src = _read("modal.js")
    for target in _MODAL_TARGETS:
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    src = src.replace("'./status.js'", "'./status.mjs'")
    (tmp_path / "modal.mjs").write_text(src, encoding="utf-8")


def test_provider_text_owns_its_ellipsis_and_the_title_stacks_at_compact():
    """S5-3: an anonymous flex item cannot paint `text-overflow: ellipsis`.

    ``.provider-link`` declared the ellipsis but its provider text was a bare
    text node inside an inline-flex row, so the link clipped mid-word (``Autc``
    at 844/root16) and squeezed the model name to 57 px at 320/root32. The text
    is now its own span, the compact identity row wraps the name onto its own
    line, and the desktop title floor is ``min(18rem, 100%)`` so it can never
    overlap the close reserve at 640/root32.
    """
    dom = _read("dom.js")
    body = re.search(r"(?:export )?function providerName\((.*?)\n\}", dom, re.S).group(1)
    module = (
        "const esc = (v) => String(v ?? '').replace(/&/g, '&amp;')"
        ".replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\"/g, '&quot;');\n"
        "const slug = (s) => String(s).toLowerCase();\n"
        "const registerTextTip = () => {};\n"
        "export function providerName(" + body + "\n}\n"
    )
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "prov.mjs").write_text(module, encoding="utf-8")
        _run_plain_node(Path(tmp), r"""
import assert from 'node:assert/strict';
const P = await import('./prov.mjs');
const linked = P.providerName('Autoloops', 'https://example.test', 'text-text-primary', '/logo.png', '');
assert.match(linked, /<span class="provider-name-text">Autoloops<\/span>/, linked);
assert.ok(linked.indexOf('provider-name-text') < linked.indexOf('</a>'), linked);
const plain = P.providerName('A & B', '', '', '', '');
assert.match(plain, /<span class="provider-name-text">A &amp; B<\/span>/, plain);
console.log('provider text owner ok');
""")

    rules = _index_style_rules()

    def bodies(selector: str, compact: bool = False) -> list[str]:
        return [
            body for context, rule_selector, body in rules
            if rule_selector == selector
            and (not compact or any("max-width: 639px" in c for c in context))
        ]

    text = bodies(".provider-name-text")
    assert text, "index.html has no .provider-name-text owner"
    css = " ".join(text)
    for declaration in (
        "display: inline-block",
        "max-width: 100%",
        "min-width: 0",
        "overflow: hidden",
        "text-overflow: ellipsis",
        "white-space: nowrap",
    ):
        assert declaration in css, f".provider-name-text is missing `{declaration}`: {css}"

    assert any(
        "flex-wrap: wrap" in body
        for body in bodies("#modal-title > span:first-child")
    ), "the identity row still forces provider and name onto one line"
    assert any(
        "flex: 1 1 100%" in body
        for body in bodies("#modal-title .modal-title-name", compact=True)
    ), "the compact model name does not get its own full-width line"
    assert any(
        "flex: 0 1 auto" in body
        for body in bodies("#modal-title .provider-link, #modal-title .provider-name-text",
                           compact=True)
    ), "the compact provider cannot shrink to an ellipsis under the close reserve"

    desktop = re.search(
        r"@media \(min-width: 640px\) \{ \.modal-header-title \{([^}]*)\}",
        (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    )
    assert desktop and "min-width: min(18rem, 100%)" in desktop.group(1), (
        "the desktop title floor can overlap the close reserve"
    )


def test_modal_title_is_phrasing_content_with_one_separator(tmp_path):
    """A <div> inside the <h2> was invalid and the name ran the parts together."""
    modal = _read("modal.js")
    title_block = re.search(r"(?:export )?function _modalTitleHTML\(entry\) \{(.*?)\n\}", modal, re.S).group(1)
    assert "<div" not in title_block, "_modalTitleHTML still emits a block element"
    assert 'class="visually-hidden">model id: ' in title_block, "the model id needs its one separator label"
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert re.search(r'<h2 id="modal-title"', index), "#modal-title must stay a heading"
    assert _rule_bodies(".visually-hidden"), "index.html must own the visually-hidden rule"
    # The name is sized by its slot, not the viewport: a three-line clamp keeps
    # the full identity when the close/right cluster leaves less than one line,
    # and paints one line whenever the slot has room. No breakpoint reintroduces
    # a nowrap ellipsis.
    assert 'class="modal-title-name text-text-secondary"' in title_block, (
        "the display name has no truncation hook"
    )
    trunc = _rule_bodies(".modal-title-name")
    assert trunc, "index.html has no .modal-title-name rule"
    css = " ".join(trunc)
    assert re.search(r"overflow:\s*hidden", css), ".modal-title-name does not clip"
    assert re.search(r"white-space:\s*normal", css), ".modal-title-name cannot wrap"
    assert re.search(r"overflow-wrap:\s*anywhere", css), ".modal-title-name cannot break a long token"
    assert re.search(r"max-height:\s*4\.8lh", css), ".modal-title-name lost its measured identity budget"
    assert not re.search(r"white-space:\s*nowrap", css), ".modal-title-name reverted to nowrap"
    assert re.search(r"min-width:\s*0", css), ".modal-title-name cannot shrink in the flex row"
    assert "_setModalTitle(titleEl, entry);" in modal
    assert "_setModalTitle(document.getElementById('modal-title'), entry);" in modal
    assert "el.innerHTML = _modalTitleHTML(entry);" in modal
    _write_modal_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.window = { innerWidth: 1280, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.document = {
  addEventListener() {}, removeEventListener() {}, getElementById: () => null, querySelector: () => null,
  querySelectorAll: () => [], createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, setAttribute() {} }),
  body: { appendChild() {} },
};
globalThis.localStorage = { getItem: () => null, setItem() {} };
const M = await import('./modal.mjs');
const html = M._modalTitleHTML({ provider: 'Prov', name: 'Flash', model_id: 'deepseek-v4.1-flash' });
const tags = [...html.matchAll(/<\/?([a-zA-Z][\w-]*)/g)].map((m) => m[1].toLowerCase());
const block = [...new Set(tags)].filter((t) => !['span', 'a', 'img', 'svg', 'path'].includes(t));
assert.deepEqual(block, [], 'heading content is not phrasing-only: ' + block);
const text = html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
assert.ok(text.endsWith('Flash model id: deepseek-v4.1-flash'), 'accessible name: ' + text);
assert.ok(!text.includes('Flashdeepseek'), 'the display name and model id ran together: ' + text);
assert.equal((text.match(/model id:/g) || []).length, 1, 'the name has more than one separator: ' + text);
console.log('modal title ok');
""")


def test_modal_keeps_the_first_opener_for_its_whole_lifetime(tmp_path):
    """A model switch from a toast discarded the dialog's focus-return target.

    A toast paints above the modal (z-index 55 over 50) and opens another model
    while the dialog is open. openModal captured `document.activeElement` on
    every call, so the second open replaced the card button with #modal-close
    inside the panel, and close then tried to focus a control in the hidden
    dialog. The first opener is now kept; a missing opener falls back to the
    results region the skip link targets.
    """
    modal = _read("modal.js")
    assert "if (!modalEl || modalEl.classList.contains('hidden')) {" in modal, (
        "openModal captures the return target on every open again"
    )
    assert "const focusTarget = _returnFocusEl && _returnFocusEl.isConnected" in modal
    assert "document.getElementById('provider-sections');" in modal, (
        "the disconnected-opener fallback is not the results landmark"
    )

    _write_modal_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.HTMLElement = class HTMLElement {};
const makeClassList = () => {
  const s = new Set();
  return { add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c),
    toggle: (c, on) => { if (on === undefined) { s.has(c) ? s.delete(c) : s.add(c); } else if (on) s.add(c); else s.delete(c); } };
};
const makeEl = (extra = {}) => Object.assign(new HTMLElement(), {
  className: '', innerHTML: '', textContent: '', hidden: false, dataset: {}, style: {}, attrs: {},
  classList: makeClassList(), focused: 0, scrollTop: 0, offsetWidth: 100, isConnected: true,
  setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k] ?? null; },
  removeAttribute(k) { delete this.attrs[k]; }, remove() {}, addEventListener() {}, removeEventListener() {},
  querySelector: () => null, querySelectorAll: () => [], contains: () => false,
  focus() { this.focused += 1; globalThis.document.activeElement = this; },
  getBoundingClientRect: () => ({ top: 0, left: 0, width: 0, height: 0, bottom: 0 }),
  ...extra,
});
const byId = new Map();
for (const id of ['modal','modal-title','modal-chk','modal-badges','modal-decor','modal-close',
                  'modal-body','modal-scroll','modal-deferred','modal-info','provider-sections']) {
  byId.set(id, makeEl());
}
const modalEl = byId.get('modal');
modalEl.classList.add('hidden');
const closeBtn = byId.get('modal-close');
const opener = makeEl();
const results = byId.get('provider-sections');
globalThis.window = { innerWidth: 1280, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.document = {
  addEventListener() {}, removeEventListener() {},
  getElementById: (id) => byId.get(id) ?? null,
  querySelector: () => null, querySelectorAll: () => [],
  createElement: () => makeEl(), body: { appendChild() {} },
  activeElement: null,
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.requestAnimationFrame = (cb) => { cb(); return 1; };
const S = await import('./stubs/state.mjs');
S.state._modelMap = {
  'P::a': { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' },
  'P::b': { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' },
};
S.state.models = Object.values(S.state._modelMap);
S.state.metrics = {};
S.state.timeRanges = [];
S.state.timeRangeDefaults = {};
const M = await import('./modal.mjs');

// First open: the card button is the opener. The module's own rAF then parks
// focus on #modal-close, which is where the second open starts from.
globalThis.document.activeElement = opener;
M.openModal('P::a');
assert.equal(globalThis.document.activeElement, closeBtn, 'the dialog did not take focus');
M.openModal('P::b');          // a toast click, dialog still open
closeBtn.focused = 0;
M.closeModal();
assert.equal(opener.focused, 1, 'focus did not return to the original opener');
assert.equal(closeBtn.focused, 0, 'focus was sent into the hidden dialog');
assert.equal(globalThis.document.activeElement, opener);

// The opener left the page: focus falls back to the focusable results region.
opener.isConnected = false;
globalThis.document.activeElement = opener;
M.openModal('P::a');
assert.equal(globalThis.document.activeElement, closeBtn);
M.closeModal();
assert.equal(results.focused, 1, 'a missing opener left focus on <body>');
assert.equal(globalThis.document.activeElement, results);
console.log('modal focus return ok');
""")


def test_toast_dismiss_meets_the_24px_target():
    """WCAG 2.2 target size: the dismiss glyph was ~14x16 CSS px."""
    bodies = _rule_bodies(".toast-dismiss")
    assert len(bodies) >= 2, "expected the base rule and the mobile override"
    base = next((body for body in bodies if "font-size" in body), None)
    assert base, "the .toast-dismiss base rule is missing"
    for prop in ("min-width", "min-height"):
        match = re.search(rf"{prop}:\s*(\d+)px", base)
        assert match, f".toast-dismiss has no {prop}"
        assert int(match.group(1)) >= 24, f".toast-dismiss {prop} is below 24px"
    assert re.search(r"display:\s*flex", base)
    assert re.search(r"align-items:\s*center", base)
    assert re.search(r"justify-content:\s*center", base)
    for body in bodies:
        if body is base:
            continue
        assert not re.search(r"(?:^|[;{])\s*(?:min-)?(?:width|height)\s*:", body), (
            "a responsive override must not shrink the dismiss target"
        )


# ── The full audit result survives a stripped /api/metrics poll ─────────────
# Regression: `setMetrics` merged the ephemeral fields only when the incoming one
# was undefined, but `/api/metrics` always ships `last_audit_result` through
# `stats.lightweight_audit()` (no `suites`). The modal's full result from
# `/api/audit` was overwritten and LAST AUDITS vanished on the next re-render.

def _write_modal_audit_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _MODAL_STUBS.items():
        if name == "state.mjs":
            continue
        (stubs / name).write_text(body, encoding="utf-8")
    # The audit harness runs the real state.js; format.js must read that same
    # module (and the real utils.js beside it), not the plain-modal stubs.
    write_real_module("format", stubs / "format.mjs", redirects={
        "./state.js": "../state.mjs", "./utils.js": "../utils.js",
    })
    # state.js and utils.js are the real modules (leaf chain): the merge owner
    # and the collapsible renderer must run as code.
    (tmp_path / "utils.js").write_text(_read("utils.js"), encoding="utf-8")
    state_src = _read("state.js")
    (tmp_path / "state.mjs").write_text(state_src, encoding="utf-8")
    write_real_module("status", tmp_path / "status.mjs", redirects={
        "./state.js": "./state.mjs", "./format.js": "./stubs/format.mjs",
    })
    src = _read("modal.js").replace("'./state.js'", "'./state.mjs'")
    for target in ("format", "chart", "dom", "api", "tooltips", "modal-ranges", "modal-history"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    src = src.replace("'./status.js'", "'./status.mjs'")
    # The picker uses the real module and the real utils chain, like state.js.
    (tmp_path / "datepicker.js").write_text(_read("datepicker.js"), encoding="utf-8")
    (tmp_path / "modal.mjs").write_text(src, encoding="utf-8")


def test_metrics_poll_keeps_the_full_audit_result(tmp_path):
    modal = _read("modal.js")
    assert "export function _modalInfoHTML(entry, data)" in modal

    _write_modal_audit_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.window = { innerWidth: 1280, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.document = {
  addEventListener() {}, removeEventListener() {}, getElementById: () => null, querySelector: () => null,
  querySelectorAll: () => [], createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, setAttribute() {} }),
  body: { appendChild() {} },
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.HTMLElement = class HTMLElement {};
globalThis.IntersectionObserver = class { observe() {} disconnect() {} unobserve() {} };
globalThis.requestAnimationFrame = (cb) => { cb(0); return 1; };
globalThis.cancelAnimationFrame = () => {};

const S = await import('./state.mjs');
const M = await import('./modal.mjs');
S.state.auditEnabled = true;
const entry = { id: 'P::m', provider: 'P', name: 'M', model_id: 'm' };
S.state._modelMap['P::m'] = entry;
S.state.models = [entry];

// /api/audit (modal open) ships suites + evals.
S.setMetrics({ 'P::m': {
  last_audit_epoch: 100,
  last_audit_result: {
    ts_epoch: 100,
    suites: [{ suite: 'synbad', passed: 2, total: 2, pass_rate: 1, evals: [{ name: 'reasoning/tone', passed: true }] }],
  },
} });
const before = M._modalInfoHTML(entry, S.state.metrics['P::m']);
assert.ok(before.includes('LAST AUDITS'), 'the full audit section did not render: ' + before);
assert.ok(before.includes('reasoning/tone'), 'the full audit evals did not render: ' + before);

// The next /api/metrics poll carries the lightweight summary (no suites).
S.setMetrics({ 'P::m': {
  last_audit_epoch: 100,
  last_audit_result: { ts_epoch: 100, passed: 2, total: 2, pass_rate: 1 },
} });
const after = M._modalInfoHTML(entry, S.state.metrics['P::m']);
assert.ok(after.includes('LAST AUDITS'), 'a stripped metrics poll erased LAST AUDITS');
assert.ok(after.includes('reasoning/tone'), 'a stripped metrics poll erased the audit evals');
assert.equal(S.state.metrics['P::m'].last_audit_result.suites.length, 1,
  'setMetrics replaced the full result with the summary');

// The server's retention projection can clear the slot: an explicit null is
// authoritative and must remove the cached full record and LAST AUDITS.
S.setMetrics({ 'P::m': { last_audit_epoch: null, last_audit_result: null } });
assert.equal(S.state.metrics['P::m'].last_audit_result, null,
  'an explicit null did not clear the cached full audit');
assert.equal(S.state.metrics['P::m'].last_audit_epoch, null);
const cleared = M._modalInfoHTML(entry, S.state.metrics['P::m']);
assert.ok(!cleared.includes('LAST AUDITS'), 'a purged audit still rendered LAST AUDITS: ' + cleared);
assert.ok(!cleared.includes('reasoning/tone'), 'a purged audit still rendered its evals');
console.log('audit merge ok');
""")


# ── History sort headers and day separators are keyboard operable ────────────

def test_history_sort_headers_and_day_separators_are_keyboard_controls(tmp_path):
    """Regression: sortable `<th>` elements had no focus target (only some had a
    tooltip tabindex) and day separators were pointer-only `<div>`/`<tr>` rows,
    so neither could be operated from the keyboard."""
    history = _read("modal-history.js")
    assert '<button type="button" class="hist-sort-btn"' in history
    assert 'aria-sort="none"' in history
    assert "el.setAttribute('aria-sort', 'none')" in history
    assert "data-day-toggle" in history and 'aria-expanded="true"' in history
    assert "toggle.setAttribute('aria-expanded', String(!collapsed))" in history
    assert "toggle.setAttribute('aria-expanded', 'false')" in history

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.__fetches = [];
globalThis.fetch = () => new Promise(() => {});
const attrs = new Map();
const headers = new Map();
for (const sort of ['time', 'ttft', 'tps', 'stalls', 'p99', 'batch', 'tail']) {
  const ind = { textContent: '' };
  const el = {
    dataset: { sort },
    setAttribute(k, v) { attrs.set(sort + ':' + k, String(v)); },
    getAttribute(k) { return attrs.get(sort + ':' + k) ?? null; },
    removeAttribute(k) { attrs.delete(sort + ':' + k); },
    querySelector: (sel) => (sel === '.sort-ind' ? ind : null),
  };
  headers.set(sort, el);
}
document.querySelectorAll = (sel) => (sel === '#history-grid th[data-sort]' ? [...headers.values()] : []);
const H = await import('./modal-history.mjs');

const html = H._headerHTML();
const ths = [...html.matchAll(/<th\b([^>]*)>([\s\S]*?)<\/th>/g)];
assert.ok(ths.length >= 2, 'no sortable headers rendered');
for (const [, tagAttrs, body] of ths) {
  if (!/data-sort="/.test(tagAttrs)) continue;
  assert.match(tagAttrs, /aria-sort="none"/, 'a sortable header has no aria-sort');
  assert.match(body, /<button type="button" class="hist-sort-btn"/,
    'a sortable header has no focusable control: ' + body);
}

H._updateSortHeaders();
assert.equal(attrs.get('time:aria-sort'), 'descending');
for (const sort of ['ttft', 'tps', 'stalls', 'p99', 'batch', 'tail']) {
  assert.equal(attrs.get(sort + ':aria-sort'), 'none', sort + ' did not reset aria-sort to none');
}

const row = { timestamp: '2026-01-01T12:00:00.000Z', ts_epoch: 1767268800, success: true, tps: 1 };
const rows = H._historyRowsHTML([row]);
assert.match(rows, /<button type="button" class="hist-day-inner" data-day-toggle [^>]*aria-expanded="true"/,
  'the table day separator is not a focusable control: ' + rows);
const accordion = H._accordionItems([row]);
assert.match(accordion, /<button type="button" class="day-sep-acc"[^>]*data-day-toggle [^>]*aria-expanded="true"/,
  'the accordion day separator is not a focusable control: ' + accordion);
console.log('history keyboard controls ok');
""")


def test_history_table_has_an_accessible_name_and_column_scope(tmp_path):
    """Regression: `#history-grid` had no accessible name and its `<th>` cells
    carried `aria-sort` without `scope="col"`, so a screen reader could not say
    which table it was in (the modal has charts and three tab groups around it)
    or which axis a header cell describes.

    The name must follow the active tab, and the visible "History" label stays
    the only printed one: the caption is visually hidden and lives in the same
    owner that renders the headers, so a re-render cannot leave it stale.
    """
    history = _read("modal-history.js")
    assert '<caption class="visually-hidden">' in history
    assert 'scope="col"' in history

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
globalThis.fetch = () => new Promise(() => {});
const H = await import('./modal-history.mjs');

for (const [tab, word] of [['benchmark', 'Benchmark'], ['health', 'Health']]) {
  H._setHistoryTab(tab);
  const html = H._headerHTML();
  assert.match(html, /^<caption class="visually-hidden">[^<]*<\/caption><thead>/,
    tab + ': the caption is missing or not first in the table: ' + html.slice(0, 120));
  const caption = html.match(/<caption[^>]*>([^<]*)<\/caption>/)[1];
  assert.equal(caption, word + ' history', tab + ': the table name names the wrong tab');
  const ths = [...html.matchAll(/<th\b([^>]*)>/g)];
  assert.ok(ths.length >= 2, tab + ': no header cells rendered');
  for (const [, tagAttrs] of ths) {
    assert.match(tagAttrs, /scope="col"/, tab + ': a header cell has no column scope: ' + tagAttrs);
  }
}
console.log('history table name ok');
""")


# ── Only rows with something to reveal are accordion controls ───────────────

def test_health_accordion_rows_without_detail_are_not_buttons(tmp_path):
    """Regression: every clean health row was a focusable `<button>`.

    `_HEALTH_ACC_DETAIL` is empty and a clean success message is '', so
    `hasDetail` was false while the row still rendered a button with no
    `data-acc-toggle`, no `aria-expanded` and an always-hidden detail panel — a
    dead focus stop announced as a button on the primary phone view. A row with
    detail stays a native button (Enter/Space dispatch the click the handler
    binds); a row without detail is a plain element outside the tab order.
    """
    history = _read("modal-history.js")
    assert "const summaryTag = hasDetail ? 'button' : 'div';" in history
    assert "const summaryAttrs = hasDetail" in history
    assert "no button semantics" in history

    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
const H = await import('./modal-history.mjs');
H._setHistoryTab('health');

function item(html) {
  const i = html.indexOf('<div class="acc-item');
  assert.ok(i >= 0, 'no accordion item rendered: ' + html);
  return html.slice(i);
}
const clean = item(H._accordionItems([
  { timestamp: '2026-11-30T10:00:00Z', ts_epoch: 1, success: true, ttft_ms: 220, test_type: 'health' },
]));
assert.ok(!clean.includes('<button'), 'a clean health row is still a button: ' + clean);
assert.ok(!clean.includes('data-acc-toggle'), clean);
assert.ok(!clean.includes('aria-expanded'), clean);
assert.ok(!clean.includes('data-focus-key'), 'a clean health row is still a tab stop: ' + clean);
assert.ok(!clean.includes('class="hidden"'), 'a clean health row still emits an empty hidden panel: ' + clean);
assert.match(clean, /<div class="w-full flex items-center justify-between px-2 py-2 text-left">/,
  'the non-interactive row lost its layout: ' + clean);

const degraded = item(H._accordionItems([
  { timestamp: '2026-11-30T09:00:00Z', ts_epoch: 0, success: true, degraded: true, ttft_ms: 300, test_type: 'health' },
]));
assert.match(degraded,
  /<button type="button" data-focus-key="row:acc:[^"]+" data-acc-toggle data-acc-key="[^"]*" aria-expanded="false"/,
  'a degraded health row is not an accordion control: ' + degraded);

// The real handler. Enter/Space on a native button dispatch this same click.
const attrs = new Map([['aria-expanded', 'false']]);
const detail = { hidden: true, classList: { toggle(cls, on) { detail.hidden = on; } } };
const btn = {
  dataset: { accKey: 'row' },
  getAttribute: (k) => attrs.get(k) ?? null,
  setAttribute: (k, v) => attrs.set(k, String(v)),
  nextElementSibling: detail,
  querySelector: () => null,
  addEventListener: (type, fn) => { if (type === 'click') btn._click = fn; },
};
document.querySelectorAll = (sel) => (sel === '[data-acc-toggle]' ? [btn] : []);
H._bindAccordionToggles();
btn._click();
assert.equal(attrs.get('aria-expanded'), 'true', 'expand did not update aria-expanded');
assert.equal(detail.hidden, false, 'expand did not reveal the detail panel');
btn._click();
assert.equal(attrs.get('aria-expanded'), 'false', 'collapse did not update aria-expanded');
assert.equal(detail.hidden, true, 'collapse did not hide the detail panel');
console.log('health accordion affordance ok');
""")


# ── Every modal button carries an accessible name ───────────────────────────

def test_every_modal_button_has_an_accessible_name(tmp_path):
    """The two icon-only date-range buttons announced nothing but their SVG."""
    failures = []
    for name in ("modal.js", "modal-ranges.js", "datepicker.js"):
        source = _read(name)
        for tag_attrs, body in re.findall(r"<button\b([^>]*)>(.*?)</button>", source, re.S):
            if re.search(r'aria-label="[^"]+"', tag_attrs) or "aria-labelledby=" in tag_attrs:
                continue
            text = re.sub(r"<[^>]+>", "", body).strip()
            if not text:
                failures.append(f"{name}: <button{tag_attrs}>")
    assert not failures, "modal buttons with no accessible name:\n" + "\n".join(failures)

    modal = _read("modal.js")
    ranges = _read("modal-ranges.js")
    # Both the chart and history custom pills are produced by the one builder,
    # which owns the escaped accessible name.
    assert 'aria-label="${customLabel}"' in ranges
    assert "esc(HELP.customDateRange)" in modal
    assert "_rangePillsHTML(ranges, rangeKey, availableRanges, 'range', esc(HELP.customDateRange))" in modal
    assert "ranges, initialHistRange, historyRanges, 'hist-range'," in modal

    _write_ranges_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const R = await import('./modal-ranges.mjs');
const ranges = [
  { key: '1h', label: '1h', seconds: 3600 },
  { key: 'max', label: 'Max', seconds: 0 },
];
const html = R._rangePillsHTML(ranges, 'max', ['1h', 'max'], 'range', 'Select a custom date range');
const buttons = [...html.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)];
assert.equal(buttons.length, 3);
for (const [, tagAttrs, body] of buttons) {
  const label = (tagAttrs.match(/aria-label="([^"]*)"/) || [])[1] || '';
  const text = body.replace(/<[^>]+>/g, '').trim();
  assert.ok(label || text, 'a range pill has no accessible name: <button' + tagAttrs + '>');
}
const custom = buttons.find(([, a]) => /data-range="custom"/.test(a));
assert.ok(custom, 'the custom-range pill is missing');
assert.match(custom[1], /aria-label="Select a custom date range"/);
console.log('range pill names ok');
""")


# ── History presets come from the same list the default resolver uses ───────
# Regression: the history row rendered custom + All only. A model advertising
# 30d/90d/max could reach 90d only through a saved/custom state, and a
# history-only 90d had no control at all.

def test_history_presets_come_from_history_ranges(tmp_path):
    modal = _read("modal.js")
    ranges = _read("modal-ranges.js")
    assert "const historyPillsHTML = _rangePillsHTML(" in modal, (
        "the history row does not render its range presets through the shared pill builder"
    )
    assert "ranges, initialHistRange, historyRanges, 'hist-range'," in modal
    assert "_histAllControlHTML" not in modal
    assert "_histAllControlHTML" not in ranges, (
        "the one-off All control survived beside the shared preset owner"
    )
    assert "document.querySelectorAll('[data-hist-range]')" in modal
    assert "_applyHistRange(key)" in modal
    # The chart keeps its own eligibility list and cannot gain history-only keys.
    assert "_rangePillsHTML(ranges, rangeKey, availableRanges, 'range', esc(HELP.customDateRange))" in modal
    assert "_updatePillUI('hist-range', rangeKey)" in ranges
    assert "_updatePillUI('hist-range', 'custom')" in ranges
    assert 'id="hist-empty-note"' in modal
    assert "_renderHistEmptyNote(history ? history.length : 0)" in ranges

    _write_ranges_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const R = await import('./modal-ranges.mjs');

const ranges = [
  { key: '30d', label: '30d', seconds: 2592000 },
  { key: '90d', label: '90d', seconds: 7776000 },
  { key: 'max', label: 'All', seconds: 0 },
];
const keys = (html) => [...html.matchAll(/data-hist-range="([^"]+)"/g)].map(m => m[1]);

const hist = R._rangePillsHTML(
  ranges, '90d', ['30d', '90d', 'max'], 'hist-range', 'Select a custom date range.',
  true, R._isHistoryRangeEligible,
);
assert.deepEqual(keys(hist), ['30d', '90d', 'max', 'custom']);
assert.match(hist, /class="chart-view-pill active"[^>]*data-hist-range="90d"/, hist);
assert.match(hist, /data-hist-range="90d"[^>]*aria-pressed="true"/, hist);
assert.match(hist, /data-hist-range="30d"[^>]*aria-pressed="false"/, hist);
assert.match(hist, /data-hist-range="custom"[^>]*aria-label="Select a custom date range\."/);

const maxOnly = R._rangePillsHTML(
  ranges, 'max', ['max'], 'hist-range', 'Select a custom date range.',
  true, R._isHistoryRangeEligible,
);
assert.deepEqual(keys(maxOnly), ['max', 'custom'], maxOnly);
assert.doesNotMatch(maxOnly, /data-hist-range="(30d|90d)"/, maxOnly);

// The chart's list is separate: a history-only 90d must not appear there.
const chart = R._rangePillsHTML(ranges, 'max', ['max'], 'range', 'Select a custom date range.');
assert.deepEqual(keys(chart), [], 'the chart never emits data-hist-range');
assert.match(chart, /data-range="max"/);
assert.doesNotMatch(chart, /data-range="(30d|90d)"/);
console.log('history presets ok');
""")


# ── The mobile notification sheet is a modal dialog ─────────────────────────
# Regression: `_openNotifPanel` showed the backdrop on small screens but the
# panel never published aria-modal and nothing trapped Tab, so keyboard focus
# walked into the page behind the sheet.

_NOTIF_STUBS = {
    "api.mjs": """
export const api = async (path, opts = {}) => {
  (globalThis.__apiCalls ??= []).push({
    path, method: opts.method || 'GET', body: opts.body,
  });
  return null;
};
export const pushValidateAction = () => 'keep';
export const validatePushSubscription = async () => 'unknown';
""",
    "cache.mjs": "export const cacheGet = async () => null;\nexport const cacheSet = () => {};\n",
    "modal-loader.mjs": "export const openModal = () => {};\n",
    "prefs.mjs": """
export const buildNotifPrefs = () => ({ enabled: false });
export const syncWSPrefs = () => {};
""",
}


def _write_notif_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _NOTIF_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    # notifications.js reads format.js at module link time; the production module
    # (with its real state.js/utils.js beside this harness) is the only export
    # list that cannot lag a new import.
    write_real_module("format", stubs / "format.mjs", redirects={
        "./state.js": "../state.js", "./utils.js": "../utils.js",
    })
    # state.js and utils.js are the real leaf modules: the prefs store and the
    # focus-trap owner must run as code.
    (tmp_path / "state.js").write_text(_read("state.js"), encoding="utf-8")
    (tmp_path / "utils.js").write_text(_read("utils.js"), encoding="utf-8")
    src = _read("notifications.js")
    for target in ("format", "api", "cache", "modal-loader", "prefs"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "notifications.mjs").write_text(src, encoding="utf-8")


def test_harness_format_module_carries_every_import(tmp_path):
    """A harness copy must not lag a production import again.

    The hand-kept format stub did not export `_fmtMs`/`fmtLatency` and the modal
    harness had no status module at all, so unrelated tests failed with a Node
    SyntaxError/ERR_MODULE_NOT_FOUND that named the harness instead of the
    missing symbol. Each harness now writes the real module with only its leaf
    imports redirected; this guard compares the generated copy and the real
    module against what the consumer imports and names any missing export. Pure
    Python: a static export comparison is exactly the ES module link contract
    and stays deterministic without a Node process.
    """
    cases = (
        ("modal", _write_modal_harness, "modal.js", ("format", "status")),
        ("audit-modal", _write_modal_audit_harness, "modal.js", ("format", "status")),
        ("notifications", _write_notif_harness, "notifications.js", ("format",)),
        ("dom", _write_dom_harness, "dom.js", ("format", "status")),
        ("modal-runtime", _write_modal_runtime_harness, "modal.js", ("status",)),
    )
    for label, writer, consumer, modules in cases:
        root = tmp_path / label
        root.mkdir()
        writer(root)
        for module in modules:
            harness = (root / "stubs" / f"{module}.mjs" if module == "format"
                       else root / f"{module}.mjs")
            assert_harness_module_surface(module, consumer, harness, label)


def test_every_status_consumer_matches_the_real_module():
    """Every production consumer imports only names the real status.js exports.

    This is the production half of the harness guard: a consumer gaining an
    import the presentation module does not publish fails here, with the symbol
    named, instead of at Node link time.
    """
    real = format_export_names(_read("status.js"))
    for consumer in ("modal.js", "dom.js", "chart-helpers.js", "filter.js", "help.js"):
        wanted = named_imports(_read(consumer), "status")
        assert wanted, f"{consumer} no longer imports ./status.js"
        assert not wanted - real, (
            f"{consumer} imports names frontend/js/status.js does not export: "
            f"{sorted(wanted - real)}"
        )


_NOTIF_PRELUDE = r"""
import assert from 'node:assert/strict';
const listeners = {};
const makeClassList = () => {
  const s = new Set();
  return {
    add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c),
    toggle: (c, on) => { if (on === undefined) { s.has(c) ? s.delete(c) : s.add(c); } else if (on) s.add(c); else s.delete(c); },
  };
};
const makeEl = (extra = {}) => {
  const attrs = {};
  const el = {
    id: '', innerHTML: '', textContent: '', style: {}, dataset: {}, hidden: false,
    offsetParent: {}, focused: false, handlers: {}, classList: makeClassList(),
    tabIndex: 0,
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(t, h) { (el.handlers[t] ||= []).push(h); },
    removeEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    focus() { el.focused = true; },
    getBoundingClientRect: () => ({ top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }),
    getClientRects: () => [{}],
    contains() { return false; },
    appendChild() {}, remove() {},
    ...extra,
  };
  return el;
};
const byId = new Map();
const panel = makeEl({ id: 'notif-panel' });
const backdrop = makeEl({ id: 'notif-backdrop' });
const notifyBtn = makeEl({ id: 'notify-btn' });
const settingsBody = makeEl({ id: 'notif-settings-body' });
byId.set('notif-panel', panel);
byId.set('notif-backdrop', backdrop);
byId.set('notify-btn', notifyBtn);
byId.set('notif-settings-body', settingsBody);
globalThis.document = {
  addEventListener(t, h) { (listeners[t] ||= []).push(h); },
  removeEventListener() {},
  getElementById(id) {
    if (!byId.has(id)) byId.set(id, makeEl({ id }));
    return byId.get(id);
  },
  querySelector: () => null,
  querySelectorAll: (sel) => (sel === '[aria-modal="true"]'
    ? [...byId.values()].filter((el) => el.getAttribute('aria-modal') === 'true')
    : []),
  body: { classList: makeClassList(), appendChild() {} },
  activeElement: null,
};
globalThis.getComputedStyle = (el) => ({
  display: el.hidden ? 'none' : 'flex', visibility: 'visible', zIndex: '60',
});
const mqHandlers = [];
const setViewport = (w) => {
  globalThis.window.innerWidth = w;
  for (const h of mqHandlers) h({ matches: w < 640 });
};
globalThis.__setViewport = setViewport;
globalThis.window = {
  innerWidth: 360, addEventListener() {}, removeEventListener() {},
  // The compact read is matchMedia-backed, so the double must answer from the
  // viewport the test sets rather than a fixed desktop answer, and expose the
  // change listener so a crossing can be fired the way a browser fires it.
  matchMedia: () => ({
    get matches() { return globalThis.window.innerWidth < 640; },
    addEventListener(t, h) { if (t === 'change') mqHandlers.push(h); },
    removeEventListener() {},
  }),
};
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
globalThis.requestAnimationFrame = (cb) => cb();
globalThis.setTimeout = (cb) => { cb(); return 0; };
globalThis.clearTimeout = () => {};
const fire = (el, type, event = {}) => {
  const handlers = (el.handlers || {})[type] || [];
  assert.ok(handlers.length, `no ${type} handler was registered`);
  for (const h of handlers) h({ target: el, preventDefault() {}, stopPropagation() {}, ...event });
};
"""


def test_mobile_notification_sheet_traps_focus_and_is_modal(tmp_path):
    notif = _read("notifications.js")
    assert "_setPanelModal(!!(backdrop && isSheet))" in notif
    assert "_setPanelModal(false);" in notif
    assert "trapTabIn(panel, e)" in notif

    _write_notif_harness(tmp_path)
    _run_plain_node(tmp_path, _NOTIF_PRELUDE + r"""
const N = await import('./notifications.mjs');
N.initNotifSystem();

fire(notifyBtn, 'click');
assert.ok(panel.classList.contains('open'), 'the bell did not open the panel');
assert.ok(backdrop.classList.contains('open'), 'the mobile backdrop is not shown');
assert.equal(panel.getAttribute('aria-modal'), 'true', 'the mobile sheet is not a modal dialog');

// Tab from the last focusable stays inside the sheet.
const first = makeEl();
const last = makeEl();
panel.querySelectorAll = () => [first, last];
document.activeElement = last;
let prevented = 0;
listeners.keydown[0]({ key: 'Tab', shiftKey: false, preventDefault: () => { prevented++; } });
assert.equal(prevented, 1, 'Tab escaped the mobile sheet');
assert.equal(first.focused, true, 'focus did not wrap to the first control');

N.closeNotifPanel();
assert.equal(panel.getAttribute('aria-modal'), null, 'closing the sheet left aria-modal behind');
document.activeElement = last;
prevented = 0;
listeners.keydown[0]({ key: 'Tab', shiftKey: false, preventDefault: () => { prevented++; } });
assert.equal(prevented, 0, 'the trap stayed active after the sheet closed');

// The desktop popover is not modal and does not trap Tab.
window.innerWidth = 1280;
fire(notifyBtn, 'click');
assert.equal(panel.getAttribute('aria-modal'), null, 'the desktop popover was marked modal');
document.activeElement = last;
prevented = 0;
listeners.keydown[0]({ key: 'Tab', shiftKey: false, preventDefault: () => { prevented++; } });
assert.equal(prevented, 0, 'the desktop popover trapped Tab');
console.log('notif sheet modal ok');
""")


def test_every_notification_switch_has_a_non_empty_accessible_name(tmp_path):
    _write_notif_harness(tmp_path)
    _run_plain_node(tmp_path, _NOTIF_PRELUDE + r"""
const N = await import('./notifications.mjs');
N.initNotifSystem();
const html = settingsBody.innerHTML;
assert.ok(html.includes('role="switch"'), 'the settings body rendered no switches');

const idText = new Map();
for (const [, id, text] of html.matchAll(/\bid="([^"]+)"[^>]*>([^<]*)</g)) {
  idText.set(id, text.replace(/<[^>]+>/g, '').trim());
}
const switches = [...html.matchAll(/<button\b([^>]*\brole="switch"[^>]*)>/g)];
assert.ok(switches.length >= 4, 'expected the master, alert, popup, and push switches');
for (const [, tag] of switches) {
  const ariaLabel = (tag.match(/aria-label="([^"]*)"/) || [])[1];
  const labelledBy = (tag.match(/aria-labelledby="([^"]*)"/) || [])[1];
  let name = '';
  if (ariaLabel !== undefined) name = ariaLabel.trim();
  else if (labelledBy) name = labelledBy.split(/\s+/).map((id) => idText.get(id) || '').join(' ').trim();
  assert.ok(name, 'a switch has an empty accessible name: <button' + tag + '>');
}
const push = switches.find(([, tag]) => /id="toggle-push"/.test(tag));
assert.ok(push, 'the push switch is missing');
assert.match(push[1], /aria-labelledby="push-status-label"/);
console.log('notif switch names ok');
""")


# ── 34: archived projection reaches the registry and the provider header ─────
# Regression: `setMetrics` landed `archived`/`archived_by` in `state.metrics`
# only. The badge, Archived filter and provider counts read `_modelMap`, which
# only `/api/providers` refreshes, so an auto-archived model still looked live
# and an all-archived provider kept a stale `total`.

_ARCHIVED_STUBS = {
    **_DOM_STUBS,
    "utils.mjs": _DOM_STUBS["utils.mjs"] + """
export const _EPHEMERAL = ['testing', 'testing_type', 'retry_attempt', 'retry_total', 'last_audit_result', 'last_audit_epoch', 'last_success_test', 'last_success_epoch'];
""",
}


def _write_archived_harness(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _ARCHIVED_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    _write_shadow_modules(tmp_path, stubs)
    state_src = _read("state.js").replace("'./utils.js'", "'./utils.mjs'")
    # state.js lives beside its utils stub; dom.js imports the same instance.
    (stubs / "state.mjs").write_text(state_src, encoding="utf-8")
    status = _read("status.js")
    status = status.replace("'./state.js'", "'./stubs/state.mjs'")
    status = status.replace("'./format.js'", "'./stubs/format.mjs'")
    (tmp_path / "status.mjs").write_text(status, encoding="utf-8")
    src = _read("dom.js")
    for target in ("state", "utils", "format", "help", "chart", "api", "tooltips", "filter"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    src = src.replace("'./status.js'", "'./status.mjs'")
    (tmp_path / "dom.mjs").write_text(src, encoding="utf-8")


def test_archived_projection_reaches_the_registry_and_counts(tmp_path):
    state_src = _read("state.js")
    assert "export function applyArchivedProjection(models)" in state_src
    assert "entry.archived = true" in state_src
    assert "delete entry.archived" in state_src
    assert "m.status = 'unknown';" in state_src
    assert "delete m.degraded_source;" in state_src
    assert "applyArchivedProjection(archived)" in state_src, "setMetrics must use the one projection"
    assert "_reconcileProviderSummaries" not in state_src, (
        "the zero-live rule must live in recalcCounts (one owner), not a payload-absence helper"
    )
    assert "if (!entries.length && state.models.some(e => e.provider === provider)) {" in state_src
    # The Archived chip predicate lives in the one status module; filter.js
    # delegates rather than keeping its own registry read.
    status_src = _read("status.js")
    assert "entry?.archived" in status_src or "entry.archived" in status_src, (
        "the Archived filter must read the registry projection"
    )
    assert "statusMatchesFilter" in _read("filter.js"), (
        "filter.js does not delegate its status predicate to status.js"
    )
    dom_src = _read("dom.js")
    assert "const archivedWord = statusSentence('archived');" in dom_src, (
        "the provider/fleet archived count must read the one archived vocabulary"
    )
    assert "${archivedCount} ${archivedWord}" in dom_src, (
        "the provider header must label an archived count"
    )

    _write_archived_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');

const entry = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
S.state._modelMap = { 'P::a': entry };
S.state.models = [entry];
S.state.metrics = {};
S.state.providerSummaries = { P: { counts: { online: 1, degraded: 0, error: 0, testing: 0 }, total: 1, scores: { c: 1 }, trends: {}, since_ts: 1 } };

// The next poll says this model was auto-archived.
S.setMetrics({ providers: {}, 'P::a': { status: 'unknown', archived: true, archived_by: 'auto' } });
assert.equal(entry.archived, true, 'the registry entry never learned it was archived');
assert.equal(entry.archived_by, 'auto', 'the archive source did not reach the registry entry');
// The server omits an all-archived provider; its old summary must not survive.
assert.deepEqual(S.state.providerSummaries.P.counts, { online: 0, degraded: 0, error: 0, testing: 0 });
assert.equal(S.state.providerSummaries.P.total, 0, 'an all-archived provider kept a stale total');
assert.equal('scores' in S.state.providerSummaries.P, false, 'stale provider scores survived');

// A later unarchive clears both fields.
S.setMetrics({ 'P::a': { status: 'online', available_ranges: [], history_ranges: [] } });
assert.equal('archived' in entry, false, 'an unarchived model stayed archived in the registry');
assert.equal('archived_by' in entry, false);

// A provider that disappeared from the registry must not keep a summary.
S.state.providerSummaries.Gone = { counts: { online: 1, degraded: 0, error: 0, testing: 0 }, total: 1 };
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [entry] } });
assert.equal('Gone' in S.state.providerSummaries, false,
  'a removed provider kept its providerSummaries entry');

// The rendered provider header names what the count counts.
S.state._modelMap = { 'Q::a': { id: 'Q::a', provider: 'Q', model_id: 'a', name: 'A', archived: true, archived_by: 'auto' },
                      'Q::b': { id: 'Q::b', provider: 'Q', model_id: 'b', name: 'B', archived: true, archived_by: 'auto' } };
S.state.models = Object.values(S.state._modelMap);
S.state.metrics = {};
S.state.providerSummaries = {};
S.state.providerOrder = ['Q'];
S.state.fetchedProviders = new Set(['Q']);
D.applyProvidersData({ Q: { api_url: 'https://q.test', models: Object.values(S.state._modelMap) } });
const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);
D.buildProviderSections();
assert.ok(container.innerHTML.includes('2 archived'), 'the archived-only provider header has no labelled count: ' + container.innerHTML.slice(0, 400));
assert.ok(!/id="phealth-[^"]*"[^>]*>\s*<span[^>]*>2<\/span>/.test(container.innerHTML),
  'the header still renders a bare "2"');
console.log('archived projection ok');
""")


def test_a_manual_archive_reaches_the_header_through_the_registry(tmp_path):
    """R2-4-02, registry half: a manual archive arrives through /api/providers.

    `config_updated` -> `refreshModelList()` rebuilds the sections from the
    registry before the metrics refresh resolves, so a server-sent provider
    summary kept counting the now-archived model (and kept its medians) for a
    whole round trip — and forever if that refresh failed. The registry apply
    now projects the changed archive flag exactly like the socket event does.
    """
    _write_archived_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const counts = (o) => ({ online: 0, degraded: 0, error: 0, testing: 0, ...o });

const a = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' };
const b = { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' };
S.state.models = [a, b];
S.state._modelMap = { 'P::a': a, 'P::b': b };
S.state.providerOrder = ['P'];
// The server's last full payload: both models live, with score medians.
S.setMetrics({
  providers: { P: { counts: counts({ online: 1, degraded: 1 }), total: 2,
                    scores: { consistency: 70 }, trends: { consistency_score: { direction: 'stable', change: 1 } }, since_ts: 100 } },
  'P::a': { status: 'online' }, 'P::b': { status: 'degraded' },
});
assert.equal(S.state.providerSummaries.P.total, 2);
assert.ok(S.state.providerSummaries.P.scores);

// models.yaml now says `archived: true`; the reloaded registry carries it.
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [
  { ...a, archived: true, archived_by: 'manual' }, { ...b },
] } });
assert.equal(S.state._modelMap['P::a'].archived, true, 'the registry entry is not archived');
assert.equal(S.state.metrics['P::a'].status, 'unknown',
  'the archived card still reported a live status before the metrics refresh');
assert.equal(S.state.providerSummaries.P.total, 1,
  'the provider header still counted the manually archived model');
assert.deepEqual(S.state.providerSummaries.P.counts, counts({ degraded: 1 }),
  'the manually archived model kept its live status bucket');
assert.equal('scores' in S.state.providerSummaries.P, false,
  'the pre-archive medians survived a manual archive');
assert.equal('trends' in S.state.providerSummaries.P, false);

// The directive is removed: the registry is authoritative for the flag, so the
// projection clears it immediately AND the header gains the model back — the
// server's total counts every live model. No metrics fetch happens in this
// harness, which is exactly the failed-refresh case: the numbers below are what
// renders while the follow-up is failing.
const countsBefore = { ...S.state.providerSummaries.P.counts };
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [{ ...b }, { ...a }] } });
assert.equal('archived' in S.state._modelMap['P::a'], false, 'an unarchived model stayed archived');
assert.equal('archived' in S.state.metrics['P::a'], false);
assert.equal(S.state.providerSummaries.P.total, 2,
  'a manual unarchive left the provider header one model short');
assert.deepEqual(S.state.providerSummaries.P.counts, countsBefore,
  'an unarchive moved a status bucket it cannot know');
assert.equal('scores' in S.state.providerSummaries.P, false,
  'the unarchive invented medians the server did not send');

// A registry apply that changes nothing must not rewrite live metrics.
S.state.metrics['P::a'] = { status: 'online' };
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [{ ...a }, { ...b }] } });
assert.equal(S.state.metrics['P::a'].status, 'online',
  'an unchanged registry apply rewrote a live metrics entry');
console.log('manual archive via registry ok');
""")


def test_a_later_failed_registry_refresh_is_recorded_for_the_retry(tmp_path):
    """R2-4-04: only the initial load wrote 'failed'.

    `refreshModelList()` — the registry apply behind `config_updated` and every
    reconnect — returned null for both a failed fetch and a 304 without touching
    `state.registryLoad`, so a failure after a successful first load left the
    fact at 'ready' and the 15 s retry could never see it: the page kept the old
    registry silently (new models invisible, removed models as ghost cards)
    until an unrelated socket event. One owner writes the fact: a failure arms
    the retry, a 304 keeps 'ready' (the rendered copy is current).
    """
    dom = _read("dom.js")
    body = dom[dom.index("export async function refreshModelList("):]
    body = body[:body.index("\n}")]
    assert "acceptRegistryAnswer(registry, registrySeq)" in body, (
        "a later registry refresh bypasses the one acceptance owner"
    )
    acceptance = dom[dom.index("export function acceptRegistryAnswer("):]
    acceptance = acceptance[:acceptance.index("\n}")]
    assert "setRegistryLoad('failed')" in acceptance, (
        "a failed later registry refresh is still not recorded for the retry"
    )
    assert "setRegistryLoad('ready')" in acceptance, (
        "a 304 is not distinguished from a failed registry fetch"
    )

    _write_archived_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const model = { id: 'P::a', provider: 'P', model_id: 'a', name: 'A', supports_vision: false };
S.state.models = [model];
S.state._modelMap = { 'P::a': model };
S.state._modelCaps = { 'P::a': { supports_vision: false } };
S.state.providerOrder = ['P'];
S.state.registryLoad = 'ready';

// A later failure lands as 'failed' so the recovery tick keeps retrying.
globalThis.__fetchProviders = async () => ({ ok: false, unchanged: false, providers: null });
assert.equal(await D.refreshModelList({ rebuild: false }), null);
assert.equal(S.state.registryLoad, 'failed',
  'a failed later registry refresh was not recorded, so nothing retries it');

// A 304 proves the rendered copy is current: never a load failure, and it must
// not touch the registry it just revalidated. `/api/model-info` is a separate
// conditional GET, so its changed answer must still be applied.
S.state.registryLoad = 'ready';
const modelsBefore = S.state.models;
globalThis.__caps = { 'P::a': { supports_vision: true } };
globalThis.__applyFilterCalls = 0;
globalThis.__fetchProviders = async () => ({ ok: true, unchanged: true, providers: null });
assert.equal(await D.refreshModelList({ rebuild: false }), null);
assert.equal(S.state.registryLoad, 'ready', 'a 304 was recorded as a load failure');
assert.equal(S.state.models, modelsBefore, 'a 304 replaced the rendered registry');
assert.equal(S.state._modelCaps['P::a'].supports_vision, true,
  'a 304 registry answer discarded a changed /api/model-info capability summary');
assert.equal(S.state._modelMap['P::a'].supports_vision, true,
  'the registry entry kept a stale capability after the 304');
assert.equal(globalThis.__applyFilterCalls, 1,
  'a changed capability summary did not re-run the filter after the 304');

// A real answer applies the registry and settles as ready.
const next = { P: { api_url: 'https://p.test', models: [
  { id: 'P::a', provider: 'P', model_id: 'a', name: 'A' },
  { id: 'P::b', provider: 'P', model_id: 'b', name: 'B' } ] } };
globalThis.__fetchProviders = async () => ({ ok: true, unchanged: false, providers: next });
assert.equal(await D.refreshModelList({ rebuild: false }), next);
assert.equal(S.state.registryLoad, 'ready');
assert.equal(S.state.models.length, 2, 'a successful later registry refresh did not apply');
console.log('later registry failure recorded ok');
""")


def test_archived_card_hides_current_measurements(tmp_path):
    """An archived card is a history entry, not a live readout.

    Regression: `buildCardDOM` always rendered the four metric cells from
    `_latestTTFT()`/`last_test`, so an auto-archived model still presented a
    Nov 10 TTFT/TPS as current and the description announced "Latest metrics".
    The card keeps the four-cell shape (explicit em dashes) so the grid does
    not collapse; the modal remains the place to inspect retained history.
    """
    dom = _read("dom.js")
    assert "function _renderCardMetric(" in dom, (
        "the WS/poll card update path does not share the archived gate"
    )
    assert "const showMetrics = !entry.archived;" in dom
    assert dom.count("_renderCardMetric(") >= 5, (
        "one of the four card metric updates bypasses the archived gate"
    )

    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const T = await import('./stubs/tooltips.mjs');
const arch = { id: 'Arch::a', provider: 'Arch', model_id: 'a', name: 'Archived A',
               archived: true, archived_by: 'auto' };
const manual = { id: 'Arch::b', provider: 'Arch', model_id: 'b', name: 'Archived B',
                 archived: true, archived_by: 'manual' };
const live = { id: 'Live::l', provider: 'Live', model_id: 'l', name: 'Live L' };
D.applyProvidersData({
  Arch: { api_url: 'https://arch.test', models: [arch, manual] },
  Live: { api_url: 'https://live.test', models: [live] },
});
S.state.metrics = {
  'Arch::a': {
    status: 'unknown', archived: true, archived_by: 'auto', uptime_pct: 44.4,
    last_benchmark_epoch: 100, last_success_epoch: 100, health_ts_epoch: 200,
    last_test: { tps: 222.2, ttft_ms: 111.1, raw_p99_itl_ms: 33.3 },
    health_ttft_ms: 111.1,
  },
  'Arch::b': {
    status: 'unknown', archived: true, archived_by: 'manual', data_start_epoch: 1700000000,
    // Production /api/metrics shape: scoreBadges reads consistency/speed/
    // reliability and the trend keys live under `trends`. The old fixture used
    // the trend-key shape, so it passed without ever exercising the score line.
    uptime_pct: 98.7, scores: { consistency: null, speed: null, reliability: 0 },
    last_test: { tps: 444.4, ttft_ms: 444.4, raw_p99_itl_ms: 44.4 },
  },
  'Live::l': {
    status: 'online', uptime_pct: 88.8,
    scores: { consistency: 80.1, speed: 70.2, reliability: 90.3 },
    last_test: { tps: 666.6, ttft_ms: 555.5, raw_p99_itl_ms: 77.7 },
  },
};
S.state.providerSummaries = {
  Arch: { counts: { online: 0, degraded: 0, error: 0, testing: 0 }, total: 0 },
  Live: { counts: { online: 1, degraded: 0, error: 0, testing: 0 }, total: 1 },
};
S.state.fetchedProviders = new Set(['Arch', 'Live']);
S.state._providerDataAt = { Arch: Date.now(), Live: Date.now() };
S.state._modelCaps = {};
// The test opens an archived card, so it must look like a returning user who
// expanded the section: first paint intentionally collapses all-archived
// providers when a live model exists elsewhere.
globalThis.localStorage.getItem = () => '[]';
const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);
D.buildProviderSections();
const html = container.innerHTML;
const cardHTML = (key) => html.split('<div id="card-').find(part => part.includes(`data-model-key="${key}"`)) || '';
const archHTML = cardHTML('Arch::a');
const liveHTML = cardHTML('Live::l');
assert.ok(archHTML, 'the archived card did not render: ' + html.slice(0, 500));
assert.ok(liveHTML, 'the live card did not render');

assert.match(archHTML, /data-tip-id="arch-Arch__a"/, 'the archived badge/tooltip is missing');
const archTip = T.tips.get('arch-Arch__a') || '';
assert.ok(archTip.includes('Auto-archived'), archTip);
assert.ok(archTip.includes('No test records are stored for this model.'), archTip);
assert.ok(!archTip.includes('Recorded test rows are kept'),
  'a model with no stored rows must not claim preserved history: ' + archTip);
const archTiles = [...archHTML.matchAll(/data-metric-label="([^"]+)">([^<]*)</g)];
assert.equal(archTiles.length, 4, 'the archived card lost its four-cell layout: ' + archHTML);
for (const [, label, value] of archTiles) {
  assert.equal(value, '&mdash;', label + ' still presents a current value: ' + value);
}
// The composite score line is retained history too. The production fixture has
// scores {consistency:null, speed:null, reliability:0}, which renders a visible
// "R 0pts" unless the shared scoreBadges gate drops it.
const manualHTML = cardHTML('Arch::b');
assert.ok(manualHTML, 'the manual-archive card did not render');
for (const html of [archHTML, manualHTML]) {
  assert.doesNotMatch(html, /class="score-group"/,
    'an archived card still paints a retained composite score: ' + html);
  assert.doesNotMatch(html, /data-tip-id="scores-/,
    'an archived card still registers a scores tooltip payload: ' + html);
  assert.doesNotMatch(html, /0pts|Reliability 0|Scores: Reliability/,
    'a retained score value reached the archived card: ' + html);
}
const manualTiles = [...manualHTML.matchAll(/data-metric-label="([^"]+)">([^<]*)</g)];
assert.equal(manualTiles.length, 4, 'the manual-archive card lost its four-cell layout');
for (const [, label, value] of manualTiles) {
  assert.equal(value, '&mdash;', label + ' still presents a retained value: ' + value);
}
// The gate is archive-specific: a live card with the production score shape
// must still render its C/S/R group.
assert.match(liveHTML, /class="score-group"/,
  'the archive gate swallowed a live card\'s composite score');
assert.match(liveHTML, /data-tip-id="scores-Live__l"/,
  'the live card lost its scores tooltip payload');
for (const stale of ['111.1', '222.2', '33.3', '44.4']) {
  assert.ok(!archHTML.includes(stale), 'stale measurement ' + stale + ' reached the archived card');
}
assert.doesNotMatch(archHTML, /Latest metrics/i, 'the archived description still claims current metrics');
assert.match(archHTML, /Status: archived automatically/, archHTML);

// The description names the archive state and row availability, never a
// metric: the card's four retained readings are history, and the em-dash tiles
// already say "not current". The no-rows and kept-rows branches are both
// pinned, for a manual archive too.
const descOf = (safe) => {
  const m = new RegExp(`id="card-desc-${safe}"[^>]*>([^<]*)<`).exec(html);
  assert.ok(m, 'no description for ' + safe);
  return m[1];
};
const autoDesc = descOf('Arch__a');
assert.match(autoDesc, /Status: archived automatically/, autoDesc);
assert.ok(autoDesc.includes('No test records are stored for this model.'), autoDesc);
for (const stale of ['TTFT', 'TPS', 'P99', 'Uptime', 't/s', '111.1', '222.2', '33.3', '44.4']) {
  assert.ok(!autoDesc.includes(stale),
    'the archived description presents a retained measurement: ' + stale + ' in ' + autoDesc);
}
const manualDesc = descOf('Arch__b');
assert.match(manualDesc, /Status: archived manually/, manualDesc);
assert.ok(manualDesc.includes('Recorded test rows are kept and remain in the detail view.'), manualDesc);
for (const stale of ['TTFT', 'TPS', 'P99', 'Uptime', 't/s', '444.4', '91', '88', '90', '98.7']) {
  assert.ok(!manualDesc.includes(stale),
    'the archived description presents a retained measurement: ' + stale + ' in ' + manualDesc);
}
const liveDesc = descOf('Live__l');
assert.ok(liveDesc.includes('TTFT 555.5'), 'a live card lost its metric sentence: ' + liveDesc);
assert.ok(liveDesc.includes('TPS 666.6'), 'a live card lost its metric sentence: ' + liveDesc);

const liveTiles = Object.fromEntries([...liveHTML.matchAll(/data-metric-label="([^"]+)">([^<]*)</g)].map(m => [m[1], m[2]]));
assert.equal(liveTiles.TTFT, '555.5');
assert.equal(liveTiles.TPS, '666.6');
assert.equal(liveTiles['P99 ITL (raw)'], '77.7');
assert.equal(liveTiles.Uptime, '88.8');
assert.doesNotMatch(liveHTML, /Latest metrics/i);
console.log('archived card measurements ok');
""")


def test_provider_count_aria_uses_display_words(tmp_path):
    """The header's count name must say "offline", not the raw `error` key."""
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const err = { id: 'Err::m', provider: 'Err', model_id: 'm', name: 'M' };
const deg = { id: 'Deg::m', provider: 'Deg', model_id: 'm', name: 'M' };
const arch = { id: 'Arch::a', provider: 'Arch', model_id: 'a', name: 'A',
               archived: true, archived_by: 'auto' };
D.applyProvidersData({
  Err: { api_url: 'https://err.test', models: [err] },
  Deg: { api_url: 'https://deg.test', models: [deg] },
  Arch: { api_url: 'https://arch.test', models: [arch] },
});
S.state.providerSummaries = {
  Err: { counts: { online: 0, degraded: 0, error: 1, testing: 0 }, total: 1 },
  Deg: { counts: { online: 0, degraded: 1, error: 0, testing: 0 }, total: 1 },
  Arch: { counts: { online: 0, degraded: 0, error: 0, testing: 0 }, total: 0 },
};
S.state.metrics = {
  'Err::m': { status: 'error' },
  'Deg::m': { status: 'degraded' },
  'Arch::a': { status: 'unknown', archived: true, archived_by: 'auto' },
};
S.state.fetchedProviders = new Set(['Err', 'Deg', 'Arch']);
S.state._providerDataAt = { Err: 1, Deg: 1, Arch: 1 };
S.state._modelCaps = {};
// The test opens an archived card, so it must look like a returning user who
// expanded the section: first paint intentionally collapses all-archived
// providers when a live model exists elsewhere.
globalThis.localStorage.getItem = () => '[]';
const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);
D.buildProviderSections();
const html = container.innerHTML;

function aria(slug) {
  const tag = html.match(new RegExp(`<span[^>]*id="phealth-${slug}"[^>]*>`));
  assert.ok(tag, 'no provider header for ' + slug + ': ' + html.slice(0, 500));
  const m = tag[0].match(/aria-label="([^"]*)"/);
  assert.ok(m, 'no aria-label for ' + slug + ': ' + tag[0]);
  return m[1];
}

assert.equal(aria('Err'), '1 offline');
assert.equal(aria('Deg'), '1 degraded');
assert.equal(aria('Arch'), '1 archived');
assert.ok(!aria('Err').includes('error'), 'the raw error key is still announced');
// Visible glyphs and counts are unchanged by the accessible-name fix.
assert.ok(html.includes('aria-hidden="true">\u2717</span>1'), 'the error glyph/count changed');
assert.ok(html.includes('aria-hidden="true">\u25b2</span>1'), 'the degraded glyph/count changed');
assert.ok(html.includes('1 archived'), 'the archived visible label changed');
console.log('provider count aria ok');
""")


# ── Score-group tips are keyed by the model, not a shared undefined id ──────
# Regression: `scoreBadges()` registered `scores-${slug(data.id)}`, but a
# /api/metrics entry has no `id`, so every card used the same key and the last
# scored card in DOM order won. Hovering one model showed another model's
# scores; the visible arrow was per-card correct, which made it worse.

def test_score_tooltip_ids_are_per_model_and_stable_across_updates(tmp_path):
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const U = await import('./stubs/utils.mjs');
const T = await import('./stubs/tooltips.mjs');

const alpha = { id: 'Alpha::m1', provider: 'Alpha', model_id: 'm1', name: 'A' };
const beta = { id: 'Beta::m2', provider: 'Beta', model_id: 'm2', name: 'B' };
D.applyProvidersData({
  Alpha: { api_url: 'https://alpha.test', models: [alpha] },
  Beta: { api_url: 'https://beta.test', models: [beta] },
});
// A server rename must move this surface too (the C/S/R names are not local).
S.state.metricLabels = {
  consistency_score: 'Server Consistency',
  speed_score: 'Server Speed',
  reliability: 'Server Reliability',
};
S.state.metrics = {
  'Alpha::m1': {
    status: 'online',
    scores: { consistency: 92.7, speed: 88.1, reliability: 90.2 },
    trends: { consistency_score: { direction: 'degrading', change: -5.4, unit: 'pts' } },
  },
  'Beta::m2': {
    status: 'online',
    scores: { consistency: 37.9, speed: 44.4, reliability: 51.5 },
    trends: { consistency_score: { direction: 'degrading', change: -5.4, unit: 'pts' } },
  },
};
S.state.providerSummaries = {};
S.state._modelCaps = {};
S.state.fetchedProviders = new Set(['Alpha', 'Beta']);
S.state._providerDataAt = { Alpha: 1, Beta: 1 };

const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);
D.buildProviderSections();

const idA = 'scores-' + U.slug('Alpha::m1');
const idB = 'scores-' + U.slug('Beta::m2');
const html = container.innerHTML;
assert.ok(html.includes(`data-tip-id="${idA}"`), 'Alpha card did not use its model key: ' + html.slice(0, 1200));
assert.ok(html.includes(`data-tip-id="${idB}"`), 'Beta card did not use its model key');
assert.notEqual(idA, idB, 'both cards still share one score tooltip id');
assert.ok(idA.includes(U.slug('Alpha::m1')), 'the id does not carry the model-key slug');

assert.ok(T.tips.has(idA), 'Alpha registered no tip');
assert.ok(T.tips.has(idB), 'Beta registered no tip');
assert.ok(T.tips.get(idA).includes('92.7'), 'Alpha tip lost its own score: ' + T.tips.get(idA));
assert.ok(!T.tips.get(idA).includes('37.9'), 'Alpha tip resolved Beta scores: ' + T.tips.get(idA));
assert.ok(T.tips.get(idB).includes('37.9'), 'Beta tip lost its own score: ' + T.tips.get(idB));
assert.ok(!T.tips.get(idB).includes('92.7'), 'Beta tip resolved Alpha scores: ' + T.tips.get(idB));
assert.ok(T.tips.get(idA).includes('Server Consistency'), 'the tip ignored the server label');
assert.ok(T.tips.get(idB).includes('Server Consistency'), 'the tip ignored the server label');

// Re-render both cards: the ids must not change, and each tip must follow its
// own model's new values.
for (const key of ['Alpha::m1', 'Beta::m2']) {
  const safe = U.slug(key);
  globalThis.__byId.set('card-' + safe, globalThis.__makeEl());
  globalThis.__byId.set('scores-' + safe, globalThis.__makeEl());
}
const before = [...T.tips.keys()].sort();
S.state.metrics['Alpha::m1'].scores.consistency = 11.1;
S.state.metrics['Beta::m2'].scores.consistency = 22.2;
D.updateCardDOM('Alpha::m1');
D.updateCardDOM('Beta::m2');
assert.deepEqual([...T.tips.keys()].sort(), before, 'updateCardDOM changed the tooltip ids');
assert.ok(T.tips.get(idA).includes('11.1'), 'Alpha tip did not follow its update: ' + T.tips.get(idA));
assert.ok(T.tips.get(idB).includes('22.2'), 'Beta tip did not follow its update: ' + T.tips.get(idB));
assert.ok(!T.tips.get(idA).includes('22.2'), 'Alpha tip absorbed Beta values');
assert.ok(!T.tips.get(idB).includes('11.1'), 'Beta tip absorbed Alpha values');
console.log('score tooltip ids ok');
""")


# ── 32: a newer stripped audit epoch invalidates the cached full result ──────
# Regression: `setMetrics` kept the previous full `last_audit_result` whenever
# the poll lacked `suites`, even when the poll's epoch was newer. The check line
# then showed the new age with the old run's pass/fail and LAST AUDITS kept the
# previous evals; `ws.js`'s audit_result branch had the same unconditional keep.

def test_newer_stripped_audit_epoch_does_not_keep_the_old_full_result(tmp_path):
    state_src = _read("state.js")
    assert "export function carryFullAuditResult(prevAudit, nextAudit, nextEpoch)" in state_src
    assert "const sameRun = nextEpoch != null" in state_src
    assert "? prevAudit.ts_epoch == null || prevAudit.ts_epoch === nextEpoch" in state_src
    ws = _read("ws.js")
    assert "carryFullAuditResult(state.metrics[msg.model].last_audit_result, ar)" in ws, (
        "ws.js still keeps the old full audit result unconditionally"
    )
    modal = _read("modal.js")
    assert "function _auditRecordIsFull(result)" in modal, (
        "modal.js has no full-record predicate for the audit gate"
    )
    assert "Array.isArray(result?.suites) && result.suites.length > 0" in modal, (
        "the full-record predicate no longer distinguishes a stripped summary"
    )
    assert "if (epoch == null || (_auditRecordIsFull(result) && have != null && have >= epoch)) {" in modal, (
        "an open modal does not refetch when the summary is stripped or a newer run starts"
    )

    _write_modal_audit_harness(tmp_path)
    (tmp_path / "stubs" / "api.mjs").write_text(
        "export const calls = [];\n"
        "export const api = (url) => { calls.push(url); return Promise.resolve(globalThis.__auditResponse); };\n"
        "export const fetchModelInfoDetail = () => Promise.resolve(null);\n"
        "export const HISTORY_PAGE_SIZE = 50;\n",
        encoding="utf-8",
    )
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.window = { innerWidth: 1280, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
const byId = new Map();
globalThis.document = {
  addEventListener() {}, removeEventListener() {},
  getElementById(id) { if (!byId.has(id)) byId.set(id, { id, innerHTML: '', className: '', style: {}, hidden: false, dataset: {}, classList: { add() {}, remove() {}, toggle() {}, contains: () => false }, setAttribute() {}, removeAttribute() {}, addEventListener() {}, focus() {}, querySelector: () => null, querySelectorAll: () => [] }); return byId.get(id); },
  querySelector: () => null, querySelectorAll: () => [],
  createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, setAttribute() {} }),
  body: { appendChild() {} },
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.HTMLElement = class HTMLElement {};
globalThis.IntersectionObserver = class { observe() {} disconnect() {} unobserve() {} };
globalThis.requestAnimationFrame = (cb) => { cb(0); return 1; };
globalThis.cancelAnimationFrame = () => {};

const S = await import('./state.mjs');
const M = await import('./modal.mjs');
const A = await import('./stubs/api.mjs');
S.state.auditEnabled = true;
const entry = { id: 'P::m', provider: 'P', name: 'M', model_id: 'm' };
S.state._modelMap['P::m'] = entry;
S.state.models = [entry];

// The modal already holds the full run from epoch 100.
S.setMetrics({ 'P::m': {
  last_audit_epoch: 100,
  last_audit_result: { ts_epoch: 100, suites: [{ suite: 'synbad', passed: 2, total: 2, pass_rate: 1, evals: [{ name: 'reasoning/tone', passed: true }] }] },
} });

// An audit ran during a WS outage: the next poll is epoch 200 without suites.
S.setMetrics({ 'P::m': {
  last_audit_epoch: 200,
  last_audit_result: { ts_epoch: 200, passed: 1, total: 2, pass_rate: 0.5 },
} });
const kept = S.state.metrics['P::m'].last_audit_result;
assert.equal(kept.ts_epoch, 200, 'a newer stripped epoch kept the older full result');
assert.equal(kept.suites, undefined, 'the old run evals survived a newer epoch');
const html = M._modalInfoHTML(entry, S.state.metrics['P::m']);
assert.ok(!html.includes('reasoning/tone'), 'the old run evals were rendered for the newer run: ' + html);
assert.ok(!html.includes('LAST AUDITS'), 'the old full section was rendered for the newer run');

// The same epoch still keeps the full result (the poll cannot improve on it).
S.setMetrics({ 'P::m': {
  last_audit_epoch: 200,
  last_audit_result: { ts_epoch: 200, passed: 1, total: 2, pass_rate: 0.5 },
} });
assert.equal(S.state.metrics['P::m'].last_audit_result.suites, undefined);

// Opening the modal refetches /api/audit for the newer run and replaces the
// stripped summary with the full record.
globalThis.__auditResponse = {
  latest: { ts_epoch: 200, passed: 1, total: 2, pass_rate: 0.5,
            suites: [{ suite: 'synbad', passed: 1, total: 2, pass_rate: 0.5, evals: [{ name: 'reasoning/tone', passed: false }] }] },
};
S.state.metrics['P::m'].uptime_pct = 99;
S.state.metrics['P::m'].history_ranges = [];
S.state.metrics['P::m'].available_ranges = [];
S.state.providerLogos = {}; S.state.providerUrls = {}; S.state.providerTitles = {};
M.openModal('P::m');
await new Promise(r => setImmediate(r));
assert.ok(A.calls.some(u => u.includes('/api/audit?model=P%3A%3Am')), 'the modal did not refetch the audit record: ' + JSON.stringify(A.calls));
assert.equal(S.state.metrics['P::m'].last_audit_result.ts_epoch, 200);
assert.ok(S.state.metrics['P::m'].last_audit_result.suites[0].evals.length, 'the full audit record did not land');
console.log('newer audit epoch ok');
""")


# ── 37: a history rebuild restores focus by stable key ──────────────────────
# Regression: sorting and the ~5-minute live refresh replace `#history-grid`,
# `#history-accordion` and `#modal-info`, dropping focus to <body> mid-task.

def test_history_and_modal_rebuilds_preserve_keyboard_focus(tmp_path):
    utils = _read("utils.js")
    assert "export function focusKeyOf(el)" in utils
    assert "export function withPreservedFocus(root, render, fallback = null)" in utils
    assert "el.closest('[data-focus-key]')" in utils
    assert "[...root.querySelectorAll('[data-focus-key]')]" in utils

    history = _read("modal-history.js")
    assert "withPreservedFocus(modal, () => {" in history
    assert 'data-focus-key="sort:${c.sort}"' in history
    assert 'data-focus-key="day:table:' in history and 'data-focus-key="day:acc:' in history
    assert 'data-focus-key="row:acc:' in history
    assert "'load:table'" in history and "'load:acc'" in history

    modal = _read("modal.js")
    assert "withPreservedFocus(document.getElementById('modal'), () => {" in modal
    assert "withPreservedFocus" in re.search(r"import \{([^}]*)\} from './utils.js'", modal).group(1), (
        "modal.js calls withPreservedFocus without importing it"
    )
    assert "setHTML(document.getElementById('modal-info'), _modalInfoHTML(entry, data));" in modal
    assert 'data-focus-key="acc:${id}"' in utils, (
        "collapsible sections must expose a stable key for the modal-info rebuild"
    )

    (tmp_path / "utils.js").write_text(utils, encoding="utf-8")
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const doc = { addEventListener() {}, activeElement: null };
globalThis.document = doc;
globalThis.window = globalThis;
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
const U = await import('./utils.js');

const node = (key) => ({
  focused: false,
  getAttribute(n) { return n === 'data-focus-key' ? key : null; },
  closest(sel) { return sel === '[data-focus-key]' ? this : null; },
  focus() { this.focused = true; },
});
const root = { children: [], contains(el) { return this.children.includes(el); }, querySelectorAll() { return this.children; } };

// A rebuilt control is detached, then re-created with the same key.
const oldBtn = node('sort:ttft');
oldBtn.isConnected = true;
root.children = [oldBtn];
doc.activeElement = oldBtn;
const newBtn = node('sort:ttft');
U.withPreservedFocus(root, () => { oldBtn.isConnected = false; root.children = [newBtn]; });
assert.equal(newBtn.focused, true, 'the rebuilt TTFT header did not regain focus');
assert.equal(oldBtn.focused, false);

// A control that survives the render keeps focus and is not refocused.
const kept = node('sort:tps');
kept.isConnected = true;
kept.focus = () => { kept.refocused = true; };
root.children = [kept];
doc.activeElement = kept;
U.withPreservedFocus(root, () => {});
assert.equal(kept.refocused, undefined, 'a surviving control was needlessly refocused');

// Focus outside the dialog is never stolen.
doc.activeElement = node('outside');
root.children = [node('sort:ttft')];
U.withPreservedFocus(root, () => { root.children = [node('sort:ttft')]; });
assert.equal(root.children[0].focused, false, 'focus outside the dialog was pulled in');
console.log('history focus ok');
""")


# ── 42: every toggle-style filter/provider control announces its state ──────

def test_every_filter_toggle_announces_aria_pressed():
    src = _read("filter.js")
    checks = {
        "status": ('aria-pressed="${isActive}"', "btn.setAttribute('aria-pressed', String(active));"),
        "score tabs": ('aria-pressed="${i === _activeScoreTab}"', "tab.setAttribute('aria-pressed', String(i === _activeScoreTab));"),
        "score ranges": ('data-score="${d.key}" data-focus-key="score-range:${d.key}" class="${classes}" aria-pressed="${isActive}"', "btn.setAttribute('aria-pressed', String(isActive));"),
        "capabilities": ("btn.setAttribute('aria-pressed', String(on));",),
        "context/parameter": ("btn.setAttribute('aria-pressed', String(active));",),
    }
    for group, needles in checks.items():
        for needle in needles:
            assert needle in src, f"{group} lost its aria-pressed state: {needle}"

    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    for attr, keys in (("data-ctx", ("all", "0-64k", "64k-262k", "262k-1m", "gte1m")),
                       ("data-param", ("all", "lt70", "70-235", "235-500", "gt500")),
                       ("data-cap", ("supports_vision", "supports_tools", "thinking", "supports_cache", "supports_structured_output"))):
        for key in keys:
            tag = re.search(rf'<button[^>]*{attr}="{re.escape(key)}"[^>]*>', index)
            assert tag, f"the static {attr}={key} button is missing"
            assert 'aria-pressed="' in tag.group(0), f"{attr}={key} has no aria-pressed"

    notif = _read("notifications.js")
    assert 'class="notif-chip${on ? \' on\' : \'\'}" data-provider="${esc(p)}" aria-pressed="${on}"' in notif
    assert "btn.setAttribute('aria-pressed', String(on));" in notif


def test_provider_chip_click_updates_aria_pressed(tmp_path):
    _write_notif_harness(tmp_path)
    _run_plain_node(tmp_path, _NOTIF_PRELUDE + r"""
const N = await import('./notifications.mjs');
const S = await import('./state.js');

// The harness's generic elements do not parse children; give the provider
// filter container a querySelectorAll that returns the chips it just rendered.
const filters = document.getElementById('notif-provider-filters');
let cachedHTML = null;
let cachedChips = [];
filters.querySelectorAll = (sel) => {
  if (sel !== '.notif-chip') return [];
  if (cachedHTML === filters.innerHTML) return cachedChips;
  cachedHTML = filters.innerHTML;
  const chips = [];
  const re = /<button[^>]*class="([^"]*notif-chip[^"]*)"[^>]*data-provider="([^"]*)"[^>]*aria-pressed="([^"]*)"[^>]*>([^<]*)<\/button>/g;
  for (const m of filters.innerHTML.matchAll(re)) {
    const attrs = { 'aria-pressed': m[3] };
    const classes = new Set(m[1].split(/\s+/).filter(Boolean));
    const chip = {
      dataset: { provider: m[2] }, textContent: m[4],
      classList: { contains: (c) => classes.has(c), toggle: (c, on) => { if (on) classes.add(c); else classes.delete(c); } },
      getAttribute: (k) => (k === 'aria-pressed' ? attrs[k] : null),
      setAttribute: (k, v) => { attrs[k] = String(v); },
      addEventListener: (t, h) => { if (t === 'click') chip.click = h; },
      click: null,
    };
    chips.push(chip);
  }
  cachedChips = chips;
  return chips;
};

S.state.providerOrder = ['A', 'B'];
S.state._notifSettings.providers = [];
N.initNotifSystem();
const chips = filters.querySelectorAll('.notif-chip');
assert.equal(chips.length, 2, 'the provider chips did not render: ' + filters.innerHTML);
assert.deepEqual(chips.map((c) => c.getAttribute('aria-pressed')), ['true', 'true'],
  'the default all-on chips do not announce pressed');

assert.ok(chips[0].click, 'no click handler was bound to the first chip');
chips[0].click();
assert.equal(chips[0].getAttribute('aria-pressed'), 'false', 'the clicked chip still announces pressed');
assert.equal(chips[0].classList.contains('on'), false, 'the clicked chip kept the on class');
assert.deepEqual(S.state._notifSettings.providers, ['B'], 'the selection did not persist');
chips[0].click();
assert.equal(chips[0].getAttribute('aria-pressed'), 'true');
console.log('provider chip aria ok');
""")


# ── 38: notification items are buttons in a list with a visible focus ring ──

def test_notification_items_are_buttons_inside_a_list():
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert '<ul id="notif-dropdown-list" class="notif-dropdown-list" role="list"' in index
    notif = _read("notifications.js")
    assert '<li><button type="button" class="notif-dropdown-item' in notif
    assert 'role="listitem" tabindex="0"' not in notif, "the item is still a non-interactive listitem"
    assert '<div class="notif-dropdown-item' not in notif
    # Both the items and the empty state are rendered into the same list.
    assert '<li><button' in notif
    assert '<li class="notif-empty">' in notif


def test_notification_item_focus_ring_is_independent_of_unread_tint():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    base = re.search(r"\.notif-dropdown-item \{([^}]*)\}", html)
    assert base, "the notification item base rule is missing"
    assert "outline: none" in base.group(1)
    focus = re.search(r"\.notif-dropdown-item:focus-visible \{([^}]*)\}", html)
    assert focus, "the notification item has no :focus-visible rule"
    body = focus.group(1)
    assert "outline: 2px solid var(--color-focus-ring)" in body
    assert "outline-offset: 2px" in body
    # The unread override may change the background only; an outline here would
    # win by order and erase the ring (the 1.00:1 pair the finding measured).
    unread = re.search(r"\.notif-dropdown-item\.unread \{([^}]*)\}", html)
    assert unread and "outline" not in unread.group(1), (
        "the unread rule overrides the focus ring"
    )
    dark = re.search(r"\.dark \.notif-dropdown-item\.unread \{([^}]*)\}", html)
    assert dark and "outline" not in dark.group(1)
    # Room for a 2 px ring + 2 px offset inside the scrolling list.
    list_rule = re.search(r"\.notif-dropdown-list \{([^}]*)\}", html)
    assert list_rule and "padding: 4px 6px" in list_rule.group(1)


def test_unread_notifications_are_named_and_the_bell_label_follows(tmp_path):
    """Regression: the badge is `aria-hidden` and the bell's accessible name is
    the only unread surface for assistive tech, but `_syncNotifUI` updated the
    badge and never called the naming owner, so the label kept its old count.
    Items were unread only through the background class, so a list item's
    accessible name never said so either.
    """
    notif = _read("notifications.js")
    assert '_updateBellIcon();' in notif
    assert '<span class="visually-hidden">Unread: </span>' in notif

    _write_notif_harness(tmp_path)
    _run_plain_node(tmp_path, _NOTIF_PRELUDE + r"""
const N = await import('./notifications.mjs');
const S = await import('./state.js');
N.initNotifSystem();
S.state._notifSettings.enabled = true;
S.state._notifSettings.popups = false;
assert.ok(!(notifyBtn.getAttribute('aria-label') || '').includes('unread'),
  'a fresh session already advertised unread mail');

N.handleNotification({ id: 'n1', model_key: 'P::m', event_type: 'offline',
  timestamp: new Date().toISOString() });
assert.equal(S.state._notifUnread, 1, 'the notification did not land in the unread list');
assert.match(notifyBtn.getAttribute('aria-label') || '', /, 1 unread$/,
  'the bell label went stale: ' + notifyBtn.getAttribute('aria-label'));

fire(notifyBtn, 'click');
const list = document.getElementById('notif-dropdown-list');
assert.ok(list.innerHTML.includes('<span class="visually-hidden">Unread: </span>'),
  'the unread item is colour-only: ' + list.innerHTML);
console.log('unread announcements ok');
""")


# ── Severity follows the server's display vocabulary ────────────────────────
# Regression: a recovery into degraded is delivered as `recovered_offline`
# (the toggle/grounding event) with `display_type: "partially_recovered"`, so
# the chip and body say the model is still degraded. Severity read only the
# delivery event, landed in the `recovered` branch, and painted the green ✓
# beside "Current: Degraded" in both the toast and the list.

def test_notification_severity_follows_the_server_display_type(tmp_path):
    _write_notif_harness(tmp_path)
    _run_plain_node(tmp_path, _NOTIF_PRELUDE + r"""
const N = await import('./notifications.mjs');
const S = await import('./state.js');
S.state.eventLabels = """ + json.dumps(EVENT_LABELS) + r""";

// The harness auto-creates generic elements; the toast owner appends and
// inspects the container's children, so give it a real list to collect into.
const container = document.getElementById('toast-container');
const toasts = [];
container.children = toasts;
container.appendChild = (el) => { toasts.push(el); };
document.createElement = () => makeEl();

N.initNotifSystem();
S.state._notifSettings.enabled = true;
S.state._notifSettings.popups = true;
S.state._notifSettings.degraded = true;
fire(notifyBtn, 'click');            // opens the popover and renders the list
const list = document.getElementById('notif-dropdown-list');

function render(notif) {
  S.state._notifHistory = [];
  S.state._notifUnread = 0;
  toasts.length = 0;
  N.handleNotification(notif);
  assert.equal(toasts.length, 1, 'the toast did not render');
  return { toast: toasts[0].innerHTML, item: list.innerHTML };
}

const base = {
  model_key: 'P::m', timestamp: new Date().toISOString(),
  message: 'P - m - X', body: 'b',
};

// 1. The recovery into degraded must paint degraded, and keep its label.
let out = render({ ...base, event_type: 'recovered_offline',
                   display_type: 'partially_recovered' });
assert.match(out.toast, /sev-degraded/, 'the toast painted a recovery check: ' + out.toast);
assert.match(out.item, /sev-degraded/, 'the list item painted a recovery check: ' + out.item);
assert.ok(out.toast.includes('\u26a0'), 'the toast kept the recovery icon: ' + out.toast);
assert.ok(out.item.includes('\u26a0'), 'the list kept the recovery icon: ' + out.item);
assert.match(out.toast, /Partially Recovered/, 'the toast chip lost the display label');
assert.match(out.item, /Partially Recovered/, 'the list chip lost the display label');
assert.ok(out.toast.includes('class="toast-icon recovered_offline sev-degraded"'),
  'the CSS hook must stay the raw event type: ' + out.toast);

// 2. Without display_type the split recovery keeps today's green mapping.
out = render({ ...base, event_type: 'recovered_offline' });
assert.match(out.toast, /sev-recovered/, out.toast);
assert.match(out.item, /sev-recovered/, out.item);

// 3. recovered_degraded is its own recovery semantics, not a partial status.
out = render({ ...base, event_type: 'recovered_degraded' });
assert.match(out.toast, /sev-recovered/, out.toast);
assert.match(out.item, /sev-recovered/, out.item);

// 4. Plain events are unchanged.
for (const [evt, sev, icon] of [
  ['recovered', 'recovered', '\u2713'],
  ['degraded', 'degraded', '\u26a0'],
  ['offline', 'offline', '\u2715'],
]) {
  out = render({ ...base, event_type: evt });
  assert.match(out.toast, new RegExp('sev-' + sev), evt + ' toast: ' + out.toast);
  assert.match(out.item, new RegExp('sev-' + sev), evt + ' list: ' + out.item);
  assert.ok(out.toast.includes(icon), evt + ' toast lost its icon');
}
console.log('notification severity ok');
""")


def test_severity_class_paints_the_icon_on_both_surfaces():
    """A partial recovery must not keep a recovery-green icon circle.

    ``_notifSeverity()`` follows the server's display vocabulary, so
    ``recovered_offline`` with ``display_type: partially_recovered`` carries
    ``sev-degraded`` while the raw event class stays for its data hooks. The
    event classes painted the icon, so the amber chip and glyph sat inside a
    recovery-green circle. Severity is the colour owner: one rule per severity
    painting both surfaces, placed after the event-class rules so equal
    specificity resolves to the severity.
    """
    tokens = {
        "offline": "var(--color-notif-offline)",
        "degraded": "var(--color-notif-degraded)",
        "recovered": "var(--color-notif-recovered)",
        "added": "var(--color-notif-added)",
        "removed": "var(--color-notif-removed)",
    }
    rules = _index_style_rules()
    painted: dict[str, int] = {}
    for index, (_context, selector, body) in enumerate(rules):
        parts = {part.strip() for part in selector.split(",")}
        for severity, token in tokens.items():
            if (f".toast-icon.sev-{severity}" in parts
                    and f".notif-list-icon.sev-{severity}" in parts):
                assert severity not in painted, f"sev-{severity} is painted twice"
                assert token in body, f"sev-{severity} does not use {token}: {body}"
                painted[severity] = index
    assert set(painted) == set(tokens), (
        f"severity paint rules missing for: {sorted(set(tokens) - set(painted))}")
    recovery_rules = [
        index for index, (_context, selector, _body) in enumerate(rules)
        if ".toast-icon.recovered_offline" in selector
        or ".notif-list-icon.recovered_offline" in selector
    ]
    assert recovery_rules, "the recovery event-class rules disappeared"
    assert painted["degraded"] > max(recovery_rules), (
        "the severity rule precedes the recovery event rule and loses the cascade")


# ── A5-1: a history response that wins the race renders into a real slot ────
# Regression: `openModal` captured `_activeHistory()` before the deferred slot
# existed and rendered that captured list one frame later. A response arriving
# first wrote into a missing `#history-grid` (setHTML is a no-op for null) and
# the frame then rendered the captured empty list, so the table stayed blank and
# the "Earlier records exist" notice never appeared until a sort click.

_MODAL_RUNTIME_STUBS = {
    "state.mjs": """
export const state = {
  charts: {}, metrics: {}, _modelMap: {}, models: [],
  timeRanges: [], timeRangeDefaults: {},
  providerLogos: {}, providerUrls: {}, providerTitles: {},
  colorThresholds: { tiers: [] }, auditEnabled: false,
  statusLabels: { online: 'Online', degraded: 'Degraded', error: 'Offline', unknown: 'Not tested yet' },
  _backendDown: false, clientRTT: null,
};
export const LS = {
  CHART_VIEW: 'mw_chart_view', CHART_RANGE: 'mw_chart_range',
  CHART_SINCE: 'mw_chart_since', CHART_UNTIL: 'mw_chart_until',
  HIST_RANGE: 'mw_hist_range', HIST_SINCE: 'mw_hist_since', HIST_UNTIL: 'mw_hist_until',
  TABLE_COLS: 'mw_table_cols', ACC_COLLAPSED: 'mw_acc_collapsed',
};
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
    "format.mjs": """
// The real format.js is the empty-state wording owner, so its text must be the
// production text rather than a stub copy. The surface formatters below stay
// stub-simple where a table assertion reads the raw value.
export * from './format-real.mjs';
const s = (v) => String(v ?? '');
export const _tierColor = () => ''; export const tpsColor = () => ''; export const ttftColor = () => '';
export const uptimeColor = () => ''; export const p99ItlColor = () => ''; export const tailColor = () => '';
export const batchingColor = () => ''; export const stallColor = () => '';
export const fmtNum = s; export const fmtTps = s; export const fmtTTFT = s; export const fmtUptime = s;
export const fmtTail = s; export const fmtBatching = s; export const fmtLatency = s; export const fmtLatencyCompact = s;
export const fmtCritical = (m, v, t) => t;
export const fmtMsCompact = s; export const fmtClock = s; export const fmtContext = s; export const fmtPrice = s; export const fmtPricePair = () => '';
export const fmtEventTime = s; export const fmtMetricPercent = s; export const timeAgo = s;
export const STATUS_TEXT = { online: '', degraded: '', error: '' };
export const recordErrorText = () => ''; export const degradedDescHTML = () => '';
export const metricCellHTML = () => ''; export const metricLabel = (m) => m; export const moeDetail = () => '';
""",
    "tooltips.mjs": "export const registerTip = () => {}; export const registerTextTip = () => {}; export const clearTips = () => {};\n",
    "chart.mjs": """
export const _loadChartJS = () => Promise.resolve();
export const initChart = () => {};
export const updateChartView = () => false;
export const CHART_VIEWS = [];
export const clearModelChartCache = () => {};
export const chartPhHTML = () => '';
export const reportChartLoadFailure = () => {};
export const cancelPendingChart = () => {};
export const _transformModalBuckets = (b) => b;
export const _calculateBuckets = () => 10;
export const setChartPlaceholder = (id, html, opts = {}) => {
  globalThis.__chartPlaceholder = { id, html, interactive: !!opts.interactive, phState: opts.phState };
  return globalThis.__chartPlaceholderEl ?? null;
};
""",
    "dom.mjs": """
export const cardBadges = () => ''; export const reliableIndicator = () => '';
export const modalCheckLineHTML = () => ''; export const providerName = (p) => '<span>' + p + '</span>';
export const _statusMessage = () => ''; export const _eventTimestamp = () => null;
export const _healthErrorIfNewer = () => null; export const statusDecorState = () => ({ isD: false });
export const applyStatusDecor = () => {};
""",
    "api.mjs": """
export const api = () => Promise.resolve(null);
export const fetchModelInfoDetail = () => Promise.resolve(null);
export const fetchChartData = () => Promise.resolve(null);
export const fetchHistory = (...a) => globalThis.__fetchHistory(...a);
export const requestRefusal = () => null;
export const HISTORY_PAGE_SIZE = 50;
""",
}


def _write_modal_runtime_harness(tmp_path) -> None:
    """Real modal.js + modal-history.js + modal-ranges.js + utils.js.

    Everything else is a leaf stub, which is what the DOM-harness pattern needs:
    the race, the focus owner, and the accordion writer all live in the real
    modules.
    """
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _MODAL_RUNTIME_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    (stubs / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    # The wording owner is production text; the stub table re-exports it so the
    # empty state cannot drift from what the page prints.
    write_real_module("format", stubs / "format-real.mjs", redirects={
        "./state.js": "./state.mjs", "./utils.js": "./utils.mjs",
    })
    write_real_module("status", tmp_path / "status.mjs", redirects={
        "./state.js": "./stubs/state.mjs", "./format.js": "./stubs/format.mjs",
    })
    ranges = _read("modal-ranges.js")
    for target in ("state", "utils", "api", "chart", "format"):
        ranges = ranges.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    ranges = ranges.replace("'./datepicker.js'", "'./datepicker.mjs'")
    (tmp_path / "modal-ranges.mjs").write_text(ranges, encoding="utf-8")
    picker = _read("datepicker.js").replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "datepicker.mjs").write_text(picker, encoding="utf-8")
    history = _read("modal-history.js")
    for target in ("state", "utils", "format", "tooltips"):
        history = history.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    history = history.replace("'./api.js'", "'./stubs/api.mjs'")
    history = history.replace("'./modal-ranges.js'", "'./modal-ranges.mjs'")
    history = history.replace("'./history-rows.js'", "'./history-rows.mjs'")
    (tmp_path / "history-rows.mjs").write_text(_read("history-rows.js"), encoding="utf-8")
    (tmp_path / "modal-history.mjs").write_text(history, encoding="utf-8")
    modal = _read("modal.js")
    for target in ("state", "utils", "format", "chart", "dom", "api", "tooltips"):
        modal = modal.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    modal = modal.replace("'./modal-ranges.js'", "'./modal-ranges.mjs'")
    modal = modal.replace("'./datepicker.js'", "'./datepicker.mjs'")
    modal = modal.replace("'./modal-history.js'", "'./modal-history.mjs'")
    modal = modal.replace("'./status.js'", "'./status.mjs'")
    (tmp_path / "modal.mjs").write_text(modal, encoding="utf-8")


_MODAL_DOM_PRELUDE = r"""
import assert from 'node:assert/strict';
const byId = new Map();
const frames = [];
const focusNodes = () => [...(byId.get('history-grid')?._nodes || []),
                          ...(byId.get('history-accordion')?._nodes || [])];
function makeEl(id) {
  const el = {
    id, _html: '', _nodes: [], textContent: '', title: '', hidden: false, disabled: false,
    dataset: {}, style: {}, isConnected: true,
    classList: (() => {
      const s = new Set();
      return { add: (c) => s.add(c), remove: (c) => s.delete(c),
               toggle: (c, on) => (on === undefined ? (s.has(c) ? s.delete(c) : s.add(c)) : (on ? s.add(c) : s.delete(c))),
               contains: (c) => s.has(c) };
    })(),
    addEventListener() {}, removeEventListener() {}, setAttribute() {}, removeAttribute() {},
    hasAttribute() { return false; },
    getAttribute() { return null; }, focus() { document.activeElement = el; },
    querySelector() { return null; }, querySelectorAll() { return []; },
    closest() { return null; }, appendChild() {},
    getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0, bottom: 0 }; },
  };
  const register = (html) => {
    for (const m of String(html).matchAll(/id="([^"]+)"/g)) {
      if (!byId.has(m[1])) byId.set(m[1], makeEl(m[1]));
    }
  };
  const parseFocusKeys = (html) => {
    for (const n of el._nodes) n.isConnected = false;
    el._nodes = [...String(html).matchAll(/data-focus-key="([^"]+)"/g)].map((m) => {
      const node = {
        key: m[1], isConnected: true,
        getAttribute(n) { return n === 'data-focus-key' ? node.key : null; },
        closest(sel) { return sel === '[data-focus-key]' ? node : null; },
        // `preventScroll` is recorded (and, when absent, reported through the
        // harness hook) so a focus-induced scroll can be simulated.
        focus(opts) {
          node.focusOpts = opts;
          document.activeElement = node;
          if (!opts || opts.preventScroll !== true) globalThis.__onFocusScroll?.(node);
        },
        querySelector() { return null; },
        handlers: {},
        addEventListener(type, handler) { node.handlers[type] = handler; },
        click() { node.handlers.click?.({ preventDefault() {} }); },
        classList: { add() {}, remove() {}, toggle() {} },
      };
      return node;
    });
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return el._html; },
    set(html) { el._html = String(html); register(el._html); parseFocusKeys(el._html); },
  });
  Object.defineProperty(el, 'outerHTML', {
    get() { return el._html; },
    set(html) { el._html = String(html); el.isConnected = false; register(el._html); },
  });
  return el;
}
for (const id of ['modal', 'modal-body', 'modal-scroll', 'modal-title', 'modal-chk', 'modal-badges', 'modal-decor', 'modal-close']) {
  byId.set(id, makeEl(id));
}
const modal = byId.get('modal');
modal.contains = (node) => focusNodes().includes(node);
modal.querySelectorAll = (sel) => {
  if (sel === '[data-focus-key]') return focusNodes();
  if (sel.includes('row:acc:')) {
    return (byId.get('history-accordion')?._nodes || []).filter((n) => n.key.startsWith('row:acc:'));
  }
  return [];
};
modal.querySelector = (sel) => {
  if (sel.includes('data-sort="time"')) return focusNodes().find((n) => n.key === 'sort:time') || null;
  if (sel.includes('row:acc:')) return focusNodes().filter((n) => n.key.startsWith('row:acc:')).pop() || null;
  return null;
};
globalThis.document = {
  activeElement: null,
  addEventListener() {}, removeEventListener() {},
  getElementById: (id) => byId.get(id) || null,
  querySelector: () => null, querySelectorAll: () => [],
  createElement: () => makeEl('tmp'),
  body: { appendChild() {} },
};
globalThis.window = {
  innerWidth: 1280, __APP_NAME__: 'test', __LOG_LEVEL__: 0,
  addEventListener() {}, removeEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
};
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.HTMLElement = class HTMLElement {};
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
  clear: () => store.clear(),
};
globalThis.requestAnimationFrame = (cb) => { frames.push(cb); return frames.length; };
globalThis.cancelAnimationFrame = () => {};
globalThis.setTimeout = (cb) => { cb(); return 0; };
const flushFrames = () => { let guard = 0; while (frames.length && guard++ < 20) frames.shift()(); };
const tick = () => new Promise((r) => setImmediate(r));
globalThis.__byId = byId;
globalThis.__flushFrames = flushFrames;
globalThis.__tick = tick;

const NOW = Math.floor(Date.now() / 1000);
const row = (i, tps) => ({
  row_id: String(20000 + i), ts_epoch: NOW - 10 * 86400 + i,
  timestamp: new Date((NOW - 10 * 86400 + i) * 1000).toISOString(),
  success: true, available: true, degraded: false,
  tps, ttft_ms: 7000 + i, raw_p99_itl_ms: 20, stall_count: 0,
  chunk_token_ratio: 1.1, effective_itl_tail_ratio: 1.5, network_jitter_ms: 1,
});
globalThis.__calls = [];
globalThis.__benchRows = [row(1, 4242), row(2, 4243)];
globalThis.__healthRows = [row(3, 5252)];
globalThis.__fetchHistory = (modelId, before, limit, testType) => {
  globalThis.__calls.push({ modelId, before, limit, testType });
  const rows = testType === 'health' ? globalThis.__healthRows : globalThis.__benchRows;
  const history = before == null ? rows : globalThis.__nextPage || [];
  return Promise.resolve({ history, has_more: before == null ? !!globalThis.__hasMore : !!globalThis.__hasMoreNext });
};

const S = await import('./stubs/state.mjs');
S.state.timeRanges = [{ key: '3d', seconds: 259200 }, { key: 'max', seconds: null }];
S.state.timeRangeDefaults = { chart: '3d', chart_mobile: '3d', history: '3d', history_mobile: '3d' };
const entry = { id: 'P::m', provider: 'P', model_id: 'm', name: 'M' };
S.state.models = [entry];
S.state._modelMap = { 'P::m': entry };
S.state.metrics = {
  'P::m': {
    status: 'online', available_ranges: ['3d', 'max'], history_ranges: ['3d', 'max'],
    data_start_epoch: NOW - 30 * 86400,
    last_test: { tps: 42, ttft_ms: 300, success: true, available: true },
  },
};
const M = await import('./modal.mjs');
const H = await import('./modal-history.mjs');
"""


def test_fast_history_response_renders_once_the_slot_exists(tmp_path):
    """The response wins the race: rows and the window notice, one GET."""
    _write_modal_runtime_harness(tmp_path)
    _run_plain_node(tmp_path, _MODAL_DOM_PRELUDE + r"""
M.openModal('P::m');
await tick();
assert.equal(globalThis.__byId.has('history-grid'), false,
  'the fixture no longer represents the race: the grid existed before the frame');
assert.equal(globalThis.__calls.length, 1, 'the open did not issue exactly one history GET');
assert.equal(globalThis.__calls[0].testType, 'benchmark');

globalThis.__flushFrames();
const grid = globalThis.__byId.get('history-grid');
// The deferred slot supplies the container; the one history renderer owns its contents (S4-F1).
const slotHtml = globalThis.__byId.get('modal-deferred')._html;
assert.ok(grid && slotHtml.includes('id="history-grid"') && !slotHtml.includes('4242'),
  'the deferred slot still hand-writes history rows: ' + slotHtml.slice(0, 400));
assert.ok(grid._html.includes('4242') && grid._html.includes('4243') && grid._html.includes('<tbody>'),
  'the rows that arrived first were not rendered by the history renderer: ' + grid._html.slice(0, 400));
const notice = globalThis.__byId.get('hist-window-notice');
assert.ok(notice, 'the notice slot is missing');
assert.equal(notice.hidden, false, 'the "earlier records" notice stayed hidden');
assert.ok(notice.innerHTML.includes('Earlier records exist'), notice.innerHTML);
assert.equal(globalThis.__calls.length, 1, 'the fix added a second history GET');
console.log('fast history ok');
""")


def test_fast_history_response_renders_the_health_list_too(tmp_path):
    """The same ordering with the health tab's list: the frame must read live
    `_activeHistory()`, not a pre-slot capture of the benchmark list."""
    _write_modal_runtime_harness(tmp_path)
    _run_plain_node(tmp_path, _MODAL_DOM_PRELUDE + r"""
M.openModal('P::m');
// The health activation lands before the first frame, exactly like a benchmark
// response that wins the race (both writes precede the slot build).
H._setHistoryTab('health');
H._fetchInitialHistory('P::m');
await tick();
assert.equal(globalThis.__byId.has('history-grid'), false);
assert.equal(globalThis.__calls.length, 2, 'one GET per tab activation');

globalThis.__flushFrames();
const grid = globalThis.__byId.get('history-grid');
const slotHtml = globalThis.__byId.get('modal-deferred')._html;
assert.ok(grid && !slotHtml.includes('7003') && grid._html.includes('7003') && !grid._html.includes('4242'),
  'the health list did not render through the history renderer: ' + (grid ? grid._html : '').slice(0, 400));
const notice = globalThis.__byId.get('hist-window-notice');
assert.equal(notice.hidden, false, 'the health window notice stayed hidden');
assert.ok(globalThis.__calls[1].testType === 'health');
console.log('fast health history ok');
""")


# ── A5-5: the final Load more page keeps focus inside the dialog ────────────
# Regression: the last page removes the focused Load more control, so
# `withPreservedFocus` found no replacement and focus fell to <body> while the
# modal stayed open. The render call site now names a surface-local survivor.

def test_final_load_more_page_keeps_focus_inside_the_modal(tmp_path):
    _write_modal_runtime_harness(tmp_path)
    _run_plain_node(tmp_path, _MODAL_DOM_PRELUDE + r"""
globalThis.__hasMore = true;
M.openModal('P::m');
globalThis.__flushFrames();
// Any later render (a sort click, a refresh) writes the table itself; that is
// where the Load more control lives.
H._fetchInitialHistory('P::m');
await tick();
const grid = globalThis.__byId.get('history-grid');
const load = grid._nodes.find((n) => n.key === 'load:table');
assert.ok(load, 'the first page did not offer Load more');
load.focus();
assert.equal(globalThis.document.activeElement, load);

// The final page has no cursor, so the control disappears.
globalThis.__nextPage = [row(9, 4343)];
H._loadMoreHistory();
await tick();
assert.equal(grid._nodes.some((n) => n.key === 'load:table'), false, 'the final page kept Load more');
const active = globalThis.document.activeElement;
assert.ok(active, 'focus was dropped to <body>');
assert.notEqual(active, load, 'focus stayed on a detached node');
assert.equal(active.isConnected, true, 'focus landed on a detached node');
assert.ok(globalThis.__byId.get('modal').contains(active), 'focus left the open dialog');
assert.equal(active.key, 'sort:time', 'the fallback is not the table-local survivor');
console.log('load more focus ok');
""")


def test_final_accordion_page_keeps_focus_inside_the_modal(tmp_path):
    """The mobile surface's Load more key is `load:acc`; its survivor is the
    last appended row, which is where the user was reading."""
    _write_modal_runtime_harness(tmp_path)
    _run_plain_node(tmp_path, _MODAL_DOM_PRELUDE + r"""
globalThis.__hasMore = true;
M.openModal('P::m');
globalThis.__flushFrames();
H._fetchInitialHistory('P::m');
await tick();
const acc = globalThis.__byId.get('history-accordion');
const load = acc._nodes.find((n) => n.key === 'load:acc');
assert.ok(load, 'the accordion did not offer Load more');
load.focus();

globalThis.__nextPage = [row(10, 4444)];
H._loadMoreHistory();
await tick();
assert.equal(acc._nodes.some((n) => n.key === 'load:acc'), false);
const active = globalThis.document.activeElement;
assert.ok(active, 'focus was dropped to <body>');
assert.equal(active.isConnected, true);
assert.ok(globalThis.__byId.get('modal').contains(active), 'focus left the open dialog');
assert.ok(active.key.startsWith('row:acc:'), 'the accordion fallback is not a row: ' + active.key);
assert.ok(active.key.endsWith('20010'), 'the fallback is not the page that was just appended: ' + active.key);
console.log('accordion load more focus ok');
""")


def test_modal_reopen_during_chart_load_binds_one_range_listener(tmp_path):
    """S4-3: close + same-model reopen while `_loadChartJS()` is pending queued
    two continuations. Both bound the live range pills, so one Custom click ran
    two handlers: the first opened the calendar, the second closed it. The open
    generation token rejects the superseded continuation."""
    _write_modal_runtime_harness(tmp_path)
    (tmp_path / "stubs" / "chart.mjs").write_text("""
let resolveLoad;
const pending = new Promise((resolve) => { resolveLoad = resolve; });
export const resolveChartLoad = () => { globalThis.__loaded = true; resolveLoad(); };
export const _loadChartJS = () => (globalThis.__loaded ? Promise.resolve() : pending);
export const initChart = () => {};
export const updateChartView = () => false;
export const CHART_VIEWS = [];
export const clearModelChartCache = () => {};
export const chartPhHTML = () => '';
export const reportChartLoadFailure = () => {};
export const cancelPendingChart = () => {};
export const _transformModalBuckets = (b) => b;
export const _calculateBuckets = () => 10;
export const setChartPlaceholder = () => null;
""", encoding="utf-8")

    _run_plain_node(tmp_path, _MODAL_DOM_PRELUDE + r"""
const CH = await import('./stubs/chart.mjs');
const D = await import('./datepicker.mjs');

// Model the live pill nodes a browser parses from #modal-body. A body rewrite
// creates new nodes; a listener stays on the node the user actually sees.
let lastHtml = null;
let pills = [];
function syncPills() {
  const html = globalThis.__byId.get('modal-body')._html;
  if (html === lastHtml) return;
  lastHtml = html;
  pills = [...html.matchAll(/data-range="([^"]+)"/g)].map(([, key]) => ({
    dataset: { range: key }, disabled: false, handlers: [],
    addEventListener(type, fn) { if (type === 'click') this.handlers.push(fn); },
    setAttribute() {}, removeAttribute() {},
    hasAttribute(name) { return name === 'aria-haspopup' && key === 'custom'; },
    getAttribute(name) { return name === 'data-range' ? key : null; },
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    getBoundingClientRect: () => ({ top: 0, left: 0, width: 40, height: 20, bottom: 20 }),
    getAnimations: () => [], querySelector: () => null, contains: () => false,
    focus() {}, remove() { this.isConnected = false; }, isConnected: true,
  }));
}
const realQueryAll = document.querySelectorAll;
document.querySelectorAll = (sel) => {
  if (sel === '[data-range]') { syncPills(); return pills; }
  return realQueryAll ? realQueryAll(sel) : [];
};
const custom = () => {
  syncPills();
  return pills.find((p) => p.dataset.range === 'custom');
};
// A body rewrite is a new node identity even when the markup is identical.
const open = (key) => { M.openModal(key); lastHtml = null; };

open('P::m');
await tick();
assert.equal(custom().handlers.length, 0, 'the deferred loader already bound the pills');

M.closeModal();
open('P::m');                    // same model, loader still pending
await tick();
assert.equal(custom().handlers.length, 0, 'a superseded continuation bound before resolution');

CH.resolveChartLoad();
for (let i = 0; i < 8; i++) await tick();
assert.equal(custom().handlers.length, 1,
  'close + same-model reopen bound more than one live range listener');

// One click must open the calendar and leave it open.
const realCreateElement = document.createElement;
document.createElement = (tag) => {
  const el = realCreateElement(tag);
  el.remove = function () { this.isConnected = false; };
  return el;
};
custom().handlers[0]();
assert.equal(D.isDatePickerOpen(), true, 'Custom opened then closed the calendar');
D.closeDatePicker({ restoreFocus: false });

// Control: a resolved-loader open also binds exactly one listener.
M.closeModal();
open('P::m');
for (let i = 0; i < 4; i++) await tick();
assert.equal(custom().handlers.length, 1, 'a later open did not bind exactly one listener');
custom().handlers[0]();
assert.equal(D.isDatePickerOpen(), true, 'a later open could not open the calendar');
D.closeDatePicker({ restoreFocus: false });
console.log('modal reopen listener ok');
""")



# Regression: `_accordionItems` always wrote aria-expanded="false" and a hidden
# detail; the click handler only mutated the DOM. A live result re-rendered the
# accordion and collapsed every open row.

def test_accordion_expansion_survives_a_live_refresh(tmp_path):
    _write_modal_runtime_harness(tmp_path)
    _run_plain_node(tmp_path, _MODAL_DOM_PRELUDE + r"""
const detail = { hidden: true, classList: {
  toggle(c, on) { if (c !== 'hidden') return; detail.hidden = on === undefined ? !detail.hidden : on; },
} };
const btn = {
  dataset: { accKey: '20005' }, attrs: { 'aria-expanded': 'false' },
  handlers: {},
  getAttribute(n) { return this.attrs[n]; },
  setAttribute(n, v) { this.attrs[n] = v; },
  addEventListener(t, h) { this.handlers[t] = h; },
  nextElementSibling: detail,
  querySelector() { return null; },
};
document.querySelectorAll = (sel) => (sel === '[data-acc-toggle]' ? [btn] : []);
H._bindAccordionToggles();
btn.handlers.click();
assert.equal(btn.attrs['aria-expanded'], 'true');
assert.equal(detail.hidden, false);

// The render input remembers it: a rebuilt accordion (a live result) reads the
// same key and keeps the row open.
const rows = [{ row_id: '20005', ts_epoch: 1800000000, timestamp: '2027-01-15T00:00:00.000Z',
  success: false, available: true, error: 'HTTP 500' }];
const html = H._accordionItems(rows);
assert.ok(html.includes('data-focus-key="row:acc:20005"'));
assert.ok(html.includes('aria-expanded="true"'), 'the rebuilt row is collapsed: ' + html);
assert.ok(!/data-acc-detail/.test(html) || !html.includes('hidden px-2'), 'the detail was hidden on rebuild');

// A fresh open starts collapsed.
H.resetHistoryForOpen();
const fresh = H._accordionItems(rows);
assert.ok(fresh.includes('aria-expanded="false"'), 'a fresh open inherited the previous expansion: ' + fresh);
console.log('accordion state ok');
""")


# ═══════════════════════════════════════════════════════════════════════════
# Round 8 A6 — viewport ownership, focus landings, and exposed semantics
# ═══════════════════════════════════════════════════════════════════════════


# ── A6-01/N2: an open overlay re-applies its mode on a breakpoint crossing ──

def test_breakpoint_crossing_reapplies_notification_panel_mode(tmp_path):
    """The sheet/popover choice was a snapshot of window.innerWidth at open:
    a desktop->compact crossing left desktop coordinates on a full-width sheet
    (x = -96) and a compact->desktop crossing left the full-page scrim behind a
    380 px popover. The mode must follow the viewport while the panel is open."""
    notif = _read("notifications.js")
    assert "watchBreakpoint(() => _applyNotifPanelMode())" in notif
    assert "function _applyNotifPanelMode()" in notif
    assert "setBodyLock(_NOTIF_LOCK_OWNER, isSheet);" in notif

    _write_notif_harness(tmp_path)
    _run_plain_node(tmp_path, _NOTIF_PRELUDE + r"""
const N = await import('./notifications.mjs');
N.initNotifSystem();

globalThis.__setViewport(1280);
fire(notifyBtn, 'click');
assert.ok(panel.classList.contains('open'), 'the bell did not open the panel');
assert.equal(backdrop.classList.contains('open'), false, 'the desktop popover showed the sheet scrim');
assert.equal(panel.getAttribute('aria-modal'), null, 'the desktop popover was marked modal');
assert.ok(panel.style.top, 'the desktop popover was not anchored to its trigger');
assert.equal(document.body.classList.contains('overflow-hidden'), false,
  'the desktop popover locked the page');

// Desktop -> compact: the sheet owns the box, the scrim, modality and the lock.
globalThis.__setViewport(375);
assert.equal(backdrop.classList.contains('open'), true, 'the compact sheet has no scrim');
assert.equal(panel.getAttribute('aria-modal'), 'true', 'the compact sheet is not modal');
assert.equal(panel.style.top, '', 'the compact sheet kept a desktop top coordinate');
assert.equal(panel.style.right, '', 'the compact sheet kept a desktop right coordinate');
assert.equal(document.body.classList.contains('overflow-hidden'), true,
  'the compact sheet does not lock the page');

// Compact -> desktop: every compact-only property is removed again.
globalThis.__setViewport(1280);
assert.equal(backdrop.classList.contains('open'), false, 'a full-page scrim survived the crossing');
assert.equal(panel.getAttribute('aria-modal'), null, 'aria-modal survived the crossing');
assert.ok(panel.style.top, 'the popover did not regain its anchor');
assert.equal(document.body.classList.contains('overflow-hidden'), false,
  'the page stayed locked under a popover');

N.closeNotifPanel();
assert.equal(document.body.classList.contains('overflow-hidden'), false,
  'a closed panel left the page locked');
console.log('notif breakpoint mode ok');
""")


def test_breakpoint_crossing_reapplies_help_scrim_mode(tmp_path):
    """The help backdrop is the dialog's modal scrim on every viewport.

    It used to be shown only below BP_SM, so a desktop dialog that declared
    aria-modal still let outside clicks through to the cards behind it (a card
    click closed Help and opened the model modal). The one applier now keeps
    the scrim present across a breakpoint crossing instead of removing it.
    """
    help = _read("help.js")
    assert "watchBreakpoint(() => _applyHelpScrimMode())" in help
    assert "function _applyHelpScrimMode()" in help

    _write_help_harness(tmp_path)
    _run_plain_node(tmp_path, _HELP_PRELUDE + r"""
const H = await import('./help.mjs');
H.initHelpPanel();
globalThis.__setViewport(1280);
fire(helpBtn, 'click');
assert.equal(H.isHelpPanelOpen(), true);
assert.equal(backdrop.classList.contains('open'), true, 'the desktop dialog lost its modal scrim');

globalThis.__setViewport(375);
assert.equal(backdrop.classList.contains('open'), true, 'the compact sheet has no scrim');
assert.equal(document.body.classList.contains('overflow-hidden'), true);

globalThis.__setViewport(1280);
assert.equal(backdrop.classList.contains('open'), true,
  'the modal scrim disappeared on the crossing back to desktop');
assert.equal(document.body.classList.contains('overflow-hidden'), true,
  'the open panel lost its body lock');
H.closeHelpPanel();
assert.equal(document.body.classList.contains('overflow-hidden'), false,
  'a closed help panel left the page locked');
console.log('help breakpoint scrim ok');
""")


# ── A6-04/15/17/N1: one body-lock owner and one containment rule ────────────

_BODY_LOCK_HARNESS = r"""
import assert from 'node:assert/strict';
const classes = new Set();
globalThis.window = { addEventListener() {}, removeEventListener() {} };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.document = {
  addEventListener() {}, removeEventListener() {},
  body: { classList: {
    toggle(name, on) { if (on) classes.add(name); else classes.delete(name); },
    contains(name) { return classes.has(name); },
  } },
};
const U = await import('./utils.js');

U.setBodyLock('notif-panel', true);
assert.equal(classes.has('overflow-hidden'), true, 'opening a sheet did not lock the page');
U.setBodyLock('help-panel', true);
U.setBodyLock('notif-panel', false);
assert.equal(classes.has('overflow-hidden'), true,
  'closing one overlay unlocked the page under another open overlay');
U.setBodyLock('help-panel', false);
assert.equal(classes.has('overflow-hidden'), false, 'the last close did not unlock the page');
console.log('body lock ownership ok');
"""


def test_body_lock_is_owned_by_every_open_overlay(tmp_path):
    (tmp_path / "utils.js").write_text(_read("utils.js"), encoding="utf-8")
    _run_plain_node(tmp_path, _BODY_LOCK_HARNESS)


_CONTAINMENT_HARNESS = r"""
import assert from 'node:assert/strict';
const target = { isConnected: true, focused: false, focus() { this.focused = true; } };
const inside = { id: 'inside' };
const scope = { contains: (node) => node === inside };
globalThis.window = { addEventListener() {}, removeEventListener() {} };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
globalThis.document = { activeElement: inside, addEventListener() {}, removeEventListener() {} };
const U = await import('./utils.js');

assert.equal(U.restoreFocusIfInside(scope, target), true, 'focus inside was not restored');
assert.equal(target.focused, true);

// An outside click already moved focus to the control the user chose.
target.focused = false;
document.activeElement = { id: 'outside' };
assert.equal(U.restoreFocusIfInside(scope, target), false, 'focus was stolen from an outside control');
assert.equal(target.focused, false);

// The opener may have been removed while the overlay was open.
document.activeElement = inside;
const gone = { isConnected: false, focus() { throw new Error('focused a detached opener'); } };
assert.equal(U.restoreFocusIfInside(scope, gone), false, 'a detached opener was focused');

// A double without isConnected is still a live element.
const stub = { focus() { this.focused = true; } };
document.activeElement = inside;
assert.equal(U.restoreFocusIfInside(scope, stub), true, 'a stub opener was treated as detached');
console.log('containment restore ok');
"""


def test_focus_restore_uses_containment_not_call_site_flags(tmp_path):
    notif = _read("notifications.js")
    help = _read("help.js")
    filt = _read("filter.js")
    assert "restoreDialogFocus(panel, trigger" in notif
    assert "restoreDialogFocus(panel, btn" in help
    assert "restoreFocusIfInside(el, trigger);" in filt
    # The chip and clear paths land somewhere named instead of <body>.
    assert "function _focusResults()" in filt
    assert "_focusResults();" in filt
    assert "after[idx] || after[idx - 1]" in filt
    assert "chip.dataset.clear" in filt and "_clearChipType(chip.dataset.clear, chip)" in filt
    (tmp_path / "utils.js").write_text(_read("utils.js"), encoding="utf-8")
    _run_plain_node(tmp_path, _CONTAINMENT_HARNESS)


# ── A6-05: one persistent bulk collapse control ─────────────────────────────

def test_provider_bulk_toggle_is_one_persistent_control(tmp_path):
    """The three innerHTML branches destroyed the focused button and replaced
    'Collapse all' with 'Expand all' (or two buttons) on every mixed state."""
    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');

const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};

const attrsFor = () => {
  const attrs = {};
  return { attrs, setAttribute(k, v) { attrs[k] = String(v); }, getAttribute(k) { return k in attrs ? attrs[k] : null; } };
};
const makeToggle = (slugId) => {
  const a = attrsFor();
  return { dataset: {}, setAttribute: a.setAttribute, getAttribute: (k) => (k === 'aria-controls' ? `content-${slugId}` : a.getAttribute(k)) };
};
const btnA = makeToggle('a');
const btnB = makeToggle('b');
const section = (slugId, btn) => ({
  dataset: { providerSlug: slugId },
  querySelector: (sel) => (sel === '.provider-toggle' ? btn : null),
});
const fakeSections = [section('a', btnA), section('b', btnB)];

let bulk = null;
const togglesEl = {
  appendChild(el) { bulk = el; },
  querySelector(sel) { return sel === '.provider-toggle-all' ? bulk : null; },
};
let created = null;
globalThis.document.createElement = () => {
  created = {
    className: '', dataset: {}, textContent: '', _attrs: {},
    setAttribute(k, v) { this._attrs[k] = String(v); },
  };
  return created;
};
globalThis.document.getElementById = (id) => (id === 'provider-toggles' ? togglesEl : null);
globalThis.document.querySelectorAll = (sel) => {
  if (sel === '.provider-section') return fakeSections;
  if (sel === '.provider-toggle[aria-controls]') return [btnA, btnB];
  return [];
};
S.state.providerOrder = ['a', 'b'];
S.state._modelCaps = {};
S.state.fetchedProviders = new Set(['a', 'b']);

D.toggleAllProviders('collapse-all');
const node = bulk;
assert.ok(node, 'the bulk control was not created');
assert.equal(created, node, 'the control was not the persistent node');
assert.equal(node.textContent, 'Expand all', 'all collapsed but the action is not Expand');
assert.equal(node.dataset.action, 'expand-all');
assert.equal(node._attrs['aria-controls'], 'provider-sections');
assert.equal('aria-expanded' in node._attrs, false,
  'a bulk action publishes a single aria-expanded for a mixed region');

D.toggleAllProviders('expand-all');
assert.equal(bulk, node, 'expanding all replaced the focused control');
assert.equal(node.textContent, 'Collapse all');
assert.equal(node.dataset.action, 'collapse-all');

// Mixed state: one provider collapsed, one expanded.
D.toggleProvider('a');
assert.equal(bulk, node, 'a mixed state replaced the focused control');
assert.equal(node.textContent, 'Collapse all', 'a mixed state lost the collapse action');
assert.equal(node.dataset.action, 'collapse-all');
console.log('persistent bulk control ok');
""")


# ── A6-10/11: one heading outline, one card tab stop, described tooltips ────

def test_card_has_one_tab_stop_and_one_description(tmp_path):
    dom = _read("dom.js")
    assert '<h2 class="provider-heading" id="pname-${providerSlug}">' in dom, 'the provider name is not a named heading'
    assert '<h3 class="card-title' in dom, 'the card name is not a heading'
    assert 'aria-describedby="${descId}"' in dom
    assert '<span id="${descId}" class="visually-hidden">' in dom

    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);

const model = { id: 'P::m', provider: 'P', model_id: 'm', name: 'M', supports_tools: true };
D.applyProvidersData({ P: { api_url: 'https://p.test', models: [model] } });
S.state.metrics = { 'P::m': { status: 'online', last_test: { success: true, tps: 10 } } };
S.state._modelCaps = {};
S.state.fetchedProviders = new Set(['P']);
S.state._providerDataAt = { P: 1 };
D.buildProviderSections();

const html = container.innerHTML;
assert.ok(html.includes('<h2 class="provider-heading" id="pname-P">'), 'no named provider heading in the render');
assert.ok(html.includes('<h3 class="card-title'), 'no card heading in the render');
assert.ok(html.includes('aria-describedby="card-desc-P__m"'), 'the card name has no description');
assert.ok(html.includes('id="card-desc-P__m" class="visually-hidden"'), 'the description node is missing');
const desc = /id="card-desc-P__m"[^>]*>([^<]*)</.exec(html);
assert.ok(desc, 'the description text is missing');
assert.ok(desc[1].includes('Status: online'), 'the description omits the status: ' + desc[1]);
assert.ok(desc[1].includes('Capabilities: Tools'), 'the description omits the capabilities: ' + desc[1]);
const start = html.indexOf('id="card-P__m"');
const card = html.slice(start, html.indexOf('id="scores-P__m"', start));
assert.ok(!card.includes('tabindex'), 'a card readout is still in the tab order: ' + card);
console.log('card heading and description ok');
""")

    # A non-control tooltip target must not be a tab stop anywhere in the app.
    offenders = []
    for path in sorted((ROOT / "frontend" / "js").glob("*.js")):
        source = path.read_text(encoding="utf-8")
        for tag, attrs in re.findall(r"<([a-zA-Z][\w-]*)([^>]*)>", source):
            if tag.lower() in {"button", "a", "input", "select", "textarea"}:
                continue
            if ("data-tip=" in attrs or "data-tip-id=" in attrs) and 'tabindex="0"' in attrs:
                offenders.append(f"{path.name}: <{tag}{attrs[:70]}")
    assert not offenders, "tooltip-only tab stops are back:\n" + "\n".join(offenders)


def test_tooltips_have_a_role_and_describe_their_controls(tmp_path):
    assert "setAttribute('role', 'tooltip')" in _read("tooltips.js")
    assert "_wireStaticDescriptions();" in _read("tooltips.js")

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "format.mjs").write_text("export const tierScaleHTML = () => '';\n", encoding="utf-8")
    (tmp_path / "utils.js").write_text(_read("utils.js"), encoding="utf-8")
    source = _read("tooltips.js").replace("'./format.js'", "'./stubs/format.mjs'")
    (tmp_path / "tooltips.mjs").write_text(source, encoding="utf-8")

    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const appended = [];
const makeEl = (id = '') => {
  const attrs = {};
  return {
    id, className: '', textContent: '', style: {}, _attrs: attrs,
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    appendChild() {}, addEventListener() {}, removeEventListener() {},
  };
};
const byId = new Map();
for (const id of ['theme-btn', 'notify-btn', 'notif-settings-btn', 'help-btn', 'repo-link']) {
  byId.set(id, makeEl(id));
}
globalThis.document = {
  createElement: () => makeEl(),
  body: { appendChild(el) { appended.push(el); } },
  getElementById: (id) => byId.get(id) ?? null,
  addEventListener() {}, removeEventListener() {},
  documentElement: { classList: { add() {}, remove() {} }, style: { setProperty() {} } },
  head: { appendChild() {} },
};
globalThis.window = {
  innerWidth: 1280, addEventListener() {}, removeEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
};
globalThis.MutationObserver = class { observe() {} disconnect() {} };
const T = await import('./tooltips.mjs');
T.initTooltips();

const tip = appended.find((el) => el.id === 'help-tip');
assert.ok(tip, 'the shared tooltip element was not created');
assert.equal(tip.getAttribute('role'), 'tooltip', 'the tooltip has no role');
assert.equal(tip.getAttribute('aria-hidden'), 'true', 'the visual tooltip must stay out of the a11y tree');

for (const [id, label] of [
  ['theme-btn', 'theme toggle'],
  ['notify-btn', 'notification bell'],
  ['notif-settings-btn', 'notification settings'],
  ['help-btn', 'help button'],
  ['repo-link', 'repository link'],
]) {
  const el = byId.get(id);
  const descId = el.getAttribute('aria-describedby');
  assert.ok(descId, label + ' has no aria-describedby');
  const desc = appended.find((node) => node.id === descId);
  assert.ok(desc, label + ' references a missing description');
  assert.ok(desc.className.includes('visually-hidden'), label + ' description is visible');
  assert.ok(desc.textContent.length > 10, label + ' description is empty: ' + descId);
}
console.log('tooltip descriptions ok');
""")


# ── A6-06: every pill group announces its pressed state ─────────────────────

def test_every_chart_and_history_pill_group_announces_aria_pressed():
    dom = _read("dom.js")
    chart = _read("chart.js")
    modal = _read("modal.js")
    ranges = _read("modal-ranges.js")
    assert 'aria-pressed="${v.key === current}"' in dom
    assert "el.setAttribute('role', 'group');" in dom
    assert "el.setAttribute('aria-label', 'Card chart view');" in dom
    assert "btn.setAttribute('aria-pressed', String(on));" in chart
    assert 'aria-pressed="${view === v.key}"' in modal
    assert 'role="group" aria-label="Chart view"' in modal
    assert 'aria-pressed="${getHistoryTab() === \'health\'}"' in modal
    assert 'aria-pressed="${getHistoryTab() === \'benchmark\'}"' in modal
    assert 'aria-pressed="${_showTier2()}"' in modal
    assert 'role="group" aria-label="History test type"' in modal
    assert 'role="group" aria-label="History time range"' in modal
    assert "paintTableColsControl();" in modal
    assert "histTabHealth.setAttribute('aria-pressed', 'true');" in modal
    assert "histTabBenchmark?.setAttribute('aria-pressed', 'false');" in modal
    assert 'aria-pressed="${active}"' in ranges
    assert "if (!btn.hasAttribute('aria-haspopup')) btn.setAttribute('aria-pressed', String(on));" in ranges
    assert "btn.setAttribute('aria-pressed', String(on));" in ranges


# ── A6-03/04/17: score tabs keep focus; clears land on a named region ───────

def test_score_tab_render_preserves_the_activated_tab():
    filt = _read("filter.js")
    assert "withPreservedFocus(panel, () => {" in filt, "the score panel render replaced the focused tab"
    assert 'data-focus-key="score-tab:${i}"' in filt
    assert 'data-focus-key="score-range:${d.key}"' in filt
    # The panel render is the only path that replaces the tab the user clicked.
    assert "_renderScoreSegments();" in filt


# ── A6-07: the calendar is a labelled grid with one roving tab stop ─────────

def test_calendar_is_a_labelled_grid_with_one_roving_tab_stop():
    ranges = _read("datepicker.js")
    assert 'role="grid" aria-labelledby="cal-month-label"' in ranges
    assert 'role="row" class="cal-row"' in ranges
    assert 'role="columnheader"' in ranges
    assert 'role="gridcell"' in ranges  # the day-cell contract in _calendarDayCellHTML
    assert "const tabbable = rovingInView();" in ranges
    assert "tabbable: iso === tabbable" in ranges
    assert "rovingISO = targetIso;" in ranges
    assert "rovingISO = iso;" in ranges
    assert "if (target == null)" not in ranges


# ── The calendar's summary changes are announced, and only changes ──────────
# Regression: `.drp-status` was plain text that `render()` rebuilt on every
# month navigation, so selecting a range (the one state change a keyboard user
# needs confirmed) produced no announcement at all.

_PICKER_LIVE_HARNESS = r"""
import assert from 'node:assert/strict';
function mkNode(tag) {
  const attrs = new Map();
  const handlers = {};
  const fakes = new Map();
  const node = {
    tagName: tag, className: '', innerHTML: '', textContent: '', style: {}, offsetHeight: 120,
    children: [], parentNode: null, isConnected: true, offsetParent: {},
    setAttribute(k, v) { attrs.set(k, String(v)); },
    removeAttribute(k) { attrs.delete(k); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    hasAttribute(k) { return attrs.has(k); },
    appendChild(c) { node.children.push(c); c.parentNode = node; return c; },
    addEventListener(type, fn) { (handlers[type] ||= []).push(fn); },
    removeEventListener() {},
    querySelector(sel) {
      if (['[data-cal-dir="-1"]', '[data-cal-dir="1"]', '.cal-grid', '.drp-apply', '.drp-clear'].includes(sel)) {
        if (!fakes.has(sel)) {
          fakes.set(sel, {
            handlers: {},
            addEventListener(type, fn) { (this.handlers[type] ||= []).push(fn); },
            focus() {}, setAttribute() {},
          });
        }
        return fakes.get(sel);
      }
      return null;
    },
    querySelectorAll: () => [],
    contains: () => false,
    focus() {},
    getBoundingClientRect: () => ({ top: 100, left: 100, width: 120, height: 24, bottom: 124, right: 220 }),
    getClientRects: () => [{ width: 1, height: 1 }],
    remove() { node.removed = true; },
    _fakes: fakes,
  };
  return node;
}
const body = mkNode('body');
const trigger = mkNode('button');
trigger.closest = () => null;
globalThis.document = {
  body, documentElement: mkNode('html'), activeElement: null,
  createElement: (t) => mkNode(t),
  getElementById: () => null,
  querySelector: () => null, querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {},
};
globalThis.window = {
  innerWidth: 1280, innerHeight: 900,
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
};
globalThis.getComputedStyle = () => ({ getPropertyValue: (p) => (p === '--date-popover-w' ? '268px' : '') });
globalThis.requestAnimationFrame = (cb) => cb();

const D = await import('./datepicker.mjs');
"""


def test_date_picker_announces_a_selection_change_only(tmp_path):
    """The visible summary is rebuilt by every calendar render. A live region
    around it would re-announce on every arrow/month navigation, so the picker
    owns one persistent status node and writes it only from the selection path.
    """
    picker = _read("datepicker.js")
    assert "live.setAttribute('role', 'status')" in picker
    assert "live.setAttribute('aria-live', 'polite')" in picker

    _write_ranges_harness(tmp_path)
    _run_plain_node(tmp_path, _PICKER_LIVE_HARNESS + r"""
const label = (y, m, d) => new Date(y, m - 1, d).toLocaleDateString(
  [], { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' });

// The sentence owner is pure, so its wording is testable without a DOM.
assert.equal(typeof D._selectionAnnouncement, 'function', 'no announcement owner');
assert.equal(D._selectionAnnouncement('', ''), 'No dates selected.');
assert.equal(D._selectionAnnouncement('2026-03-10', ''),
  `Start date selected: ${label(2026, 3, 10)}. Choose an end date.`);
assert.equal(D._selectionAnnouncement('2026-03-10', '2026-03-16'),
  `Range selected: ${label(2026, 3, 10)} to ${label(2026, 3, 16)}.`);
assert.equal(D._selectionAnnouncement('2026-03-10', '2026-03-10'),
  `Date selected: ${label(2026, 3, 10)}.`);

D.openDatePicker({
  anchor: trigger,
  initial: { since: new Date(2026, 2, 10).getTime() / 1000 },
  onApply() {}, onClear() {},
});
const pop = D.getDatePickerElement();
assert.ok(pop, 'the popover did not open');
const live = pop.children.find(c => c.getAttribute('role') === 'status');
assert.ok(live, 'the picker has no status live region');
assert.equal(live.getAttribute('aria-live'), 'polite');
assert.equal(live.getAttribute('aria-atomic'), 'true');
assert.equal(live.className, 'visually-hidden', 'the live region is visible');
assert.equal(live.textContent, '', 'the picker announced before any selection');

const nextMonth = pop._fakes.get('[data-cal-dir="1"]');
nextMonth.handlers.click[0]({ stopPropagation() {} });
assert.equal(live.textContent, '', 'month navigation chattered into the live region');

// A day click completes the range and is the one thing announced.
const dayBtn = {
  dataset: { drpDate: '2026-03-16' }, handlers: {},
  addEventListener(type, fn) { (this.handlers[type] ||= []).push(fn); },
};
pop.querySelectorAll = (sel) => (String(sel).includes('[data-drp-date]') ? [dayBtn] : []);
nextMonth.handlers.click[0]({ stopPropagation() {} }); // rebind against the day fixture
assert.ok(dayBtn.handlers.click, 'the day cells got no click handler');
dayBtn.handlers.click[0]({ stopPropagation() {} });
assert.equal(live.textContent,
  `Range selected: ${label(2026, 3, 10)} to ${label(2026, 3, 16)}.`);
nextMonth.handlers.click[0]({ stopPropagation() {} });
assert.equal(live.textContent,
  `Range selected: ${label(2026, 3, 10)} to ${label(2026, 3, 16)}.`,
  'a navigation re-render repeated the announcement');
console.log('picker announcements ok');
""")


# ── A6-16: the backend-down transition is announced, not only revealed ──────

def test_ws_status_live_region_carries_the_status_word(tmp_path):
    """A6-16 sibling: `#ws-status` was a role=status region with no text.

    Live regions announce mutations of their subtree text; this one only ever
    changed its class and aria-label, so a screen-reader user was never told that
    live updates stopped or resumed. The status word now lives in a visually
    hidden text node (written by the one shared owner), and the accessible name
    is the same phrase instead of the raw internal key.

    A5-3: the dot also painted fixed palette fills (`bg-success-400` etc.) that
    were 1.67/2.64/1.60:1 against the light float bar, and connected vs
    disconnected differed only by hue. It now paints the shared status tokens
    (`STATUS_DOT`, which `test_design_tokens.py` proves at 4.5:1 on every text
    surface) and a disconnected socket is an open ring as well as a colour.
    """
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    tag = re.search(r'<span id="ws-status"[^>]*>', index).group(0)
    assert 'role="status"' in tag, "the dot is not a status region"
    assert 'aria-label="Connecting"' in tag, "the initial accessible name is not a word"
    assert '<span id="ws-status-text" class="visually-hidden">Connecting</span>' in index, (
        "the status region has no text node to announce"
    )
    utils = _read("utils.js")
    assert "export const WS_STATUS_TEXT = {" in utils
    assert "export function setWSStatusText(el, key)" in utils
    assert "setWSStatusText(el, s);" in _read("ws.js"), "the socket owner does not write the status word"
    api = _read("api.js")
    assert "export function setBackendUIHook(fn)" in api, (
        "api.js has no way to report the backend transition to the socket owner"
    )
    assert "setWSStatusText" not in api, (
        "api.js still paints the socket dot; ws.js owns that vocabulary"
    )
    ws = _read("ws.js")
    assert "setBackendUIHook(({ down }) => {" in ws, (
        "ws.js does not register the backend-down renderer"
    )
    assert "updateWSStatus(down ? 'down' : (state._wsConnected ? 'connected' : 'connecting'))" in ws, (
        "the backend transition renderer does not restore a live socket"
    )

    # A5-3: the dot paints format.js's one status-token vocabulary, and a
    # disconnected socket is a ring (shape), not hue alone.
    assert "import { STATUS_DOT } from './format.js';" in ws, (
        "ws.js does not paint the shared STATUS_DOT map")
    assert "connected: STATUS_DOT.online" in ws, (
        "the connected dot does not use STATUS_DOT.online")
    assert "disconnected: `${STATUS_DOT.error} ws-dot-hollow`" in ws, (
        "the disconnected dot does not use STATUS_DOT.error plus the ring")
    assert "error: `${STATUS_DOT.error} ws-dot-hollow`" in ws
    assert "restarting: `${STATUS_DOT.degraded} ws-dot-pulse`" in ws, (
        "the restarting dot does not use STATUS_DOT.degraded plus the pulse")
    assert "down: `${STATUS_DOT.error} ws-dot-hollow`" in ws
    assert "connecting: 'ws-dot-connecting'" in ws, (
        "the socket-only connecting marker became a model-status token")
    fmt = _read("format.js")
    dot_block = fmt[fmt.index("export const STATUS_DOT ="):]
    dot_block = dot_block[:dot_block.index("};")]
    status_dot = dict(re.findall(r"(\w+): '([^']+)'", dot_block))
    for key in ("online", "degraded", "error"):
        assert key in status_dot, f"STATUS_DOT lost its {key} token"
    for palette in ("bg-success-400", "bg-danger-400", "bg-warn-400"):
        assert palette not in ws, f"the socket dot kept the fixed {palette} fill"
        assert palette not in tag, f"the initial socket dot still paints {palette}"
    assert "ws-dot-connecting" in tag, "the initial paint is not the connecting state"
    assert "#ws-status { flex: 0 0 auto; }" in index, (
        "the dot can still be flex-shrunk into an 8.5x10 ellipse at 320 px"
    )
    hollow = re.search(r"\.ws-dot-hollow\s*\{([^}]*)\}", index)
    assert hollow and "box-shadow: inset 0 0 0 2px var(--color-status-error)" in hollow.group(1), (
        "the disconnected state has no non-colour ring: " + (hollow.group(1) if hollow else "")
    )

    (tmp_path / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
const node = { textContent: 'Connecting' };
const dot = { attrs: {}, setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k] ?? null; } };
globalThis.document = { documentElement: null, getElementById: (id) => (id === 'ws-status-text' ? node : null) };
const U = await import('./utils.mjs');
for (const [key, word] of [
  ['connecting', 'Connecting'], ['connected', 'Connected'], ['disconnected', 'Reconnecting'],
  ['restarting', 'Restarting'], ['error', 'Offline'], ['down', 'Offline'],
]) {
  U.setWSStatusText(dot, key);
  assert.equal(node.textContent, word, key + ' did not write its word');
  assert.equal(dot.getAttribute('aria-label'), word, key + ' left the accessible name as a raw key');
}
assert.equal(U.setWSStatusText(dot, 'nonsense'), 'Connecting', 'an unknown state has no safe default');
console.log('ws status words ok');
""")


def test_backend_down_has_an_always_rendered_live_region():
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    live = re.search(r'<div id="backend-status-live"[^>]*>', index)
    assert live, "the always-rendered status region is missing"
    tag = live.group(0)
    for attr in ('role="status"', 'aria-live="polite"', 'aria-atomic="true"'):
        assert attr in tag, f"the live region lost {attr}"
    assert "visually-hidden" in tag, "the live region is not visually hidden"
    banner = re.search(r'<div id="backend-down-banner"[^>]*>', index).group(0)
    assert 'aria-hidden="true"' in banner, "the visible banner double-announces the status"

    api = _read("api.js")
    assert "const _DOWN_BANNER_TEXT = 'Server unreachable - retrying automatically';" in api
    assert "const live = document.getElementById('backend-status-live');" in api
    assert "if (live && live.textContent !== text) live.textContent = text;" in api


# ── A6-14: the help copy states the backend's actual critical threshold ─────

def test_help_copy_matches_the_critical_metric_threshold():
    scheduler = (ROOT / "backend" / "scheduler.py").read_text(encoding="utf-8")
    threshold = re.search(r"len\(critical\)\s*>=\s*(\d+)", scheduler)
    assert threshold, "the critical-metric threshold moved out of scheduler.py"
    count = int(threshold.group(1))
    assert count == 2, f"the backend threshold changed to {count}; update the help copy and this test"

    utils = _read("utils.js")
    assert "two or more metrics at the worst level" in utils or f"{count} or more metrics at the worst level" in utils
    assert "Two or more metrics reached the Critical" in utils
    assert "one or more metrics" not in utils.lower(), "the old 'one or more' critical copy is back"

    scores = re.search(r"scores: '([^']+)'", utils)
    assert scores, "the scores help entry is missing"
    copy = scores.group(1)
    assert "every final check" in copy, "R's population is not stated"
    assert "availability" in copy, "R's availability weight is not stated"
    assert "uptime trend" not in copy, "R is still described as an uptime trend"


# ── A6-10: the skip link lands on a real, focusable results region ──────────

def test_skip_link_targets_the_focusable_results_region():
    index = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    link = re.search(r'<a href="#provider-sections" class="skip-link">([^<]+)</a>', index)
    assert link, "the skip link is missing or does not point at the results region"
    assert link.group(1).strip(), "the skip link has no text"
    assert index.index('class="skip-link"') < index.index("<header"), (
        "the skip link must be the first focusable element in <body>"
    )
    region = re.search(r'<div id="provider-sections"[^>]*>', index)
    assert region, "the results region is missing"
    tag = region.group(0)
    for attr in ('tabindex="-1"', 'role="region"', 'aria-label="Models"'):
        assert attr in tag, f"the results region lost {attr}"
    rule_match = re.search(r"\.skip-link\s*\{([^}]*)\}", index)
    assert rule_match, "the skip link has no paint rule"
    rule = rule_match.group(1)
    assert "position: fixed" in rule and "top: -64px" in rule, (
        "the skip link is not off-screen until focused"
    )
    assert "--color-selected-bg" in rule and "--color-selected-text" in rule, (
        "the skip link does not use the one selected pair"
    )
    focus_match = re.search(r"\.skip-link:focus\s*\{([^}]*)\}", index)
    assert focus_match and "top: 8px" in focus_match.group(1), (
        "the focused skip link does not appear"
    )


# ── A: the history empty note follows the request lifecycle ──────────────────
# Regression: the note rendered "No history was retained for this model." on the
# first paint (before any request settled) and on a 304/transport failure, so a
# slow or failed fetch was reported as a model with no data.

def test_history_empty_note_waits_for_a_defined_outcome(tmp_path):
    ranges = _read("modal-ranges.js")
    history = _read("modal-history.js")
    assert "No history was retained" not in ranges, "the pre-request claim came back"
    assert "setHistFetchStatus('pending')" in history
    assert "setHistFetchStatus('done')" in history
    assert "setHistFetchStatus('failed')" in history

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const S = await import('./stubs/state.mjs');
const F = await import('./stubs/format.mjs');
const baseGet = document.getElementById;
const retries = [];
R.setHistFetchFn((id) => retries.push(id));
R.setOpenModelKey('P::m');
S.state.metrics['P::m'] = { data_start_epoch: null };

const retryBtn = { addEventListener(type, handler) { if (type === 'click') this.click = handler; } };
const note = {
  hidden: true, _text: '', _html: '',
  get textContent() { return this._text; },
  set textContent(v) { this._text = v; this._html = ''; },
  get innerHTML() { return this._html; },
  set innerHTML(v) { this._html = v; this._text = ''; },
  querySelector(sel) { return sel === '.hist-retry' ? retryBtn : null; },
};
document.getElementById = (id) => (id === 'hist-empty-note' ? note : baseGet(id));

// Nothing has been asked yet: say nothing rather than claim emptiness.
assert.equal(note.hidden, true);
R._updateHistRangeLabel([]);
assert.equal(note.hidden, true, 'the note spoke before any request settled');

// Pending is not empty either.
R.setHistFetchStatus('pending');
R._updateHistRangeLabel([]);
assert.equal(note.hidden, true, 'a pending request was reported as an empty model');

// A failed/304 answer is a failure with the fetch owner's retry.
R.setHistFetchStatus('failed');
R._updateHistRangeLabel([]);
assert.equal(note.hidden, false);
assert.ok(note.innerHTML.includes('Could not load history.'), note.innerHTML);
assert.ok(note.innerHTML.includes('Retry'), note.innerHTML);
retryBtn.click();
assert.deepEqual(retries, ['P::m'], 'the retry did not call the fetch owner');

// Only a completed successful response can claim there are no records.
R.setHistFetchStatus('done');
R._updateHistRangeLabel([]);
assert.equal(note.hidden, false);
assert.equal(note.textContent, F.NO_RECORDS_TEXT);
assert.equal(note.textContent, 'No test records are stored for this model.');
R._updateHistRangeLabel([{ ts_epoch: 1 }]);
assert.equal(note.hidden, true, 'a populated table kept the empty note');
console.log('history empty lifecycle ok');
""")


# ── C: empty chart text is one owner, and failure is not emptiness ──────────
# Regression: a resolved-empty modal kept "Loading chart…" forever, a failed
# fetch painted a permanent spinner, and the card admitted no state at all.

def test_chart_empty_and_failure_are_told_apart(tmp_path):
    fmt = _read("format.js")
    chart = _read("chart.js")
    dom = _read("dom.js")
    assert "export function emptyChartText" in fmt
    assert "export function emptyChartState" in fmt
    assert "tooFew: 'Not enough samples to plot'" in fmt
    assert "export const NO_RECORDS_TEXT" in fmt
    assert "phEl.textContent = emptyChartText({})" in chart
    assert "(!phState || phState === 'auto')" in chart
    assert "emptyChartText({ archived: isArchived, hasData: data.data_start_epoch != null })" in dom
    assert "chartPhHTML('chart-' + safeId, emptyChartText" in dom
    helpers = _read("chart-helpers.js")
    assert "text = emptyChartText({})" in helpers
    assert 'data-state="${phState}"' in helpers

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const S = await import('./stubs/state.mjs');
const F = await import('./stubs/format.mjs');

// One pure function decides every empty sentence.
assert.equal(F.emptyChartText({}), 'No data yet');
assert.equal(F.emptyChartText({ archived: true }), 'Archived \u2014 no test records are stored');
assert.equal(F.emptyChartText({ archived: true, hasData: true }), 'Archived \u2014 recorded history is in the detail view');
assert.equal(F.emptyChartText({ hasData: true, windowEmpty: true }), 'No data in this window');
assert.equal(F.emptyChartText({ hasData: true }), 'No benchmark data to plot');
assert.equal(F.emptyChartText({ failed: true }), 'Could not load this chart');
assert.equal(F.emptyChartText({ failed: true, archived: true }), 'Could not load this chart',
  'a failure must win over an archive explanation');
assert.equal(F.emptyChartText({ tooFew: true }), 'Not enough samples to plot');
assert.equal(F.emptyChartText({ tooFew: true, archived: true }),
  'Archived \u2014 no test records are stored', 'an archive must win over one sample');
assert.equal(F.emptyChartText({ tooFew: true, failed: true }), 'Could not load this chart',
  'a failure must win over one sample');
assert.equal(F.emptyChartState({ tooFew: true }), 'tooFew');
assert.equal(F.emptyChartState({ tooFew: true, archived: true }), 'archived');
assert.equal(F.emptyChartState({ tooFew: true, failed: true }), 'failed');

// Fetch failure paints the failure state with a retry that reissues the fetch.
const retryBtn = { addEventListener(type, handler) { if (type === 'click') this.click = handler; } };
globalThis.__chartPlaceholderEl = { querySelector: (sel) => (sel === '.chart-retry' ? retryBtn : null) };
R.setOpenModelKey('P::m');
S.state._modelMap['P::m'] = { id: 'P::m', archived: false };
S.state.metrics['P::m'] = { data_start_epoch: null };
R._fetchForRange('P::m', null, 'speed');
assert.equal(pending.length, 1);
pending[0].resolve(null);
await tick();
assert.equal(globalThis.__chartPlaceholder.interactive, true);
assert.ok(globalThis.__chartPlaceholder.html.includes('Could not load this chart'),
  globalThis.__chartPlaceholder.html);
retryBtn.click();
assert.equal(pending.length, 2, 'the failure retry did not reissue the fetch');
pending[1].resolve({ buckets: [] });
await tick();
assert.equal(globalThis.__chartPlaceholder.interactive, false);
assert.ok(globalThis.__chartPlaceholder.html.includes('No data yet'),
  globalThis.__chartPlaceholder.html);

// Archived with rows: the chart explains where the history went.
S.state._modelMap['P::m'] = { id: 'P::m', archived: true };
S.state.metrics['P::m'] = { data_start_epoch: 1000 };
R._fetchForRange('P::m', null, 'speed');
pending[pending.length - 1].resolve({ buckets: [] });
await tick();
assert.ok(globalThis.__chartPlaceholder.html.includes('see History below'),
  globalThis.__chartPlaceholder.html);
assert.ok(!globalThis.__chartPlaceholder.html.includes('recorded history is in the detail view'),
  'the modal pointed at the view it is already showing: ' + globalThis.__chartPlaceholder.html);

// The health view fetches its own series family, so its empty state must name
// health checks instead of borrowing the benchmark sentence.
localStorage.setItem(S.LS.CHART_VIEW, 'health');
R._fetchHealthForRange('P::m', null, true);
pending[pending.length - 1].resolve({ buckets: [] });
await tick();
assert.ok(globalThis.__chartPlaceholder.html.includes(
  'No health-check data to plot for this archived model \u2014 see History below'),
  globalThis.__chartPlaceholder.html);
assert.ok(!globalThis.__chartPlaceholder.html.includes('No benchmark data to plot'),
  'the health view claimed no benchmark data: ' + globalThis.__chartPlaceholder.html);
localStorage.setItem(S.LS.CHART_VIEW, 'speed');

// A down backend never issues a request and never claims "no data".
S.state._modelMap['P::m'] = { id: 'P::m', archived: false };
S.state.metrics['P::m'] = { data_start_epoch: null };
S.state._backendDown = true;
const beforeDown = pending.length;
R._fetchForRange('P::m', null, 'speed');
assert.equal(pending.length, beforeDown, 'a down backend still issued a chart request');
assert.ok(globalThis.__chartPlaceholder.html.includes('Could not load this chart'));

// One bucket is data with no line to draw: it must not claim "No data yet".
S.state._backendDown = false;
S.state._modelMap['P::m'] = { id: 'P::m', archived: false };
S.state.metrics['P::m'] = { data_start_epoch: 1000 };
R._fetchForRange('P::m', null, 'speed');
pending[pending.length - 1].resolve({ buckets: [{ ts: 1, count: 1, tps: 5 }] });
await tick();
assert.ok(globalThis.__chartPlaceholder.html.includes('Not enough samples to plot'),
  globalThis.__chartPlaceholder.html);
assert.equal(globalThis.__chartPlaceholder.phState, 'tooFew');
console.log('chart empty/failure ok');
""")


def test_archived_modal_chart_names_the_surface_it_is_in(tmp_path):
    """Regression: the archived-with-rows copy said "recorded history is in the
    detail view" inside the detail view itself. The card keeps that sentence
    (the history really is one click away); the modal names where to look next.
    """
    fmt = _read("format.js")
    assert "No benchmark data to plot for this archived model" in fmt
    ranges = _read("modal-ranges.js")
    assert "surface: 'modal'" in ranges, "the modal does not tell the word owner where it is"

    _run_node(tmp_path, r"""
const F = await import('./stubs/format.mjs');

// The card surface (no flag) keeps the historical sentence.
assert.equal(F.emptyChartText({ archived: true, hasData: true }),
  'Archived \u2014 recorded history is in the detail view', 'the card copy changed');
// The modal surface points at the History table below the chart.
assert.equal(F.emptyChartText({ archived: true, hasData: true, surface: 'modal' }),
  'No benchmark data to plot for this archived model \u2014 see History below');
// Every benchmark view plots benchmark buckets, so all three share that family.
for (const view of ['speed', 'consistency', 'scores']) {
  assert.equal(F.emptyChartText({ archived: true, hasData: true, surface: 'modal', view }),
    'No benchmark data to plot for this archived model \u2014 see History below', view);
}
// The health view plots health checks. The view is the renderer's own state:
// an empty payload cannot say which family it has no rows for.
assert.equal(F.emptyChartText({ archived: true, hasData: true, surface: 'modal', view: 'health' }),
  'No health-check data to plot for this archived model \u2014 see History below');
// No surface keeps the card copy, whatever the view was.
assert.equal(F.emptyChartText({ archived: true, hasData: true, view: 'health' }),
  'Archived \u2014 recorded history is in the detail view', 'the card copy followed the view');
// Only the archived-with-rows kind is surface-specific; a failure still wins and
// an archived model with no rows keeps its truthful sentence.
assert.equal(F.emptyChartText({ failed: true, archived: true, hasData: true, surface: 'modal' }),
  'Could not load this chart');
assert.equal(F.emptyChartText({ archived: true, surface: 'modal' }),
  'Archived \u2014 no test records are stored');
assert.equal(F.emptyChartState({ archived: true, hasData: true, surface: 'modal' }), 'archived',
  'the placeholder state must not change with the surface');
console.log('archived modal copy ok');
""")


# ── D: no eligible preset is its own state, and max is not privileged ───────
# Regression: `_isRangeEligible` returned true for `max` unconditionally, so a
# model the server gave no ranges still showed an enabled All time pill and the
# label "All time" for a window the history request never selected.

def test_no_eligible_range_is_an_explicit_state(tmp_path):
    ranges = _read("modal-ranges.js")
    assert "if (r.key === 'max') return true;" not in ranges
    assert "return Array.isArray(availableRanges) && availableRanges.includes(r.key);" in ranges
    assert "export const NO_RANGE_TEXT" in ranges

    _run_node(tmp_path, r"""
const R = await import('./modal-ranges.mjs');
const S = await import('./stubs/state.mjs');

const all = S.state.timeRanges;
assert.equal(R._isRangeEligible({ key: 'max' }, []), false, 'max is still privileged');
assert.equal(R._isRangeEligible({ key: 'max' }, undefined), false, 'a missing list admitted max');
assert.equal(R.resolveRangeKey('max', all, () => false), null, 'nothing eligible must resolve nothing');

const html = R._rangePillsHTML(all, null, [], 'range', 'Select a custom date range');
assert.ok(html.includes(R.NO_RANGE_TEXT), 'the no-range state is not rendered: ' + html);
assert.ok(!html.includes('data-range="max"'), 'an ineligible max pill was rendered: ' + html);
assert.ok(html.includes('data-range="custom"'), 'the calendar must stay available: ' + html);
assert.ok(!/chart-view-pill active/.test(html), 'a pill was active with no selection: ' + html);

// The label and the request agree: null means all time, and the row says so.
const fetches = [];
R.setHistFetchFn((id) => fetches.push(id));
R.setOpenModelKey('P::m');
S.state.metrics['P::m'] = { data_start_epoch: 1000 };
R._applyHistRange('1h');
assert.equal(fetches.length, 1);
R._applyHistRange(null);
assert.equal(fetches.length, 2, 'selecting the no-preset state did not refetch');
assert.equal(R.getHistSince(), null);
assert.equal(document.getElementById('hist-range-label').textContent, R.NO_RANGE_TEXT);

// Nothing eligible at open must not write a preset preference.
localStorage.clear();
const opened = R.initRangeStateForOpen('1h', all, () => false, '1h');
assert.equal(opened.histRangeKey, null);
assert.equal(localStorage.getItem('mw_hist_range'), null, 'an impossible preset was persisted');
console.log('no eligible range ok');
""")


# ── G: a load-more render must not re-arm its own observer ──────────────────
# Regression: restoring focus to the recreated Load more button scrolled it into
# view, the IntersectionObserver fired, and one click loaded page after page.

def test_load_more_focus_restore_does_not_start_another_page(tmp_path):
    assert "next.focus({ preventScroll: true })" in _read("utils.js")

    _write_modal_runtime_harness(tmp_path)
    _run_plain_node(tmp_path, _MODAL_DOM_PRELUDE + r"""
let io = null;
globalThis.IntersectionObserver = class {
  constructor(cb) { this.cb = cb; io = this; }
  observe() {} disconnect() {} unobserve() {}
};
// A focus that scrolls the restored control is what re-arms the observer.
globalThis.__onFocusScroll = () => { if (io) io.cb([{ isIntersecting: true }]); };
document.querySelector = (sel) => (sel === '#history-grid .load-more-row' ? {} : null);
document.querySelectorAll = (sel) => (sel === '.load-more-btn'
  ? (globalThis.__byId.get('history-grid')?._nodes || []).filter((n) => n.key.startsWith('load:'))
  : []);
globalThis.__hasMore = true;
globalThis.__hasMoreNext = true;
globalThis.__nextPage = [row(30, 9000), row(31, 9001)];

M.openModal('P::m');
await tick();
globalThis.__flushFrames();
H._fetchInitialHistory('P::m');
await tick();
const grid = globalThis.__byId.get('history-grid');
const load = grid._nodes.find((n) => n.key === 'load:table');
assert.ok(load, 'the first page did not offer Load more');
const before = globalThis.__calls.length;

// A real pointer click focuses the button first. Focusing it must not be
// mistaken for a scroll-induced load.
load.focus({ preventScroll: true });
load.click();
await tick();
assert.equal(globalThis.__calls.length, before + 1,
  'one Load more click issued another page through the focus-induced observer');
const restored = grid._nodes.find((n) => n.key === 'load:table');
assert.ok(restored, 'the appended page lost Load more');
assert.equal(restored.focusOpts?.preventScroll, true,
  'the restored control was focused without preventScroll');

// A genuine user scroll still loads exactly one page.
io.cb([{ isIntersecting: true }]);
await tick();
assert.equal(globalThis.__calls.length, before + 2, 'a real scroll loaded more than one page');
console.log('load more single page ok');
""")


# ── H: every legend status has a glossary row and a HELP entry ──────────────
# Regression: the glossary listed a fixed status set, so the server's unknown
# state (and any future state) rendered in the legend but had no explanation.

def test_glossary_status_rows_cover_the_legend_vocabulary(tmp_path):
    help_src = _read("help.js")
    assert "STATUS_LEGEND.map" in help_src, "the glossary keys are not derived from the legend"
    assert "export const _GLOSSARY_STATUS_KEY = {" not in help_src, (
        "a second status-key table came back"
    )

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "state.mjs").write_text(
        "export const state = { statusLabels: { online: 'Online', degraded: 'Degraded',"
        " error: 'Offline', unknown: 'Not tested yet' } };\n"
        "export const _NOTIF_OPTS = [];\n"
        "export function storageGet(key) {\n  try {\n    const store = globalThis.localStorage;\n    return store ? store.getItem(key) : null;\n  } catch (e) { return null; }\n}\nexport function storageSet(key, value) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.setItem(key, String(value));\n    return true;\n  } catch (e) { return false; }\n}\nexport function storageRemove(key) {\n  try {\n    const store = globalThis.localStorage;\n    if (!store) return false;\n    store.removeItem(key);\n    return true;\n  } catch (e) { return false; }\n}\n", encoding="utf-8")
    (stubs / "format.mjs").write_text(
        "export const tierScaleHTML = () => '';\n"
        "export const FRESHNESS_TIERS = [];\n"
        "export const TIER_DOT_BG = {};\n"
        "export const STATUS_DOT = { online: '', degraded: '', error: '', testing: '', unknown: '' };\n",
        encoding="utf-8")
    status = _read("status.js")
    status = status.replace("'./state.js'", "'./stubs/state.mjs'")
    status = status.replace("'./format.js'", "'./stubs/format.mjs'")
    (tmp_path / "status.mjs").write_text(status, encoding="utf-8")
    (tmp_path / "utils-real.mjs").write_text(_read("utils.js"), encoding="utf-8")
    help = _read("help.js")
    help = help.replace("'./utils.js'", "'./utils-real.mjs'")
    help = help.replace("'./format.js'", "'./stubs/format.mjs'")
    help = help.replace("'./status.js'", "'./status.mjs'")
    help = help.replace("'./state.js'", "'./stubs/state.mjs'")
    help += "\nexport { _GLOSSARY_STATUS_KEY, HELP_CATEGORIES };\n"
    (tmp_path / "help.mjs").write_text(help, encoding="utf-8")

    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';
globalThis.document = {
  addEventListener() {}, getElementById: () => null,
  querySelector: () => null, querySelectorAll: () => [],
};
globalThis.window = { innerWidth: 1280, addEventListener() {}, removeEventListener() {} };
Object.defineProperty(globalThis, 'navigator', { value: { maxTouchPoints: 0 }, configurable: true });
const G = await import('./help.mjs');
const U = await import('./utils-real.mjs');
const S = await import('./status.mjs');

const statusCat = G.HELP_CATEGORIES.find((c) => c.id === 'status');
assert.ok(statusCat, 'the status glossary category is missing');
for (const key of S.STATUS_LEGEND) {
  const glossary = key === 'error' ? 'offline' : key;
  assert.equal(G._GLOSSARY_STATUS_KEY[glossary], key, 'the legend key has no glossary row: ' + key);
  assert.ok(statusCat.keys.includes(glossary), 'the category omits ' + glossary);
  assert.ok(U.HELP[glossary], 'the glossary row has no HELP text: ' + glossary);
}
assert.ok(U.HELP.unknown, 'the not-tested state has no explanation');
console.log('glossary vocabulary ok');
""")


# ── B: the archived badge tells the truth about what was kept ───────────────
# Regression: three HELP entries said "historical data is preserved" for every
# archived model, including one whose rows had never existed or had been pruned.

def test_online_legend_names_both_status_owners():
    """The glossary said status refreshes on benchmark runs only.

    backend/db.py::_derive_status_from_result answers online/error for a health
    result too, and health_check.interval is far shorter than the benchmark
    interval, so a model is marked offline on the next health check — about a
    minute later, not an hour. The same glossary's uptime and scores rows
    already name health checks, so the page contradicted itself.

    The readings claim is scoped for the same reason: the card's TTFT tile is
    `_latestTTFT()` — the newer of the last benchmark and the last health check —
    so only the OTHER readings come from the last benchmark.
    """
    db = (ROOT / "backend" / "db.py").read_text(encoding="utf-8")
    block = re.search(r"def _derive_status_from_result\(.*?\n(?=def )", db, re.S).group(0)
    assert "if test_type == TEST_HEALTH:" in block
    assert 'return "online", None' in block, "health checks no longer flip the status"

    online = re.search(r"online: '([^']+)'", _read("utils.js")).group(1)
    assert "health check" in online, "the legend still implies benchmarks are the only status source: " + online
    assert "benchmark" in online, "the legend stopped naming benchmarks: " + online
    assert "TTFT" in online, "the legend does not name the TTFT tile's source: " + online
    assert re.search(r"(other|remaining) readings[^.]*benchmark", online, re.I), (
        "the legend does not scope its benchmark claim to the benchmark-sourced readings: " + online
    )


def test_archived_tooltip_only_claims_rows_that_exist(tmp_path):
    utils = _read("utils.js")
    assert "export function archivedTip(source, hasRecords, { offlineSeconds = null, recheckSeconds = null, word = 'Archived' } = {})" in utils
    for stale in ("archivedManual: '", "archivedAuto: '", "archived: 'This model or provider"):
        assert stale not in utils, f"the vague archived HELP entry survived: {stale}"

    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const T = await import('./stubs/tooltips.mjs');
const U = await import('./utils-real.mjs');

const kept = { id: 'Old::r', provider: 'Old', model_id: 'r', name: 'Kept rows',
               archived: true, archived_by: 'auto' };
const empty = { id: 'Gone::n', provider: 'Gone', model_id: 'n', name: 'No rows',
                archived: true, archived_by: 'manual' };
D.applyProvidersData({
  Old: { api_url: 'https://old.test', models: [kept] },
  Gone: { api_url: 'https://gone.test', models: [empty] },
});
S.state.metrics = {
  'Old::r': { archived: true, archived_by: 'auto', data_start_epoch: 1700000000 },
  'Gone::n': { archived: true, archived_by: 'manual', data_start_epoch: null },
};
S.state.fetchedProviders = new Set(['Old', 'Gone']);
S.state._providerDataAt = { Old: Date.now(), Gone: Date.now() };
globalThis.localStorage.getItem = () => '[]';
const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);
D.buildProviderSections();

const keptTip = T.tips.get('arch-p-Old') || '';
const emptyTip = T.tips.get('arch-p-Gone') || '';
assert.ok(keptTip.includes('Recorded test rows are kept'), keptTip);
assert.ok(keptTip.includes('Auto-archived'), keptTip);
assert.ok(!keptTip.includes('historical data is preserved'), keptTip);
assert.ok(emptyTip.includes('No test records are stored for this model.'), emptyTip);
assert.ok(!emptyTip.includes('Recorded test rows are kept'), emptyTip);
assert.ok(!emptyTip.includes('historical data is preserved'), emptyTip);
assert.ok(emptyTip.includes('Remove the archived flag'), 'the manual re-enable hint is missing');

// The old per-source HELP keys are gone; the one status explanation remains.
assert.ok(U.HELP.unknown, 'the not-tested state has no HELP entry');
assert.equal(U.HELP.archived, undefined);
assert.equal(U.HELP.archivedAuto, undefined);
assert.equal(U.HELP.archivedManual, undefined);
console.log('archived tooltip truth ok');
""")


# ── Auto-archive timing is the server's, not a guessed cadence ──────────────
# Regression: the archived tooltip said only "after being offline for an
# extended period", so the dashboard never explained why 60 of 64 models were
# archived or that a successful recheck can restore one.

def test_auto_archive_tooltip_explains_the_server_cadence(tmp_path):
    utils = _read("utils.js")
    assert "export function archivedTip(source, hasRecords, { offlineSeconds = null, recheckSeconds = null, word = 'Archived' } = {})" in utils
    dom = _read("dom.js")
    assert "offlineSeconds: state.autoArchiveOfflineSeconds" in dom
    assert "recheckSeconds: state.autoArchiveRecheckSeconds" in dom

    _write_dom_harness(tmp_path)
    _run_plain_node(tmp_path, _DOM_PRELUDE + r"""
const D = await import('./dom.mjs');
const S = await import('./stubs/state.mjs');
const T = await import('./stubs/tooltips.mjs');
const U = await import('./utils-real.mjs');
const F = await import('./stubs/format-real.mjs');

// Raw seconds run through the existing duration formatter.
const auto = U.archivedTip('auto', true, { offlineSeconds: 7200, recheckSeconds: 300 });
assert.equal(F.fmtSince(Date.now() - 7200 * 1000), '2h', 'fmtSince lost the duration owner');
assert.ok(auto.includes('Auto-archived after 2h offline'), auto);
assert.ok(auto.includes('Rechecked every 5m'), auto);
assert.ok(auto.includes('a successful check restores it'), auto);
assert.ok(auto.includes('Recorded test rows are kept'), auto);

const disabled = U.archivedTip('auto', false, { offlineSeconds: 7200, recheckSeconds: null });
assert.ok(disabled.includes('Auto-archived after 2h offline'), disabled);
assert.ok(disabled.includes('Automatic rechecks are disabled'), disabled);
assert.ok(!/every/i.test(disabled), disabled);
assert.ok(disabled.includes('archived: false is set manually in the config'), disabled);
assert.ok(disabled.includes('No test records are stored for this model.'), disabled);
assert.ok(!disabled.includes('Recorded test rows are kept'), disabled);

const manual = U.archivedTip('manual', true);
assert.ok(manual.includes('Manually archived via models.yaml.'), manual);
assert.ok(manual.includes('Recorded test rows are kept'), manual);
assert.ok(!/recheck|every|offline/i.test(manual), manual);

// The badge passes the server cadence through state -> fmtSeconds.
S.state.autoArchiveOfflineSeconds = 7200;
S.state.autoArchiveRecheckSeconds = 300;
const kept = { id: 'Old::r', provider: 'Old', model_id: 'r', name: 'R', archived: true, archived_by: 'auto' };
D.applyProvidersData({ Old: { api_url: 'https://old.test', models: [kept] } });
S.state.metrics = { 'Old::r': { archived: true, archived_by: 'auto', data_start_epoch: 1700000000 } };
S.state.fetchedProviders = new Set(['Old']);
S.state._providerDataAt = { Old: Date.now() };
globalThis.localStorage.getItem = () => '[]';
const container = globalThis.__makeEl();
globalThis.__byId.set('provider-sections', container);
globalThis.__sections([]);
D.buildProviderSections();
const tip = T.tips.get('arch-p-Old') || '';
assert.ok(tip.includes('2h') && tip.includes('5m'), tip);
assert.ok(tip.includes('a successful check restores it'), tip);
assert.ok(tip.includes('Recorded test rows are kept'), tip);

S.state.autoArchiveRecheckSeconds = null;
D.buildProviderSections();
const disabledTip = T.tips.get('arch-p-Old') || '';
assert.ok(disabledTip.includes('Automatic rechecks are disabled'), disabledTip);
assert.ok(!/every/i.test(disabledTip), disabledTip);
console.log('archive timing tip ok');
""")


# ── The tooltip and the installed-window shell ──────────────────────────────

def test_tooltip_wraps_unbreakable_provider_text():
    """The tooltip received arbitrary provider text with no wrap property.

    `#help-tip` declared `max-width` but no `overflow-wrap`/`word-break`, so a
    long URL or model id painted on one line outside the tooltip background —
    while every other long-text surface in the page wraps. The viewport clamp in
    tooltips.js moves the box; it cannot pull overflowing glyphs back inside it.
    """
    body = " ".join(_rule_bodies("#help-tip"))
    assert body, "#help-tip has no rule"
    wrap = re.search(r"(?:overflow-wrap|word-break)\s*:\s*([a-z-]+)", body)
    assert wrap, "#help-tip has no wrap rule: " + body
    assert wrap.group(1) in ("anywhere", "break-word"), wrap.group(0)
    # The project's other free-text surfaces keep the same promise.
    kv = " ".join(_rule_bodies(".kv-value"))
    audit = " ".join(_rule_bodies(".audit-pre"))
    assert re.search(r"overflow-wrap|word-break", kv + audit)


def test_installed_window_respects_safe_area_insets():
    """The manifest ships a black-translucent standalone status bar.

    Without `viewport-fit=cover` every `env(safe-area-inset-*)` is zero, and
    with it the sticky bars, the modal, the scrolling content, the compact
    notification/date sheets and the Help sheet would otherwise sit under the
    status bar, the notch and the home indicator. env() is 0 wherever the
    browser already reserves the space, so an ordinary tab keeps today's
    geometry. The four inset values live once in `:root` and every surface
    consumes `var(--safe-*)`; the fixed sheets cannot inherit a body padding,
    so each applies max(<design minimum>, var()) at its own containing block.
    """
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    meta = re.search(r'<meta name="viewport"[^>]*>', html).group(0)
    assert "viewport-fit=cover" in meta, "the viewport never exposes the safe-area insets"

    # One owner for the inset value: the four env() reads exist only in :root.
    assert html.count("env(safe-area-inset-") == 4, (
        "a consumer still reads env() directly instead of the --safe-* owner"
    )
    for side in ("top", "right", "bottom", "left"):
        assert re.search(
            rf"--safe-{side}:\s*env\(safe-area-inset-{side},\s*0px\)", html
        ), f"the --safe-{side} owner is missing"

    def get(pattern: str) -> bool:
        return bool(re.search(pattern, html, re.S))

    checks = {
        r"header\.float-bar\s*\{[^}]*padding-top:\s*var\(--safe-top\)": "header top inset",
        r"footer\.float-bar\s*\{[^}]*padding-bottom:\s*var\(--safe-bottom\)": "footer bottom inset",
        r"#modal\s*\{[^}]*--modal-pad-top:\s*max\(0\.25rem,\s*var\(--safe-top\)\)": "modal top inset",
        r"#modal\s*\{[^}]*--modal-pad-bottom:\s*max\(0\.25rem,\s*var\(--safe-bottom\)\)": "modal bottom inset",
        r"#notif-panel\s*\{[^}]*padding-bottom:\s*var\(--safe-bottom\)": "compact sheet bottom inset",
        r"#notif-panel\s*\{[^}]*padding-left:\s*var\(--safe-left\)": "compact sheet left inset",
        r"#notif-panel\s*\{[^}]*padding-right:\s*var\(--safe-right\)": "compact sheet right inset",
        r"#help-panel\s*\{[^}]*padding-top:\s*var\(--safe-top\)": "help side-sheet top inset",
        r"#help-panel\s*\{[^}]*padding-right:\s*var\(--safe-right\)": "help side-sheet right inset",
        r"#help-panel\s*\{[^}]*padding-bottom:\s*var\(--safe-bottom\)": "help bottom inset",
        r"#help-panel\s*\{[^}]*padding-left:\s*var\(--safe-left\)": "help compact sheet left inset",
        r"\.date-range-popover\s*\{[^}]*padding-top:\s*max\(16px,\s*var\(--safe-top\)\)": "compact date sheet top inset",
    }
    missing = [label for pattern, label in checks.items() if not get(pattern)]
    assert not missing, "safe-area padding missing: " + ", ".join(missing)

    # The desktop modal keeps its p-4 geometry rather than collapsing to p-1.
    assert get(
        r"@media\s*\(min-width:\s*640px\)\s*\{\s*#modal\s*\{"
        r"[^}]*--modal-pad-top:\s*max\(1rem,\s*var\(--safe-top\)\)"
    )

    # The scrolling field was the one surface that never consumed the insets.
    # Its mobile gutters are design minima (0 left / 0.375rem right), not a
    # replacement; the >=640 rule keeps the 1.5rem desktop gutter.
    assert get(
        r"main\.content-shell\s*\{[^}]*padding-left:\s*max\(0px,\s*var\(--safe-left\)\)"
        r"[^}]*padding-right:\s*max\(0\.375rem,\s*var\(--safe-right\)\)"
    ), "the main content shell does not own the horizontal safe-area inset"
    assert get(
        r"@media\s*\(min-width:\s*640px\)\s*\{\s*main\.content-shell\s*\{"
        r"[^}]*padding-left:\s*max\(1\.5rem,\s*var\(--safe-left\)\)"
        r"[^}]*padding-right:\s*max\(1\.5rem,\s*var\(--safe-right\)\)"
    ), "the desktop content gutter was replaced instead of max()-ed"

    # The compact date-range sheet is a body-level fixed child too: both sides
    # keep their 16 px design minimum at zero inset.
    assert get(
        r"\.date-range-popover\s*\{[^}]*padding-left:\s*max\(16px,\s*var\(--safe-left\)\)"
        r"[^}]*padding-right:\s*max\(16px,\s*var\(--safe-right\)\)"
    ), "the compact date sheet does not own the horizontal safe-area inset"

    # The compact Help sheet is bottom-anchored, so it must not add the top
    # inset: a padded top would lift the sheet off the bottom edge for no gain.
    help_bodies = re.findall(r"#help-panel\s*\{([^}]*)\}", html)
    assert any(re.search(r"padding-top:\s*0\b", body) for body in help_bodies), (
        "the compact Help sheet still reserves the top inset: " + str(help_bodies)
    )


def test_corrupt_read_ids_do_not_abort_notification_refresh(tmp_path):
    """A corrupt read-id list used to kill the whole history/badge update.

    ``refreshNotifHistory`` parsed ``mw_notif_read_ids`` unguarded inside its
    promise callback: ``not-json`` threw SyntaxError and ``{}`` threw
    ``TypeError: object is not iterable``, both caught by the outer catch after
    the history and badge had already been abandoned. One tolerant reader now
    answers "no ids read" for either shape.
    """
    notif = _read("notifications.js")
    assert notif.count("_readReadIds()") == 3, (
        "one definition and both read sites (mark-read and refresh) must share "
        "the tolerant reader"
    )
    assert notif.count("JSON.parse(storageGet(LS.NOTIF_READ_IDS)") == 1, (
        "the raw parse must live only inside _readReadIds"
    )

    _write_notif_harness(tmp_path)
    (tmp_path / "stubs" / "api.mjs").write_text(
        "const cfg = { enabled: true, in_app: { history_size: 50 }, history: [\n"
        "  { id: 'n1', timestamp: '2026-01-01T00:00:00Z', event_type: 'offline',\n"
        "    model_key: 'P::m', message: 'P - m - Offline', body: 'offline' },\n"
        "]};\n"
        "export const api = async () => cfg;\n"
        "export const pushValidateAction = () => 'keep';\n"
        "export const validatePushSubscription = async () => 'unknown';\n",
        encoding="utf-8",
    )
    _run_plain_node(tmp_path, _NOTIF_PRELUDE + r"""
localStorage.setItem('mw_notif_settings', JSON.stringify({ enabled: true }));
localStorage.setItem('mw_notif_read_ids', 'not-json');
const N = await import('./notifications.mjs');
N.initNotifSystem();
N.refreshNotifHistory();
await new Promise((resolve) => setImmediate(resolve));
const badge = document.getElementById('notif-badge');
assert.equal(badge.textContent, '1', 'the corrupt read-id list aborted the badge update');

// The other corrupt shape: a parsed non-array. A refresh must still complete.
localStorage.setItem('mw_notif_read_ids', '{}');
N.refreshNotifHistory();
await new Promise((resolve) => setImmediate(resolve));
assert.equal(badge.textContent, '1', 'a non-array read-id list aborted the refresh');
console.log('corrupt read ids tolerated');
""")


# ── Filter chips: an unchanged row is not rebuilt; the × is not in the name ──
# Regression (A4 C4 / A5 C1): `_updateChips` compared the authored HTML with
# `innerHTML`. The browser serializes `&times;`, `&quot;`, `&lt;`, `&gt;` to
# literal characters, so the comparison never matched and every `applyFilter()`
# replaced the row, dropping keyboard focus to <body> (the 30 s check-line
# flush did it while a filter was active). The × also contributed to the
# accessible name and painted `text-faint` (3.98:1 on the dark chip).

_BROWSER_LIKE_SET_HTML = (
    'const _decodeEntities = (html) => String(html ?? "")'
    '.replace(/&times;/g, "\\u00d7").replace(/&quot;/g, "\\"")'
    '.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");\n'
    'export const setHTML = (el, html) => {\n'
    '  if (!el) return;\n'
    '  globalThis.__lastAuthoredHTML = html;\n'
    '  if (el._writes === undefined) el._writes = 0;\n'
    '  const rendered = _decodeEntities(html);\n'
    '  if (el.innerHTML !== rendered) { el.innerHTML = rendered; el._writes += 1; }\n'
    '};'
)


def test_filter_chip_row_is_idempotent_and_the_x_is_decorative(tmp_path):
    _write_filter_harness(tmp_path, set_html=_BROWSER_LIKE_SET_HTML)
    _run_plain_node(tmp_path, _FILTER_PRELUDE + r"""
const F = await import('./filter.mjs');
const S = await import('./stubs/state.mjs');

// A search with a quote and an angle bracket, plus a status filter: the row
// carries `&quot;`/`&lt;`/`&times;`, the three entity spellings that made the
// authored HTML differ from the serialized DOM every time.
S.state.models = [
  { id: 'P::a', provider: 'P', model_id: 'a', name: 'Alpha' },
  { id: 'P::b', provider: 'P', model_id: 'b', name: 'Beta' },
];
S.state.metrics = { 'P::a': { status: 'online' }, 'P::b': { status: 'online' } };
F.initFilter();
F.filter.search = 'a"<';
F.filter.status = 'online';
F.applyFilter();
const chips = globalThis.__byId.get('filter-chips');
assert.equal(chips.hidden, false, 'the chip row is hidden with two active filters');
assert.ok(chips._writes >= 1, 'the chip row was never rendered');
const writes = chips._writes;
const html = chips.innerHTML;
assert.ok(html.includes('aria-hidden="true"'), 'the × is still exposed: ' + html);
// The exact attribute (captured before the browser-like setter decodes the
// entities) proves the label went through the real escaper: a raw quote would
// close the attribute early, and the prefix check alone cannot see that.
const authored = globalThis.__lastAuthoredHTML || '';
const attr = authored.match(/aria-label="Remove ([^"]*) filter"/);
assert.ok(attr, 'the removal attribute is missing or broken: ' + authored);
assert.ok(attr[1].includes('&quot;') && attr[1].includes('&lt;'),
  'the label was interpolated without escaping: ' + authored);
assert.ok(html.includes('&times;') || html.includes('\u00d7'));

// In the browser `innerHTML` serializes the entity to the glyph; the model is
// merely "focus was inside this row". Any rewrite detaches that node.
const focused = { isConnected: true };
chips.contains = (node) => node === focused;

F.applyFilter();
assert.equal(chips._writes, writes,
  'an unchanged chip model rewrote the row, which drops keyboard focus: '
  + JSON.stringify({ before: writes, after: chips._writes }));
assert.equal(focused.isConnected, true, 'the focused chip was replaced by a no-op render');

// Clearing the filters writes the empty state once and stays idempotent.
F.filter.search = '';
F.filter.status = 'all';
F.applyFilter();
assert.equal(chips.hidden, true, 'the empty chip row is not hidden');
assert.equal(chips.dataset.chipsSig, '[]',
  'the chip signature is not the chip model on the container');
const cleared = chips._writes;
F.applyFilter();
assert.equal(chips._writes, cleared, 'the empty chip row is rewritten on every flush');
console.log('filter chip idempotence ok');
""")
    print("chip idempotence ok")


# ── Option enablement follows live data with no filter active ────────────────
# Regression (A4 C3): `frame.js::_flush` called `applyFilter()` only when a
# filter was active, and `_updateDisabledOptions()` had no other live caller.
# Under the default All view a result that turned a model offline left the
# Offline chip disabled, and the click guard made it inert until All was clicked.

_FRAME_FILTER_STUBS = {
    "dom.mjs": """
export function updateFleetSummary() {}
export function updateProviderCounts() {}
export function updateCardDOM() {}
export function updateTimeAgoLabels() {}
""",
    "help.mjs": "export const updateStatusLegend = () => {};\n",
    "chart.mjs": """
export const refreshVisibleCharts = () => {};
export const updateChartForModel = () => {};
""",
    "modal-loader.mjs": "export const updateModalIfNeeded = () => {};\n",
}


def _write_frame_filter_harness(tmp_path):
    _write_filter_harness(tmp_path)
    (tmp_path / "stubs" / "chart.mjs").write_text(_FRAME_FILTER_STUBS["chart.mjs"], encoding="utf-8")
    for name in ("dom.mjs", "help.mjs", "modal-loader.mjs"):
        (tmp_path / "stubs" / name).write_text(_FRAME_FILTER_STUBS[name], encoding="utf-8")
    src = _read("frame.js")
    for target in ("state", "utils", "dom", "help", "chart", "modal-loader"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    src = src.replace("'./filter.js'", "'./filter.mjs'")
    (tmp_path / "frame.mjs").write_text(src, encoding="utf-8")


_FRAME_FILTER_PRELUDE = _FILTER_PRELUDE + r"""
globalThis.requestAnimationFrame = (cb) => { globalThis.__raf = cb; return 1; };
globalThis.cancelAnimationFrame = () => {};
const statusButtons = new Map();
for (const key of ['online', 'degraded', 'offline', 'unknown', 'archived']) {
  const btn = makeEl({ dataset: { status: key } });
  btn.closest = (sel) => {
    if (sel === '[aria-disabled="true"]') return btn.attrs['aria-disabled'] === 'true' ? btn : null;
    if (sel === '[data-status]') return btn;
    return null;
  };
  statusButtons.set(key, btn);
}
document.querySelector = (sel) => {
  const m = /^#filter-status \[data-status="([^"]+)"\]$/.exec(sel);
  return m ? (statusButtons.get(m[1]) ?? null) : null;
};
globalThis.__statusButton = (key) => statusButtons.get(key);
const filterBar = globalThis.__bar;
globalThis.__clickStatus = (btn) => {
  const handler = (filterBar.listeners.click || [])[0];
  handler({ target: btn, stopPropagation() {}, preventDefault() {} });
};
"""


def test_frame_refreshes_option_enablement_with_no_filter_active(tmp_path):
    _write_frame_filter_harness(tmp_path)
    _run_plain_node(tmp_path, _FRAME_FILTER_PRELUDE + r"""
const Frame = await import('./frame.mjs');
const F = await import('./filter.mjs');
const S = await import('./stubs/state.mjs');

const entry = { id: 'P::a', provider: 'P', model_id: 'a', name: 'Alpha' };
S.state.charts = {};
S.state.models = [entry];
S.state.metrics = { 'P::a': { status: 'online' } };
F.initFilter();
assert.equal(F.filterActive(), false, 'the fixture starts with an active filter');

Frame.scheduleUI({ models: ['P::a'], summary: true });
globalThis.__raf();

// One online model: Offline has no candidate, Online does.
assert.equal(__statusButton('offline').attrs['aria-disabled'], 'true',
  'a zero-match Offline chip was not disabled');
assert.equal(__statusButton('online').attrs['aria-disabled'], 'false');

// Live result moves the only model offline. No filter is active, so the full
// hide/show pass is skipped, but enablement must follow the data.
S.state.metrics['P::a'] = { status: 'error' };
Frame.scheduleUI({ models: ['P::a'], summary: true });
globalThis.__raf();
assert.equal(__statusButton('offline').attrs['aria-disabled'], 'false',
  'Offline stayed disabled after a model went offline: the chip is inert');
assert.equal(__statusButton('online').attrs['aria-disabled'], 'true',
  'Online stayed enabled with no online model');
assert.equal(__statusButton('offline').classList.contains('filter-disabled'), false);

// The now-relevant chip is clickable through the delegated guard.
__clickStatus(__statusButton('offline'));
assert.equal(F.filter.status, 'offline', 'clicking the enabled Offline chip did nothing');

// An archive broadcast (entry.archived + unknown status) enables Archived.
F.filter.status = 'all';
F.applyFilter();
assert.equal(__statusButton('archived').attrs['aria-disabled'], 'true',
  'Archived was enabled with no archived model');
entry.archived = true;
entry.archived_by = 'auto';
S.state.metrics['P::a'] = { status: 'unknown' };
Frame.scheduleUI({ models: ['P::a'], summary: true });
globalThis.__raf();
assert.equal(__statusButton('archived').attrs['aria-disabled'], 'false',
  'Archived stayed disabled after an archive broadcast');
__clickStatus(__statusButton('archived'));
assert.equal(F.filter.status, 'archived', 'the enabled Archived chip could not be clicked');
console.log('filter option refresh ok');
""")
    print("filter option refresh ok")


# ── A later /api/config must relabel the status chips ───────────────────────
# Regression (A4 C5): `_renderStatusOptions` ran only from `initFilter`, so a
# config applied after the filter bar existed (cold start recovered on the
# tick, or a live `config_updated`) updated tier colours but left the chips
# reading raw keys ("online", "error", …). Both config paths call
# `refreshScoreRanges()`; that hook owns the re-render.

def test_config_refresh_relabels_status_chips_and_keeps_the_selection(tmp_path):
    _write_filter_harness(tmp_path)
    filt = _read("filter.js")
    # Both config-path rebuilds replace live controls, so both name each control
    # by a label-independent key and own the render through the shared wrapper.
    assert 'data-focus-key="status:${d.key}"' in filt, (
        "the status buttons have no stable focus key"
    )
    assert 'data-focus-key="chip:${c.clear}"' in filt, (
        "the active-filter chips have no stable focus key"
    )
    assert "withPreservedFocus(container, () => {" in filt, (
        "the status render is not wrapped in the focus-preservation owner"
    )
    assert "withPreservedFocus(container, () => setHTML(container, chips.map(" in filt, (
        "the chip-row render is not wrapped in the focus-preservation owner"
    )
    _run_plain_node(tmp_path, _FILTER_PRELUDE + r"""
const F = await import('./filter.mjs');
const S = await import('./stubs/state.mjs');

S.state.models = [{ id: 'P::a', provider: 'P', model_id: 'a', name: 'Alpha' }];
S.state.metrics = { 'P::a': { status: 'error' } };
F.initFilter();
const status = globalThis.__byId.get('filter-status');
assert.ok(status.innerHTML.includes('>error<'),
  'the pre-config fallback must be the raw key, not invented words: ' + status.innerHTML);
assert.ok(status.innerHTML.includes('data-focus-key="status:offline"'),
  'the status buttons do not carry their stable key: ' + status.innerHTML);

S.state.statusLabels = {
  online: 'Online', degraded: 'Degraded', error: 'Offline', unknown: 'Not tested yet',
};
F.filter.status = 'offline';
F.refreshScoreRanges();

const html = status.innerHTML;
assert.ok(html.includes('>Offline<'), 'the error chip kept the raw key: ' + html);
assert.ok(html.includes('>Online<'), 'the online chip kept the raw key: ' + html);
assert.ok(!html.includes('>error<'), 'a raw status key survived the config refresh');
assert.ok(html.includes('data-status="offline" data-focus-key="status:offline" class="active" aria-pressed="true"'),
  'the active status filter was not preserved through the relabel: ' + html);
assert.equal(F.filter.status, 'offline', 'the relabel changed the active filter');
console.log('status chip relabel ok');
""")
    print("status chip relabel ok")


def test_config_rebuilds_keep_focus_on_the_same_status_and_chip_key(tmp_path):
    """A4-2: the config hook rebuilt focusable controls without preserving focus.

    `refreshScoreRanges()` (cold-start retry, recovery tick, `config_updated`)
    rewrites `#filter-status` unconditionally and rebuilds `#filter-chips`
    whenever a label changes, unlike `_renderScoreSegments`. A keyboard user on
    either control was dropped to `<body>`. The status key and the chip's clear
    target are label-independent, so the rebuilt node is found again. This runs
    the real `filter.js` with the real `utils.withPreservedFocus` over a
    container whose `innerHTML` setter models a browser replacing its children.
    """
    _write_filter_harness(tmp_path)
    (tmp_path / "stubs" / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    _run_plain_node(tmp_path, _FILTER_PRELUDE + r"""
const F = await import('./filter.mjs');
const S = await import('./stubs/state.mjs');

const keyNode = (key) => ({
  key, isConnected: true, opts: null,
  getAttribute(n) { return n === 'data-focus-key' ? key : null; },
  closest(sel) { return sel === '[data-focus-key]' ? this : null; },
  focus(opts) { this.opts = opts; document.activeElement = this; },
});
// The browser behavior under contract: assigning innerHTML detaches every old
// child and builds a new tree from the authored `data-focus-key`s.
const focusable = (el) => {
  let html = '';
  let children = [];
  let serialized = null;
  Object.defineProperty(el, 'innerHTML', {
    configurable: true,
    get: () => (serialized === null ? html : serialized),
    set: (value) => {
      serialized = null;
      html = String(value);
      for (const n of children) n.isConnected = false;
      children = [...html.matchAll(/data-focus-key="([^"]+)"/g)].map(m => keyNode(m[1]));
      el._children = children;
    },
  });
  el.contains = (n) => children.includes(n);
  el.querySelectorAll = (sel) => (sel === '[data-focus-key]' ? children : []);
  // `_syncUI` activates a control with classList/setAttribute; a browser can
  // serialize those writes in an order the originally authored string does not
  // use, so `setHTML`'s equality guard still replaces the node. Model that
  // drift without touching the live children.
  el.__serializeDifferently = () => {
    serialized = html.replace('data-status="offline"',
      'data-status="offline" aria-pressed="true"');
  };
};
const status = globalThis.__byId.get('filter-status');
const chips = globalThis.__byId.get('filter-chips');
focusable(status);
focusable(chips);
globalThis.document.activeElement = null;

S.state.models = [{ id: 'P::a', provider: 'P', model_id: 'a', name: 'Alpha' }];
S.state.metrics = { 'P::a': { status: 'error' } };
F.initFilter();

// 1. A status chip is focused and the labels do not change: the unconditional
//    render still rebuilds it and must put focus back on the same key.
const first = status._children.find(n => n.key === 'status:offline');
assert.ok(first, 'the status buttons carry no stable focus key: ' + status.innerHTML);
globalThis.document.activeElement = first;
// The active chip was toggled by `_syncUI`, so the serialized DOM no longer
// equals the authored string and the render really replaces the buttons.
status.__serializeDifferently();
F.refreshScoreRanges();
const after = globalThis.document.activeElement;
assert.notEqual(after, first, 'the fixture did not rebuild the buttons');
assert.equal(after.key, 'status:offline',
  'an unchanged relabel dropped focus out of the status panel');
assert.equal(after.opts && after.opts.preventScroll, true,
  'the restored status chip was focused with a scroll');

// 2. The server words replace the raw keys: the label changes, the key does not.
S.state.statusLabels = {
  online: 'Online', degraded: 'Degraded', error: 'Offline', unknown: 'Not tested yet',
};
F.refreshScoreRanges();
assert.equal(globalThis.document.activeElement.key, 'status:offline',
  'the relabel dropped focus to <body>');
assert.ok(status.innerHTML.includes('>Offline<'), status.innerHTML);

// 3. An active-filter chip is focused and its label is corrected by config.
F.filter.status = 'offline';
F.applyFilter();
const chip = chips._children.find(n => n.key === 'chip:status');
assert.ok(chip, 'the chip row carries no stable focus key: ' + chips.innerHTML);
assert.ok(chips.innerHTML.includes('>Offline<span class="filter-chip-x"'), chips.innerHTML);
globalThis.document.activeElement = chip;
S.state.statusLabels.error = 'Offline (corrected)';
F.refreshScoreRanges();
const afterChip = globalThis.document.activeElement;
assert.notEqual(afterChip, chip, 'the fixture did not rebuild the chip row');
assert.equal(afterChip.key, 'chip:status',
  'a chip label correction dropped focus out of the filter bar');
assert.ok(chips.innerHTML.includes('>Offline (corrected)<span class="filter-chip-x"'),
  'the corrected label did not render: ' + chips.innerHTML);
console.log('filter focus keys ok');
""")
    print("filter focus keys ok")


def test_score_schema_prune_moves_focus_to_a_stable_control(tmp_path):
    """R2: a tier change that removes the focused score band dropped focus.

    `refreshScoreRanges()` prunes a selection whose band the new schema no
    longer has; `_renderScoreSegments()` then rebuilds the panel and found no
    same-key replacement, so focus fell to `<body>`. The shared
    `utils.withPreservedFocus()` fallback now names a survivor: the first range
    control, else the filter search input. This executes the real `filter.js`
    and the real `utils.withPreservedFocus` over a container whose `innerHTML`
    setter models a browser replacing its children.
    """
    _write_filter_harness(tmp_path)
    (tmp_path / "stubs" / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    _run_plain_node(tmp_path, _FILTER_PRELUDE + r"""
const F = await import('./filter.mjs');
const S = await import('./stubs/state.mjs');

const keyNode = (key) => ({
  key, isConnected: true, opts: null,
  getAttribute(n) { return n === 'data-focus-key' ? key : null; },
  closest(sel) { return sel === '[data-focus-key]' ? this : null; },
  focus(opts) { this.opts = opts; document.activeElement = this; },
});
const focusable = (el) => {
  let html = '';
  let children = [];
  Object.defineProperty(el, 'innerHTML', {
    configurable: true,
    get: () => html,
    set: (value) => {
      html = String(value);
      for (const n of children) n.isConnected = false;
      children = [...html.matchAll(/data-focus-key="([^"]+)"/g)].map(m => keyNode(m[1]));
      el._children = children;
    },
  });
  el.contains = (n) => children.includes(n);
  el.querySelectorAll = (sel) => (sel === '[data-focus-key]' ? children : []);
  el.querySelector = (sel) => (sel === '#filter-score-range [data-score]'
    ? children.find(n => n.key.startsWith('score-range:')) || null
    : null);
};
const panel = globalThis.__byId.get('filter-score-panel');
focusable(panel);
const search = {
  isConnected: true, value: '',
  addEventListener() {},
  focus(opts) { this.opts = opts; document.activeElement = this; },
};
globalThis.__byId.set('filter-search', search);
globalThis.document.activeElement = null;

const five = { tiers: [
  { label: 'Excellent', color: 'accent-400' },
  { label: 'Good', color: 'success-400' },
  { label: 'OK', color: 'warn-400' },
  { label: 'Bad', color: 'danger-400' },
  { label: 'Critical', color: 'danger-700' },
] };
const three = { tiers: [
  { label: 'Excellent', color: 'accent-400' },
  { label: 'OK', color: 'warn-400' },
  { label: 'Critical', color: 'danger-700' },
] };
S.state.colorThresholds = five;
S.state.models = [{ id: 'P::a', provider: 'P', model_id: 'a', name: 'Alpha' }];
S.state.metrics = { 'P::a': { status: 'online' } };
F.initFilter();

// The 5-tier schema's top band (min 80) is the selection and the focused chip.
F.filter.consistencyRange = '80';
F.refreshScoreRanges();
const chip = panel._children.find(n => n.key === 'score-range:80');
assert.ok(chip, 'the 5-tier render has no 80 band: '
  + JSON.stringify(panel._children.map(n => n.key)));
globalThis.document.activeElement = chip;

// An unchanged schema must restore the same chip, not the fallback.
F.refreshScoreRanges();
assert.equal(globalThis.document.activeElement.key, 'score-range:80',
  'an unchanged tier schema moved focus off the selected band');

// The 3-tier schema has no 80 band: the selection is pruned to `all` and the
// removed chip has no same-key replacement.
S.state.colorThresholds = three;
F.refreshScoreRanges();
assert.equal(F.filter.consistencyRange, 'all',
  'the removed score band was not pruned from the selection');
const active = globalThis.document.activeElement;
assert.ok(active && active.isConnected, 'focus fell to <body> after the band was removed');
assert.equal(active.key, 'score-range:all',
  'focus did not land on the first range control: ' + (active && active.key));
assert.equal(active.opts && active.opts.preventScroll, true,
  'the fallback was focused with a scroll');
console.log('score prune focus ok');
""")
    print("score prune focus ok")
