"""Test scheduler, dual-tier dispatch (benchmark + health check), and provider test execution.

Runs an event-driven loop that dispatches due tests per model: health checks
first (fast, free provider slots), then benchmarks, then probes, then audits.
Concurrency is bounded by a global semaphore and per-provider semaphores.
Also owns retry logic, critical-tier degradation detection, auto-archiving of
long-offline models, and the BroadcastBatcher that coalesces WS result messages.
Durable progress gates the cycle: a dispatch that records nothing backs off,
a retry is broadcast only after its epoch advances, and a test refuses a key
whose archive sequence has already reserved it.
"""

import asyncio
import random
import time
import uuid

import orjson

import backend.db as db
import backend.db_probe as db_probe
import backend.db_push as db_push
import backend.state as st
from backend.batch import PeriodicBatcher
from backend.gate import ConcurrencyGate
from backend.metrics import ensure_model
from backend.models import get_provider_concurrency, get_provider_for
from backend.notifications import (
    check_tps_degradation,
    check_ttft_degradation,
    notify_status_change,
)
from backend.prompts import random_prompt
from backend.security import is_internal_error, safe_internal_error, scrub_pii, scrub_urls
from backend.state import (
    TEST_AUDIT,
    TEST_BENCHMARK,
    TEST_HEALTH,
    TEST_PROBE,
    parse_model_key,
    strip_internal,
    utc_now_iso,
)
from backend.stats import (
    THRESHOLD_TO_RESULT_KEY,
    _status_projection,
    cached_range_scores,
    find_critical_metrics,
    ui_trends,
)
from backend.streaming import stream_test, strip_health_metrics
from backend.websocket import ws_mgr

# ── Concurrency control ────────────────────────────────────────────────────────

# Implementation floor on the scheduler's inter-cycle wait. This is NOT a config
# knob: "which model is due" (_next_due_in) and "which test may be dispatched"
# (_dispatch_due) are separate answers, and a future divergence between them
# must not remove the loop body's only await. Without the floor such a model
# reports a 0 wait on every cycle and the loop spins synchronously, wedging the
# event loop (no HTTP, WebSocket, or liveness probe is served).
_MIN_LOOP_WAIT = 0.05

# A dispatch that records no result (internal error, cancellation, refused
# write) must not stay due forever. One next-attempt time per (model, type):
# the delay starts at the loop floor, doubles, and is capped by the type's own
# interval (config-owned). Any durable row clears it.
_DISPATCH_BACKOFF: dict[tuple[str, str], tuple[float, float]] = {}


def _dispatch_backoff_delay(previous: float, interval: float | None) -> float:
    """Next no-progress delay: floor, double, cap at the type interval."""
    cap = interval if interval is not None and interval > 0 else _MIN_LOOP_WAIT
    return min(_MIN_LOOP_WAIT if previous <= 0 else previous * 2, cap)


def _clear_dispatch_backoff(model_key: str, test_type: str) -> None:
    _DISPATCH_BACKOFF.pop((model_key, test_type), None)


def _note_dispatch_outcome(model_key: str, test_type: str, *, recorded: bool) -> None:
    """Back off after no durable progress; clear the backoff on progress."""
    key = (model_key, test_type)
    if recorded or model_key not in st.model_cache:
        _clear_dispatch_backoff(model_key, test_type)
        return
    interval, _ = st.test_type_schedule(test_type)
    previous = _DISPATCH_BACKOFF.get(key, (0.0, 0.0))[1]
    delay = _dispatch_backoff_delay(previous, interval)
    _DISPATCH_BACKOFF[key] = (time.monotonic() + delay, delay)


def reset_dispatch_backoff() -> None:
    """Clear every no-progress dispatch delay on an applied config reload.

    A reload is the operator's explicit "re-evaluate now" action: the edit may
    have fixed the cause (a bad model entry, a refused write, a temporary
    provider fault), so a backed-off key must become due immediately instead of
    waiting out a delay capped at its test-type interval. The scheduler loop
    never clears this itself; only this owner (called from ``reload_config``)
    does. An empty map is a no-op with no log line.
    """
    cleared = len(_DISPATCH_BACKOFF)
    if not cleared:
        return
    _DISPATCH_BACKOFF.clear()
    st.log.info("Config reload cleared %d no-progress dispatch backoff key(s)", cleared)


# Limits are mutable in place (see backend/gate.py): a config reload must never
# replace a gate that tests still hold permits from.
_global_gate: ConcurrencyGate | None = None
_provider_gates: dict[str, ConcurrencyGate] = {}


def _get_global_gate() -> ConcurrencyGate:
    global _global_gate
    if _global_gate is None:
        _global_gate = ConcurrencyGate(st.c.max_concurrent_tests, name="global")
    return _global_gate


def _get_provider_gate(provider_name: str) -> ConcurrencyGate:
    gate = _provider_gates.get(provider_name)
    if gate is None:
        gate = ConcurrencyGate(get_provider_concurrency(provider_name), name=f"provider:{provider_name}")
        _provider_gates[provider_name] = gate
    return gate


def apply_concurrency_limits() -> None:
    """Apply the configured concurrency limits to the existing gates.

    Called on every config reload. Limits change in place, so a test already
    holding a permit keeps it and the new ceiling takes effect as holders
    release. Rebuilding the gates here would hand a second full permit set to
    later acquires while the first is still held.
    """
    _get_global_gate().set_limit(st.c.max_concurrent_tests)
    registered = {p.get("name") for p in st.models_cfg.get("providers", []) if p.get("name")}
    for name in registered:
        _get_provider_gate(name).set_limit(get_provider_concurrency(name))
    # Gates for providers that are gone stay until their last test finishes, so
    # an in-flight test is never yanked out from under itself.
    for name in [n for n in _provider_gates if n not in registered]:
        gate = _provider_gates[name]
        if gate.active == 0 and gate.waiters == 0:
            del _provider_gates[name]


# ── Retry helpers ──────────────────────────────────────────────────────────────


def _mark_insufficient_as_degraded(result):
    """Mark a clean-success BENCHMARK result as degraded if output is below minimum thresholds.

    Uses AND logic (completion_tokens < min_tokens AND token_count < min_chunks)
    - intentionally strict so only truly insufficient output is flagged.
    Health checks are skipped: any tokens received means the model is alive.
    """
    if result.get("test_type") == TEST_HEALTH:
        return
    if not result.get("success") or result.get("degraded"):
        return
    ct = result.get("completion_tokens") or 0
    tc = result.get("token_count") or 0
    if ct < st.c.benchmark_min_tokens and tc < st.c.benchmark_min_chunks:
        result["degraded"] = True
        result["degraded_reason"] = "insufficient_output"
        result["error"] = (
            f"Insufficient output ({tc} chunks, {ct} tokens;"
            f" min {st.c.benchmark_min_chunks} chunks and {st.c.benchmark_min_tokens} tokens)"
        )


def _retry_reason(result) -> str:
    """Printable bounded retry reason; a present ``None`` is not a string."""
    return (result.get("error") or "?")[:60]


def _should_retry(result, attempt, total_attempts):
    """Determine whether to retry. Retries all failures except HTTP 4xx (auth/config issues),
    and all degraded results (insufficient_output, stream_error, critical_tier).
    Clean successes are never retried."""
    if attempt >= total_attempts - 1:
        st.log.debug(
            "_should_retry %s: no more attempts (attempt %d/%d)",
            _retry_reason(result), attempt + 1, total_attempts,
        )
        return False
    if not result.get("success"):
        should = not (result.get("error") or "").startswith("HTTP 4")
        st.log.debug(
            "_should_retry %s: attempt %d/%d, success=False, should_retry=%s",
            _retry_reason(result), attempt + 1, total_attempts, should,
        )
        return should
    if result.get("degraded"):
        st.log.debug(
            "_should_retry degraded (%s): attempt %d/%d, will retry",
            result.get("degraded_reason", "?"), attempt + 1, total_attempts,
        )
        return True
    st.log.debug("_should_retry: clean success, no retry (attempt %d/%d)", attempt + 1, total_attempts)
    return False


def _build_retry_record(result, attempt, total_attempts):
    """Build a standardized retry record for an intermediate attempt."""
    ts = time.time()
    return {
        "timestamp": utc_now_iso(),
        "_ts_epoch": ts,
        "ts_epoch": ts,
        "available": bool(result.get("available", False)),
        "retry_attempt": attempt,
        "retry_total": total_attempts,
        **result,
    }


def _log_retry(model_key, attempt, total, result):
    """Log a retry attempt with context about why."""
    label = "degraded" if result.get("degraded") else "failed"
    test_type = result.get("test_type", "benchmark")
    err = scrub_urls(str(result.get("error") or "unknown"), 100)
    st.log.warning("%s [%s]: attempt %d/%d %s (%s) - retrying", model_key, test_type, attempt, total, label, err)





# ── Broadcast batcher: aggregates WS result messages ──────────────────────────

async def _dispatch_notifications(batch: dict):
    """Fire accumulated notifications (immediate, not batched). Shared by BroadcastBatcher and _broadcast_result.

    Per-model isolation: a notification that raises (a webhook/history/broadcast
    edge for one model's payload) is logged and skipped, never allowed to abort
    the loop. Before this, one failing model's notification propagated out of
    ``BroadcastBatcher.flush()``, the snapshot restored the whole batch, and
    every later flush retried the same poison - so no model's notifications
    were delivered again.
    """
    for model_key, info in batch.items():
        changed = info.get("changed")
        if not changed:
            continue
        degradation = info.get("degradation") or {}
        uptime_pct = info["msg"].get("uptime_pct")
        try:
            if changed == "degraded":
                await notify_status_change(model_key, "degraded", uptime_pct, degradation=degradation)
            elif changed == "offline":
                await notify_status_change(model_key, changed, uptime_pct, degradation=degradation)
            else:
                notif_event = "partially_recovered" if degradation.get("new_status") == "degraded" else changed
                await notify_status_change(model_key, notif_event, uptime_pct, degradation=degradation)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            st.log_error(f"Notification dispatch failed for {model_key} ({changed})", e)


def _deliverable_results(batch: dict) -> dict:
    """Drop result messages that cannot be serialised, keeping the rest.

    ``ws_mgr.broadcast`` serialises the whole ``result_batch`` at once, so one
    record carrying an unserialisable value (a provider-controlled field that
    reached the cache before validation) used to fail every model's live
    update and, because the flush restores its snapshot, repeat forever. The
    check is the same serialiser the socket uses, so anything that passes here
    is deliverable by the batch; a failure is logged and the model's message
    dropped.
    """
    deliverable: dict[str, dict] = {}
    dropped: list[str] = []
    for model_key, info in batch.items():
        msg = info.get("msg")
        try:
            orjson.dumps({"type": "result_batch", "results": {model_key: msg}})
        except Exception as e:
            dropped.append(model_key)
            st.log_error(f"BroadcastBatcher: dropping unserialisable result for {model_key}", e)
            continue
        deliverable[model_key] = info
    if dropped:
        st.log_error(
            f"BroadcastBatcher: {len(dropped)} unserialisable result(s) dropped; "
            f"{len(deliverable)} delivered"
        )
    return deliverable


class BroadcastBatcher(PeriodicBatcher):
    """Aggregates WebSocket result messages per model, flushes periodically.

    Instead of sending one WS message per test result, buffers them and sends
    a single result_batch message per flush with the latest state per model.
    Notifications remain immediate (they are low-volume and time-sensitive).
    """

    def __init__(self, flush_interval: float = 2.0):
        super().__init__(flush_interval)
        self._pending: dict[str, dict] = {}

    def add(self, model_key: str, msg: dict, changed: str | None = None,
            degradation: dict | None = None):
        """Buffer a WS result message for batched delivery.

        For duplicate model_keys within a flush window, the latest result
        wins (the client already got the intermediate cache updates).
        Notification-relevant data (changed, degradation) is accumulated
        last-writer-wins: a new changed != None overwrites previous change
        info; a new changed == None preserves the previous change info (a
        deferred notification from an earlier result). So a model that goes
        degraded->recovered within one flush window only triggers a
        "recovered" notification - the transient degradation resolved itself.
        """
        existing = self._pending.get(model_key)
        if existing:
            existing["msg"] = msg
            if changed:
                existing["changed"] = changed
                existing["degradation"] = degradation
        else:
            self._pending[model_key] = {
                "msg": msg,
                "changed": changed,
                "degradation": degradation,
            }

    async def flush(self):
        """Flush all pending results as a single WS broadcast.

        Delivery contract, in order:

        * The WS ``result_batch`` is **at-least-once**. ``ws_mgr.broadcast``
          fans out concurrently and this flush commits immediately after it, so
          if the task is cancelled mid-fan-out some connections may already
          have the message while the snapshot is restored and the final flush
          in ``stop()`` sends it again to everyone. The payload is an
          idempotent latest-state batch: a duplicate is harmless, dropping it
          would not be.
        * Notification dispatch is **at-most-once**. It runs only after
          ``snap.commit()``, so a cancellation before the commit never notifies
          (the restored batch notifies when it is delivered), and a
          cancellation during dispatch propagates without replaying it.

        The commit therefore stays *after* the broadcast: moving it earlier
        would turn a cancelled fan-out into a lost result.
        """
        if not self._pending:
            return
        with self.flush_snapshot(self._take_pending, self._restore_pending) as snap:
            batch = snap.items
            deliverable = _deliverable_results(batch)
            if not deliverable:
                # Every pending result was unserialisable: the poison has been
                # logged and dropped. Commit so the snapshot is not restored
                # (which would retry the same poison forever) and deliver no
                # notifications for a message that never arrived.
                snap.commit()
                return
            results = {mk: info["msg"] for mk, info in deliverable.items()}
            await ws_mgr.broadcast({"type": "result_batch", "results": results})
            snap.commit()
            # Notifications are per-model isolated inside the dispatcher, so a
            # single model's failing alert cannot strand the rest of the batch.
            await _dispatch_notifications(deliverable)

    async def stop(self):
        """Stop the flush loop and deliver what is still buffered.

        A shutdown broadcast failure is logged, not raised: there is no caller
        left to retry, the snapshot already returned the batch to ``_pending``,
        and raising here would abort the rest of shutdown cleanup with nothing
        gained. In-loop flushes keep raising so ``_flush_loop`` can log and
        retry them.
        """
        try:
            await super().stop()
        except Exception as e:
            st.log_error("BroadcastBatcher: final flush failed during shutdown; batch kept in _pending", e)

    def _take_pending(self) -> dict[str, dict]:
        """Take the whole buffer; results added during the flush land in the new one."""
        batch, self._pending = self._pending, {}
        return batch

    def _restore_pending(self, batch: dict[str, dict]) -> None:
        """Return an undelivered snapshot, merging each model's notification data.

        The newer message wins (it carries the latest state), but a status
        transition is one-shot: when the newer entry has no ``changed`` (a plain
        result added while the failed flush was in flight), the buffered entry's
        ``changed``/``degradation`` are carried over. Replacing the whole entry
        would discard that alert and break ``add()``'s rule that a later
        ``changed is None`` preserves the earlier transition.
        """
        merged = dict(batch)
        for model_key, newer in self._pending.items():
            buffered = merged.get(model_key)
            if buffered is None or newer["changed"]:
                merged[model_key] = newer
            else:
                merged[model_key] = {
                    "msg": newer["msg"],
                    "changed": buffered["changed"],
                    "degradation": buffered["degradation"],
                }
        self._pending = merged


# Singleton - started/stopped by main.py lifespan
broadcast_batcher: BroadcastBatcher | None = None

async def _broadcast_result(model_key: str, record: dict, uptime_pct: float | None, changed: str | None = None, prev_status: str | None = None, degraded_since: float | None = None):
    """Broadcast a test result (final or retry) via WS and send notifications on status change.

    Retry records can temporarily set degraded until the final attempt resolves.
    When BroadcastBatcher is active, WS messages are buffered and sent as a
    result_batch; notifications remain immediate for status changes.
    """
    entry = st.model_cache.get(model_key, {})
    # One current-status projection for REST and WS: an archived model is a
    # retained historical record, not a live endpoint. Broadcasting the raw
    # cache status made a finishing test report "online" over WS while REST
    # reported "unknown"/archived for the same model.
    projection = _status_projection(model_key, entry)
    msg = {
        "type": "result",
        "model": model_key,
        "record": strip_internal(record),
        "uptime_pct": entry.get("uptime_pct") if changed is None else uptime_pct,
        "test_type": record.get("test_type", TEST_BENCHMARK),
        "status": projection.get("status"),
        "scores": cached_range_scores(entry),
        # One shipped trend shape for both transports: the REST builders and
        # this broadcast both go through ui_trends(), which projects the stored
        # map onto the three score trends plus since_ts.
        "trends": ui_trends(entry.get("trends")),
    }
    if projection.get("archived"):
        msg["archived"] = True
        if projection.get("archived_by"):
            msg["archived_by"] = projection["archived_by"]
    else:
        ds = entry.get("degraded_source")
        if ds is not None:
            msg["degraded_source"] = ds
        dsince = entry.get("degraded_since")
        if dsince is not None:
            msg["degraded_since"] = dsince

    degradation = None
    if changed:
        new_status = entry.get("status")
        if changed == "degraded":
            degradation = {
                "degraded_reason": record.get("degraded_reason") or ("test_retry" if record.get("retry_attempt") is not None else None),
                "critical_metrics": record.get("critical_metrics"),
                "prev_status": prev_status,
                "new_status": new_status,
            }
            cm = record.get("critical_metrics") or []
            if cm:
                degradation["metric_values"] = {m: record.get(THRESHOLD_TO_RESULT_KEY.get(m, m)) for m in cm}
        elif changed == "offline":
            error = record.get("error", "")
            degradation = {"prev_status": prev_status, "new_status": new_status}
            if error:
                degradation["error"] = error
        else:
            degradation = {"prev_status": prev_status, "new_status": new_status}
            if degraded_since:
                degradation["degraded_since"] = degraded_since

    if broadcast_batcher is not None:
        broadcast_batcher.add(model_key, msg, changed=changed, degradation=degradation)
        return

    await ws_mgr.broadcast(msg)
    if not changed:
        return
    batch = {model_key: {"msg": msg, "changed": changed, "degradation": degradation}}
    await _dispatch_notifications(batch)


async def _clear_testing_state(model_key: str, test_type: str,
                               invalidate: bool = True, broadcast: bool = True):
    """Clear testing flags in model_cache, optionally invalidate metrics and broadcast WS."""
    if model_key not in st.model_cache:
        return
    if test_type == TEST_HEALTH:
        st.model_cache[model_key]["testing_health"] = False
    elif test_type == TEST_AUDIT:
        st.model_cache[model_key]["testing_audit"] = False
    elif test_type == TEST_PROBE:
        st.model_cache[model_key]["testing_probe"] = False
    else:
        st.model_cache[model_key]["testing_benchmark"] = False
    if invalidate:
        st.invalidate_metrics_cache()
    if broadcast and test_type not in (TEST_HEALTH, TEST_AUDIT, TEST_PROBE):
        await ws_mgr.broadcast({"type": "testing", "model": model_key, "testing": False, "test_type": test_type})


async def run_test(model_key: str, test_type: str = TEST_BENCHMARK):
    """Execute a test for a model with retries, record results, and notify.

    test_type is TEST_BENCHMARK for full benchmarks or TEST_HEALTH for
    lightweight health checks. Concurrency is controlled by a global
    concurrency gate (max_concurrent_tests) and a per-provider gate
    (concurrent_models). The scheduler pre-adds the model to
    running_tests/running_health before dispatching; this function ensures
    it is present (defensive for direct calls) and removes it on completion.

    Resumes interrupted retry cycles from where they left off - if the model
    has recent retry records with no subsequent final result (e.g. server
    restarted mid-retry), the next attempt continues from that point rather
    than starting from attempt 0.
    """
    # Guard: reject if opposite test type is already running for this model
    if test_type not in (TEST_BENCHMARK, TEST_HEALTH):
        return {"error": f"run_test does not support {test_type}"}
    if test_type == TEST_HEALTH and model_key in st.running_tests:
        return {"error": "benchmark already running"}
    if test_type == TEST_BENCHMARK and model_key in st.running_health:
        return {"error": "health already running"}
    if db.is_archiving(model_key):
        # The archive sequence owns this key; a result here would land after its prune.
        return {"error": "Model is being archived"}
    interval, epoch_key = st.test_type_schedule(test_type)
    start_epoch = st.model_cache.get(model_key, {}).get(epoch_key)
    recorded = False
    # Defensive add (scheduler pre-adds, but this handles direct calls)
    if test_type == TEST_HEALTH:
        st.running_health.add(model_key)
    else:
        st.running_tests.add(model_key)
    try:
        global_gate = _get_global_gate()
        await global_gate.acquire()
        try:
            provider = get_provider_for(model_key)
            if not provider:
                st.log.warning("%s: provider not found, cannot test", model_key)
                return {"error": f"Model {model_key} not found"}

            provider_gate = _get_provider_gate(provider.get("name", ""))
            await provider_gate.acquire()
            try:
                # The registry is the single owner of which models exist. The
                # snapshot above was taken before the gates, which can queue for
                # minutes: a models.yaml edit in that window removes the key,
                # and a queued test must not resurrect it (cache entry, durable
                # row, and an /api/metrics model for a model that is gone).
                # Re-resolve now and use the fresh provider, which also drops a
                # stale api_key/api_url snapshot.
                provider = get_provider_for(model_key)
                if not provider:
                    st.log.warning("%s: removed from the registry while queued; abandoning test", model_key)
                    return {"error": f"Model {model_key} not found"}
                ensure_model(model_key)
                # Consume pending-retry flag (set by scheduler for due-checking).
                st.model_cache[model_key].pop("_pending_retry", None)
                if test_type == TEST_HEALTH:
                    st.model_cache[model_key]["testing_health"] = True
                else:
                    st.model_cache[model_key]["testing_benchmark"] = True
                st.invalidate_metrics_cache()
                if test_type != TEST_HEALTH:
                    await ws_mgr.broadcast({"type": "testing", "model": model_key, "testing": True, "test_type": test_type})

                # Resume an interrupted retry cycle or start fresh.
                total_attempts = 1 + st.c.max_retries
                skip = await asyncio.to_thread(db.get_resume_attempt, model_key, interval, test_type)
                if skip > 0 and skip < total_attempts:
                    st.log.debug("%s: resuming retry cycle from attempt %d/%d", model_key, skip + 1, total_attempts)
                else:
                    skip = 0

                # Generate prompt based on test type.
                prompt = random.choice(st.c.health_prompts) if test_type == TEST_HEALTH else random_prompt()

                retry_count = skip
                result = None
                for attempt in range(skip, total_attempts):
                    if st._shutting_down:
                        break
                    result = await stream_test(provider, prompt, test_type=test_type)
                    st.log.debug(
                        "%s [%s]: attempt %d/%d result: success=%s degraded=%s error=%s",
                        model_key, test_type, attempt + 1, total_attempts,
                        result.get("success"), result.get("degraded"),
                        (result.get("error") or "")[:80],
                    )
                    _mark_insufficient_as_degraded(result)
                    # Strip meaningless metrics from health checks before recording.
                    if test_type == TEST_HEALTH:
                        strip_health_metrics(result)
                    if not _should_retry(result, attempt, total_attempts):
                        break
                    retry_count += 1
                    _log_retry(model_key, attempt + 1, total_attempts, result)
                    retry_record = _build_retry_record(result, attempt + 1, total_attempts)
                    # A retry row does not count toward uptime, so uptime_pct is
                    # None even when the row was persisted. The type's epoch
                    # advances only inside a committed write and rolls back with
                    # the cache, so it is the durable-write signal here.
                    epoch_before_retry = st.model_cache.get(model_key, {}).get(epoch_key)
                    uptime_pct, changed, prev_status, degraded_since = await db.record_retry_async(model_key, retry_record, st.model_cache)
                    if st.model_cache.get(model_key, {}).get(epoch_key) != epoch_before_retry:
                        recorded = True
                        await _broadcast_result(model_key, retry_record, uptime_pct, changed, prev_status, degraded_since)
                    await asyncio.sleep(st.c.retry_delay)

                if result is None:
                    await _clear_testing_state(model_key, test_type, invalidate=True, broadcast=False)
                    return {"error": "shutting down"}

                if retry_count > 0:
                    result["retry_count"] = retry_count

                # Critical-tier degradation check - benchmark only (health metrics
                # are too minimal for critical-tier detection).
                if test_type == TEST_BENCHMARK:
                    critical = find_critical_metrics(result)
                    if len(critical) >= 2:
                        result["degraded"] = True
                        result["degraded_reason"] = "critical_tier"
                        result["critical_metrics"] = critical

                # Reachability is measured, not inferred from success: a
                # reasoning-only 200 answered the request but failed the
                # benchmark, and must not be published as downtime.
                available = bool(result.get("available", False))
                ts = time.time()
                record = {
                    "timestamp": utc_now_iso(),
                    "_ts_epoch": ts,
                    "ts_epoch": ts,
                    "available": available,
                    "test_type": test_type,
                    **result,
                }

                uptime_pct, changed, prev_status, degraded_since = await db.record_result_async(model_key, record, available, st.model_cache)

                if uptime_pct is not None:
                    recorded = True
                    await _broadcast_result(model_key, record, uptime_pct, changed, prev_status, degraded_since)
                    if not changed and available:
                        # TPS/TTFT degradation - benchmark only (health checks
                        # produce too few tokens for reliable TPS, and health
                        # TTFT is stripped).
                        if test_type == TEST_BENCHMARK and result.get("tps"):
                            degraded_tps = check_tps_degradation(model_key, result["tps"])
                            if degraded_tps:
                                await notify_status_change(model_key, degraded_tps["event_type"], uptime_pct, degradation=degraded_tps)
                        # TTFT degradation - benchmark only (health TTFT is stripped).
                        if test_type == TEST_BENCHMARK and result.get("ttft_ms"):
                            degraded_ttft = check_ttft_degradation(model_key, result["ttft_ms"])
                            if degraded_ttft:
                                await notify_status_change(model_key, degraded_ttft["event_type"], uptime_pct, degradation=degraded_ttft)
                return record

            finally:
                provider_gate.release()
        finally:
            global_gate.release()

    except asyncio.CancelledError:
        await _clear_testing_state(model_key, test_type)
        st.log.debug("run_test cancelled %s type=%s", model_key, test_type)
        raise
    except Exception as e:
        if st._shutting_down:
            return {"error": "shutting down"}
        if is_internal_error(e):
            st.log_error(f"Internal error in test for {model_key}", e)
            await _clear_testing_state(model_key, test_type)
            return {"error": "Internal error"}
        # Legitimate model-availability error - record as failure (no DB record for internal errors).
        st.log.warning("Test failed for %s: %s", model_key,
                       scrub_urls(scrub_pii(str(e)), 200))
        record = {
            "timestamp": utc_now_iso(),
            "success": False,
            "available": False,
            "error": safe_internal_error(e),
            "_ts_epoch": time.time(),
            "test_type": test_type,
            "request_id": str(uuid.uuid4()),
        }
        uptime_pct, changed, prev_status, degraded_since = await db.record_result_async(model_key, record, False, st.model_cache)
        if uptime_pct is not None:
            recorded = True
            await _broadcast_result(model_key, record, uptime_pct, changed, prev_status, degraded_since)
        return {"error": safe_internal_error(e)}
    finally:
        st.running_tests.discard(model_key)
        st.running_health.discard(model_key)
        await _clear_testing_state(model_key, test_type, invalidate=False, broadcast=False)
        current_epoch = st.model_cache.get(model_key, {}).get(epoch_key)
        _note_dispatch_outcome(
            model_key, test_type,
            recorded=recorded or current_epoch != start_epoch,
        )
        if st._wake_event:
            st._wake_event.set()


# ── Provider stagger ──────────────────────────────────────────────────────────


def _stagger_allowed_provider(undispatched: list[str] | None = None) -> str | None:
    """Return the single provider allowed to dispatch benchmarks under stagger.

    Returns None when stagger is disabled (all providers allowed) or when
    no provider is active and none are due.

    When stagger is enabled:
      1. If a provider has running benchmarks, finish its turn.
      2. Otherwise, pick the most overdue provider (lowest earliest epoch).
    """
    if not st.c.benchmark_stagger:
        return None
    for mk in st.running_tests:
        return parse_model_key(mk)[0]
    # No active provider - find the most overdue one
    interval, epoch_key = st.test_type_schedule(TEST_BENCHMARK)
    now = time.time()
    best_provider: str | None = None
    best_earliest: float | None = None
    for mk in (undispatched or _iter_undispatched_models()):
        cache = st.model_cache.get(mk, {})
        if not st.test_type_allows_status(TEST_BENCHMARK, cache.get("status")):
            continue
        pr = cache.get("_pending_retry")
        is_due = (
            (pr and pr.get("test_type") == TEST_BENCHMARK)
            or cache.get(epoch_key) is None
            or (now - cache.get(epoch_key, 0)) >= interval
        )
        if not is_due:
            continue
        provider = parse_model_key(mk)[0]
        ts = cache.get(epoch_key) or 0.0
        if best_earliest is None or ts < best_earliest:
            best_earliest = ts
            best_provider = provider
    return best_provider


# ── Due model detection ────────────────────────────────────────────────────────


def _test_type_available(test_type: str) -> bool:
    """Whether this test type may be dispatched at all in the current config.

    Single owner for "is this test type runnable": ``_due_tests`` and
    ``_next_due_in`` both consult it, so a disabled test type (or an enabled
    audit whose runner is missing) can never be reported as due. Reporting it
    due while ``_dispatch_due`` can never admit it is what used to make the
    scheduler loop spin without yielding.
    """
    if test_type == TEST_HEALTH:
        return bool(st.c.health_enabled)
    if test_type == TEST_AUDIT:
        # Local import: mirrors the dispatch-time import and keeps audit's
        # module load (SynBad wiring) out of the scheduler import path.
        from backend.audit import audit_available
        return bool(audit_available())
    if test_type == TEST_PROBE:
        return bool(st.c.probe_enabled)
    return True


def _is_dispatchable(model_key: str) -> bool:
    """One owner of "this model may start a test right now".

    Excludes a test already running for any type, an archived model, and a
    model whose archive sequence holds a reservation (``db.is_archiving``):
    a result accepted during the prune would land after it and never be pruned.
    """
    return (
        model_key not in st.running_tests
        and model_key not in st.running_health
        and model_key not in st.running_audit
        and model_key not in st.running_probe
        and model_key not in st._archived_model_keys
        and not db.is_archiving(model_key)
    )


def _iter_undispatched_models() -> list[str]:
    """Return model keys not running, archived, or being archived."""
    return [e["id"] for e in st.model_registry if _is_dispatchable(e["id"])]


# ── Auto-archive ───────────────────────────────────────────────────────────────


def _model_offline_for(key: str, threshold: float, now: float) -> bool:
    """Check if a model has been in error status for >= threshold seconds.

    An unknown start is not evidence of a long outage: it is skipped, never
    assumed old. Assuming old archived models that had failed minutes ago,
    because the old startup derivation used the last (successful, hours-old)
    benchmark timestamp as the outage start.
    """
    ce = st.model_cache.get(key)
    if not ce or ce.get("status") != "error":
        return False
    ds = ce.get("degraded_since")
    return ds is not None and (now - ds) >= threshold


def _running_model_keys() -> set[str]:
    """Every model key currently dispatched or running for any test type."""
    return st.running_tests | st.running_health | st.running_audit | st.running_probe


async def apply_auto_archive():
    """Archive models/providers offline (error status) for >= offline_duration.

    Persists archived state to SQLite via db.set_archived (archived_by='auto')
    so it survives server restarts and config reloads. Exempt models:
    auto_archive: false, and explicit `archived: false` (an active unarchive
    directive keeps the model enabled; removing the directive returns it to
    auto-archive management). Disabling the feature via auto_archive.enabled:
    false stops new auto-archiving but does NOT unarchive models that were
    previously auto-archived - use archived: false in models.yaml to
    explicitly unarchive.

    Ordering rules, all of which used to be violated:

    * Nothing is archived until every accepted result is durable: the prune is
      a read-modify-write over durable rows, so a row still buffered in the
      write batcher would land afterwards with pre-prune counters. A failed
      barrier flush defers the whole cycle.
    * The prune runs before the archived flag is persisted: a failed prune
      leaves the model unarchived, so the next cycle retries it instead of
      leaving a permanent archived-but-unpruned model.
    * Models with a test in flight are not candidates: its result would land
      after the prune and never be re-pruned. Deferring persists nothing, so
      the next cycle retries.
    * In-memory archive state follows the DB: the map is updated only after
      the durable archive succeeded, so memory cannot claim an archive the DB
      rejected.

    The sequence itself lives in ``db.archive_models`` so manual archives
    (``apply_db_changes``) and this cycle share exactly one ordering.
    """
    if not st.c.auto_archive_enabled:
        return
    threshold = st.c.auto_archive_offline_duration
    now = time.time()

    # Collect the provider groups without touching _archived_model_keys: the
    # decision is only real once it is persisted. The "all models offline"
    # premise is evaluated over every eligible model, not just the idle ones,
    # so a busy model never makes a partially-online provider look archived.
    provider_models: dict[str, list[str]] = {}
    for entry in st.model_registry:
        key = entry["id"]
        if key in st._archived_model_keys:
            continue
        if entry.get("auto_archive") is False:
            continue
        if entry.get("archived") is False:
            continue
        provider_models.setdefault(entry["provider"], []).append(key)

    # A model with a test in flight is not a candidate this cycle: its result
    # would land after the prune and never be re-pruned. Nothing is persisted,
    # so the next cycle retries it.
    busy = _running_model_keys()
    decisions: list[tuple[str, list[str], list[str], bool]] = []
    for provider, keys in provider_models.items():
        # If ALL models in a provider are offline for >= threshold, archive them all
        if keys and all(_model_offline_for(k, threshold, now) for k in keys):
            targets = [k for k in keys if k not in busy]
            if targets:
                decisions.append((provider, keys, targets, True))
            continue
        targets = [k for k in keys if k not in busy and _model_offline_for(k, threshold, now)]
        if targets:
            decisions.append((provider, keys, targets, False))

    candidates = [k for _provider, _keys, targets, _wide in decisions for k in targets]
    if not candidates:
        return

    # Shared archive sequence: barrier flush, busy re-check, prune, then the
    # archived flag. A deferred or failed step archives nothing and persists
    # nothing, so the next cycle retries.
    archived = await db.archive_models(set(candidates), "auto")
    if not archived:
        return

    st._archived_model_keys.update(dict.fromkeys(sorted(archived), "auto"))
    for provider, keys, targets, provider_wide in decisions:
        kept = [k for k in targets if k in archived]
        if not kept:
            continue
        if provider_wide and len(kept) == len(keys):
            st.log.info(
                "Auto-archived provider %s: all %d model(s) offline for >= %ds",
                provider, len(keys), threshold,
            )
        else:
            for key in kept:
                st.log.info("Auto-archived model %s: offline for >= %ds", key, threshold)

    st.invalidate_metrics_cache()
    st.invalidate_providers_cache()
    # One event per persisted batch. A WS-connected page skips the 30 s metrics
    # poll and the 5 min bucket refresh copies only card_buckets, so without this
    # a runtime auto-archive stays invisible (Offline badge, error count, absent
    # from the Archived filter) for the tab's lifetime. A deferred archive
    # returns above with no keys, so nothing is announced. Manual archives reach
    # clients through `config_updated`.
    await ws_mgr.broadcast({
        "type": "archive",
        "models": dict.fromkeys(sorted(archived), "auto"),
    })


def _due_tests(test_type: str = TEST_BENCHMARK, undispatched: list[str] | None = None) -> list[str]:
    """Return model keys that are past their test interval for the given test_type.

    Returns [] when the test type cannot be dispatched at all (see
    ``_test_type_available``), so this answer always agrees with
    ``_next_due_in``.

    When stagger is enabled, benchmarks are restricted to a single provider
    at a time - either the one currently running or the first due provider
    in sorted order.
    """
    if not _test_type_available(test_type):
        return []
    interval, epoch_key = st.test_type_schedule(test_type)
    now = time.time()
    stagger_provider = (
        _stagger_allowed_provider(undispatched)
        if test_type == TEST_BENCHMARK and st.c.benchmark_stagger
        else None
    )
    due = []
    mono_now = time.monotonic()
    for mk in (undispatched or _iter_undispatched_models()):
        if stagger_provider is not None and parse_model_key(mk)[0] != stagger_provider:
            continue
        cache = st.model_cache.get(mk, {})
        if not st.test_type_allows_status(test_type, cache.get("status")):
            continue
        backoff = _DISPATCH_BACKOFF.get((mk, test_type))
        if backoff is not None and backoff[0] > mono_now:
            continue
        pr = cache.get("_pending_retry")
        if pr and pr.get("test_type") == test_type:
            due.append(mk)
            continue
        ts = cache.get(epoch_key)
        if ts is None or (now - ts) >= interval:
            due.append(mk)
    return due


def _next_due_in(test_type: str = TEST_BENCHMARK, undispatched: list[str] | None = None) -> float:
    """Seconds until the soonest undispatched model becomes due for the given test_type.

    Returns ``inf`` when the test type cannot be dispatched at all (see
    ``_test_type_available``), matching ``_due_tests`` so a model that can
    never be admitted never reports a 0 wait.
    """
    if not _test_type_available(test_type):
        return float("inf")
    interval, epoch_key = st.test_type_schedule(test_type)
    now = time.time()
    stagger_provider = (
        _stagger_allowed_provider(undispatched)
        if test_type == TEST_BENCHMARK and st.c.benchmark_stagger
        else None
    )
    waits = []
    mono_now = time.monotonic()
    for mk in (undispatched or _iter_undispatched_models()):
        if stagger_provider is not None and parse_model_key(mk)[0] != stagger_provider:
            continue
        cache = st.model_cache.get(mk, {})
        if not st.test_type_allows_status(test_type, cache.get("status")):
            continue
        backoff = _DISPATCH_BACKOFF.get((mk, test_type))
        if backoff is not None and backoff[0] > mono_now:
            waits.append(backoff[0] - mono_now)
            continue
        ts = cache.get(epoch_key)
        if ts is not None:
            waits.append(max(interval - (now - ts), 0))
    if not waits:
        return 5.0 if (st.running_tests or st.running_health or st.running_audit or st.running_probe) else interval
    return max(min(waits), 0)


# ── Dispatch ─────────────────────────────────────────────────────────────────


def _provider_inflight() -> dict[str, int]:
    """Count in-flight tests per provider from running_tests + running_health + running_audit.

    All test types hit the same provider API, so all count toward
    per-provider concurrency at the dispatch level.  This prevents
    overloading a provider with more concurrent requests than its
    concurrent_models limit allows - regardless of test type.
    """
    counts: dict[str, int] = {}
    for mk in _running_model_keys():
        provider = parse_model_key(mk)[0]
        counts[provider] = counts.get(provider, 0) + 1
    return counts


def _dispatch_due(undispatched: list[str] | None = None) -> int:
    """Dispatch due tests: health checks first, then benchmarks, then probes, then audits.

    Health checks get priority - they finish fast, freeing provider slots
    quickly for the longer-running benchmarks. All test types count toward
    per-provider concurrency at dispatch time (they hit the same API).

    When stagger is enabled, _due_tests() already filters benchmarks to a
    single provider at a time.
    """
    und = undispatched or _iter_undispatched_models()
    # Dispatchability is owned by _test_type_available() inside _due_tests():
    # an unavailable test type returns [] there, so no duplicate enable checks
    # live here.
    bench_due = _due_tests(TEST_BENCHMARK, und)
    health_due = _due_tests(TEST_HEALTH, und)
    audit_due = _due_tests(TEST_AUDIT, und)
    probe_due = _due_tests(TEST_PROBE, und)
    due_providers = {mk: parse_model_key(mk)[0] for mk in bench_due + health_due + audit_due + probe_due}
    inflight = _provider_inflight()
    bench_count = 0
    health_count = 0
    audit_count = 0
    probe_count = 0
    global_slots = max(st.c.max_concurrent_tests - len(_running_model_keys()), 0)
    if global_slots <= 0:
        return 0

    # Priority 1: Health checks (dispatch first - finish fast, free the slot)
    for mk in health_due:
        if global_slots <= 0:
            break
        if not _is_dispatchable(mk):
            continue
        provider = due_providers[mk]
        capacity = get_provider_concurrency(provider)
        if inflight.get(provider, 0) < capacity:
            st.running_health.add(mk)
            st.create_task(_run_test_managed(mk, test_type=TEST_HEALTH), name=f"health:{mk}")
            inflight[provider] = inflight.get(provider, 0) + 1
            global_slots -= 1
            health_count += 1

    # Priority 2: Benchmarks (already stagger-filtered by _due_tests)
    for mk in bench_due:
        if global_slots <= 0:
            break
        if not _is_dispatchable(mk):
            continue
        provider = due_providers[mk]
        capacity = get_provider_concurrency(provider)
        if inflight.get(provider, 0) < capacity:
            st.running_tests.add(mk)
            st.create_task(_run_test_managed(mk, test_type=TEST_BENCHMARK), name=f"benchmark:{mk}")
            inflight[provider] = inflight.get(provider, 0) + 1
            global_slots -= 1
            bench_count += 1

    # Priority 3: Probe tests (lightweight capability detection)
    for mk in probe_due:
        if global_slots <= 0:
            break
        if not _is_dispatchable(mk):
            continue
        provider = due_providers[mk]
        capacity = get_provider_concurrency(provider)
        if inflight.get(provider, 0) < capacity:
            st.running_probe.add(mk)
            st.create_task(_run_probe_managed(mk), name=f"probe:{mk}")
            inflight[provider] = inflight.get(provider, 0) + 1
            global_slots -= 1
            probe_count += 1

    # Priority 4: Audit tests
    for mk in audit_due:
        if global_slots <= 0:
            break
        if not _is_dispatchable(mk):
            continue
        provider = due_providers[mk]
        capacity = get_provider_concurrency(provider)
        if inflight.get(provider, 0) < capacity:
            st.running_audit.add(mk)
            st.create_task(_run_audit_managed(mk), name=f"audit:{mk}")
            inflight[provider] = inflight.get(provider, 0) + 1
            global_slots -= 1
            audit_count += 1

    if bench_count or health_count or audit_count or probe_count:
        suffix = ""
        if st.c.benchmark_stagger and bench_due:
            suffix = f" (stagger: {due_providers[bench_due[0]]})"
        st.log.info("Dispatched %d/%d health, %d/%d bench, %d/%d probe, %d/%d audit%s",
                     health_count, len(health_due), bench_count, len(bench_due),
                     probe_count, len(probe_due), audit_count, len(audit_due), suffix)

    return bench_count + health_count + audit_count + probe_count


async def _run_test_managed(model_key: str, test_type: str = TEST_BENCHMARK):
    """Fire-and-forget wrapper with top-level error handling."""
    try:
        await run_test(model_key, test_type=test_type)
    except asyncio.CancelledError:
        # Never swallow cancellation: shutdown awaits these tasks and a supervisor
        # must be able to observe that the test was aborted.
        st.log.debug("run_test_managed cancelled %s type=%s", model_key, test_type)
        raise
    except Exception as e:
        st.log_error(f"Uncaught exception in managed test for {model_key}", e)


async def _run_audit_managed(model_key: str):
    """Run audit tests for a model. Simpler than run_test - no retries, no status changes."""
    from backend.audit import run_audit_test
    entry = st.model_cache.get(model_key)
    start_epoch = entry.get("last_audit_epoch") if entry else None
    recorded = False
    try:
        if model_key not in st.model_cache:
            return
        st.model_cache[model_key]["testing_audit"] = True
        st.invalidate_metrics_cache()

        result = await run_audit_test(model_key)
        if result is None:
            # A run that produced no result owns no result: leave the last
            # completed audit (epoch and payload) untouched so /api/audit keeps
            # serving it. Not advancing the epoch also allows a retry sooner.
            st.log.info("Audit %s: no result (suite unavailable?)", model_key)
            return

        ts = time.time()
        result["ts_epoch"] = ts
        result["model_key"] = model_key

        recorded = bool(await asyncio.to_thread(db_probe.insert_audit_result, model_key, result))

        entry = st.model_cache.get(model_key, {})
        entry["last_audit_epoch"] = ts
        audit_stripped = strip_internal(result)
        audit_stripped.pop("model_key", None)
        entry["last_audit_result"] = audit_stripped
        st.invalidate_metrics_cache()

        st.log.info("Audit %s: %d/%d passed (%.1f%%) in %.1fs%s",
                     model_key, result.get("passed", 0), result.get("total", 0),
                     result.get("pass_rate", 0) * 100, result.get("duration_ms", 0) / 1000,
                     " - FAILED" if not result.get("success") else "")

        await ws_mgr.broadcast({
            "type": "audit_result",
            "model": model_key,
            "result": audit_stripped,
        })
    except asyncio.CancelledError:
        # Do not touch last_audit_epoch or last_audit_result: a shutdown is not
        # a completed audit, so the last completed run still owns both fields.
        # Re-raise so the shutdown drain observes the abort (same contract as
        # _run_test_managed).
        st.log.debug("audit cancelled %s", model_key)
        raise
    except Exception as e:
        # Same ownership rule: a crashed run leaves the last completed audit in
        # place. The DB still holds that row, so clearing the cache here would
        # make /api/audit disagree with durable state.
        st.log_error(f"Uncaught exception in audit for {model_key}", e)
    finally:
        st.running_audit.discard(model_key)
        _ae = st.model_cache.get(model_key)
        if _ae:
            _ae["testing_audit"] = False
        st.invalidate_metrics_cache()
        current_epoch = (st.model_cache.get(model_key) or {}).get("last_audit_epoch")
        _note_dispatch_outcome(
            model_key, TEST_AUDIT,
            recorded=recorded or current_epoch != start_epoch,
        )
        if st._wake_event:
            st._wake_event.set()


def probe_epoch_for_attempt(ts: float, success: bool) -> float:
    """The ``last_probe_epoch`` value that schedules the next probe after one attempt.

    ``_due_tests`` treats a model as due when
    ``now - last_probe_epoch >= probe_interval``, so the stored value is a
    schedule position, not the attempt's timestamp:

    * success -> ``ts``: the next attempt is one full ``probe_interval`` later.
    * failure -> ``ts - probe_interval + probe_retry_backoff``: the next attempt
      is ``probe_retry_backoff`` later.

    A failed probe parsed nothing, so it must not buy a full interval; it must
    also not leave the epoch unset, because ``_due_tests`` would then report the
    model as due on every scheduler tick and each tick writes another probe row.
    """
    if success:
        return ts
    return ts - st.c.probe_interval + st.c.probe_retry_backoff


def _probe_info_updates(result: dict) -> dict:
    """Build the model_info update for a successful probe result.

    Only observed values are persisted. ``supports_tools`` is asserted only by
    a positive tool call - a prose answer is "not observed" (None) and must not
    clear a provider-declared capability. A False thinking verdict is a
    positive no-reasoning observation but still has no richer string form, so
    it is not written over the declared thinking value (the probe result in
    model_cache remains the live veto).
    """
    info_updates = {}
    for field in ("supports_vision", "supports_tools", "supports_structured_output",
                  "supports_cache", "thinking", "served_by",
                  "engine_version", "tensor_parallel", "served_model",
                  "quantization", "fp_server", "fp_features"):
        v = result.get(field)
        if v is None:
            continue
        if field == "supports_tools" and v is not True:
            continue
        if field == "thinking" and isinstance(v, bool):
            v = "enabled" if v else None
        if v is not None:
            info_updates[field] = v
    if result.get("system_fingerprint"):
        info_updates["fingerprint"] = result["system_fingerprint"]
    return info_updates


async def _run_probe_managed(model_key: str):
    """Run a capability probe for a model. Like audit - no status changes, no retries."""
    from backend.probe import run_probe_test
    entry = st.model_cache.get(model_key)
    start_epoch = entry.get("last_probe_epoch") if entry else None
    recorded = False
    try:
        if not entry:
            return
        entry["testing_probe"] = True
        st.invalidate_metrics_cache()

        result = await run_probe_test(model_key)
        ts = time.time()
        result["ts_epoch"] = ts
        result["model_key"] = model_key

        recorded = bool(await asyncio.to_thread(db_probe.insert_probe_result, model_key, result))

        if result.get("success"):
            info_updates = _probe_info_updates(result)

            if info_updates:
                await asyncio.to_thread(db.update_model_info, model_key, info_updates, True)
                st.model_info_cache.setdefault(model_key, {}).update(info_updates)
                st.invalidate_providers_cache()
                st.invalidate_model_info_response_cache()

            cap_str = ", ".join(
                f"{k}={'✓' if v else '✗'}" if isinstance(v, bool) else f"{k}={v}"
                for k, v in info_updates.items()
            )
            st.log.info("Probe %s: %s (%.1fs)", model_key,
                        scrub_urls(cap_str, 512) or "no changes",
                        result.get("duration_ms", 0) / 1000)
        else:
            st.log.info("Probe %s: failed - %s", model_key,
                        scrub_urls(str(result.get("error") or "unknown"), 200))

        # One rule for both outcomes: a success defers the next probe by the
        # full interval, a failure by the short retry backoff. Leaving the epoch
        # unset after a failure would make every scheduler tick re-dispatch the
        # probe (and write a row) while the interval never applies.
        entry["last_probe_epoch"] = probe_epoch_for_attempt(ts, bool(result.get("success")))
        stripped = st.strip_internal(result)
        stripped.pop("model_key", None)
        entry["last_probe_result"] = stripped
        st.invalidate_metrics_cache()
        st.invalidate_model_info_response_cache()

        await ws_mgr.broadcast({
            "type": "probe_result",
            "model": model_key,
            "result": stripped,
        })
    except asyncio.CancelledError:
        # Do not update last_probe_epoch: a shutdown or restart is not a completed
        # probe, so the next run must not be deferred by a whole probe interval.
        # Re-raise so the shutdown drain observes the abort.
        st.log.debug("probe cancelled %s", model_key)
        raise
    except Exception as e:
        # A crash produced no result and no row, so it must not own a schedule
        # slot: leave last_probe_epoch untouched (the next cycle retries), the
        # same contract as the audit handler and the cancellation path above.
        # A *returned* failure is different - it has a result and is scheduled
        # by probe_epoch_for_attempt().
        st.log_error(f"Uncaught exception in probe for {model_key}", e)
    finally:
        st.running_probe.discard(model_key)
        _entry = st.model_cache.get(model_key)
        if _entry:
            _entry["testing_probe"] = False
        st.invalidate_metrics_cache()
        st.invalidate_model_info_response_cache()
        current_epoch = (st.model_cache.get(model_key) or {}).get("last_probe_epoch")
        _note_dispatch_outcome(model_key, TEST_PROBE, recorded=recorded or current_epoch != start_epoch)
        if st._wake_event:
            st._wake_event.set()


async def scheduler():
    """Event-driven scheduler: dispatches on test completion, config change, or timer.

    Dispatch order per cycle: health checks first (finish fast, free provider
    slots), then benchmarks, then probes, then audits. Dispatches up to each
    provider's concurrent_models capacity (greedy dispatch) to prevent
    semaphore queue buildup and keep benchmarks close to their scheduled time.
    """
    if st.scheduler_running:
        return
    st.scheduler_running = True
    # Everything after the flag is set must clear it again, including a
    # cancellation during the initial delay or the error backoff. Otherwise the
    # flag stays True and no later scheduler() call will ever run.
    try:
        st._wake_event = asyncio.Event()
        st.config_changed = asyncio.Event()
        stagger_msg = ", stagger: 1 provider at a time" if st.c.benchmark_stagger else ""
        audit_msg = f"{st.c.audit_interval}s" if st.c.audit_interval else "disabled"
        archive_msg = f", auto-archive: {st.c.auto_archive_offline_duration}s" if st.c.auto_archive_enabled else ""
        st.log.info(
            "Scheduler started - benchmark: %ss, health: %ss, audit: %s, probe: %ss, max concurrent: %d%s%s (first run in %ds)",
            st.c.benchmark_interval, st.c.health_interval, audit_msg, st.c.probe_interval, st.c.max_concurrent_tests, stagger_msg, archive_msg, st.c.initial_delay,
        )
        await asyncio.sleep(st.c.initial_delay)
        _last_cleanup = time.monotonic()
        while True:
            try:
                await apply_auto_archive()
                undispatched = _iter_undispatched_models()
                # Producer backpressure: at the write batcher's hard capacity
                # the durable store cannot accept another result, so a new
                # test would only produce a result the cache must roll back.
                # Skip dispatch and wait at least one flush interval below;
                # add() also reports "rejected" in this state and
                # _persist_record then writes synchronously, so the loop can
                # neither spin nor outrun the writer.
                persist_saturated = (
                    db.write_batcher is not None and db.write_batcher.is_saturated()
                )
                dispatched = 0 if persist_saturated else _dispatch_due(undispatched)
                if dispatched:
                    st.last_run_time = time.monotonic()

                # Periodic DB cleanup: delete old results and orphaned entries
                now = time.monotonic()
                if now - _last_cleanup >= st.c.cleanup_interval:
                    _last_cleanup = now
                    try:
                        cutoff = time.time() - st.c.retention_days * 86400
                        deleted = await asyncio.to_thread(db.delete_old_results, cutoff)
                        if deleted:
                            st.log.info("DB cleanup: deleted %d old results (retention=%dd)", deleted, st.c.retention_days)
                        audit_deleted = await asyncio.to_thread(db_probe.delete_old_audit_results, cutoff)
                        if audit_deleted:
                            st.log.info("DB cleanup: deleted %d old audit results (retention=%dd)", audit_deleted, st.c.retention_days)
                        probe_deleted = await asyncio.to_thread(db_probe.delete_old_probe_results, cutoff)
                        if probe_deleted:
                            st.log.info("DB cleanup: deleted %d old probe results (retention=%dd)", probe_deleted, st.c.retention_days)
                        push_deleted = await asyncio.to_thread(db_push.delete_stale_push_subs, st.c.notif_push_retention_days)
                        if push_deleted:
                            st.log.info("DB cleanup: deleted %d stale push subscriptions (retention=%dd)", push_deleted, st.c.notif_push_retention_days)
                        reg_keys = {e["id"] for e in st.model_registry}
                        reg_providers = {e["provider"] for e in st.model_registry}
                        removed = await asyncio.to_thread(db.delete_removed_entries, reg_keys, reg_providers)
                        if removed["models"] or removed["providers"]:
                            st.log.info("DB cleanup: removed %d orphaned models (%d results), %d orphaned providers",
                                        removed["models"], removed["results"], removed["providers"])
                            for mk in list(st.model_cache.keys()):
                                if mk not in reg_keys:
                                    st.model_cache.pop(mk, None)
                            st.invalidate_metrics_cache()
                            st.invalidate_providers_cache()
                            st.invalidate_model_info_response_cache()
                        # Reclaim the pages the purges just freed and refresh
                        # the planner statistics for tables that lost a large
                        # fraction of their rows. Runs on the same writer
                        # thread the deletes use, never on the event loop.
                        await asyncio.to_thread(db.maintain_storage, {
                            "test_results": deleted + removed["results"],
                            "audit_results": audit_deleted,
                            "probe_results": probe_deleted,
                        })
                    except Exception as e:
                        st.log_error("DB cleanup error", e)

                # Ordering: dispatch first, then wait. Every cycle asks
                # _dispatch_due() what it can start and _next_due_in() when the
                # next model is due; both consult _test_type_available(), so a
                # test type that can never be dispatched reports no wait. The
                # floor below keeps a future divergence between those two
                # answers from removing this body's only await (a synchronous
                # spin would wedge the event loop).
                health_wait = _next_due_in(TEST_HEALTH, undispatched)
                bench_wait = _next_due_in(TEST_BENCHMARK, undispatched)
                audit_wait = _next_due_in(TEST_AUDIT, undispatched)
                probe_wait = _next_due_in(TEST_PROBE, undispatched)
                sleep_time = min(health_wait, bench_wait, audit_wait, probe_wait)

                # While the write batcher is saturated, one flush interval is
                # the floor: the next batch flush (or the synchronous write on
                # rejection) is what can free capacity, so waking sooner would
                # only re-check a state that cannot have changed.
                if persist_saturated:
                    sleep_time = max(sleep_time, st.c.write_batch_interval)

                # A test in flight may finish (or free a slot) at any moment.
                if (st.running_tests or st.running_health or st.running_audit or st.running_probe) and sleep_time < 1.0:
                    sleep_time = 1.0

                sleep_time = max(sleep_time, _MIN_LOOP_WAIT)
                st.next_run_time = time.monotonic() + sleep_time
                try:
                    await asyncio.wait_for(st._wake_event.wait(), timeout=sleep_time)
                except TimeoutError:
                    st.log.debug("Scheduler wait timed out after %.2fs; next cycle", sleep_time)
                else:
                    # An already-set event returns immediately; the timeout
                    # floor alone cannot bound the next cycle, so sleep it.
                    await asyncio.sleep(_MIN_LOOP_WAIT)
                st._wake_event.clear()
                st.config_changed.clear()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                st.log_error("Scheduler error", e)
                await asyncio.sleep(5.0)
    except asyncio.CancelledError:
        st.log.info("Scheduler stopped")
    finally:
        st.scheduler_running = False
