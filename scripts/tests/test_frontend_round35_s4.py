"""Round-35 S4 prevention tests: the one config acceptance owner, the registry
and capabilities request-order gate, the accepted-body repaint, the focus
survivor for a revealed empty/filter state, and reconnect reconciliation.

Every rendered case drives the shipped page in Chromium against
``_frontend_fixture``. The cases are the five round-35 S4 findings, the
independent recheck's ADJ-1 registry-writer race, and C-ADJ-2 (the Phase-1
IndexedDB first paint is a registry/caps writer too); the Phase-2 cache
assertion the shipped round-34 case was missing lives in that module.
"""
from __future__ import annotations

import contextlib
import copy
import json
from urllib.parse import parse_qs, urlparse

from _frontend_fixture import CONFIG, Fixture, metrics, providers


@contextlib.contextmanager
def _context(browser):
    context = browser.new_context(
        viewport={"width": 1280, "height": 900}, service_workers="block")
    try:
        yield context
    finally:
        context.close()


def _json_route(route, body, status=200, etag=None):
    headers = {"cache-control": "no-store"}
    if etag:
        headers["ETag"] = etag
    route.fulfill(status=status, content_type="application/json",
                  headers=headers, body=json.dumps(body))


# A legal slow disk: hold the IndexedDB open's success callback until the test
# releases it, so the Phase-1 cached paint is still pending while a socket
# `config_updated` answers. The release makes the ordering deterministic instead
# of racing a fixed delay.
_SLOW_IDB = r"""
(() => {
  const nativeOpen = indexedDB.open.bind(indexedDB);
  indexedDB.open = function(name, version) {
    const req = nativeOpen(name, version);
    return new Proxy(req, {
      set(target, prop, value) {
        if (prop === 'onsuccess') {
          target.onsuccess = (event) => {
            const release = () => window.__release_idb
              ? value.call(target, event) : setTimeout(release, 25);
            release();
          };
          return true;
        }
        target[prop] = value;
        return true;
      },
      get(target, prop) {
        const v = target[prop];
        return typeof v === 'function' ? v.bind(target) : v;
      },
    });
  };
  window.__slow_idb = true;
})();
"""


def _config_body(interval, tps_label, thresholds=None):
    body = copy.deepcopy(CONFIG)
    body["benchmark_interval_seconds"] = interval
    body["metric_labels"]["tps"] = tps_label
    if thresholds is not None:
        body["color_thresholds"]["tps"]["thresholds"] = list(thresholds)
    return body


def _config_state(page):
    return page.evaluate("""async () => {
      const s = await import('/frontend/js/state.js');
      return { interval: s.state.benchmarkInterval,
               tpsLabel: s.state.metricLabels.tps,
               confirmed: s.state.configConfirmed,
               confirmedGen: s.state._configConfirmedGen,
               requestGen: s.state._configRequestGen,
               inFlight: s.state._configInFlightGen };
    }""")


def _wait_config(page, predicate, timeout=20000):
    waited = 0
    last = None
    while waited < timeout:
        last = _config_state(page)
        if predicate(last):
            return last
        page.wait_for_timeout(100)
        waited += 100
    raise AssertionError(f"config state did not converge: {last}")


def _cache_get(page, key):
    return page.evaluate("""async (key) => {
      const c = await import('/frontend/js/cache.js');
      return await c.cacheGet(key);
    }""", key)


def _wait_cache_interval(page, value, timeout=8000):
    waited = 0
    last = None
    while waited < timeout:
        body = _cache_get(page, "config")
        last = body.get("benchmark_interval_seconds") if body else None
        if last == value:
            return body
        page.wait_for_timeout(100)
        waited += 100
    raise AssertionError(
        f"the config cache never held {value}: {last}")


def _state_model_ids(page):
    return page.evaluate("""async () => {
      const s = await import('/frontend/js/state.js');
      return s.state.models.map(m => m.id);
    }""")


def _cached_provider_ids(page):
    return page.evaluate("""async () => {
      const c = await import('/frontend/js/cache.js');
      const body = await c.cacheGet('providers_full');
      const ids = [];
      for (const p of Object.values(body || {})) {
        for (const m of (p.models || [])) ids.push(m.id);
      }
      return ids;
    }""")


def _wait_state(page, script, timeout=8000, label="state"):
    waited = 0
    last = None
    while waited < timeout:
        last = page.evaluate(script)
        if last:
            return last
        page.wait_for_timeout(100)
        waited += 100
    raise AssertionError(f"{label} did not converge: {last}")


def _wait_empty(page, title, timeout=8000):
    waited = 0
    last = None
    while waited < timeout:
        last = page.evaluate("""() => {
          const el = document.getElementById('filter-empty');
          return { hidden: el ? el.hidden : null,
                   title: document.getElementById('filter-empty-title')?.textContent };
        }""")
        if last["hidden"] is False and last["title"] == title:
            return last
        page.wait_for_timeout(100)
        waited += 100
    raise AssertionError(f"the {title!r} empty state was not revealed: {last}")


def _focus_state(page):
    return page.evaluate("""() => {
      const a = document.activeElement;
      const empty = document.getElementById('filter-empty');
      return { id: a?.id || null, tag: a?.tagName || null,
               isBody: a === document.body || a === document.documentElement,
               rects: a && a.getClientRects ? a.getClientRects().length : 0,
               emptyHidden: empty ? empty.hidden : null,
               emptyTitle: document.getElementById('filter-empty-title')?.textContent };
    }""")


def _wait_focus(page, timeout=8000):
    waited = 0
    last = None
    while waited < timeout:
        last = _focus_state(page)
        if not last["isBody"] and last["rects"] > 0:
            return last
        page.wait_for_timeout(100)
        waited += 100
    raise AssertionError(f"focus never reached a rendered control: {last}")


def _focus_card(page, model_key):
    return page.evaluate("""(key) => {
      const card = document.querySelector(`[data-model-key="${key}"]`);
      const btn = card && card.querySelector('.card-open');
      if (!btn) return false;
      btn.focus();
      return document.activeElement === btn;
    }""", model_key)


def _close_socket(page):
    page.evaluate("""() => {
      const sockets = window.__sockets || [];
      sockets[sockets.length - 1].__close(1006, 'test');
    }""")


def _wait_sockets(page, count, timeout=15000):
    waited = 0
    while waited < timeout:
        sockets = page.evaluate("() => (window.__sockets || []).length")
        if sockets >= count:
            return sockets
        page.wait_for_timeout(100)
        waited += 100
    raise AssertionError(f"the page never opened {count} sockets")


# ── S4-R35-1: Phase-2 config cache write is inside the acceptance owner ─────

def test_round35_a_phase2_config_body_cannot_overwrite_a_newer_accepted_cache(
        browser, base_url):
    """Hold the Phase-2 provider answer so the older config body is accepted
    before a WS body. The WS body is the newest representation; releasing the
    Phase-2 continuation must not write the pre-reload cadence to IndexedDB.
    An offline reload then paints the newest accepted body, not the stale one."""
    old, new = (_config_body(3600, "TPS"), _config_body(111, "TPS-NEW"))
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        config_calls = []
        provider_calls = []
        held = []
        offline = {"on": False}

        def config_route(route):
            config_calls.append(route)
            if offline["on"]:
                _json_route(route, {"error": "config down"}, status=503)
            elif len(config_calls) == 1:
                _json_route(route, old, etag='"cfg-1"')
            else:
                _json_route(route, new, etag='"cfg-2"')

        def provider_route(route):
            provider_calls.append(route)
            if len(provider_calls) == 1:
                held.append(route)
            else:
                _json_route(route, providers())

        page.route("**/api/config", config_route)
        page.route("**/api/providers", provider_route)
        fixture.goto(base_url, wait_for_models=False)
        page.wait_for_function(
            "() => (window.__sockets || []).length > 0", timeout=10000)
        _wait_config(page, lambda s: s["interval"] == 3600 and s["confirmed"],
                     timeout=5000)

        fixture.ws({"type": "config_updated"})
        _wait_config(page, lambda s: s["interval"] == 111 and s["confirmed"],
                     timeout=10000)
        _wait_cache_interval(page, 111)

        assert len(held) == 1, "the Phase-2 provider answer was not held"
        _json_route(held.pop(0), providers())
        page.wait_for_timeout(1200)
        cached = _cache_get(page, "config")
        assert cached and cached["benchmark_interval_seconds"] == 111, (
            "the older Phase-2 config body overwrote the newer accepted cache: "
            f"{cached}")

        # An offline reload paints the newest accepted body from IndexedDB.
        offline["on"] = True
        page.reload(wait_until="domcontentloaded")
        schedule = _wait_state(page, """() => {
          const el = document.getElementById('schedule-info');
          return el && el.textContent.includes('Bench:') ? el.textContent : null;
        }""", timeout=15000, label="cached schedule")
        assert "Bench: 1m" in schedule and "Bench: 1h" not in schedule, (
            f"the offline reload painted the stale cadence: {schedule!r}")
        assert _cache_get(page, "config")["benchmark_interval_seconds"] == 111


# ── S4-R35-2: Phase-2 registry/caps cannot revert a newer WS refresh ────────

def test_round35_a_phase2_registry_and_caps_answer_cannot_revert_a_newer_ws_refresh(
        browser, base_url):
    """A legal config reload adds a model and changes capabilities. The WS
    refresh applies both while the older Phase-2 answers are held; releasing
    them must not prune the model or revert the capability field."""
    new_registry = copy.deepcopy(providers())
    new_registry["Autoloops"]["models"].append({
        "id": "Autoloops::brand-new", "provider": "Autoloops",
        "model_id": "brand-new", "name": "Brand New",
    })
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        provider_calls = []
        caps_calls = []
        held_providers = []
        held_caps = []

        def provider_route(route):
            provider_calls.append(route)
            if len(provider_calls) == 1:
                held_providers.append(route)
            else:
                _json_route(route, new_registry)

        def caps_route(route):
            caps_calls.append(route)
            if len(caps_calls) == 1:
                held_caps.append(route)
            else:
                _json_route(route, {"P::m": {"context_window": 999999}})

        page.route("**/api/providers", provider_route)
        page.route("**/api/model-info", caps_route)
        fixture.goto(base_url, wait_for_models=False)
        page.wait_for_function(
            "() => (window.__sockets || []).length > 0", timeout=10000)
        waited = 0
        while (len(held_providers) < 1 or len(held_caps) < 1) and waited < 5000:
            page.wait_for_timeout(50)
            waited += 50
        assert held_providers and held_caps, "the Phase-2 answers were not held"

        fixture.ws({"type": "config_updated"})
        _wait_state(page, """async () => {
          const s = await import('/frontend/js/state.js');
          return s.state.models.some(m => m.id === 'Autoloops::brand-new')
            && s.state._modelMap['P::m']?.context_window === 999999;
        }""", timeout=10000, label="new registry and caps")
        waited = 0
        while "Autoloops::brand-new" not in _cached_provider_ids(page) and waited < 5000:
            page.wait_for_timeout(100)
            waited += 100
        assert "Autoloops::brand-new" in _cached_provider_ids(page), (
            "the WS-accepted registry was not cached")

        _json_route(held_providers.pop(0), providers())
        _json_route(held_caps.pop(0), {"P::m": {"context_window": 111}})
        page.wait_for_timeout(1200)

        assert "Autoloops::brand-new" in _state_model_ids(page), (
            "the older Phase-2 registry pruned the model the WS refresh added")
        assert "Autoloops::brand-new" in _cached_provider_ids(page), (
            "the older Phase-2 registry overwrote the newer providers cache")
        caps = page.evaluate("""async () => {
          const s = await import('/frontend/js/state.js');
          return s.state._modelMap['P::m']?.context_window;
        }""")
        assert caps == 999999, f"the older Phase-2 caps reverted context_window: {caps}"


# ── S4-R35-3: an accepted config body repaints across 304 collaborators ─────

def test_round35_a_config_label_change_repaints_cards_description_aria_and_modal(
        browser, base_url):
    """When the registry and the same metrics query answer 304, an accepted
    config body still owns the rendered vocabulary: tile label, description,
    accessible description, tier colour and the open modal must follow it."""
    configs = [
        _config_body(3600, "TPS"),
        _config_body(3600, "TPS-NEW"),
        _config_body(222, "TPS-2", thresholds=[10, 5, 4, 1, 0]),
    ]
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        config_calls = []
        metrics_etags = {}
        hits = {"metrics": 0, "metrics304": 0, "providers": 0, "providers304": 0}

        def config_route(route):
            index = min(len(config_calls), len(configs) - 1)
            config_calls.append(route)
            _json_route(route, configs[index])

        def provider_route(route):
            hits["providers"] += 1
            if route.request.headers.get("if-none-match") == '"p1"':
                hits["providers304"] += 1
                return route.fulfill(status=304, headers={"ETag": '"p1"'}, body="")
            _json_route(route, providers(), etag='"p1"')

        def metrics_route(route):
            url = route.request.url
            params = ({k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
                      if "?" in url else {})
            if params.get("type"):
                return fixture._metrics(route, params)
            hits["metrics"] += 1
            etag = metrics_etags.get(url)
            if etag and route.request.headers.get("if-none-match") == etag:
                hits["metrics304"] += 1
                return route.fulfill(status=304, headers={"ETag": etag}, body="")
            metrics_etags[url] = '"m1"'
            _json_route(route, metrics(stamp=1000, audit=fixture.audit),
                        etag='"m1"')

        page.route("**/api/config", config_route)
        page.route("**/api/providers", provider_route)
        page.route("**/api/metrics**", metrics_route)
        fixture.goto(base_url)
        page.wait_for_selector('[data-model-key="P::m"]', timeout=15000)
        page.locator('[data-model-key="P::m"] .card-open').click()
        page.wait_for_selector("#modal:not(.hidden)", timeout=10000)
        page.wait_for_timeout(500)

        fixture.ws({"type": "config_updated"})
        _wait_config(page, lambda s: s["tpsLabel"] == "TPS-NEW", timeout=10000)
        page.wait_for_timeout(1500)

        fixture.ws({"type": "config_updated"})
        _wait_config(page, lambda s: s["tpsLabel"] == "TPS-2", timeout=10000)
        expected = _wait_state(page, """() => {
          const card = document.querySelector('[data-model-key="P::m"]');
          const btn = card && card.querySelector('.card-open');
          const tile = card && card.querySelector('[id^="tps-"]');
          const desc = btn && document.getElementById(btn.getAttribute('aria-describedby'));
          const label = tile && tile.parentElement.querySelector('.tip-label');
          const modal = document.querySelector('#modal [data-tip="tps"] .tip-label');
          return label?.textContent.trim() === 'TPS-2' && modal?.textContent.trim() === 'TPS-2'
            && { label: label.textContent.trim(), desc: desc?.textContent || '',
                 valueClass: tile.className, modal: modal.textContent.trim() };
        }""", timeout=8000, label="repainted card and modal")
        assert "TPS-2" in expected["desc"], expected
        assert "TPS-NEW" not in expected["desc"], expected
        assert "text-tier-accent" in expected["valueClass"], (
            "the accepted thresholds did not repaint the tier colour: "
            f"{expected['valueClass']}")
        assert hits["providers304"] >= 1 and hits["metrics304"] >= 1, (
            f"the case did not reproduce the 304 collaborators: {hits}")
        final = _config_state(page)
        assert final["interval"] == 222 and final["tpsLabel"] == "TPS-2", final


# ── S4-R35-4: a rebuild with no visible provider leaves a usable focus ──────

def test_round35_an_empty_registry_hands_focus_to_the_revealed_empty_action(
        browser, base_url):
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        fixture.goto(base_url)
        page.wait_for_selector(".provider-toggle", timeout=10000)
        assert _focus_card(page, "P::m") is True

        fixture.set_registry({}, {})
        fixture.ws({"type": "config_updated"})
        _wait_empty(page, "No models configured")
        state = _wait_focus(page)
        assert state["id"] == "filter-empty-reload", (
            f"the empty registry did not reveal its Reload action as the survivor: {state}")
        assert state["emptyHidden"] is False, state
        assert state["emptyTitle"] == "No models configured", state


def test_round35_a_filtered_out_registry_hands_focus_to_the_revealed_clear_action(
        browser, base_url):
    zebra = copy.deepcopy(providers())
    for model in zebra["P"]["models"]:
        model["name"] = "Zebra Model"
    without_p = copy.deepcopy(providers())
    without_p.pop("P", None)
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        fixture.set_registry(zebra, metrics())
        fixture.goto(base_url)
        page.wait_for_selector(".provider-toggle", timeout=10000)
        page.fill("#filter-search", "zebra")
        page.wait_for_timeout(500)
        assert _focus_card(page, "P::m") is True

        fixture.set_registry(without_p, {})
        fixture.ws({"type": "config_updated"})
        _wait_empty(page, "No models match these filters")
        state = _wait_focus(page)
        assert state["id"] == "filter-empty-clear", (
            f"the filtered-empty state did not take focus: {state}")
        assert state["emptyHidden"] is False, state
        assert state["emptyTitle"] == "No models match these filters", state


# ── S4-R35-5: a config change missed while the socket was down ─────────────

def test_round35_a_missed_config_change_is_reconciled_on_reconnect_and_retried(
        browser, base_url):
    """Close the socket, change the served config with no `config_updated`, and
    reconnect: the same lifecycle must fetch and apply it. A failed reconnect
    fetch must leave the gate armed so the bounded 15 s tick retries."""
    old = _config_body(3600, "TPS")
    late = _config_body(111, "TPS-LATE")
    retried = _config_body(222, "TPS-RETRY")
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        served = {"body": old}
        config_calls = []

        def config_route(route):
            config_calls.append(route)
            if served["body"] is None:
                _json_route(route, {"error": "config down"}, status=503)
            else:
                _json_route(route, served["body"])

        page.route("**/api/config", config_route)
        fixture.goto(base_url)
        _wait_config(page, lambda s: s["interval"] == 3600 and s["confirmed"],
                     timeout=15000)

        served["body"] = late
        _close_socket(page)
        _wait_sockets(page, 2)
        _wait_config(page, lambda s: s["interval"] == 111 and s["tpsLabel"] == "TPS-LATE"
                     and s["confirmed"], timeout=15000)
        assert len(config_calls) >= 2, (
            f"the reconnect did not reconcile the missed config: {len(config_calls)}")

        # A failed reconnect answer must not close the gate: the tick retries.
        served["body"] = None
        _close_socket(page)
        _wait_sockets(page, 3)
        _wait_config(page, lambda s: s["confirmed"] is False, timeout=15000)
        waited = 0
        while len(config_calls) < 3 and waited < 8000:
            page.wait_for_timeout(100)
            waited += 100
        assert len(config_calls) >= 3, "the reconnect did not ask for the config"
        served["body"] = retried
        final = _wait_config(page, lambda s: s["interval"] == 222
                             and s["tpsLabel"] == "TPS-RETRY" and s["confirmed"],
                             timeout=25000)
        assert final["confirmedGen"] == final["requestGen"], final
        assert len(config_calls) >= 4, (
            f"the bounded recovery tick did not retry the failed reconnect: "
            f"{len(config_calls)}")


# ── ADJ-1: reconnect registry vs a newer WS registry ───────────────────────

def test_round35_a_reconnect_registry_body_cannot_revert_a_newer_ws_registry(
        browser, base_url):
    """A reconnect's held registry answer is older than the WS refresh that
    landed while it waited. Releasing it must not prune the added model from
    state or the persisted registry."""
    new_registry = copy.deepcopy(providers())
    new_registry["Autoloops"]["models"].append({
        "id": "Autoloops::brand-new", "provider": "Autoloops",
        "model_id": "brand-new", "name": "Brand New",
    })
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        provider_calls = []
        held = []

        def provider_route(route):
            provider_calls.append(route)
            if len(provider_calls) == 1:
                _json_route(route, providers())       # Phase 2
            elif len(provider_calls) == 2:
                held.append(route)                    # reconnect syncRegistry
            else:
                _json_route(route, new_registry)      # WS config_updated

        page.route("**/api/providers", provider_route)
        fixture.goto(base_url)
        _wait_config(page, lambda s: s["confirmed"], timeout=15000)

        _close_socket(page)
        _wait_sockets(page, 2)
        waited = 0
        while not held and waited < 10000:
            page.wait_for_timeout(100)
            waited += 100
        assert held, "the reconnect registry answer was not held"

        fixture.ws({"type": "config_updated"})
        _wait_state(page, """async () => {
          const s = await import('/frontend/js/state.js');
          return s.state.models.some(m => m.id === 'Autoloops::brand-new');
        }""", timeout=10000, label="WS registry")
        waited = 0
        while "Autoloops::brand-new" not in _cached_provider_ids(page) and waited < 5000:
            page.wait_for_timeout(100)
            waited += 100
        assert "Autoloops::brand-new" in _cached_provider_ids(page)

        _json_route(held.pop(0), providers())
        page.wait_for_timeout(1200)
        assert "Autoloops::brand-new" in _state_model_ids(page), (
            "the older reconnect registry reverted the newer WS membership")
        assert "Autoloops::brand-new" in _cached_provider_ids(page), (
            "the older reconnect registry overwrote the newer providers cache")


# ── C-ADJ-2: the Phase-1 cache is a registry/caps writer too ───────────────

def test_round35_a_phase1_cached_registry_cannot_revert_a_newer_ws_refresh(
        browser, base_url):
    """Hold the IndexedDB first paint, then let a WS refresh add a model and
    change caps. Releasing the older cached body must not replace the newer
    registry/capabilities; the Phase-2 304 must not be the only repair."""
    old = providers()
    new = copy.deepcopy(providers())
    new["Autoloops"]["models"].append({
        "id": "Autoloops::brand-new", "provider": "Autoloops",
        "model_id": "brand-new", "name": "Brand New"})
    with _context(browser) as context:
        fixture = Fixture(context.new_page())
        page = fixture.page
        reloading = {"on": False}
        provider_log, caps_log = [], []

        def provider_route(route):
            if not reloading["on"]:
                provider_log.append("200-old")
                return _json_route(route, old, etag='"p-old"')
            if route.request.headers.get("if-none-match") == '"p-new"':
                provider_log.append("304-new")
                return route.fulfill(status=304, headers={"ETag": '"p-new"'}, body="")
            provider_log.append("200-new")
            return _json_route(route, new, etag='"p-new"')

        def caps_route(route):
            if not reloading["on"]:
                caps_log.append("200-111")
                return _json_route(route, {"P::m": {"context_window": 111}},
                                   etag='"c-old"')
            if route.request.headers.get("if-none-match") == '"c-new"':
                caps_log.append("304-new")
                return route.fulfill(status=304, headers={"ETag": '"c-new"'}, body="")
            caps_log.append("200-999999")
            return _json_route(route, {"P::m": {"context_window": 999999}},
                               etag='"c-new"')

        page.route("**/api/providers", provider_route)
        page.route("**/api/model-info", caps_route)
        fixture.goto(base_url)
        _wait_config(page, lambda s: s["confirmed"], timeout=15000)
        page.wait_for_selector('[data-model-key="P::m"]', timeout=15000)
        waited = 0
        while "P::m" not in _cached_provider_ids(page) and waited < 5000:
            page.wait_for_timeout(100)
            waited += 100
        assert "Autoloops::brand-new" not in _cached_provider_ids(page)
        caps_cached = _cache_get(page, "model_info_caps")
        assert caps_cached and caps_cached["P::m"]["context_window"] == 111, caps_cached

        page.add_init_script(_SLOW_IDB)
        reloading["on"] = True
        page.reload(wait_until="domcontentloaded")
        _wait_sockets(page, 1)
        # The IndexedDB open is held; this WS refresh is newer than the cache.
        fixture.ws({"type": "config_updated"})
        _wait_state(page, """async () => {
          const s = await import('/frontend/js/state.js');
          return s.state.models.some(m => m.id === 'Autoloops::brand-new');
        }""", timeout=10000, label="WS registry during the cache read")
        page.evaluate("() => { window.__release_idb = true; }")

        waited = 0
        while "304-new" not in provider_log and waited < 10000:
            page.wait_for_timeout(100)
            waited += 100
        assert provider_log[-1] == "304-new" and caps_log[-1] == "304-new", (
            f"Phase 2 did not revalidate the WS representation: {provider_log} {caps_log}")
        page.wait_for_timeout(500)

        models = _state_model_ids(page)
        assert "Autoloops::brand-new" in models, (
            f"the older Phase-1 cache reverted the newer WS membership: {models}")
        assert "Autoloops::brand-new" in _cached_provider_ids(page), (
            "the Phase-1 cache apply overwrote the newer providers cache")
        state = page.evaluate("""async () => {
          const s = await import('/frontend/js/state.js');
          return { caps: s.state._modelMap['P::m']?.context_window,
                   load: s.state.registryLoad };
        }""")
        assert state["caps"] == 999999, f"the Phase-1 cache reverted the WS caps: {state}"
        assert state["load"] == "ready", state
        card = page.evaluate("""() => [...document.querySelectorAll('[data-model-key]')]
          .some(el => el.dataset.modelKey === 'Autoloops::brand-new')""")
        assert card is True, "the new model did not reach the card grid"
