"""Round-31 S3 client contract: the push read proof travels as a header.

The backend half (S3-R31-3) elects prefs and history scope by the
``(client_id, auth)`` row. The client half is only useful if both read requests
carry that exact subscription auth: ``/api/notifications`` from
``refreshNotifHistory`` and ``/api/push/validate``. These contracts execute the
real ``api.js`` and the real ``notifications.js`` with their network leaves
stubbed, and assert the observed header rather than a helper's return value.
"""
from __future__ import annotations

from pathlib import Path

from _frontend_harness import _read, _run_plain_node

_API_STUBS = {
    "state.mjs": """
export const state = { _backendDown: false, _apiFailStreak: 0, _deployVersion: null };
export const _etags = {};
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
export const logError = () => {};
export const logDebug = () => {};
export const logWarn = () => {};
export const logInfo = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const setWSStatusText = () => '';
""",
}

_NOTIF_STUBS = {
    "format.mjs": """
export const TIER_TEXT = {};
export const TIER_BG = {};
export const timeAgo = () => '';
export const fmtLatency = () => '';
""",
    "cache.mjs": """
export const cacheGet = async () => null;
export const cacheSet = async () => {};
""",
    "modal-loader.mjs": "export const openModal = () => {};\n",
    "prefs.mjs": """
export const buildNotifPrefs = () => ({});
export const syncWSPrefs = () => {};
""",
}


def _write_api_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _API_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    api = _read("api.js")
    for target in ("state", "utils"):
        api = api.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "api.mjs").write_text(api, encoding="utf-8")


def _write_notif_harness(tmp_path: Path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _NOTIF_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    # state.js and utils.js are real leaf modules: the prefs object and the
    # localStorage key owner must run as code, not as a hand-kept stub. api.js
    # runs as code too, so the history request is observed at its fetch edge.
    (tmp_path / "state.js").write_text(_read("state.js"), encoding="utf-8")
    (tmp_path / "utils.js").write_text(_read("utils.js"), encoding="utf-8")
    (tmp_path / "api.mjs").write_text(_read("api.js"), encoding="utf-8")
    notes = _read("notifications.js")
    for target in ("format", "api", "cache", "modal-loader", "prefs"):
        replacement = "'./api.mjs'" if target == "api" else f"'./stubs/{target}.mjs'"
        notes = notes.replace(f"'./{target}.js'", replacement)
    (tmp_path / "notifications.mjs").write_text(notes, encoding="utf-8")


def _prelude():
    return r"""
import assert from 'node:assert/strict';
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
  clear: () => store.clear(),
};
globalThis.window = globalThis;
globalThis.document = {
  addEventListener() {}, getElementById: () => null, querySelector: () => null,
  querySelectorAll: () => [], body: { classList: { add() {}, remove() {} } },
};
globalThis.__seen = null;
"""


def test_the_validate_request_carries_or_omits_the_exact_subscription_auth(tmp_path):
    _write_api_harness(tmp_path)
    _run_plain_node(tmp_path, _prelude() + r"""
const A = await import('./api.mjs');
const respond = (body) => ({
  status: 200, ok: true, json: async () => body,
  headers: { get: () => null },
});
globalThis.fetch = async (url, opts) => {
  globalThis.__seen = { url, opts };
  return respond({ valid: true });
};
assert.equal(await A.validatePushSubscription('c_round31', 'exact-auth'), 'valid');
assert.equal(globalThis.__seen.url,
  '/api/push/validate?client_id=c_round31');
assert.equal(globalThis.__seen.opts.headers['X-Push-Auth'], 'exact-auth',
  'validate omitted the subscription auth');

assert.equal(await A.validatePushSubscription('c_round31'), 'valid');
assert.ok(!('X-Push-Auth' in globalThis.__seen.opts.headers),
  'validate sent a push-auth header without a subscription');

// The history read shares the same header owner through `api()`, which strips
// the transport-only option before passing the request to fetch.
globalThis.fetch = async (url, opts) => {
  globalThis.__seen = { url, opts };
  return respond({ enabled: true, history: [] });
};
await A.api('/api/notifications?client_id=c_round31', { pushAuth: 'exact-auth' });
assert.equal(globalThis.__seen.opts.headers['X-Push-Auth'], 'exact-auth',
  'the notifications request omitted the subscription auth');
assert.ok(!('pushAuth' in globalThis.__seen.opts),
  'the push-auth option leaked into the fetch options');
await A.api('/api/notifications?client_id=c_round31', { pushAuth: '' });
assert.ok(!('X-Push-Auth' in globalThis.__seen.opts.headers),
  'the notifications request sent a push-auth header without a subscription');
console.log('push read headers ok');
""")


def test_refresh_history_reads_the_stored_subscription_auth(tmp_path):
    _write_notif_harness(tmp_path)
    _run_plain_node(tmp_path, _prelude() + r"""
localStorage.setItem('mw_client_id', 'c_round31');
localStorage.setItem('mw_notif_settings', JSON.stringify({ enabled: true }));
const S = await import('./state.js');
S.state._notifSettings.enabled = true;
// A 304 is a successful conditional answer, so api() stops before the UI
// rebuild; the request and its headers are still observable.
globalThis.fetch = async (url, opts) => {
  globalThis.__seen = { url, opts };
  return { status: 304 };
};
globalThis.window._pushSub = { toJSON: () => ({ keys: { auth: 'exact-auth' } }) };
const N = await import('./notifications.mjs');

N.refreshNotifHistory();
await new Promise((resolve) => setImmediate(resolve));
assert.match(globalThis.__seen.url, /^\/api\/notifications\?client_id=c_round31/);
assert.equal(globalThis.__seen.opts.headers['X-Push-Auth'], 'exact-auth',
  'refreshNotifHistory did not read the stored subscription auth');

globalThis.window._pushSub = null;
N.refreshNotifHistory();
await new Promise((resolve) => setImmediate(resolve));
assert.ok(!('X-Push-Auth' in globalThis.__seen.opts.headers),
  'refreshNotifHistory invented a push-auth proof without a subscription');
console.log('notification history auth ok');
""")


def test_both_validate_call_sites_pass_the_subscription_auth():
    notes = _read("notifications.js")
    assert notes.count("validatePushSubscription(_getClientId(), _pushAuthKey(sub))") == 2, (
        "both push validate call sites must pass the active subscription's auth"
    )
