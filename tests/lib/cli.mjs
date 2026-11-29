// Tiny shared CLI parser. Flag metadata lives in config.mjs so usage text and
// accepted flags have one owner.
import { BASE_URL, ARTIFACT_DIR, SCRIPTS } from './config.mjs';

class UsageError extends Error {}

function knownFlags(scriptKey) {
  const spec = SCRIPTS[scriptKey];
  if (!spec) throw new UsageError(`Unknown script key: ${scriptKey}`);
  return new Set(spec.flags.map((f) => f.flag));
}

function helpText(scriptKey) {
  const spec = SCRIPTS[scriptKey];
  if (!spec) throw new UsageError(`Unknown script key: ${scriptKey}`);
  const lines = [
    `Usage: ${spec.usage}`,
    '',
    spec.summary,
    '',
    'Options:',
    '  -h, --help   Show this help and exit.',
    ...spec.flags.map((f) => `  ${f.flag.padEnd(12)} ${f.description}`),
    '',
    'Environment:',
    `  MW_TEST_URL  Base URL to test (default ${BASE_URL}).`,
    '               The production host stats.ai4fun.dev is refused.',
    '',
    `Artifacts: ${ARTIFACT_DIR}`,
    '',
    'Requires: npm run perf:install (Playwright + Chromium), and a running app.',
  ];
  return lines.join('\n');
}

export function printHelp(scriptKey) {
  console.log(helpText(scriptKey));
}

/**
 * Load the Playwright-backed harness with an actionable error when browser
 * deps are missing. Kept in cli so --help stays dependency-free.
 */
export async function loadHarness() {
  try {
    return await import('./harness.mjs');
  } catch (error) {
    if (error?.code === 'ERR_MODULE_NOT_FOUND' && String(error.message).includes('playwright')) {
      throw new Error(
        'Playwright is not installed. Run `npm run perf:install` ' +
        '(installs dependencies and the Chromium browser), then retry.',
      );
    }
    throw error;
  }
}

/**
 * Parse argv for one script. Returns { help, quick, har } with booleans.
 * Unknown flags are usage errors - never silently ignored.
 */
export function parseFlags(argv, scriptKey) {
  const known = knownFlags(scriptKey);
  const flags = { help: false, quick: false, har: false };
  for (const arg of argv) {
    if (arg === '--help' || arg === '-h') {
      flags.help = true;
      continue;
    }
    if (!known.has(arg)) {
      const kind = arg.startsWith('-') ? 'flag' : 'argument';
      throw new UsageError(`Unknown ${kind} "${arg}" for ${SCRIPTS[scriptKey].name}.\n\n${helpText(scriptKey)}`);
    }
    flags[arg.slice(2)] = true;
  }
  return flags;
}
