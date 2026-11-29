// Profiling variant of the stress harness.
//
// Runs the same deterministic WS burst, wrapped in a Chrome DevTools Protocol
// CPU profile, then captures a heap snapshot summary. Raw profile + heap files
// and the JSON artifact all land in tests/.artifacts/.
import { BASE_URL, RUN, TIMEOUTS } from './lib/config.mjs';
import { parseFlags, printHelp, loadHarness } from './lib/cli.mjs';
import { Report } from './lib/report.mjs';

async function main() {
  let flags;
  try {
    flags = parseFlags(process.argv.slice(2), 'profile');
  } catch (error) {
    console.error(error.message);
    return 2;
  }
  if (flags.help) {
    printHelp('profile');
    return 0;
  }

  const report = new Report('stress-profile', {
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
    withTimeout,
  } = await loadHarness();
  const {
    prepareStressBurst,
    recordStressResults,
    runStressMeasurement,
  } = await import('./lib/stress.mjs');
  const {
    captureHeapSnapshot,
    printProfileSummary,
    startCpuProfile,
    stopCpuProfile,
    summarizeCpuProfile,
    summarizeHeapSnapshot,
    writeCpuProfile,
    writeHeapSnapshot,
  } = await import('./lib/profile.mjs');
  let browser = null;
  let context = null;
  let page = null;
  let session = null;
  let profileStarted = false;
  let profileStopped = false;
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

    session = await withTimeout(
      context.newCDPSession(page),
      TIMEOUTS.closeMs,
      'CDP session',
    );
    await withTimeout(
      startCpuProfile(session, RUN.profile.samplingIntervalUs),
      TIMEOUTS.closeMs,
      'Profiler.start',
    );
    profileStarted = true;

    const measured = await runStressMeasurement(page, payload, {
      chunkSize: RUN.stress.chunkSize,
      chunkDelayMs: RUN.stress.chunkDelayMs,
      settleMs: RUN.stress.settleMs,
    });

    const profile = await withTimeout(
      stopCpuProfile(session),
      TIMEOUTS.closeMs,
      'Profiler.stop',
    );
    profileStopped = true;
    const cpu = summarizeCpuProfile(profile, RUN.profile.topFunctions);
    const cpuFile = writeCpuProfile(report, profile);

    const heapCapture = await withTimeout(
      captureHeapSnapshot(session, RUN.profile.heapSnapshotMaxBytes),
      TIMEOUTS.heapSnapshotMs,
      'HeapProfiler.takeHeapSnapshot',
    );
    const heap = heapCapture.text
      ? summarizeHeapSnapshot(heapCapture.text, RUN.profile.topHeapEntries)
      : null;
    const heapFile = heapCapture.text
      ? writeHeapSnapshot(report, heapCapture.text)
      : null;
    if (heapCapture.skippedReason) report.note(heapCapture.skippedReason);

    recordStressResults(report, measured, opened.errors);
    report.details.stress = {
      ...report.details.stress,
      quick: flags.quick,
      modelsUsed: payload.models,
    };

    report.add({
      id: 'cpu_profile_samples',
      label: 'CPU samples',
      value: cpu.sampleCount,
      unit: 'count',
    });
    report.add({
      id: 'cpu_profile_ms',
      label: 'CPU profile window',
      value: cpu.durationMs,
    });
    report.add({
      id: 'heap_snapshot_nodes',
      label: 'heap nodes',
      value: heap ? heap.nodeCount : null,
      unit: 'count',
      required: false,
    });
    report.add({
      id: 'heap_snapshot_mb',
      label: 'heap shallow',
      value: heap ? heap.totalShallowBytes / (1024 * 1024) : null,
      unit: 'mb',
      required: false,
    });

    report.details.profile = {
      quick: flags.quick,
      cpuFile,
      heapFile,
      heapBytes: heapCapture.bytes,
      heapSkippedReason: heapCapture.skippedReason,
      cpu,
      heap,
    };

    printProfileSummary(cpu, heap);
  } catch (error) {
    report.setError(error);
    console.error(`\nstress-profile: ${error.message}`);
    if (error.stack) console.error(error.stack);
  } finally {
    if (session && profileStarted && !profileStopped) {
      try {
        await withTimeout(stopCpuProfile(session), TIMEOUTS.closeMs, 'Profiler.stop (cleanup)');
      } catch (error) {
        teardownFailed = true;
        console.error(`Profiler.stop cleanup failed: ${error.message}`);
      }
    }
    if (page) {
      if (!(await closePage(page))) teardownFailed = true;
    }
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
