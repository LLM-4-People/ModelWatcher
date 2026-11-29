// WebSocket burst stress harness.
//
// Opens the dashboard, verifies the real /ws endpoint from the page origin,
// replays a deterministic burst of result + notification frames through the
// app's own onmessage handler, and measures long tasks, frame rate, DOM node
// growth, heap growth, and modal-open latency under load.
import { BASE_URL, RUN } from './lib/config.mjs';
import { parseFlags, printHelp, loadHarness } from './lib/cli.mjs';
import { Report } from './lib/report.mjs';

async function main() {
  let flags;
  try {
    flags = parseFlags(process.argv.slice(2), 'stress');
  } catch (error) {
    console.error(error.message);
    return 2;
  }
  if (flags.help) {
    printHelp('stress');
    return 0;
  }

  const report = new Report('stress-ui', {
    baseUrl: BASE_URL,
    argv: process.argv.slice(2),
  });
  // Imported after flag parsing so --help works before `npm run perf:install`.
  const {
    assertServerReachable,
    closeBrowser,
    closeContext,
    closePage,
    createContext,
    installInstrumentation,
    launchBrowser,
    openAppPage,
    waitForSettle,
  } = await loadHarness();
  const {
    prepareStressBurst,
    recordStressResults,
    runStressMeasurement,
  } = await import('./lib/stress.mjs');
  let browser = null;
  let context = null;
  let page = null;
  let teardownFailed = false;

  try {
    const server = await assertServerReachable(BASE_URL);
    const count = flags.quick
      ? RUN.stress.messagesQuick
      : RUN.stress.messagesFull;

    browser = await launchBrowser();
    context = await createContext(browser);
    await installInstrumentation(context, { notificationsEnabled: true });

    const opened = await openAppPage(context, BASE_URL);
    page = opened.page;
    await waitForSettle(page, RUN.stress.settleMs);
    const payload = await prepareStressBurst(page, server.models, {
      count,
      notificationEvery: RUN.stress.notificationEvery,
    });

    const measured = await runStressMeasurement(page, payload, {
      chunkSize: RUN.stress.chunkSize,
      chunkDelayMs: RUN.stress.chunkDelayMs,
      settleMs: RUN.stress.settleMs,
    });
    recordStressResults(report, measured, opened.errors);
    report.details.stress = {
      ...report.details.stress,
      quick: flags.quick,
      modelsUsed: payload.models,
    };
  } catch (error) {
    report.setError(error);
    console.error(`\nstress-ui: ${error.message}`);
    if (error.stack) console.error(error.stack);
  } finally {
    if (!(await closePage(page))) teardownFailed = true;
    const contextClosed = await closeContext(context);
    const browserClosed = await closeBrowser(browser);
    if (!contextClosed || !browserClosed) teardownFailed = true;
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
