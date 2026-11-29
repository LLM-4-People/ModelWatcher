// Cold-load + interaction performance harness.
//
// Measures: navigation timing, LCP/CLS, JS heap, request count/bytes, the real
// WebSocket handshake, and time to a visible modal chart canvas. Every budget is
// named in tests/lib/config.mjs. Writes a JSON artifact (and an optional HAR).
import path from 'node:path';
import {
  ARTIFACT_DIR,
  BASE_URL,
  BUDGETS,
  ENDPOINTS,
  RUN,
  TIMEOUTS,
} from './lib/config.mjs';
import { parseFlags, printHelp, loadHarness } from './lib/cli.mjs';
import { Report } from './lib/report.mjs';

function positive(values) {
  return values.filter((v) => typeof v === 'number' && Number.isFinite(v) && v > 0);
}

/**
 * A modal chart needs at least two benchmark rows. data_start_epoch alone is
 * not enough (it can be set by health checks or a single benchmark), so ask the
 * same history endpoint the modal uses.
 */
async function hasChartableHistory(fetchJson, modelKey) {
  if (!modelKey) return false;
  const url = new URL(ENDPOINTS.metrics, BASE_URL);
  url.searchParams.set('model', modelKey);
  url.searchParams.set('type', 'history');
  url.searchParams.set('limit', '2');
  url.searchParams.set('test_type', 'benchmark');
  const response = await fetchJson(url.href);
  return Array.isArray(response?.history) && response.history.length >= 2;
}

async function main() {
  let flags;
  try {
    flags = parseFlags(process.argv.slice(2), 'perf');
  } catch (error) {
    console.error(error.message);
    return 2;
  }
  if (flags.help) {
    printHelp('perf');
    return 0;
  }

  const report = new Report('perf', {
    baseUrl: BASE_URL,
    argv: process.argv.slice(2),
  });
  // Imported after flag parsing so --help works before `npm run perf:install`.
  const {
    assertServerReachable,
    closeBrowser,
    closeContext,
    closeModal,
    closePage,
    collectPageMetrics,
    createContext,
    fetchJson,
    installInstrumentation,
    launchBrowser,
    maxValue,
    measureModal,
    median,
    openAppPage,
    resolveFirstCardModelKey,
    waitForAppSocket,
    waitForSettle,
  } = await loadHarness();
  let browser = null;
  let context = null;
  let teardownFailed = false;
  const harPath = flags.har
    ? path.join(ARTIFACT_DIR, `perf-${report.stamp}.har`)
    : null;

  try {
    const server = await assertServerReachable(BASE_URL);
    const iterations = flags.quick
      ? RUN.perf.iterationsQuick
      : RUN.perf.iterationsFull;

    browser = await launchBrowser();
    context = await createContext(browser, { harPath });
    await installInstrumentation(context, { notificationsEnabled: false });

    const samples = [];
    for (let index = 0; index < iterations; index += 1) {
      const { page, errors } = await openAppPage(context, BASE_URL);
      try {
        await waitForSettle(page, RUN.perf.settleMs);
        const appSocket = await waitForAppSocket(page);
        const sample = await collectPageMetrics(page);
        if (appSocket) sample.wsOpenMs = appSocket.openMs;

        const cardModelKey = await resolveFirstCardModelKey(page, server.models);
        const expectChart = await hasChartableHistory(fetchJson, cardModelKey);
        const modal = await measureModal(page, {
          expectChart,
          chartTimeoutMs: RUN.perf.chartTimeoutMs,
          noChartSettleMs: RUN.perf.settleMs,
          modalTimeoutMs: TIMEOUTS.modalMs,
        });
        const modalClosed = await closeModal(page);
        samples.push({
          ...sample,
          modal,
          modalClosed,
          errors,
          cardModelKey,
          expectChart,
        });
      } finally {
        if (!(await closePage(page))) teardownFailed = true;
      }
    }

    if (!samples.length) {
      throw new Error('no page loads completed; cannot compute performance budgets');
    }
    const first = samples[0];
    const lcpValues = positive(samples.map((s) => s.lcpMs));
    const interactionSamples = samples.filter((s) => s.expectChart);
    const chartTimes = interactionSamples
      .map((s) => s.modal.chartMs)
      .filter((v) => typeof v === 'number' && Number.isFinite(v));
    const pageErrors = samples.reduce((sum, s) => sum + s.errors.pageErrors.length, 0);
    const consoleErrors = samples.reduce((sum, s) => sum + s.errors.consoleErrors.length, 0);

    report.add({
      id: 'iterations',
      label: 'measured loads',
      value: samples.length,
      unit: 'count',
    });
    report.add({
      id: 'ttfb_ms',
      label: 'TTFB (median)',
      value: median(samples.map((s) => s.ttfbMs)),
      budget: BUDGETS.navigation.ttfbMs,
    });
    report.add({
      id: 'dom_content_loaded_ms',
      label: 'DOMContentLoaded (median)',
      value: median(samples.map((s) => s.dclMs)),
      budget: BUDGETS.navigation.domContentLoadedMs,
    });
    report.add({
      id: 'load_ms',
      label: 'load event (median)',
      value: median(samples.map((s) => s.loadMs)),
      budget: BUDGETS.navigation.loadMs,
    });
    report.add({
      id: 'lcp_ms',
      label: 'LCP (median)',
      value: lcpValues.length ? median(lcpValues) : null,
      budget: BUDGETS.vitals.lcpMs,
      note: lcpValues.length ? '' : 'browser reported no largest-contentful-paint entry',
    });
    report.add({
      id: 'cls',
      label: 'CLS (worst load)',
      value: maxValue(samples.map((s) => s.cls)),
      unit: 'ratio',
      budget: BUDGETS.vitals.cls,
    });
    report.add({
      id: 'heap_after_load_mb',
      label: 'JS heap after load (max)',
      value: maxValue(samples.map((s) => s.heapMb)),
      unit: 'mb',
      budget: BUDGETS.memory.heapAfterLoadMb,
      required: false,
      note: 'performance.memory unavailable',
    });
    report.add({
      id: 'requests',
      label: 'requests (cold load)',
      value: first.requestCount,
      unit: 'count',
      budget: BUDGETS.resources.requestCount,
    });
    report.add({
      id: 'transferred_bytes',
      label: 'transferred (cold load)',
      value: first.transferredBytes,
      unit: 'bytes',
      budget: BUDGETS.resources.transferredBytes,
    });
    report.add({
      id: 'ws_open_ms',
      label: 'WebSocket handshake',
      value: first.wsOpenMs,
      budget: BUDGETS.realtime.wsOpenMs,
    });
    report.add({
      id: 'modal_open_ms',
      label: 'modal open (max)',
      value: maxValue(samples.map((s) => s.modal.modalMs)),
      budget: BUDGETS.interaction.modalOpenMs,
      note: first.modal.error || '',
    });
    report.add({
      id: 'modal_chart_ms',
      label: 'modal chart paint (max)',
      value: chartTimes.length ? Math.max(...chartTimes) : null,
      budget: BUDGETS.interaction.modalChartMs,
      required: interactionSamples.length > 0,
      note: interactionSamples.length === 0
        ? 'first card has no benchmark history; chart measurement skipped'
        : (chartTimes.length ? '' : 'chart canvas never became visible'),
    });
    report.add({
      id: 'page_errors',
      label: 'page errors',
      value: pageErrors,
      unit: 'count',
      budget: BUDGETS.quality.pageErrors,
    });
    report.add({
      id: 'console_errors',
      label: 'console errors',
      value: consoleErrors,
      unit: 'count',
      note: first.errors.consoleErrors.slice(0, 2).join(' | ').slice(0, 240),
    });

    const skippedModals = samples.filter((s) => !s.modalClosed).length;
    if (skippedModals) {
      report.note(`${skippedModals}/${samples.length} modal(s) did not close within 3 s`);
    }
    if (first.initErrors.length) {
      report.note(`instrumentation: ${first.initErrors.join('; ')}`);
    }
    if (consoleErrors) {
      report.note(`console errors: ${first.errors.consoleErrors.slice(0, 3).join(' | ').slice(0, 300)}`);
    }
    if (samples.some((s) => s.cardModelKey == null)) {
      report.note('could not map the first card slug back to a /api/providers model id');
    }

    report.details.perf = {
      quick: flags.quick,
      iterations: samples.length,
      modelCount: server.models.length,
      cardModelKey: first.cardModelKey,
      expectChart: first.expectChart,
      harPath: harPath && context ? harPath : null,
      samples,
    };
  } catch (error) {
    report.setError(error);
    console.error(`\nperf-test: ${error.message}`);
    if (error.stack) console.error(error.stack);
  } finally {
    const contextClosed = await closeContext(context);
    const browserClosed = await closeBrowser(browser);
    if (!contextClosed || !browserClosed) teardownFailed = true;
    if (harPath) {
      report.note(
        contextClosed
          ? `HAR: ${harPath}`
          : `HAR may be incomplete: ${harPath}`,
      );
      report.note('HAR recording is enabled; network timings include recording overhead');
    }
  }

  const code = report.finish();
  return code || (teardownFailed ? 1 : 0);
}

main()
  .then((code) => { process.exitCode = code; })
  .catch((error) => {
    console.error(error?.stack || String(error));
    process.exitCode = 1;
  });
