// Deterministic synthetic WebSocket messages that match the server contract:
//   result      -> backend/scheduler.py _broadcast_result()
//   notification-> backend/notifications.py _record_in_app_history()
// Shapes were read from the backend, not guessed. Timestamps are derived from a
// fixed epoch so no assertion depends on the wall clock.
import { SEED } from './config.mjs';

const BASE_EPOCH_S = 1735689600; // 2025-01-01T00:00:00Z, fixed
const NOTIFICATION_CYCLE = ['offline', 'recovered_offline', 'degraded_critical', 'degraded_tps'];

function createRng(seed) {
  let state = seed >>> 0;
  return () => {
    state = (state * 1664525 + 1013904223) >>> 0;
    return state / 4294967296;
  };
}

function round(value, decimals) {
  const factor = 10 ** decimals;
  return Math.round(value * factor) / factor;
}

function isoAt(index) {
  return new Date((BASE_EPOCH_S + index * 30) * 1000).toISOString();
}

function splitModelKey(modelKey) {
  const idx = String(modelKey).indexOf('::');
  if (idx < 0) return { provider: String(modelKey), model: String(modelKey) };
  return {
    provider: String(modelKey).slice(0, idx),
    model: String(modelKey).slice(idx + 2),
  };
}

function baseRecord(index, rng) {
  const ts = BASE_EPOCH_S + index * 30;
  const completion = Math.round(700 + rng() * 500);
  const tps = round(35 + rng() * 85, 1);
  const ttft = round(180 + rng() * 900, 1);
  return {
    ts_epoch: ts,
    timestamp: isoAt(index),
    test_type: 'benchmark',
    success: true,
    available: true,
    error: null,
    error_trace: null,
    ttft_ms: ttft,
    tps,
    tpot_ms: round(1000 / tps, 2),
    total_latency_ms: round(ttft + (completion / tps) * 1000, 1),
    token_count: completion,
    completion_tokens: completion,
    reasoning_tokens: 0,
    chunk_token_ratio: round(1 + rng() * 2, 2),
    chunk_token_cv: 0.12,
    chunk_token_max: 3,
    finish_reason: 'length',
    stall_count: rng() > 0.6 ? 1 : 0,
    hiccup_count: 0,
    raw_max_itl_ms: round(40 + rng() * 120, 1),
    raw_median_itl_ms: round(12 + rng() * 18, 1),
    raw_avg_itl_ms: round(14 + rng() * 20, 1),
    raw_p99_itl_ms: round(45 + rng() * 90, 1),
    effective_median_itl_ms: round(10 + rng() * 12, 1),
    effective_avg_itl_ms: round(12 + rng() * 14, 1),
    effective_p99_itl_ms: round(40 + rng() * 70, 1),
    effective_itl_tail_ratio: round(1.5 + rng() * 2.5, 2),
    effective_itl_tail_ratio_estimated: false,
    network_rtt_ms: round(4 + rng() * 10, 1),
    network_jitter_ms: round(2 + rng() * 8, 1),
    burst_arrivals: 1,
    burst_arrival_pct: round(rng() * 6, 1),
    shrinkage_factor: 0.98,
    thinking_duration_ms: 0,
    itl_reliable: true,
    degraded: false,
    degraded_reason: null,
    request_id: `harness-${index}`,
    consistency_score: round(70 + rng() * 28, 1),
    speed_score: round(65 + rng() * 32, 1),
    stall_first_pct: null,
    stall_last_pct: null,
    stall_clusters: 0,
    stall_ratio: 0,
  };
}

function resultMessage(modelKey, index, rng) {
  const record = baseRecord(index, rng);
  const isRetry = index > 0 && index % 17 === 0;
  const isFailure = !isRetry && index > 0 && index % 23 === 0;
  const isDegraded = !isFailure && (isRetry || (index > 0 && index % 11 === 0));

  let status = 'online';
  if (isFailure) {
    status = 'error';
    Object.assign(record, {
      success: false,
      available: false,
      error: 'Harness simulated upstream timeout',
      ttft_ms: null,
      tps: null,
      tpot_ms: null,
      total_latency_ms: null,
      token_count: 0,
      completion_tokens: 0,
      stall_count: null,
      raw_p99_itl_ms: null,
      effective_itl_tail_ratio: null,
      itl_reliable: null,
      degraded: false,
      degraded_reason: null,
      consistency_score: null,
      speed_score: null,
    });
  } else if (isDegraded) {
    status = 'degraded';
    Object.assign(record, {
      degraded: true,
      degraded_reason: isRetry ? 'test_retry' : 'critical_tier',
      critical_metrics: isRetry ? ['tps'] : ['tps', 'stall_count'],
      tps: isRetry ? record.tps : 8.4,
      stall_count: isRetry ? record.stall_count : 12,
      raw_p99_itl_ms: isRetry ? record.raw_p99_itl_ms : 640,
      itl_reliable: false,
    });
  }
  if (isRetry) {
    record.retry_attempt = 1;
    record.retry_total = 3;
    record.retry_count = 3;
  }

  const message = {
    type: 'result',
    model: modelKey,
    record,
    uptime_pct: round(96 + rng() * 4, 1),
    test_type: 'benchmark',
    status,
    scores: {
      consistency: record.consistency_score,
      speed: record.speed_score,
      reliability: round(90 + rng() * 10, 1),
    },
    trends: {},
  };
  if (status === 'degraded') message.degraded_source = 'benchmark';
  return message;
}

function notificationMessage(modelKey, index, rng) {
  const kind = NOTIFICATION_CYCLE[(Math.floor(index / 6) - 1) % NOTIFICATION_CYCLE.length];
  const { provider, model } = splitModelKey(modelKey);
  const ts = BASE_EPOCH_S + index * 30;
  const id = `harness-notif-${index}`;
  const timestamp = isoAt(index);
  const title = (suffix) => `${provider} - ${model} - ${suffix}`;
  const transition = (from, to) => `Before: ${from} -> Current: ${to}`;

  const base = {
    id,
    timestamp,
    model_key: modelKey,
    message: title('Update'),
    body: 'Harness notification',
  };

  if (kind === 'offline') {
    return {
      type: 'notification',
      notification: {
        ...base,
        event_type: 'offline',
        message: title('Offline'),
        body: `${transition('Online', 'Offline')}. Harness simulated upstream timeout`,
        prev_status: 'online',
        new_status: 'error',
        error: 'Harness simulated upstream timeout',
      },
    };
  }

  if (kind === 'recovered_offline') {
    return {
      type: 'notification',
      notification: {
        ...base,
        event_type: 'recovered_offline',
        message: title('Recovered'),
        body: transition('Offline (12m)', 'Online'),
        prev_status: 'error',
        new_status: 'online',
        degraded_since: BASE_EPOCH_S - 3600,
      },
    };
  }

  if (kind === 'degraded_critical') {
    return {
      type: 'notification',
      notification: {
        ...base,
        event_type: 'degraded',
        message: title('Degraded'),
        body: `${transition('Online', 'Degraded')}. Critical metrics: TPS: 8.4 t/s, Stalls: 12`,
        prev_status: 'online',
        new_status: 'degraded',
        degraded_reason: 'critical_tier',
        critical_metrics: ['tps', 'stall_count'],
        metric_values: { tps: 8.4, stall_count: 12 },
      },
    };
  }

  const currentValue = round(7 + rng() * 6, 1);
  return {
    type: 'notification',
    notification: {
      ...base,
      event_type: 'degraded_tps',
      message: title('TPS Degraded'),
      body: `Before: 88.2 t/s (Good) -> Current: ${currentValue} t/s (Bad)`,
      current_tier: 3,
      prev_tier: 1,
      current_value: currentValue,
      prev_value: 88.2,
      threshold: 30,
      degraded_tier: 2,
    },
  };
}

/**
 * Build a fixed-size burst of serialized WS frames. Result frames dominate;
 * every `notificationEvery`-th frame is a notification.
 */
export function buildStressBurst({ models, count, notificationEvery, seed = SEED }) {
  if (!Array.isArray(models) || models.length === 0) {
    throw new Error('buildStressBurst requires at least one model key');
  }
  if (!Number.isInteger(count) || count <= 0) {
    throw new Error(`buildStressBurst count must be a positive integer, got ${count}`);
  }
  const rng = createRng(seed);
  const payloads = [];
  let results = 0;
  let notifications = 0;

  for (let i = 0; i < count; i += 1) {
    const modelKey = models[i % models.length];
    if (notificationEvery > 0 && i > 0 && i % notificationEvery === 0) {
      payloads.push(JSON.stringify(notificationMessage(modelKey, i, rng)));
      notifications += 1;
    } else {
      payloads.push(JSON.stringify(resultMessage(modelKey, i, rng)));
      results += 1;
    }
  }

  return { payloads, results, notifications, models, count };
}
