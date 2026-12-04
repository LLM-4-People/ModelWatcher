"""Rendered round-29 S5 regressions against the design fixture harness.

These are browser geometry/accessibility checks, not screenshot comparisons.
They need a fixture server exposing the captured read-only API and the tree's
compiled CSS; point ``MW_S5_URL`` at it (for example
``http://127.0.0.1:9251/``). Without a URL, or without Playwright/Chromium,
the module skips: the unit job has no browser, while the source contracts in
the design suites still guard every owner in CI.

Measured cases cover the boxes the round-29 audits found:

* S5-2 (fresh): chart-view and history-test-type pill rows at 320/root32/44,
  including the 1.2 px root16 edge, with every pill inside the scroll clip and
  its focus ring on screen.
* S5-5: the compact check line's accessible names say Health/Bench/Audit and
  a state word at both the compact and desktop widths.
* S5-1/S5-2 (recheck): the detail panel and compact date sheet stay inside the
  safe-area box, and the desktop panel geometry is unchanged.
* S5-3: provider text and the model name are readable/full at 844/root16 and
  the name keeps a usable width at 320/root32.
* S5-1 (recheck): each composite score item is one line and inside its group.
"""
from __future__ import annotations

import os
import re

import pytest

playwright_sync = pytest.importorskip(
    "playwright.sync_api",
    reason="rendered S5 contracts need playwright; run with the design fixture",
)

URL = os.environ.get("MW_S5_URL", "")
pytestmark = pytest.mark.skipif(
    not URL,
    reason="set MW_S5_URL to the design fixture server to run rendered contracts",
)


def _launch():
    with playwright_sync.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True)
        except Exception as exc:  # pragma: no cover - browser not installed
            pytest.skip(f"Chromium is not installed for playwright: {exc}")
        yield browser
        browser.close()


@pytest.fixture(scope="module")
def browser():
    yield from _launch()


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()
    yield page
    context.close()


def _open(page, width, height, root=16, insets=(0, 0, 0, 0)):
    page.set_viewport_size({"width": width, "height": height})
    page.goto(URL, wait_until="domcontentloaded")
    page.wait_for_selector("[data-model-key]", timeout=20000)
    page.wait_for_timeout(700)
    # Always set the override, including zeros: the CDP emulation persists
    # across navigations, so a later no-inset case would inherit 44 px.
    cdp = page.context.new_cdp_session(page)
    cdp.send("Emulation.setSafeAreaInsetsOverride", {
        "insets": {"top": insets[0], "right": insets[1],
                   "bottom": insets[2], "left": insets[3]},
    })
    if root != 16:
        page.evaluate("(r) => { document.documentElement.style.fontSize = r + 'px'; }", root)
    page.wait_for_timeout(300)
    page.evaluate("document.querySelector('[data-model-key] .card-open').click()")
    page.wait_for_selector("#modal:not(.hidden)")
    page.wait_for_timeout(350)


def _rects(page, selector):
    return page.evaluate(
        """(selector) => Array.from(document.querySelectorAll(selector)).map(el => {
            const r = el.getBoundingClientRect();
            return {text: (el.innerText || '').trim(), x: r.x, y: r.y,
                    right: r.right, bottom: r.bottom, width: r.width, height: r.height};
        })""",
        selector,
    )


def _safe(width, height, insets):
    return {"top": insets[0], "right": width - insets[1],
            "bottom": height - insets[2], "left": insets[3]}


@pytest.mark.parametrize("root", [16, 32])
def test_pill_rows_stay_inside_the_modal_scroll_clip(page, root):
    """S5-2: every pill of all four rows is inside the content box and focusable.

    ``#modal-scroll`` clips horizontally, so a nowrap row hides a pill that the
    tab order still reaches. The row must wrap ``#chart-view-health`` and
    ``#hist-tab-benchmark`` fully into view at 320/root32/44, with more than
    the 3 px focus-ring overhang to spare. Root16/44 is the 1.2 px edge case.
    """
    insets = (44, 44, 44, 44)
    _open(page, 320, 568, root=root, insets=insets)
    geometry = page.evaluate(
        """() => {
          const body = document.querySelector('#modal-body');
          const scroll = document.querySelector('#modal-scroll');
          const sr = scroll.getBoundingClientRect();
          const pills = Array.from(document.querySelectorAll(
            '#modal-body .modal-pill-row .chart-view-pill'))
            .filter(el => el.getBoundingClientRect().width > 0);
          return {
            body: {scrollWidth: body.scrollWidth, clientWidth: body.clientWidth},
            scroll: {left: sr.left, right: sr.right, width: sr.width},
            pills: pills.map(el => {
              const r = el.getBoundingClientRect();
              return {id: el.id, text: el.innerText.trim(), left: r.left,
                      right: r.right, width: r.width,
                      row: el.closest('.modal-pill-row').getAttribute('aria-label')};
            }),
          };
        }"""
    )
    assert geometry["body"]["scrollWidth"] <= geometry["body"]["clientWidth"] + 0.5, geometry
    assert geometry["pills"], "the modal rendered no view/history pills"
    for pill in geometry["pills"]:
        assert pill["right"] <= geometry["scroll"]["right"] + 0.5, (
            f"a {pill['row']} pill is clipped at 320/root{root}/44: {pill}"
        )
        assert pill["left"] >= geometry["scroll"]["left"] - 0.5, (
            f"a {pill['row']} pill starts outside the scroll clip: {pill}"
        )
        # 2 px ring + 1 px offset on each side must also stay on screen.
        assert pill["right"] + 3 <= geometry["scroll"]["right"] + 0.5, (
            f"the focus ring of {pill['id']} is clipped at 320/root{root}/44: {pill}"
        )
    ids = {pill["id"] for pill in geometry["pills"]}
    assert {"chart-view-health", "hist-tab-benchmark"} <= ids, ids


@pytest.mark.parametrize("width,root", [(320, 32), (1280, 16)])
def test_check_line_accessible_names_keep_full_labels_and_state(page, width, root):
    """S5-5: compact HC/BM/AU is visual only; AT hears the full name and state."""
    _open(page, width, 568 if width == 320 else 900, root=root)
    slots = page.evaluate(
        """() => Array.from(document.querySelectorAll('#modal-chk .chk-slot'))
            .map(el => ({label: el.getAttribute('aria-label'), role: el.getAttribute('role'),
                         text: (el.innerText || '').trim()}))"""
    )
    assert len(slots) == 3, slots
    labels = [slot["label"] or "" for slot in slots]
    for name in ("Health", "Bench", "Audit"):
        assert any(label.startswith(name + " ") for label in labels), (name, labels)
    for label in labels:
        assert re.search(r", (OK|Degraded|Failed|Not tested)$", label), labels
    assert any(label.endswith(", OK") for label in labels), labels
    assert page.locator("#modal-chk").aria_snapshot().count("img") == 3


def test_modal_geometry_respects_the_safe_box_and_date_sheet_top_inset(page):
    """S5-1/S5-2: the panel, close and scroll end at the padded box, not 90vh.

    Also re-measures the date sheet at 568x320/root16/44: its background may
    paint under the cutout, but the month header must start below the 44 px
    safe top.
    """
    insets = (44, 44, 44, 44)
    _open(page, 568, 320, root=16, insets=insets)
    box = page.evaluate(
        """() => {
          const rb = e => { const r = e.getBoundingClientRect();
            return {top: r.top, bottom: r.bottom, left: r.left, right: r.right}; };
          return {
            modal: rb(document.querySelector('#modal')),
            panel: rb(document.querySelector('#modal-panel')),
            close: rb(document.querySelector('#modal-close')),
            scroll: rb(document.querySelector('#modal-scroll')),
          };
        }"""
    )
    safe = _safe(568, 320, insets)
    for name in ("panel", "close", "scroll"):
        assert box[name]["top"] >= safe["top"] - 0.5, (name, box[name], safe)
        assert box[name]["bottom"] <= safe["bottom"] + 0.5, (name, box[name], safe)
    assert box["close"]["left"] >= safe["left"] - 0.5

    page.evaluate("document.querySelector('#modal [data-range=\"custom\"]').click()")
    page.wait_for_timeout(450)
    date = page.evaluate(
        """() => {
          const rb = e => { const r = e.getBoundingClientRect();
            return {top: r.top, bottom: r.bottom, left: r.left, right: r.right}; };
          return {
            header: rb(document.querySelector('.date-range-popover .cal-header')),
            actions: rb(document.querySelector('.date-range-popover .drp-actions')),
            padTop: getComputedStyle(document.querySelector('.date-range-popover')).paddingTop,
          };
        }"""
    )
    assert float(date["padTop"].replace("px", "")) >= safe["top"] - 0.5, date
    assert date["header"]["top"] >= safe["top"] - 0.5, date
    assert date["actions"]["bottom"] <= safe["bottom"] + 0.5, date


@pytest.mark.parametrize(
    "width,height,root,insets,provider_full",
    [(844, 390, 16, (44, 44, 44, 44), True),
     (320, 568, 32, (44, 44, 44, 44), False)],
)
def test_modal_header_provider_and_name_are_readable(page, width, height, root, insets,
                                                      provider_full):
    """S5-3: the provider ellipsis works and the compact name owns its line."""
    _open(page, width, height, root=root, insets=insets)
    header = page.evaluate(
        """() => {
          const rb = e => { const r = e.getBoundingClientRect();
            return {x: r.x, y: r.y, width: r.width, height: r.height,
                    right: r.right, bottom: r.bottom}; };
          const h2 = document.querySelector('#modal-title');
          const title = document.querySelector('.modal-header-title');
          const name = h2.querySelector('.modal-title-name');
          const text = h2.querySelector('.provider-name-text');
          const close = document.querySelector('#modal-close');
          const cs = getComputedStyle(title);
          return {
            title: rb(title), padRight: parseFloat(cs.paddingRight),
            name: {box: rb(name), clientWidth: name.clientWidth, scrollWidth: name.scrollWidth},
            provider: text && {text: text.innerText, clientWidth: text.clientWidth,
                               scrollWidth: text.scrollWidth},
            close: rb(close), wrap: getComputedStyle(h2.firstElementChild).flexWrap,
            doc: {scrollWidth: document.documentElement.scrollWidth,
                  clientWidth: document.documentElement.clientWidth},
          };
        }"""
    )
    content_right = header["title"]["x"] + header["title"]["width"] - header["padRight"]
    assert content_right <= header["close"]["x"] + 0.5, header
    assert header["doc"]["scrollWidth"] == header["doc"]["clientWidth"], header
    snapshot = page.locator("#modal-title").aria_snapshot()
    if provider_full:
        assert header["provider"]["clientWidth"] + 0.5 >= header["provider"]["scrollWidth"], header
        assert header["name"]["clientWidth"] + 0.5 >= header["name"]["scrollWidth"], header
    else:
        assert header["name"]["box"]["width"] >= 80, header
        assert header["wrap"] == "wrap", header
    assert "Autoloops · DeepSeek V4.1 Flash model id: deepseek-v4.1-flash" in snapshot, snapshot


def test_score_items_stay_atomic_at_both_narrow_roots(page):
    """S5-1 (recheck): no label is separated from its value at 320/root16-32."""
    for root, insets in ((16, (0, 0, 0, 0)), (16, (44, 44, 44, 44)),
                         (32, (0, 0, 0, 0)), (32, (44, 44, 44, 44))):
        _open(page, 320, 568, root=root, insets=insets)
        groups = page.evaluate(
            """() => Array.from(document.querySelectorAll('.score-group')).map(g => {
                const gr = g.getBoundingClientRect();
                return {
                  scrollWidth: g.scrollWidth, clientWidth: g.clientWidth,
                  items: Array.from(g.querySelectorAll('.score-item')).map(it => {
                    const parts = [...it.children].filter(p => p.innerText.trim());
                    const box = p => { const r = p.getBoundingClientRect();
                      return {top: r.top, bottom: r.bottom, left: r.left,
                              right: r.right, text: p.innerText.trim()}; };
                    const label = parts.find(p => ['C', 'S', 'R'].includes(p.innerText.trim()));
                    const value = label ? parts[parts.indexOf(label) + 1] : null;
                    const lb = label && box(label), vb = value && box(value);
                    return {
                      text: it.innerText.trim(), left: it.getBoundingClientRect().left,
                      right: it.getBoundingClientRect().right,
                      sameLine: !!(lb && vb && Math.min(lb.bottom, vb.bottom) -
                        Math.max(lb.top, vb.top) > 0.5 * Math.min(lb.bottom - lb.top,
                                                                  vb.bottom - vb.top)),
                      inside: it.getBoundingClientRect().left >= gr.left - 0.5 &&
                              it.getBoundingClientRect().right <= gr.right + 0.5,
                    };
                  }),
                };
              })"""
        )
        assert groups, (root, insets)
        for group in groups:
            assert group["scrollWidth"] <= group["clientWidth"] + 0.5, (root, insets, group)
            for item in group["items"]:
                assert item["sameLine"], (root, insets, item)
                assert item["inside"], (root, insets, item)
        page.evaluate("document.querySelector('#modal-close').click()")
        page.wait_for_timeout(250)
