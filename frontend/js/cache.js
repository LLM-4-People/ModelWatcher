// IndexedDB-backed cache layer for providers, config, metrics, and VAPID key.
import { logError, logWarn, logTag } from './utils.js';

const _DB_NAME = 'mw_cache';
const _DB_VERSION = 2;
const _STORE = 'items';
// A `blocked` upgrade never settles on its own (the browser waits for the other
// tab), and a missing `success` has the same effect. `init()` awaits cacheGet()
// in Phase 1, so both must become a bounded failure that falls back to network.
const _OPEN_TIMEOUT_MS = 5000;
let _db = null;
let _openPromise = null;
let _openSeq = 0;

function _open() {
  if (_db) return Promise.resolve(_db);
  if (_openPromise) return _openPromise;
  const seq = ++_openSeq;
  _openPromise = new Promise((resolve, reject) => {
    let settled = false;
    const finish = (fn, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      fn(value);
    };
    const timer = setTimeout(() => {
      finish(reject, new Error(`IndexedDB ${_DB_NAME} open timed out`));
    }, _OPEN_TIMEOUT_MS);
    let req;
    try {
      req = indexedDB.open(_DB_NAME, _DB_VERSION);
    } catch (e) {
      logError(logTag('Cache', '\u2190', 'Error', 'Open'), e);
      finish(reject, e);
      return;
    }
    req.onupgradeneeded = e => {
      const db = e.target.result;
      if (e.oldVersion < 2 && db.objectStoreNames.contains(_STORE)) {
        db.deleteObjectStore(_STORE);
      }
      if (!db.objectStoreNames.contains(_STORE)) {
        db.createObjectStore(_STORE, { keyPath: 'key' });
      }
    };
    req.onsuccess = e => {
      const db = e.target.result;
      // A later tab may need a version bump. Release this connection instead of
      // blocking it forever. The memoized `_openPromise` resolves with THIS
      // connection, so it must be cleared too: leaving it in place made every
      // later cache call reject for the tab's lifetime (no reopen was ever
      // attempted). The sequence bump keeps a newer attempt's slot intact.
      db.onversionchange = () => {
        db.close();
        if (_db === db) _db = null;
        if (_openSeq === seq) {
          _openSeq++;
          _openPromise = null;
        }
        logWarn(logTag('Cache', '\u2190', 'Close', 'VersionChange'));
      };
      _db = db;
      finish(resolve, db);
    };
    req.onerror = () => {
      finish(reject, req.error || new Error(`IndexedDB ${_DB_NAME} open failed`));
    };
    req.onblocked = () => {
      // An older tab holds the previous version. Settle now (callers fall back
      // to the network) and retry on the next call, when that tab may be gone.
      finish(reject, new Error(`IndexedDB ${_DB_NAME} upgrade blocked by another tab`));
    };
  }).catch(e => {
    // A rejected promise must not stay memoized: the blocking tab can close.
    // Only this attempt may clear the slot; a newer retry owns it now.
    if (_openSeq === seq) _openPromise = null;
    logWarn(logTag('Cache', '\u2190', 'Warn', 'Open'), e);
    throw e;
  });
  return _openPromise;
}

// `db.transaction()` throws when the connection is closing. Creating it inside
// an async function's `try` does not help: the throw happens inside the Promise
// executor, whose rejection the `return new Promise(...)` adopts, so the outer
// catch never sees it and the caller gets a rejection. Every executor body
// therefore constructs its transaction inside its own try and settles a cache
// miss / no-op instead.
export async function cacheGet(key) {
  let db;
  try { db = await _open(); }
  catch (e) { logError(logTag('Cache', '←', 'Error', 'Get'), e); return null; }
  return new Promise((resolve) => {
    let done = false;
    const settle = (value) => { if (!done) { done = true; resolve(value); } };
    try {
      const tx = db.transaction(_STORE, 'readonly');
      const req = tx.objectStore(_STORE).get(key);
      req.onsuccess = () => {
        const entry = req.result;
        if (!entry) return settle(null);
        if (entry.expires && Date.now() > entry.expires) {
          // Expiry cleanup is best effort. It must never decide the read: a
          // throwing delete used to leave this promise pending forever, which
          // hangs `init()`'s Phase 1 instead of producing a cache miss.
          try {
            const tx2 = db.transaction(_STORE, 'readwrite');
            tx2.objectStore(_STORE).delete(key);
            tx2.onabort = () => logWarn(logTag('Cache', '←', 'Warn', 'ExpiryDelete'), tx2.error);
          } catch (e) { logWarn(logTag('Cache', '←', 'Warn', 'ExpiryDelete'), e); }
          return settle(null);
        }
        settle(entry.data);
      };
      req.onerror = () => settle(null);
      tx.onabort = () => { logWarn(logTag('Cache', '←', 'Warn', 'GetAbort'), tx.error); settle(null); };
    } catch (e) {
      logError(logTag('Cache', '←', 'Error', 'Get'), e);
      settle(null);
    }
  });
}

export async function cacheSet(key, data, ttlSeconds = 300) {
  let db;
  try { db = await _open(); }
  catch (e) { logError(logTag('Cache', '←', 'Error', 'Set'), e); return; }
  return new Promise((resolve) => {
    let done = false;
    const settle = () => { if (!done) { done = true; resolve(); } };
    try {
      const tx = db.transaction(_STORE, 'readwrite');
      tx.objectStore(_STORE).put({
        key,
        data,
        expires: ttlSeconds > 0 ? Date.now() + ttlSeconds * 1000 : null,
      });
      tx.oncomplete = () => settle();
      tx.onerror = () => { logError(logTag('Cache', '←', 'Error', 'Set'), tx.error); settle(); };
      tx.onabort = () => { logWarn(logTag('Cache', '←', 'Warn', 'SetAbort'), tx.error); settle(); };
    } catch (e) {
      logError(logTag('Cache', '←', 'Error', 'Set'), e);
      settle();
    }
  });
}
