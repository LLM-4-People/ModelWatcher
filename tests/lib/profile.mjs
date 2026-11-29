// CPU-profile and heap-snapshot parsing for stress-profile. Pure functions so
// the heavy Chrome payloads never leak into the harness logic.

export async function startCpuProfile(session, samplingIntervalUs) {
  await session.send('Profiler.enable');
  await session.send('Profiler.setSamplingInterval', { interval: samplingIntervalUs });
  await session.send('Profiler.start');
}

export async function stopCpuProfile(session) {
  const { profile } = await session.send('Profiler.stop');
  await session.send('Profiler.disable');
  return profile;
}

function locationLabel(url, lineNumber) {
  if (!url) return '';
  const oneLine = url.replace(/^https?:\/\/[^/]+/, '');
  const line = Number.isFinite(lineNumber) ? lineNumber + 1 : null;
  return line ? `${oneLine}:${line}` : oneLine;
}

const PSEUDO_FRAMES = new Set(['(idle)', '(program)', '(root)']);

/**
 * Chrome CPU profiles store samples (node ids) and timeDeltas (microseconds,
 * delta since the previous sample). Aggregate the delta onto the sampled node
 * to get self time, then group by function+location. Runtime pseudo-frames are
 * reported separately instead of crowding out real functions.
 */
export function summarizeCpuProfile(profile, topN) {
  const nodes = profile?.nodes || [];
  const samples = profile?.samples || [];
  const timeDeltas = profile?.timeDeltas || [];
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const selfUs = new Map();
  let totalUs = 0;

  for (let i = 0; i < samples.length; i += 1) {
    const delta = Number(timeDeltas[i]) || 0;
    if (delta <= 0) continue;
    const node = byId.get(samples[i]);
    if (!node) continue;
    const frame = node.callFrame || {};
    const key = [
      frame.functionName || '(anonymous)',
      frame.url || '',
      Number.isFinite(frame.lineNumber) ? frame.lineNumber : '',
    ].join('\u0000');
    selfUs.set(key, (selfUs.get(key) || 0) + delta);
    totalUs += delta;
  }

  const entries = [...selfUs.entries()].map(([key, us]) => {
    const [functionName, url, line] = key.split('\u0000');
    return {
      functionName,
      url,
      line: line === '' ? null : Number(line),
      selfMs: us / 1000,
      share: totalUs > 0 ? us / totalUs : 0,
    };
  });
  const runtime = entries.filter((entry) => PSEUDO_FRAMES.has(entry.functionName));
  const runtimeMs = runtime.reduce((sum, entry) => sum + entry.selfMs, 0);
  const top = entries
    .filter((entry) => !PSEUDO_FRAMES.has(entry.functionName))
    .sort((a, b) => b.selfMs - a.selfMs)
    .slice(0, topN);

  const startedAt = Number(profile?.startTime);
  const endedAt = Number(profile?.endTime);
  return {
    sampleCount: samples.length,
    nodeCount: nodes.length,
    durationMs: Number.isFinite(startedAt) && Number.isFinite(endedAt)
      ? (endedAt - startedAt) / 1000
      : null,
    totalSelfMs: totalUs / 1000,
    runtimeMs,
    runtimeShare: totalUs > 0 ? runtimeMs / (totalUs / 1000) : 0,
    top,
  };
}

export async function captureHeapSnapshot(session, maxBytes) {
  const chunks = [];
  let bytes = 0;
  const onChunk = (event) => {
    chunks.push(event.chunk);
    bytes += Buffer.byteLength(event.chunk, 'utf8');
  };

  await session.send('HeapProfiler.enable');
  await session.send('HeapProfiler.collectGarbage');
  session.on('HeapProfiler.addHeapSnapshotChunk', onChunk);
  try {
    await session.send('HeapProfiler.takeHeapSnapshot', {
      reportProgress: false,
      captureNumericValue: false,
      exposeInternals: false,
    });
  } finally {
    session.off('HeapProfiler.addHeapSnapshotChunk', onChunk);
    try {
      await session.send('HeapProfiler.disable');
    } catch (error) {
      console.error(`HeapProfiler.disable failed: ${error.message}`);
    }
  }

  const text = chunks.join('');
  return {
    bytes,
    // Keep the raw snapshot only when it fits the artifact budget; the summary
    // below still tells the operator what the heap looked like.
    text: bytes <= maxBytes ? text : null,
    skippedReason: bytes > maxBytes
      ? `heap snapshot is ${(bytes / (1024 * 1024)).toFixed(1)} MB, above the ` +
        `${(maxBytes / (1024 * 1024)).toFixed(0)} MB artifact cap`
      : null,
  };
}

/** Summarize the V8 .heapsnapshot JSON: counts, total shallow size, top names. */
export function summarizeHeapSnapshot(text, topN) {
  const snapshot = JSON.parse(text);
  const meta = snapshot?.snapshot?.meta || {};
  const nodeFields = meta.node_fields || [];
  const edgeFields = meta.edge_fields || [];
  const nodeTypes = meta.node_types?.[nodeFields.indexOf('type')] || [];
  const nameOffset = nodeFields.indexOf('name');
  const sizeOffset = nodeFields.indexOf('self_size');
  const typeOffset = nodeFields.indexOf('type');
  const stride = nodeFields.length || 1;
  const strings = snapshot.strings || [];
  const nodes = snapshot.nodes || [];
  const nodeCount = snapshot?.snapshot?.node_count
    ?? Math.floor(nodes.length / stride);
  const edgeCount = snapshot?.snapshot?.edge_count
    ?? Math.floor((snapshot?.edges || []).length / (edgeFields.length || 1));

  const byName = new Map();
  const byType = new Map();
  let totalShallowBytes = 0;

  for (let i = 0; i + stride <= nodes.length; i += stride) {
    const name = strings[nodes[i + nameOffset]] || '(anonymous)';
    const size = nodes[i + sizeOffset] || 0;
    const type = nodeTypes[nodes[i + typeOffset]] || 'unknown';
    totalShallowBytes += size;

    const entry = byName.get(name) || { name, type, nodes: 0, shallowBytes: 0 };
    entry.nodes += 1;
    entry.shallowBytes += size;
    byName.set(name, entry);
    byType.set(type, (byType.get(type) || 0) + 1);
  }

  const top = [...byName.values()]
    .sort((a, b) => b.shallowBytes - a.shallowBytes)
    .slice(0, topN)
    .map((entry) => ({
      ...entry,
      share: totalShallowBytes > 0 ? entry.shallowBytes / totalShallowBytes : 0,
    }));

  return {
    nodeCount,
    edgeCount,
    totalShallowBytes,
    typeCounts: Object.fromEntries(
      [...byType.entries()].sort((a, b) => b[1] - a[1]),
    ),
    top,
  };
}

function formatSize(bytes) {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${(bytes / 1024).toFixed(1)} KB`;
}

function padTable(headers, rows) {
  const widths = headers.map((header, index) =>
    Math.max(header.length, ...rows.map((row) => row[index].length)),
  );
  const line = (cells) =>
    cells.map((cell, index) => cell.padEnd(widths[index])).join('  ').trimEnd();
  return [line(headers), widths.map((w) => '-'.repeat(w)).join('  '), ...rows.map(line)];
}

export function printProfileSummary(cpu, heap) {
  console.log('\nCPU PROFILE (self time)');
  console.log(
    `samples: ${cpu.sampleCount}   duration: ${cpu.durationMs == null ? 'n/a' : `${cpu.durationMs.toFixed(0)} ms`}` +
    `   runtime: ${cpu.runtimeMs.toFixed(1)} ms (${(cpu.runtimeShare * 100).toFixed(1)}%)`,
  );
  const cpuRows = cpu.top.map((entry) => [
    entry.functionName.slice(0, 46),
    `${entry.selfMs.toFixed(1)} ms`,
    `${(entry.share * 100).toFixed(1)}%`,
    locationLabel(entry.url, entry.line).slice(0, 70),
  ]);
  console.log(padTable(['FUNCTION', 'SELF', 'SHARE', 'LOCATION'], cpuRows).join('\n'));

  if (!heap) {
    console.log('\nHEAP SNAPSHOT\nnot captured');
    return;
  }
  console.log('\nHEAP SNAPSHOT');
  console.log(`nodes: ${heap.nodeCount}   edges: ${heap.edgeCount}   shallow: ${formatSize(heap.totalShallowBytes)}`);
  const heapRows = heap.top.map((entry) => [
    entry.name.slice(0, 46),
    entry.type,
    `${entry.nodes}`,
    formatSize(entry.shallowBytes),
    `${(entry.share * 100).toFixed(1)}%`,
  ]);
  console.log(padTable(['CONSTRUCTOR', 'TYPE', 'NODES', 'SHALLOW', 'SHARE'], heapRows).join('\n'));
}

export function writeCpuProfile(report, profile) {
  return report.writeSidecar('cpu-profile.json', profile);
}

export function writeHeapSnapshot(report, text) {
  return report.writeSidecar('heap.heapsnapshot', text);
}
