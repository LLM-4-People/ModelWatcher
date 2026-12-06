"""Round-33 S5 prevention tests (expected to fail on v1.2.8).

Findings:
  R33-S5-01  desktop toast tray is anchored to a fixed 70 px, not the measured
             header; at 640/768 px and 200 % text it covers the Help button.
  R33-S5-02  non-camel-case wordmarks are still clipped; the <wbr> owner only
             creates breaks at lower/digit-to-upper transitions and the wrap
             CSS is gated to compact/root>=24.
  R33-S5-03  the three-line modal identity clamp still clips legal long names.
  R33-S5-04  the modal provider label is flex-shrunk to a few glyphs at
             640/768 px with 200 % text.
  R33-S5-05  (latent) the projection stack cannot promote a second pre-existing
             body dialog; the lower modal stays exposed in the AX tree.

Run:
  python -m pytest \
      scripts/tests/test_round33_s5_prevention.py -c pyproject.toml \
      --confcutdir scripts/tests -q --tb=short
"""
from __future__ import annotations

import pathlib
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tests"))

from _frontend_fixture import (  # noqa: E402
    _NOTIF_SEED,
    DESIGN_MODEL,
    Fixture,
    prepare_design_page,
    server_url,
)


@pytest.fixture(scope="module")
def base_url():
    with server_url("MW_S5_R33_URL") as url:
        yield url


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 640, "height": 900},
                                  service_workers="block")
    page = context.new_page()
    page._mw_fixture = Fixture(page, init_script=_NOTIF_SEED)
    yield page
    context.close()


def _notification(i):
    return {
        "id": f"r33-{i}",
        "model_key": DESIGN_MODEL,
        "event_type": "offline",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "title": "offline",
        "body": ("The model stopped responding after a sustained timeout. "
                 "This body wraps over several lines at two hundred percent text."),
    }


def _help_box(page):
    return page.evaluate(
        """() => {
          const help = document.getElementById('help-btn');
          const r = help.getBoundingClientRect();
          const hit = document.elementFromPoint(r.left + r.width/2,
                                                r.top + r.height/2);
          const tray = document.getElementById('toast-container').getBoundingClientRect();
          return {help: {top:r.top, bottom:r.bottom,
                         x:r.left + r.width/2, y:r.top + r.height/2},
                  headerBottom: document.querySelector('header.float-bar')
                    .getBoundingClientRect().bottom,
                  footerTop: document.querySelector('footer.float-bar')
                    .getBoundingClientRect().top,
                  trayTop: tray.top, trayBottom: tray.bottom,
                  inHelp: help.contains(hit),
                  hit: hit ? (hit.id || String(hit.className)) : null};
        }""")


@pytest.mark.parametrize("width,height,insets,count", [
    (640, 900, (0, 0, 0, 0), 1),
    (640, 900, (0, 0, 0, 0), 3),
    (640, 900, (44, 44, 44, 44), 1),
    (640, 900, (44, 44, 44, 44), 3),
    (768, 1024, (0, 0, 0, 0), 1),
    (768, 1024, (44, 44, 44, 44), 3),
])
def test_round33_desktop_toast_burst_clears_the_measured_header(
        page, base_url, width, height, insets, count):
    """R33-S5-01: at 640/768 px and root32 the 70 px desktop anchor covers Help.

    The compact rule uses the measured header/footer; the desktop rule still
    says `top: calc(70px + var(--safe-top))`. A 200 % text header is 141 px at
    640/768 and 185-273 px with insets, while Help ends at y=92-180. A single
    toast is enough; a real Help click opens a model modal instead.
    """
    prepare_design_page(page, base_url, width, height, root=32, insets=insets)
    page._mw_fixture.ws_many([
        {"type": "notification", "notification": _notification(i)}
        for i in range(count)
    ])
    page.wait_for_selector("#toast-container .toast", timeout=10000)
    page.wait_for_timeout(500)
    data = _help_box(page)
    assert data["trayTop"] >= data["headerBottom"] - 0.5, data
    assert data["trayBottom"] <= data["footerTop"] + 0.5, data
    assert data["inHelp"], data
    page.mouse.click(data["help"]["x"], data["help"]["y"])
    page.wait_for_timeout(600)
    clicked = page.evaluate(
        """() => ({
          helpOpen: document.getElementById('help-panel').classList.contains('open'),
          modalOpen: !document.getElementById('modal').classList.contains('hidden')})""")
    assert clicked["helpOpen"] and not clicked["modalOpen"], clicked


def _named_route(name):
    def handler(route):
        response = route.fetch()
        body = response.text().replace("ModelWatcher", name)
        route.fulfill(response=response, body=body)
    return handler


def _paint_probe(page):
    return page.evaluate(
        """() => {
          const el = document.querySelector('.header-home-link h1');
          const r = el.getBoundingClientRect();
          const range = document.createRange();
          range.selectNodeContents(el);
          const rects = [...range.getClientRects()].filter(x => x.width > 0);
          return {text: el.textContent, cw: el.clientWidth, sw: el.scrollWidth,
                  ch: el.clientHeight, sh: el.scrollHeight,
                  painted: rects.length
                    ? Math.max(...rects.map(x => x.right)) <= r.right + .5
                      && Math.max(...rects.map(x => x.bottom)) <= r.bottom + .5
                    : false,
                  ws: getComputedStyle(el).whiteSpace,
                  tight: document.documentElement.classList.contains('header-tight')};
        }""")


@pytest.mark.parametrize("width,height,root,insets,name", [
    (640, 900, 32, (44, 44, 44, 44), "Model Watcher"),
    (640, 900, 32, (44, 44, 44, 44), "SUPERWATCHER"),
    (640, 900, 32, (44, 44, 44, 44), "modelwatcher"),
    (320, 568, 16, (44, 44, 44, 44), "MODELWATCHEREXTRA"),
    (320, 568, 20, (44, 44, 44, 44), "SUPERWATCHER"),
])
def test_round33_non_camel_wordmark_paints_full(
        page, base_url, width, height, root, insets, name):
    """R33-S5-02: only camel-case names get break opportunities.

    At 639 px the same names wrap fully in the compact header; at 640 and at
    320/root16/20 the base `nowrap` ellipsis clips them. A 17-character app name
    is a documented 320 px case. `ModelWatcherExtra` at the same 640 case wraps
    (the <wbr> path works), which isolates the name-shape gate.
    """
    page.route(base_url.rstrip("/") + "/", _named_route(name))
    prepare_design_page(page, base_url, width, height, root=root, insets=insets)
    data = _paint_probe(page)
    assert data["text"] == name, data
    assert data["cw"] + 0.5 >= data["sw"], data
    assert data["ch"] + 0.5 >= data["sh"], data
    assert data["painted"], data


def _open_model(page):
    page.evaluate("""(key) => {
      const card = [...document.querySelectorAll('[data-model-key]')]
        .find(el => el.dataset.modelKey === key);
      card.querySelector('.card-open').click();
    }""", DESIGN_MODEL)
    page.wait_for_selector("#modal:not(.hidden)", timeout=15000)
    page.wait_for_timeout(500)


def _identity(page, provider, name, model_id):
    return page.evaluate("""async (c) => {
      const {state} = await import('/frontend/js/state.js');
      const {_modalTitleHTML} = await import('/frontend/js/modal.js');
      state.providerUrls[c.provider] = 'https://example.test';
      state.providerTitles[c.provider] = c.provider;
      document.querySelector('#modal-title').innerHTML = _modalTitleHTML({
        id: c.provider + '::' + c.modelId, provider: c.provider,
        model_id: c.modelId, name: c.name});
      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
      const title = document.querySelector('#modal-title');
      const name = title.querySelector('.modal-title-name');
      const prov = title.querySelector('.provider-name-text');
      const nr = name.getBoundingClientRect();
      const range = document.createRange();
      range.selectNodeContents(name);
      const rects = [...range.getClientRects()].filter(x => x.width > 0);
      return {
        name: {text: name.textContent, cw: name.clientWidth, sw: name.scrollWidth,
                ch: name.clientHeight, sh: name.scrollHeight,
                lineClamp: getComputedStyle(name).webkitLineClamp,
                painted: rects.length
                  ? Math.max(...rects.map(x => x.bottom)) <= nr.bottom + .5
                  : false},
        prov: prov ? {text: prov.textContent, cw: prov.clientWidth,
                      sw: prov.scrollWidth,
                      textOverflow: getComputedStyle(prov).textOverflow} : null,
      };
    }""", {"provider": provider, "name": name, "modelId": model_id})


def test_round33_long_modal_identity_paints_full(page, base_url):
    """R33-S5-03: a 30-character display name needs four lines at 320/root32.

    The shared clamp is three lines; 'Qwen2.5 Coder 32B Instruct AWQ' paints
    the first three lines and drops the distinguishing AWQ suffix. A legal
    display name (the model `name` is free text and defaults to the id) must
    keep the complete identity or expose it in a measured slot.
    """
    prepare_design_page(page, base_url, 320, 568, root=32,
                        insets=(44, 44, 44, 44))
    _open_model(page)
    data = _identity(page, "Autoloops",
                     "Qwen2.5 Coder 32B Instruct AWQ", "qwen")
    assert data["name"]["sh"] <= data["name"]["ch"] + 0.5, data
    assert "AWQ" in data["name"]["text"] and data["name"]["painted"], data


@pytest.mark.parametrize("width,height,insets", [
    (640, 900, (44, 44, 44, 44)),
    (768, 1024, (44, 44, 44, 44)),
])
def test_round33_modal_provider_label_is_readable(
        page, base_url, width, height, insets):
    """R33-S5-04: the provider label is shrunk to 'Aut'/'Autoloo' at root32.

    `.modal-provider-group` and `.provider-name-text` have min-width:0 and the
    title row never wraps on desktop, so the model name outbids the provider.
    The provider's full 170 px text paints in 59 px at 640 and 149 px at 768.
    """
    prepare_design_page(page, base_url, width, height, root=32, insets=insets)
    _open_model(page)
    data = _identity(page, "Autoloops", "DeepSeek V4.1 Flash",
                     "deepseek-v4.1-flash")
    assert data["prov"] is not None, data
    assert data["prov"]["text"] == "Autoloops", data
    assert data["prov"]["cw"] + 0.5 >= data["prov"]["sw"], data


def test_round33_nested_dialog_projection_reprojects_the_stack(page, base_url):
    """R33-S5-05 (latent): a second pre-existing body dialog is not promoted.

    No current click path nests two pre-existing body dialogs: Help/notification
    opens close each other, and the date popover is created after projection.
    The stack owner is exported and the contract says the lower dialog is
    projected; if such a path is added, the modal stays exposed in the AX tree
    while Help owns the interaction. The probe opens Help programmatically.
    """
    prepare_design_page(page, base_url, 1280, 900)
    _open_model(page)
    page.evaluate("""() => {
      document.querySelector('header.float-bar').removeAttribute('inert');
      document.getElementById('help-btn').click();
    }""")
    page.wait_for_timeout(400)
    data = page.evaluate("""() => ({
      helpOpen: document.getElementById('help-panel').classList.contains('open'),
      helpInert: document.getElementById('help-panel').hasAttribute('inert'),
      helpAria: document.getElementById('help-panel').getAttribute('aria-hidden'),
      modalInert: document.getElementById('modal').hasAttribute('inert'),
      modalAria: document.getElementById('modal').getAttribute('aria-hidden'),
    })""")
    assert data["helpOpen"] and not data["helpInert"] and data["helpAria"] is None, data
    assert data["modalInert"] and data["modalAria"] == "true", data
    page.locator(".help-close-btn").click()
    page.wait_for_timeout(600)
    restored = page.evaluate("""() => ({
      helpOpen: document.getElementById('help-panel').classList.contains('open'),
      modalOpen: !document.getElementById('modal').classList.contains('hidden'),
      modalInert: document.getElementById('modal').hasAttribute('inert'),
      modalAria: document.getElementById('modal').getAttribute('aria-hidden'),
      headerInert: document.querySelector('header.float-bar').hasAttribute('inert'),
      headerAria: document.querySelector('header.float-bar').getAttribute('aria-hidden'),
    })""")
    assert not restored["helpOpen"] and restored["modalOpen"], restored
    assert not restored["modalInert"] and restored["modalAria"] is None, restored
    assert restored["headerInert"] and restored["headerAria"] == "true", restored


def test_round33_resize_observer_defers_class_mutations(page, base_url):
    """R33-S5-06: a header resize must not log a ResizeObserver loop error.

    The measured header watches its own height. Toggling ``header-tight`` or
    ``wordmark-wrap`` inside the observer callback changes that height in the
    same delivery, and Chromium reports ``ResizeObserver loop completed with
    undelivered notifications``. The shipped callbacks apply both classes on
    the next animation frame; a synchronous apply must fail this case.
    """
    messages: list[str] = []
    errors: list[str] = []
    page.on("console", lambda message: messages.append(message.text))
    page.on("pageerror", lambda error: errors.append(str(error)))
    prepare_design_page(page, base_url, 640, 900, root=32,
                        insets=(44, 44, 44, 44))
    for width in (1280, 640, 320, 640, 1280, 640, 320, 1280):
        page.set_viewport_size({"width": width, "height": 900})
        page.wait_for_timeout(350)
    page.wait_for_timeout(300)
    loop_errors = [text for text in (*messages, *errors)
                   if "ResizeObserver loop completed" in text]
    assert not loop_errors, loop_errors
