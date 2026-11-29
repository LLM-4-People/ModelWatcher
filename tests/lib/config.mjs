// Single source of truth for the browser harnesses: target URL, DOM contract,
// API endpoints, iteration counts, timeouts, and every pass/fail budget.
//
// All three entry points import this module. Budgets are intentionally named
// constants - the entry points never invent thresholds of their own.
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const LIB_DIR = path.dirname(fileURLToPath(import.meta.url));
const TESTS_DIR = path.dirname(LIB_DIR);
export const ARTIFACT_DIR = path.join(TESTS_DIR, '.artifacts');

const DEFAULT_BASE_URL = 'http://127.0.0.1:8080';
const PRODUCTION_HOSTS = new Set(['stats.ai4fun.dev']);

/**
 * Validate and normalize MW_TEST_URL.
 *
 * The app serves its API and assets from the origin root, so a path prefix is
 * rejected instead of silently producing broken endpoint URLs.
 */
export function normalizeBaseUrl(raw) {
  let url;
  try {
    url = new URL(raw);
  } catch {
    throw new Error(`MW_TEST_URL is not a valid URL: ${raw}`);
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error(`MW_TEST_URL must use http or https, got: ${raw}`);
  }
  if (PRODUCTION_HOSTS.has(url.hostname.replace(/\.$/, ''))) {
    throw new Error(
      `Refusing to run against production (${url.origin}). ` +
      'Set MW_TEST_URL to a local or staging instance.',
    );
  }
  if (url.pathname !== '/' || url.search || url.hash) {
    throw new Error(
      `MW_TEST_URL must be an origin without a path, query, or hash, got: ${raw}`,
    );
  }
  return url.origin;
}

export const BASE_URL = normalizeBaseUrl(process.env.MW_TEST_URL || DEFAULT_BASE_URL);

// ── HTTP + WebSocket contract (backend/main.py, backend/websocket.py) ──────
export const ENDPOINTS = Object.freeze({
  index: '/',
  health: '/health',
  providers: '/api/providers',
  config: '/api/config',
  metrics: '/api/metrics',
  modelInfo: '/api/model-info',
  notifications: '/api/notifications',
  deployVersion: '/api/deploy-version',
  websocket: '/ws',
});

// ── DOM contract (frontend/js/dom.js, frontend/js/modal.js, index.html) ────
export const SELECTORS = Object.freeze({
  modelCard: '[data-model-key]',
  modal: '#modal',
  modalClose: '#modal-close',
  modalChart: '#modal-chart',
  modalChartPlaceholder: '#chart-ph-modal-chart',
  toastContainer: '#toast-container',
});

/**
 * Mirror of frontend/js/utils.js slug() - the card id/data-model-key is the
 * slugged model key, not the raw model key. Kept here as the one Node-side
 * owner of that mapping.
 */
export function slugModelKey(modelKey) {
  return String(modelKey).replace(/[^a-zA-Z0-9_-]/g, '_');
}

// ── Run shapes ──────────────────────────────────────────────────────────────
export const SEED = 0x5eed1234;

// Budgets are calibrated for a warm same-host FastAPI instance with an empty
// browser cache. Tight enough to catch regressions, loose enough for CI noise.
//   - TTFB/DCL/load: cold navigation of a JS-heavy dashboard on localhost.
//   - Web vitals: Google "good" LCP (2.5s) and CLS (0.1) thresholds.
//   - Heap/requests/bytes: catches accidental megabyte-scale payloads.
//   - modalOpenMs 300: the interaction budget explicitly required for stress.
//   - modalChartMs 3000: cold Chart.js vendor load + one bucketed history fetch.
//   - Long tasks: one 300ms task is already visible jank; 1.5s total over a
//     burst is the point where the page stops feeling live.
//   - 24 fps: below this a burst reads as stutter, not animation.
//   - DOM growth 500 nodes: toasts are capped at 4; unbounded nodes mean a leak.
export const BUDGETS = Object.freeze({
  navigation: Object.freeze({
    ttfbMs: 800,
    domContentLoadedMs: 2500,
    loadMs: 4000,
  }),
  vitals: Object.freeze({
    lcpMs: 2500,
    cls: 0.1,
  }),
  resources: Object.freeze({
    requestCount: 120,
    transferredBytes: 8 * 1024 * 1024,
  }),
  memory: Object.freeze({
    heapAfterLoadMb: 96,
  }),
  quality: Object.freeze({
    pageErrors: 0,
  }),
  realtime: Object.freeze({
    wsOpenMs: 2000,
  }),
  interaction: Object.freeze({
    modalOpenMs: 300,
    modalChartMs: 3000,
  }),
  stress: Object.freeze({
    longTaskMaxMs: 300,
    longTaskTotalMs: 1500,
    minFps: 24,
    domNodeGrowth: 500,
    heapGrowthMb: 48,
    requiredToasts: 1,
  }),
});

export const RUN = Object.freeze({
  perf: Object.freeze({
    iterationsFull: 3,
    iterationsQuick: 1,
    settleMs: 600,
    // A chart that is still not painted after the budget plus this grace is a
    // failure, not a "no data" skip.
    chartTimeoutMs: BUDGETS.interaction.modalChartMs + 2000,
  }),
  stress: Object.freeze({
    messagesFull: 240,
    messagesQuick: 120,
    chunkSize: 8,
    chunkDelayMs: 16,
    notificationEvery: 6,
    modelsToUse: 3,
    settleMs: 800,
    modalSettleMs: 250,
  }),
  profile: Object.freeze({
    samplingIntervalUs: 200,
    topFunctions: 15,
    topHeapEntries: 12,
    // Full heap snapshots can be tens of MB. Above this they are summarized but
    // not persisted, keeping artifacts bounded.
    heapSnapshotMaxBytes: 256 * 1024 * 1024,
  }),
});

export const TIMEOUTS = Object.freeze({
  serverMs: 5000,
  browserLaunchMs: 30000,
  pageMs: 20000,
  readyMs: 15000,
  socketMs: 10000,
  burstMs: 60000,
  modalMs: 8000,
  heapSnapshotMs: 120000,
  closeMs: 15000,
});

export const VIEWPORT = Object.freeze({ width: 1440, height: 900 });

// ── CLI contract (package.json scripts) ─────────────────────────────────────
export const SCRIPTS = Object.freeze({
  perf: Object.freeze({
    name: 'perf-test',
    usage: 'node tests/perf-test.mjs [--quick] [--har]',
    summary: 'Cold-load, web-vitals, network, WebSocket, and modal-open performance budgets.',
    flags: Object.freeze([
      Object.freeze({
        flag: '--quick',
        description: `Run ${RUN.perf.iterationsQuick} page load instead of ${RUN.perf.iterationsFull}.`,
      }),
      Object.freeze({
        flag: '--har',
        description: 'Record HTTP traffic as a HAR file in tests/.artifacts/.',
      }),
    ]),
  }),
  stress: Object.freeze({
    name: 'stress-ui',
    usage: 'node tests/stress-ui.mjs [--quick]',
    summary: 'Replay a synthetic WebSocket burst through the real handlers and measure UI responsiveness.',
    flags: Object.freeze([
      Object.freeze({
        flag: '--quick',
        description: `Send ${RUN.stress.messagesQuick} messages instead of ${RUN.stress.messagesFull}.`,
      }),
    ]),
  }),
  profile: Object.freeze({
    name: 'stress-profile',
    usage: 'node tests/stress-profile.mjs [--quick]',
    summary: 'Same WebSocket burst plus a CPU profile and heap snapshot summary.',
    flags: Object.freeze([
      Object.freeze({
        flag: '--quick',
        description: `Send ${RUN.stress.messagesQuick} messages instead of ${RUN.stress.messagesFull}.`,
      }),
    ]),
  }),
});
