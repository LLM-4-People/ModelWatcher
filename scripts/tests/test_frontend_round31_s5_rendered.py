"""Rendered round-31 S5 design/accessibility contracts.

The shared ``_frontend_fixture.py`` serves the tree and mocks the API; this
module owns the cases that need a real layout and accessibility tree:

* S5-3: page chrome is inert and absent from the AX tree while a dialog is open,
  including the date popover layered over the detail dialog.
* S5-4: the skip link lands below the measured sticky header.
* S5-5: compact card titles fit inside their three-line clamp.
* S5-7: reduced motion stops the history chevron transitions.
* S5-8: ready-empty and failed registries name themselves in the fleet live
  region.
* S5-9: the compact toast tray clears the measured footer.
* S5-10: at 200 % text and insets the header budget leaves every filter control
  above the footer at scroll 0.
"""
from __future__ import annotations

import time

import pytest
from _frontend_fixture import (
    DESIGN_MODEL,
    Fixture,
    _NOTIF_SEED,
    browser,
    open_design_modal,
    prepare_design_page,
    server_url,
)


@pytest.fixture(scope="module")
def base_url():
    with server_url("MW_S5_URL") as url:
        yield url


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1280, "height": 900},
                                  service_workers="block")
    page = context.new_page()
    page._mw_fixture = Fixture(page)
    yield page
    context.close()


@pytest.fixture
def notif_page(browser):
    context = browser.new_context(viewport={"width": 320, "height": 568},
                                  service_workers="block")
    page = context.new_page()
    page._mw_fixture = Fixture(page, init_script=_NOTIF_SEED)
    yield page
    context.close()


def _mock(page, providers_body, metrics_body, failed=False):
    page._mw_fixture.set_registry(providers_body, metrics_body, failed=failed)


def _ax_names(page):
    cdp = page.context.new_cdp_session(page)
    tree = cdp.send("Accessibility.getFullAXTree")
    return [node.get("name", {}).get("value", "") for node in tree["nodes"]
            if not node.get("ignored") and node.get("name", {}).get("value")]


def _chrome(page):
    return page.evaluate(
        """() => {
          const g = s => document.querySelector(s);
          const state = el => el && {inert: el.inert,
            ariaHidden: el.getAttribute('aria-hidden')};
          return {header: state(g('header.float-bar')), main: state(g('main')),
                  footer: state(g('footer.float-bar')),
                  modalOpen: !g('#modal').classList.contains('hidden')};
        }"""
    )


def _notif(nid):
    return {"id": nid, "model_key": DESIGN_MODEL, "event_type": "offline",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "title": "Autoloops - DeepSeek V4.1 Flash - offline",
            "body": "alert"}


# ── S5-3: aria-modal is an inert projection, not a promise ──────────────────

def test_every_dialog_projects_an_inert_page_and_the_date_popover_stacks(notif_page, base_url):
    page = notif_page
    open_design_modal(page, base_url, 1280, 900)
    names = _ax_names(page)
    chrome = _chrome(page)
    assert chrome["header"]["inert"] and chrome["main"]["inert"] and chrome["footer"]["inert"], chrome
    for background in ("Search models", "AUTOLOOPS models", "MIT License",
                       "Legacy Retired Model"):
        assert background not in names, (background, names[:20])
    assert not any(name.startswith("Autoloops DeepSeek V4.1 Flash. Status:") for name in names), names
    assert "Close details" in names, names[:30]

    # The date popover is a body-attached second dialog. It must stay exposed
    # while the modal panel is inert, and closing it must restore the modal's
    # projection rather than clearing the page chrome.
    page.evaluate("document.querySelector('#modal [data-range=\"custom\"]').click()")
    page.wait_for_selector(".date-range-popover", timeout=10000)
    page.wait_for_timeout(350)
    names = _ax_names(page)
    date = page.evaluate(
        """() => {
          const pop = document.querySelector('.date-range-popover');
          return {popoverInert: pop.inert, days: pop.querySelectorAll('.cal-day').length,
                  panelInert: document.querySelector('#modal-panel').inert};
        }"""
    )
    assert date["popoverInert"] is False, date
    assert date["panelInert"] is True, date
    assert date["days"] >= 28, date
    assert "Select date range" in names, names[:30]
    assert "Close details" not in names, names[:30]
    for background in ("Search models", "MIT License"):
        assert background not in names, (background, names[:20])

    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    after_date = _chrome(page)
    assert after_date["modalOpen"], after_date
    assert after_date["header"]["inert"], after_date
    assert not page.evaluate("document.querySelector('#modal-panel').inert"), "the modal panel stayed inert"

    page.click("#modal-close")
    page.wait_for_timeout(300)
    restored = _chrome(page)
    for landmark in ("header", "main", "footer"):
        assert not restored[landmark]["inert"], (landmark, restored)
        assert restored[landmark]["ariaHidden"] is None, (landmark, restored)

    # Help, notifications and the notification settings view use the same owner.
    page.set_viewport_size({"width": 320, "height": 568})
    page.wait_for_timeout(450)
    page.click("#help-btn")
    page.wait_for_selector("#help-panel.open", timeout=10000)
    page.wait_for_timeout(350)
    names = _ax_names(page)
    assert _chrome(page)["header"]["inert"]
    assert "Help & reference" in names, names[:30]
    assert "Search models" not in names, names[:30]

    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    page.click("#notify-btn")
    page.wait_for_selector("#notif-panel.open", timeout=10000)
    page.wait_for_timeout(350)
    names = _ax_names(page)
    assert _chrome(page)["header"]["inert"]
    assert any("Notifications" in name for name in names), names[:30]
    assert "Search models" not in names, names[:30]

    page.click("#notif-panel .notif-panel-header-list .notif-close-btn")
    page.wait_for_timeout(300)
    assert not _chrome(page)["header"]["inert"]
    page.click("#notif-settings-btn")
    page.wait_for_selector("#notif-panel.open", timeout=10000)
    page.wait_for_timeout(350)
    names = _ax_names(page)
    assert _chrome(page)["header"]["inert"]
    assert any("Settings" in name for name in names), names[:30]
    assert "Search models" not in names, names[:30]


# ── S5-4: the skip link uses the measured sticky header ─────────────────────

@pytest.mark.parametrize(
    "width,height,root,insets",
    [(390, 844, 16, (59, 0, 0, 0)),
     (320, 568, 16, (44, 44, 44, 44)),
     (390, 844, 32, (59, 0, 59, 0)),
     (320, 568, 32, (44, 44, 44, 44))],
)
def test_skip_link_lands_below_the_measured_header(page, base_url, width, height, root, insets):
    prepare_design_page(page, base_url, width, height, root=root, insets=insets)
    page.locator(".skip-link").focus()
    page.keyboard.press("Enter")
    page.wait_for_timeout(450)
    data = page.evaluate(
        """() => {
          const rb = e => { const r = e.getBoundingClientRect();
            return {top: r.top, bottom: r.bottom, height: r.height}; };
          return {header: rb(document.querySelector('header.float-bar')),
                  heading: rb(document.querySelector('#provider-sections .provider-header')),
                  headerVar: parseFloat(getComputedStyle(document.documentElement)
                    .getPropertyValue('--header-h'))};
        }"""
    )
    assert data["heading"]["top"] >= data["header"]["bottom"] - 0.5, data
    assert abs(data["headerVar"] - data["header"]["height"]) <= 1.5, data


# ── S5-5: compact card identities use three lines, not a one-line ellipsis ──

@pytest.mark.parametrize("insets", [(0, 0, 0, 0), (44, 44, 44, 44)])
def test_compact_card_titles_fit_inside_their_clamp(page, base_url, insets):
    prepare_design_page(page, base_url, 320, 568, root=32, insets=insets)
    names = ("DeepSeek V4.1 Flash", "Qwen3.5 72B", "Legacy Retired Model")
    cards = page.evaluate(
        """(names) => [...document.querySelectorAll('.card-open')].map(btn => {
          const r = btn.getBoundingClientRect();
          const desc = document.getElementById(btn.getAttribute('aria-describedby'));
          const cs = getComputedStyle(btn);
          return {text: btn.textContent.trim(), clientWidth: btn.clientWidth,
                  scrollWidth: btn.scrollWidth, clientHeight: btn.clientHeight,
                  scrollHeight: btn.scrollHeight, desc: desc ? desc.textContent : '',
                  lineClamp: cs.webkitLineClamp, whiteSpace: cs.whiteSpace,
                  width: r.width};
        }).filter(card => names.includes(card.text))""",
        list(names),
    )
    assert {card["text"] for card in cards} == set(names), cards
    for card in cards:
        assert card["whiteSpace"] == "normal", card
        assert card["lineClamp"] == "3", card
        assert card["clientWidth"] + 0.5 >= card["scrollWidth"], card
        assert card["clientHeight"] + 0.5 >= card["scrollHeight"], card
        assert card["text"] in card["desc"], card


# ── S5-7: reduced motion wins for the history chevrons ──────────────────────

def test_reduced_motion_stops_the_history_chevron_transitions(page, base_url):
    page.emulate_media(reduced_motion="reduce")
    open_design_modal(page, base_url, 320, 568, root=32)
    page.wait_for_selector("#history-accordion .day-sep-acc .day-chevron", timeout=15000)
    data = page.evaluate(
        """() => {
          const selectors = ['.hist-day .day-chevron',
                             '.day-sep-acc .day-chevron',
                             '#history-accordion [data-acc-toggle] svg'];
          const durations = {};
          for (const sel of selectors) {
            const el = document.querySelector(sel);
            durations[sel] = el ? getComputedStyle(el).transitionDuration : null;
          }
          return {durations, textDuration: getComputedStyle(
            document.querySelector('.day-sep-acc .day-chevron')).transitionDuration};
        }"""
    )
    assert data["durations"]["#history-accordion [data-acc-toggle] svg"] is not None, data
    for selector, duration in data["durations"].items():
        assert duration is not None and set(duration.split(",")) == {"0s"}, (selector, data)
    page.evaluate("document.querySelector('.day-sep-acc').click()")
    page.wait_for_timeout(60)
    running = page.evaluate(
        """() => document.getAnimations().filter(a =>
             a.transitionProperty && a.transitionProperty.includes('transform')).length"""
    )
    assert running == 0, f"a reduced-motion chevron transition is still running: {running}"


# ── S5-8: empty and failed registries name themselves ───────────────────────

@pytest.mark.parametrize("failed,expected", [
    (False, "No models configured"),
    (True, "Can't reach the server"),
])
def test_empty_and_failed_registries_set_the_fleet_summary(page, base_url, failed, expected):
    _mock(page, {}, {}, failed=failed)
    page.goto(base_url.rstrip("/") + "/", wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    data = page.evaluate(
        """() => {
          const el = document.querySelector('#fleet-summary');
          return {text: el.textContent.trim(), aria: el.getAttribute('aria-label')};
        }"""
    )
    assert data["text"] == expected, data
    assert data["aria"] == expected, data


# ── S5-9: the toast tray clears the measured footer ─────────────────────────

def test_compact_toast_clears_the_measured_footer(notif_page, base_url):
    page = notif_page
    prepare_design_page(page, base_url, 320, 568, root=32,
                        insets=(59, 0, 34, 0))
    page._mw_fixture.ws({"type": "notification", "notification": _notif("n1")})
    page.wait_for_selector("#toast-container .toast", timeout=10000)
    page.wait_for_timeout(250)
    data = page.evaluate(
        """() => {
          const rb = e => { const r = e.getBoundingClientRect();
            return {top: r.top, bottom: r.bottom, height: r.height}; };
          const toast = document.querySelector('#toast-container .toast');
          const footer = document.querySelector('footer.float-bar');
          const license = document.querySelector('footer .footer-link');
          return {toast: rb(toast), footer: rb(footer), license: rb(license),
                  footerVar: parseFloat(getComputedStyle(document.documentElement)
                    .getPropertyValue('--footer-h'))};
        }"""
    )
    assert data["toast"]["bottom"] <= data["footer"]["top"] - 0.5, data
    assert data["toast"]["bottom"] <= data["license"]["top"] + 0.5, data
    assert abs(data["footerVar"] - data["footer"]["height"]) <= 1.5, data


# ── S5-10: 200 % chrome leaves every filter control reachable ───────────────

def test_compact_200_percent_header_keeps_filters_above_the_footer(page, base_url):
    prepare_design_page(page, base_url, 320, 568, root=32,
                        insets=(44, 44, 44, 44))
    page.wait_for_timeout(900)
    data = page.evaluate(
        """() => {
          const rb = e => { const r = e.getBoundingClientRect();
            return {top: r.top, bottom: r.bottom, height: r.height,
                    text: (e.innerText || '').trim().slice(0, 20)}; };
          const header = document.querySelector('header.float-bar');
          const footer = document.querySelector('footer.float-bar');
          const bar = document.querySelector('.filter-bar');
          const controls = [...bar.querySelectorAll('input,button,select,[role="button"]')]
            .filter(el => el.getBoundingClientRect().height > 0).map(rb);
          return {header: rb(header), footer: rb(footer),
                  controls, schedule: getComputedStyle(
                    document.querySelector('.header-schedule-group')).display,
                  doc: {scrollWidth: document.documentElement.scrollWidth,
                        clientWidth: document.documentElement.clientWidth}};
        }"""
    )
    assert data["header"]["height"] <= 568 * 0.45, data
    assert data["schedule"] == "none", data
    assert data["controls"], data
    for control in data["controls"]:
        assert control["bottom"] <= data["footer"]["top"] + 0.5, control
    assert data["doc"]["scrollWidth"] == data["doc"]["clientWidth"], data
