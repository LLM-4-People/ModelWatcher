"""Rendered round-31 S4 regressions on the shipped modules.

The shared fixture (server, mocked API, controllable WebSocket and page helpers)
is in ``_frontend_fixture.py``; this module owns the cases. Playwright/Chromium
are optional: without them the cases skip, and the Node contracts in
``test_frontend_round31_s4_runtime.py`` still guard the same owners.

Cases: S4-F1 (fast first page keeps a bound Load more), S4-F2 (failed sort
refetch paints no dead control and Retry re-requests the committed sort), S4-F3
(all three rebuilt controls keep focus, including the mobile logo title), S4-F5
(the mobile survivor is visible), S4-F7 (a live prepend keeps the scrolled row)
and S4-F8 (the empty CTA and toast removal move focus).
"""
from __future__ import annotations

import time

from _frontend_fixture import (
    _NOTIF_SEED,
    _audit,
    _live,
    _new_fixture,
    _now,
    _open,
    _result,
    _wait_rows,
    base_url,
    browser,
)

# ── S4-F1: a fast page still owns a bound Load more ─────────────────────────

def test_a_fast_first_page_paints_a_bound_load_more(browser, base_url):
    init = """
    const nativeRAF = window.requestAnimationFrame.bind(window);
    window.requestAnimationFrame = (cb) => setTimeout(() => nativeRAF(cb), 250);
    """
    fixture = _new_fixture(
        browser, base_url, init_script=init,
        history_pages=[{"count": 50, "has_more": True},
                       {"count": 3, "has_more": True},
                       {"count": 3, "has_more": False}])
    page = fixture.page
    _open(fixture)
    _wait_rows(page, 50)

    controls = page.evaluate("""() => ({
      table: !!document.querySelector('#history-grid .load-more-btn'),
      accordion: !!document.querySelector('#history-accordion .load-more-btn'),
      buttons: document.querySelectorAll('.load-more-btn').length,
    })""")
    assert controls["table"], "the fast page painted no table Load more"
    assert controls["accordion"], "the fast page painted no accordion Load more"

    page.click("#history-grid .load-more-btn")
    page.wait_for_function(
        "() => document.querySelectorAll('#history-grid tbody tr[data-history-key]').length === 53",
        timeout=15000)
    assert fixture.history_calls[-1]["before"] is not None

    page.evaluate("document.querySelector('#history-accordion .load-more-btn').click()")
    page.wait_for_function(
        "() => document.querySelectorAll('#history-grid tbody tr[data-history-key]').length === 56",
        timeout=15000)
    assert fixture.history_calls[-1]["before"] is not None
    assert not fixture.errors, fixture.errors
    fixture.context.close()


# ── S4-F2: a failed sort refetch paints an honest body, and Retry works ─────

def test_a_failed_sort_refetch_paints_no_dead_load_more(browser, base_url):
    fixture = _new_fixture(
        browser, base_url,
        history_pages=[{"count": 50, "has_more": True},
                       {"count": 50, "has_more": False}])
    page = fixture.page
    _open(fixture)
    _wait_rows(page, 50)

    fixture.hold_history = lambda p: p.get("sort") == "-tps"
    page.click('#history-grid th[data-sort="tps"]')
    page.wait_for_timeout(300)
    assert fixture.held, "the TPS sort request was not held"
    pending = page.evaluate("""() => ({
      rows: document.querySelectorAll(
        '#history-grid tbody tr[data-history-key]').length,
      loadMore: !!document.querySelector('#history-grid .load-more-btn'),
      tps: document.querySelector('#history-grid th[data-sort="tps"]')
        ?.getAttribute('aria-sort'),
    })""")
    assert pending["rows"] == 0, "the pending sort refetch kept the old rows: " + repr(pending)
    assert not pending["loadMore"], "a dead Load more was painted while the page was held"
    assert pending["tps"] == "descending", pending

    fixture.fulfill_held(503)
    page.wait_for_timeout(500)
    failed = page.evaluate("""() => ({
      rows: document.querySelectorAll(
        '#history-grid tbody tr[data-history-key]').length,
      note: document.getElementById('hist-empty-note')?.textContent || '',
      retry: !!document.querySelector('#hist-empty-note .hist-retry'),
      loadMore: !!document.querySelector('#history-grid .load-more-btn'),
      tps: document.querySelector('#history-grid th[data-sort="tps"]')
        ?.getAttribute('aria-sort'),
    })""")
    assert failed["rows"] == 0, failed
    assert "503" in failed["note"], failed
    assert failed["retry"], failed
    assert not failed["loadMore"], "the failed refetch left a painted, inert Load more"
    assert failed["tps"] == "descending", failed

    fixture.hold_history = None
    page.click("#hist-empty-note .hist-retry")
    page.wait_for_timeout(400)
    assert fixture.history_calls[-1]["sort"] == "-tps", fixture.history_calls[-1]
    _wait_rows(page, 50)
    assert not fixture.errors, fixture.errors
    fixture.context.close()


# ── S4-F3: every rebuilt control keeps focus ────────────────────────────────

def _open_audit(fixture):
    page = fixture.page
    _open(fixture)
    page.wait_for_function(
        "() => document.getElementById('modal-info')?.innerText.includes('LAST AUDITS')",
        timeout=15000)
    page.click('[data-focus-key="acc:audit-results"]')
    page.wait_for_selector("[data-expand-err]", timeout=10000)
    return page


def test_live_repaint_keeps_focus_on_the_title_provider_link(browser, base_url):
    fixture = _new_fixture(browser, base_url)
    page = fixture.page
    _open(fixture)
    page.evaluate("document.querySelector('#modal-title a.provider-link')?.focus()")
    fixture.ws(_result(_live(int(_now()), 9101, 43)))
    page.wait_for_timeout(400)
    title = page.evaluate("""() => ({
      tag: document.activeElement?.tagName || '',
      key: document.activeElement?.getAttribute('data-focus-key') || '',
      href: document.activeElement?.getAttribute('href') || '',
      body: document.activeElement === document.body,
    })""")
    assert not title["body"], "the title repaint dropped focus to <body>"
    assert title["tag"] == "A", title
    assert title["key"] == "prov:P", title
    assert title["href"] == "https://p.example", title
    assert not fixture.errors, fixture.errors
    fixture.context.close()


def test_live_repaint_keeps_focus_on_the_audit_tool_link(browser, base_url):
    fixture = _new_fixture(browser, base_url, audit=_audit())
    page = _open_audit(fixture)
    page.evaluate(
        """() => document.querySelector(
             '#modal-info a[href="https://suite.example"]')?.focus()""")
    fixture.ws(_result(_live(int(_now()), 9102, 44)))
    page.wait_for_timeout(400)
    tool = page.evaluate("""() => ({
      key: document.activeElement?.getAttribute('data-focus-key') || '',
      href: document.activeElement?.getAttribute('href') || '',
      body: document.activeElement === document.body,
    })""")
    assert not tool["body"], "the audit repaint dropped focus to <body>"
    assert tool["key"].startswith("audit-tool:"), tool
    assert tool["href"] == "https://suite.example", tool
    assert not fixture.errors, fixture.errors
    fixture.context.close()


def test_live_repaint_keeps_focus_on_the_eval_expander(browser, base_url):
    fixture = _new_fixture(browser, base_url, audit=_audit())
    page = _open_audit(fixture)
    page.evaluate("""() => document.querySelector('[data-expand-err]')?.focus()""")
    err_id = page.evaluate(
        """() => document.activeElement?.dataset.expandErr || ''""")
    fixture.ws(_result(_live(int(_now()), 9103, 45)))
    page.wait_for_timeout(400)
    expander = page.evaluate("""() => ({
      err: document.activeElement?.dataset.expandErr || '',
      key: document.activeElement?.getAttribute('data-focus-key') || '',
      body: document.activeElement === document.body,
    })""")
    assert not expander["body"], "the audit repaint dropped focus off the eval expander"
    assert expander["err"] == err_id, expander
    assert expander["key"].startswith("audit-eval:"), expander
    assert not fixture.errors, fixture.errors
    fixture.context.close()


def test_the_mobile_logo_provider_link_keeps_focus(browser, base_url):
    fixture = _new_fixture(browser, base_url,
                           viewport={"width": 390, "height": 844})
    page = fixture.page
    _open(fixture)
    link = page.evaluate("""() => {
      const el = document.querySelector('#modal-title a.provider-link');
      el?.focus();
      return { found: !!el, image: !!el?.querySelector('img'),
               key: el?.getAttribute('data-focus-key') || '' };
    }""")
    assert link["found"], "the mobile title did not render a provider link"
    assert link["image"], "the mobile title fixture did not use the logo branch"
    fixture.ws(_result(_live(int(_now()), 9201, 46)))
    page.wait_for_timeout(400)
    after = page.evaluate("""() => ({
      tag: document.activeElement?.tagName || '',
      key: document.activeElement?.getAttribute('data-focus-key') || '',
      body: document.activeElement === document.body,
    })""")
    assert not after["body"], "the mobile title repaint dropped focus to <body>"
    assert after["tag"] == "A", after
    assert after["key"] == "prov:P", after
    assert not fixture.errors, fixture.errors
    fixture.context.close()


# ── S4-F5: the mobile survivor is on the visible surface ────────────────────

def test_the_mobile_accordion_survivor_is_visible(browser, base_url):
    fixture = _new_fixture(
        browser, base_url, viewport={"width": 390, "height": 844},
        history_pages=[{"count": 50, "has_more": True},
                       {"count": 50, "has_more": True},
                       {"count": 50, "has_more": True},
                       {"count": 50, "has_more": False}])
    page = fixture.page
    _open(fixture)
    page.wait_for_function(
        "() => document.querySelectorAll('#history-accordion [data-acc-row]').length === 50",
        timeout=15000)
    for expected in (100, 150, 200):
        page.evaluate("document.querySelector('#history-accordion .load-more-btn').click()")
        page.wait_for_function(
            "(n) => document.querySelectorAll('#history-accordion [data-acc-row]').length === n",
            arg=expected, timeout=15000)

    focused = page.evaluate("""() => {
      const rows = [...document.querySelectorAll('#history-accordion [data-focus-key^="row:acc:"]')];
      const last = rows[rows.length - 1];
      last?.focus();
      return { key: last?.getAttribute('data-focus-key') || '', rows: rows.length };
    }""")
    assert focused["rows"] == 200, focused

    now = int(_now())
    fixture.ws_many([_result(_live(now + i, 9300 + i, 50 + i), now + i)
                     for i in range(51)])
    page.wait_for_timeout(900)
    after = page.evaluate("""() => {
      const acc = document.getElementById('history-accordion');
      const active = document.activeElement;
      return {
        accRows: acc.querySelectorAll('[data-acc-row]').length,
        inside: !!active && acc.contains(active),
        body: active === document.body,
        table: !!active && document.getElementById('history-grid').contains(active),
        height: active ? active.getBoundingClientRect().height : 0,
        key: active?.getAttribute('data-focus-key') || '',
      };
    }""")
    assert after["accRows"] == 250, after
    assert not after["body"], "focus fell to <body> after the accordion row was removed"
    assert after["inside"], "the survivor is not inside the visible accordion: " + repr(after)
    assert not after["table"], "the survivor is the hidden table header: " + repr(after)
    assert after["height"] > 0, "the survivor has no box: " + repr(after)
    assert not fixture.errors, fixture.errors
    fixture.context.close()


# ── S4-F7: a live prepend keeps the row under the viewport ──────────────────

def test_a_live_prepend_keeps_the_scrolled_row(browser, base_url):
    fixture = _new_fixture(browser, base_url,
                           history_pages=[{"count": 50, "has_more": True}])
    page = fixture.page
    _open(fixture)
    _wait_rows(page, 50)

    def sample():
        return page.evaluate("""() => {
          const ms = document.getElementById('modal-scroll');
          const grid = document.getElementById('history-grid');
          const top = ms.getBoundingClientRect().top;
          const rows = [...document.querySelectorAll(
            '#history-grid tbody tr:not(.load-more-row):not(.hist-day)')];
          const first = rows.find(r => r.getBoundingClientRect().bottom > top);
          return {
            scrollTop: ms.scrollTop,
            maxScroll: ms.scrollHeight - ms.clientHeight,
            gridTop: grid.getBoundingClientRect().top - top,
            text: first?.textContent?.trim() || '',
            offset: first ? first.getBoundingClientRect().top - top : null,
          };
        }""")

    before = page.evaluate("""() => {
      const ms = document.getElementById('modal-scroll');
      ms.scrollTop = 1100;
      return ms.scrollTop;
    }""")
    assert before == 1100, f"the fixture could not scroll to 1100: {before}"
    start = sample()
    assert start["gridTop"] < 0, "the reader is not scrolled into the table: " + repr(start)
    assert start["maxScroll"] > 1100, start

    fixture.ws(_result(_live(int(_now()), 9401, 7777)))
    page.wait_for_timeout(500)
    end = sample()
    assert end["text"] == start["text"], (
        f"the viewport shifted from {start['text']} to {end['text']}: {start} {end}")
    assert abs(end["offset"] - start["offset"]) <= 1.5, (start, end)
    assert not fixture.errors, fixture.errors
    fixture.context.close()


# ── S4-F8: notification rebuilds and toast removal keep focus ──────────────

def _notif(nid, event="offline"):
    return {"id": nid, "model_key": "P::m", "event_type": event,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "title": f"P - Model M - {nid}", "body": f"alert {nid}"}


def _seed_toasts(fixture, page, count=4):
    for i in range(1, count + 1):
        fixture.ws({"type": "notification", "notification": _notif(f"n{i}")})
    page.wait_for_function(
        "(n) => document.querySelectorAll('#toast-container .toast').length === n",
        arg=count, timeout=10000)


def test_notification_empty_cta_rebuild_keeps_focus(browser, base_url):
    fixture = _new_fixture(browser, base_url, init_script=_NOTIF_SEED)
    page = fixture.page
    page.wait_for_timeout(600)

    page.click("#notify-btn")
    page.wait_for_selector("#notif-dropdown-list .notif-empty-cta", timeout=10000)
    # The panel focuses its own header in a frame; wait for that before moving
    # focus to the CTA, or the two focus writes race.
    page.wait_for_function(
        "() => document.activeElement?.classList?.contains('notif-close-btn')",
        timeout=5000)
    page.evaluate("document.querySelector('#notif-dropdown-list .notif-empty-cta').focus()")
    fixture.ws({"type": "notification", "notification": _notif("n1")})
    page.wait_for_selector("#notif-dropdown-list .notif-dropdown-item", timeout=10000)
    page.wait_for_timeout(100)
    cta = page.evaluate("""() => ({
      key: document.activeElement?.getAttribute('data-focus-key') || '',
      tag: document.activeElement?.tagName,
      id: document.activeElement?.id || '',
      cls: document.activeElement?.className || '',
      text: (document.activeElement?.textContent || '').slice(0, 40),
      panelOpen: document.getElementById('notif-panel')?.classList.contains('open'),
      items: document.querySelectorAll('#notif-dropdown-list .notif-dropdown-item').length,
    })""")
    assert cta["panelOpen"], cta
    assert cta["items"] == 1, cta
    assert cta["tag"] == "BUTTON", "the empty-state rebuild dropped focus to <body>: " + repr(cta)
    assert cta["key"] == "notif:n1", cta
    assert not fixture.errors, fixture.errors
    fixture.context.close()


def test_toast_eviction_keeps_focus_on_a_remaining_toast(browser, base_url):
    fixture = _new_fixture(browser, base_url, init_script=_NOTIF_SEED)
    page = fixture.page
    page.wait_for_timeout(600)
    _seed_toasts(fixture, page)
    page.evaluate(
        """() => document.querySelector('#toast-container .toast .toast-dismiss')?.focus()""")
    fixture.ws({"type": "notification", "notification": _notif("n5")})
    page.wait_for_function(
        "() => document.querySelectorAll('#toast-container .toast').length === 4",
        timeout=10000)
    page.wait_for_timeout(100)
    evicted = page.evaluate("""() => ({
      toasts: document.querySelectorAll('#toast-container .toast').length,
      dismiss: !!document.activeElement?.classList?.contains('toast-dismiss'),
      inToast: !!document.activeElement?.closest?.('.toast'),
      body: document.activeElement === document.body,
    })""")
    assert evicted["toasts"] == 4, evicted
    assert not evicted["body"], "toast eviction dropped focus to <body>: " + repr(evicted)
    assert evicted["dismiss"] and evicted["inToast"], evicted
    assert not fixture.errors, fixture.errors
    fixture.context.close()


def test_explicit_toast_dismiss_keeps_focus(browser, base_url):
    fixture = _new_fixture(browser, base_url, init_script=_NOTIF_SEED)
    page = fixture.page
    page.wait_for_timeout(600)
    _seed_toasts(fixture, page)
    page.evaluate(
        """() => document.querySelector('#toast-container .toast .toast-dismiss')?.focus()""")
    page.evaluate(
        """() => document.querySelector('#toast-container .toast .toast-dismiss')?.click()""")
    page.wait_for_function(
        "() => document.querySelectorAll('#toast-container .toast').length === 3",
        timeout=10000)
    dismissed = page.evaluate("""() => ({
      dismiss: !!document.activeElement?.classList?.contains('toast-dismiss'),
      bell: document.activeElement?.id === 'notify-btn',
      body: document.activeElement === document.body,
    })""")
    assert not dismissed["body"], "explicit Dismiss dropped focus to <body>: " + repr(dismissed)
    assert dismissed["dismiss"] or dismissed["bell"], dismissed
    assert not fixture.errors, fixture.errors
    fixture.context.close()
