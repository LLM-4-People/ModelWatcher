"""Round-32 S5 prevention tests.

Each test names one mechanism from the S5 design/identity/accessibility audit:
measured chrome budgets, compact modal identity, inert dialog projection,
reduced motion, the registry-load live region, compact wordmark identity, and
focus return from the date-popover outside-click path. The independent recheck
added the exact fleet sentence (empty and non-empty), the 390 px wordmark and
its vertical fit, and the focusable-vs-non-focusable outside-click split.

Run:
  python3 -m pytest \
      scripts/tests/test_round32_s5_prevention.py -c pyproject.toml \
      --confcutdir scripts/tests -q
"""
from __future__ import annotations

import pathlib
import time

import pytest
from _frontend_fixture import (
    _NOTIF_SEED,
    DESIGN_MODEL,
    Fixture,
    prepare_design_page,
    server_url,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def base_url():
    with server_url("MW_S5_URL") as url:
        yield url


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 320, "height": 568},
                                  service_workers="block")
    page = context.new_page()
    page._mw_fixture = Fixture(page, init_script=_NOTIF_SEED)
    yield page
    context.close()


def _open_model(page, key=DESIGN_MODEL):
    page.evaluate(
        """(key) => {
          const card = [...document.querySelectorAll('[data-model-key]')]
            .find(el => el.dataset.modelKey === key);
          card.querySelector('.card-open').click();
        }""",
        key,
    )
    page.wait_for_selector("#modal:not(.hidden)", timeout=15000)
    page.wait_for_timeout(400)


def _ax_names(page):
    cdp = page.context.new_cdp_session(page)
    tree = cdp.send("Accessibility.getFullAXTree")
    return [node.get("name", {}).get("value", "") for node in tree["nodes"]
            if not node.get("ignored") and node.get("name", {}).get("value")]


def _notification(nid):
    return {
        "id": nid,
        "model_key": DESIGN_MODEL,
        "event_type": "offline",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "title": "Autoloops - DeepSeek V4.1 Flash - offline",
        "body": ("The model stopped responding. This body wraps over several "
                 "lines at 200 percent text and takes vertical space."),
    }


@pytest.mark.parametrize(
    "width,height,insets",
    [(320, 568, (44, 44, 44, 44)), (568, 320, (0, 44, 21, 44))],
)
def test_round32_compact_toast_burst_clears_the_measured_header(
        page, base_url, width, height, insets):
    """S5-9: three toasts cover the Help button at 320/32/44 (and landscape).

    The compact tray capped itself to 50dvh and anchored above the measured
    footer, but never read the measured header. At 320x568/root32/insets44 the
    header is 219 px and the tray top is 107 px, so it covers the action cluster;
    the hit test at the Help button's centre lands on a toast header. The
    realistic landscape notch case (568x320, insets 0/44/21/44) has the same
    defect.
    """
    prepare_design_page(page, base_url, width, height, root=32, insets=insets)
    page._mw_fixture.ws_many([
        {"type": "notification", "notification": _notification(f"burst-{i}")}
        for i in range(3)
    ])
    page.wait_for_selector("#toast-container .toast", timeout=10000)
    page.wait_for_timeout(500)
    data = page.evaluate(
        """() => {
          const rb = e => { const r = e.getBoundingClientRect();
            return {top: r.top, bottom: r.bottom}; };
          const help = document.querySelector('#help-btn');
          const hr = help.getBoundingClientRect();
          const hit = document.elementFromPoint(
            hr.left + hr.width / 2, hr.top + hr.height / 2);
          return {header: rb(document.querySelector('header.float-bar')),
                  footer: rb(document.querySelector('footer.float-bar')),
                  tray: rb(document.querySelector('#toast-container')),
                  help: rb(help),
                  hit: hit ? {id: hit.id, cls: String(hit.className),
                             inHelp: help.contains(hit)} : null};
        }"""
    )
    assert data["tray"]["top"] >= data["header"]["bottom"] - 0.5, data
    assert data["tray"]["bottom"] <= data["footer"]["top"] + 0.5, data
    assert data["hit"] and data["hit"]["inHelp"], data


def test_round32_compact_modal_title_keeps_the_whole_model_name(page, base_url):
    """S5-1: the two-line clamp hides the last word at 320/root32/insets44.

    `Legacy Retired Model` needs three lines at the documented compact case:
    clientHeight 112, scrollHeight 168, line-clamp 2. The existing S5 case only
    opens DeepSeek, which fits.
    """
    prepare_design_page(page, base_url, 320, 568, root=32,
                        insets=(44, 44, 44, 44))
    _open_model(page, "Autoloops::legacy-retired-model")
    data = page.evaluate(
        """() => {
          const el = document.querySelector('#modal-title .modal-title-name');
          return {text: el.textContent, clientHeight: el.clientHeight,
                  scrollHeight: el.scrollHeight, clientWidth: el.clientWidth,
                  scrollWidth: el.scrollWidth,
                  clamp: getComputedStyle(el).webkitLineClamp};
        }"""
    )
    assert data["scrollHeight"] <= data["clientHeight"] + 0.5, data


def test_round32_desktop_modal_title_keeps_the_model_name(page, base_url):
    """S5-1: at 640/root32 the compact clamp is off and the name is truncated.

    Cross the 639->640 breakpoint at 200 % text: the title reverts to
    `white-space: nowrap` in a 257 px slot for a 354 px string, so
    `DeepSeek V4.1 Flash` and `DeepSeek V4.1 Pro` both paint `DeepSeek V4.1`.
    """
    prepare_design_page(page, base_url, 640, 900, root=32)
    _open_model(page)
    data = page.evaluate(
        """() => {
          const el = document.querySelector('#modal-title .modal-title-name');
          return {text: el.textContent, clientWidth: el.clientWidth,
                  scrollWidth: el.scrollWidth,
                  whiteSpace: getComputedStyle(el).whiteSpace,
                  clamp: getComputedStyle(el).webkitLineClamp};
        }"""
    )
    assert data["scrollWidth"] <= data["clientWidth"] + 0.5, data


def test_round32_dialog_projection_covers_body_level_descriptions(page, base_url):
    """S5-3: five tooltip descriptions and the filter live region stay exposed.

    The projection owner lists five body selectors; `tooltips.js` appends the
    static `desc-*` spans to <body> and `#filter-status-live` is a body child,
    so they remain StaticText/InlineTextBox nodes while every dialog is open.
    """
    prepare_design_page(page, base_url, 1280, 900)
    page.fill("#filter-search", "DeepSeek")
    page.wait_for_timeout(400)
    _open_model(page)
    names = _ax_names(page)
    prefixes = (
        "Switch between light and dark theme",
        "Notification settings and recent alerts",
        "Open settings panel",
        "Help, glossary, and reference panel",
        "View source code on GitHub",
    )
    leaked = [name for name in names if name.startswith(prefixes)]
    leaked += [name for name in names if "of 12 models" in name]
    assert not leaked, leaked


def test_round32_dialog_projection_has_one_generic_owner():
    """S5-3 owner: a five-selector chrome allowlist is already stale.

    Body-level surfaces added after the header/main/footer set (`tooltips.js`
    descriptions, `#filter-status-live`) must be projected by the same owner
    without a second list to maintain.
    """
    utils = (ROOT / "frontend" / "js" / "utils.js").read_text(encoding="utf-8")
    assert "_CHROME_SELECTORS" not in utils, (
        "the dialog projection still maintains a selector allowlist")
    assert "document.body.children" in utils, (
        "the dialog projection does not iterate the body's element children")
    assert "SCRIPT" in utils and "STYLE" in utils and "NOSCRIPT" in utils, (
        "script/style/noscript are not excluded from the projection")


def test_round32_reduced_motion_has_one_filter_chevron_owner():
    """S5-7 owner: the reduce declaration must follow the base it cancels.

    An early reduce block loses at equal specificity; a second late block passes
    but leaves two owners. The selector has exactly one motion override, after
    the base transform transition.
    """
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    base = html.index(".filter-specs-chevron { transition: transform")
    override = html.index(".filter-specs-chevron { transition: none; }")
    assert override > base, "the filter-chevron reduce rule still loses the cascade"
    assert html.count(".filter-specs-chevron { transition: none; }") == 1, (
        "the filter chevron has two motion owners")


def test_round32_reduced_motion_stops_the_filter_chevrons(page, base_url):
    """S5-7: the filter chevron base transition is declared after its reduce rule.

    `.filter-specs-chevron { transition: transform .15s }` sits at line ~1436,
    after the early reduce block at 614, so all three chevrons still animate
    under `prefers-reduced-motion: reduce`; clicking Status starts a 150 ms
    transform transition.
    """
    page.emulate_media(reduced_motion="reduce")
    prepare_design_page(page, base_url, 390, 844)
    moving = page.evaluate(
        """() => [...document.querySelectorAll('*')].map(el => {
          const cs = getComputedStyle(el);
          return {cls: typeof el.className === 'string' ? el.className
                         : el.className.baseVal,
                  prop: cs.transitionProperty,
                  dur: cs.transitionDuration};
        }).filter(x => x.prop.includes('transform')
                  && !x.dur.split(',').every(d => parseFloat(d) === 0))"""
    )
    assert not moving, moving
    page.click("#filter-status-toggle")
    page.wait_for_timeout(30)
    running = page.evaluate(
        """() => document.getAnimations().filter(a =>
             a.transitionProperty &&
             a.transitionProperty.includes('transform')).length"""
    )
    assert running == 0, running


def _fleet_reload(page, fixture, providers):
    """Apply a registry body while the paired metrics request fails."""
    page.route("**/api/metrics*", lambda route: route.abort("connectionrefused"))
    fixture.set_registry(providers, {}, failed=False)
    page.evaluate("import('/frontend/js/ws.js').then(m => m.syncRegistry())")
    page.wait_for_timeout(1200)
    return page.evaluate(
        """() => {
          const el = document.querySelector('#fleet-summary');
          return {
            summary: el.getAttribute('aria-label'),
            text: el.textContent.trim(),
            cards: document.querySelectorAll('[data-model-key]').length,
            providers: document.querySelectorAll('.provider-header').length,
          };
        }"""
    )


def test_round32_empty_registry_reload_updates_the_fleet_summary(page, base_url):
    """S5-8: an empty registry reload leaves "12 online" in the live region.

    `applyProvidersData` clears and repopulates `state.models` after
    `setRegistryLoad('ready')`, so a repaint inside `setRegistryLoad` would
    still print the old fleet. A registry answer that removes every model
    rebuilds the page to zero providers and zero cards; when the paired metrics
    fetch fails, the live region must say exactly `No models configured`, not a
    stale count or a generic `0 online`.
    """
    fixture = page._mw_fixture
    prepare_design_page(page, base_url, 390, 844)
    before = page.evaluate(
        "document.querySelector('#fleet-summary').getAttribute('aria-label')")
    assert before == "12 online", before

    data = _fleet_reload(page, fixture, {})
    assert data["providers"] == 0 and data["cards"] == 0, data
    assert data["summary"] == "No models configured", data
    assert data["text"] == "No models configured", data


def test_round32_nonempty_registry_reload_updates_the_fleet_summary(page, base_url):
    """S5-8: the same stale live region survives a non-empty registry change.

    A later `/api/providers` answer that keeps one model leaves one card but the
    metrics fetch fails, so no summary flush runs. The live region must repaint
    from the mutated registry and its surviving metrics, not keep `12 online`.
    """
    fixture = page._mw_fixture
    prepare_design_page(page, base_url, 390, 844)
    before = page.evaluate(
        "document.querySelector('#fleet-summary').getAttribute('aria-label')")
    assert before == "12 online", before

    providers = {
        "P": {
            "api_url": "https://p.example",
            "title": "P",
            "models": [{"id": "P::m", "provider": "P", "model_id": "m",
                        "name": "Model M"}],
        }
    }
    data = _fleet_reload(page, fixture, providers)
    assert data["providers"] == 1 and data["cards"] == 1, data
    assert data["summary"] == "1 online", data
    assert data["text"] == "\u25cf1 online", data


def test_round32_failed_registry_reload_updates_the_fleet_summary(page, base_url):
    """S5-8: a later registry failure must replace a stale fleet count.

    The 15 s retry records `failed` so the page keeps trying, but the live
    region must also switch to the reachability sentence; no metrics body is
    scheduled on the failure path.
    """
    fixture = page._mw_fixture
    prepare_design_page(page, base_url, 390, 844)
    before = page.evaluate(
        "document.querySelector('#fleet-summary').getAttribute('aria-label')")
    assert before == "12 online", before

    fixture.set_registry(None, None, failed=True)
    page.evaluate("import('/frontend/js/ws.js').then(m => m.syncRegistry())")
    page.wait_for_timeout(800)
    data = page.evaluate(
        """() => {
          const el = document.querySelector('#fleet-summary');
          return {summary: el.getAttribute('aria-label'),
                  text: el.textContent.trim()};
        }"""
    )
    assert data["summary"] == "Can't reach the server", data
    assert data["text"] == "Can't reach the server", data


@pytest.mark.parametrize("width,height", [(320, 568), (360, 640), (390, 844)])
def test_round32_compact_wordmark_survives_horizontal_insets(page, base_url, width, height):
    """S5-6: the wordmark is cut at 320/360/390 with root32 and insets44.

    The compact title group's 10.5rem basis is 336 px at root32 while the inset
    content box is 232 px; the group, mark and socket dot leave 132 px for a
    217 px one-token wordmark. The existing wordmark test runs without insets.
    The fix must fit both axes and keep the full configured name, whether it
    paints on one line or the explicit two-line tight-header layout.
    """
    prepare_design_page(page, base_url, width, height, root=32,
                        insets=(44, 44, 44, 44))
    data = page.evaluate(
        """() => {
          const el = document.querySelector('.header-home-link h1');
          const header = document.querySelector('header.float-bar');
          return {text: el.textContent, clientWidth: el.clientWidth,
                  scrollWidth: el.scrollWidth, clientHeight: el.clientHeight,
                  scrollHeight: el.scrollHeight,
                  h1Bottom: el.getBoundingClientRect().bottom,
                  headerBottom: header.getBoundingClientRect().bottom,
                  whiteSpace: getComputedStyle(el).whiteSpace};
        }"""
    )
    assert data["text"] == "ModelWatcher", data
    assert data["clientWidth"] + 0.5 >= data["scrollWidth"], data
    assert data["clientHeight"] + 0.5 >= data["scrollHeight"], data
    assert data["h1Bottom"] <= data["headerBottom"] + 0.5, data


def _open_date_popover(page, base_url):
    prepare_design_page(page, base_url, 1280, 900)
    _open_model(page)
    page.evaluate("document.querySelector('#modal [data-range=\"custom\"]').click()")
    page.wait_for_selector(".date-range-popover", timeout=10000)
    page.wait_for_timeout(300)


def test_round32_date_popover_outside_click_focus_policy(page, base_url):
    """S5-3: outside-click focus depends on where the user aimed.

    DESIGN says the trigger regains focus on an outside click, but a click on a
    real control must keep the focus it moved there. Clicking `#modal-decor`
    (non-focusable) parks focus on <body>; the handler must return it to the
    custom-range trigger after restoring the panel. A body-attached button
    (focusable) is the counter-case: it keeps focus.
    """
    _open_date_popover(page, base_url)
    page.mouse.click(1050, 800)
    page.wait_for_timeout(500)
    restored = page.evaluate(
        """() => {
          const modal = document.querySelector('#modal');
          const trigger = document.querySelector('#modal [data-range="custom"]');
          return {
            modalOpen: !modal.classList.contains('hidden'),
            popover: !!document.querySelector('.date-range-popover'),
            panelInert: document.querySelector('#modal-panel').hasAttribute('inert'),
            focusIsTrigger: document.activeElement === trigger,
          };
        }"""
    )
    assert restored["modalOpen"] and not restored["popover"] and not restored["panelInert"], restored
    assert restored["focusIsTrigger"], restored

    # Reopen on the same modal and click a focusable surface outside the
    # popover. The close must not pull focus back to the trigger.
    page.evaluate("document.querySelector('#modal [data-range=\"custom\"]').click()")
    page.wait_for_selector(".date-range-popover", timeout=10000)
    page.wait_for_timeout(300)
    page.evaluate(
        """() => {
          const button = document.createElement('button');
          button.id = 'probe-outside-control';
          button.textContent = 'outside';
          button.style.cssText = 'position:fixed;left:600px;top:120px;z-index:1000;'
            + 'width:160px;height:44px;';
          document.body.appendChild(button);
        }"""
    )
    page.click("#probe-outside-control")
    page.wait_for_timeout(400)
    kept = page.evaluate(
        """() => ({
          popover: !!document.querySelector('.date-range-popover'),
          panelInert: document.querySelector('#modal-panel').hasAttribute('inert'),
          focusId: document.activeElement ? document.activeElement.id : null,
          focusTag: document.activeElement ? document.activeElement.tagName : null,
        })"""
    )
    assert not kept["popover"] and not kept["panelInert"], kept
    assert kept["focusId"] == "probe-outside-control", kept
