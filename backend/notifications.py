"""Notification dispatch, degradation detection, and in-app notification history.

Web-push delivery and the subscriber preference filter live in
backend.push_service. This module owns metric degradation/recovery detection
(TPS/TTFT), notification construction, and dispatch to webhooks, in-app
history, and WebSocket broadcast.
"""

import asyncio
import collections
import hmac
import itertools
import math
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta

import orjson

import backend.db_push as db_push
import backend.state as st
from backend.models import _registry_by_id
from backend.push_service import (
    client_id_error,
    event_toggle,
    provider_matches,
    send_push,
    should_notify,
)
from backend.security import scrub_urls, url_origin
from backend.state import (
    EVENT_LABELS,
    METRIC_LABELS,
    STATUS_LABELS,
    c,
    log,
    log_error,
    parse_instant,
    parse_model_key,
    utc_now_iso,
)
from backend.stats import display_value, tier_idx
from backend.websocket import ws_mgr

# The one `since` cause this module can raise. `routes.get_notifications` maps
# it to the shared 400 body and main.py's OpenAPI description quotes this same
# string, so the published cause and the raised cause cannot drift.
ERR_SINCE = "Invalid 'since' parameter - expected ISO 8601 datetime"

# ── Shared helpers ───────────────────────────────────────────────────────────


def _attach_degradation(target: dict, degradation: dict | None):
    """Copy degradation details into a target dict (webhook payload or history entry)."""
    if degradation:
        for k, v in degradation.items():
            if k != "event_type" and v is not None:
                target[k] = v


# ── Notification filtering ───────────────────────────────────────────────────


def effective_degraded_tier(metric: str) -> int:
    """Server-configured degradation threshold tier for a metric.

    Returns the server-level tier index only; per-subscriber filtering is
    applied by push_service.should_notify() at delivery time.
    """
    return c.notif_degraded_tps_tier if metric == "tps" else c.notif_degraded_ttft_tier


def should_notify_model(webhook_cfg: dict, model_key: str) -> bool:
    """Check if a webhook's provider/model filters match the given model key."""
    filters = webhook_cfg.get("filters", {})
    if not provider_matches(filters.get("providers", []), model_key):
        return False
    models = filters.get("models", [])
    return not (models and model_key not in models)


# ── Webhook sending ──────────────────────────────────────────────────────────

# Webhook responses are provider text: only the bounded prefix is ever read and
# logged, so a 32 MB error page cannot become a 32 MB allocation or log line.
_MAX_WEBHOOK_BODY_BYTES = 64 * 1024


async def send_webhook(webhook_cfg: dict, payload: dict):
    """Send a notification to a single webhook endpoint. Fire-and-forget with error logging.

    The endpoint name, the response body, and the exception text are external:
    each is collapsed to one bounded line before it is formatted into the log.
    When no name is configured, the label is the URL's **origin** only
    (``url_origin``): a webhook URL is a bearer capability and a Slack/Discord
    secret lives in its path, so the path, query, and userinfo must never reach
    a log line. The response snippet and the exception text are additionally
    URL-scrubbed by ``security.scrub_urls``: a proxy/404 page or a transport
    error can echo the request URL, whose path/query/userinfo is the same
    capability. Each URL becomes its origin and the exception class name is
    kept, so the record still names the failure without the secret.

    The response is streamed: a non-2xx body is read through the shared
    ``state.read_capped_body`` under ``_MAX_WEBHOOK_BODY_BYTES`` (truncating
    mode), decoded with replacement, and only the first 200 characters are
    logged. A success body is never read. The per-read timeout is the configured
    webhook timeout, so a peer that sends headers and then no body still fails
    within that budget; the response is closed on success, non-2xx, a read
    failure, and cancellation.
    """
    from backend.state import get_http_client
    url = webhook_cfg.get("url", "")
    if not url:
        return
    # One label for every log line below: the configured name, else the origin.
    # A name is free text and can itself embed a URL, so the same rule applies.
    name = scrub_urls(str(webhook_cfg.get("name", "") or url_origin(url)))
    resp = None
    try:
        headers = {"Content-Type": "application/json"}
        custom_headers = webhook_cfg.get("headers", {})
        if isinstance(custom_headers, dict):
            headers.update(custom_headers)
        body_bytes = orjson.dumps(payload)
        secret = webhook_cfg.get("secret", "")
        if secret:
            sig = hmac.new(secret.encode(), body_bytes, "sha256").hexdigest()
            headers["X-ModelWatcher-Signature"] = f"sha256={sig}"
        client = get_http_client()
        timeout = float(c.notif_webhook_timeout)
        # The httpx timeout is per socket read; this outer deadline bounds the
        # whole request, response read, and context-manager close. A peer that
        # drips one byte under the read timeout therefore cannot hold the task.
        async with asyncio.timeout(timeout):
            async with client.stream("POST", url, content=body_bytes, headers=headers,
                                     timeout=timeout) as resp:
                if resp.status_code >= 400:
                    raw = await st.read_capped_body(
                        resp, _MAX_WEBHOOK_BODY_BYTES, truncate=True)
                    text = raw.decode("utf-8", errors="replace")
                    log.warning("Webhook %s returned %d: %s", name, resp.status_code,
                                scrub_urls(text, 200))
                else:
                    log.info("Webhook %s delivered (%d)", name, resp.status_code)
    except TimeoutError:
        log.warning("Webhook %s exceeded its %gs budget", name, timeout)
    except Exception as e:
        # The class name and the origin stay: scrub_urls replaces an echoed URL
        # with its origin instead of dropping the failure. A URL-less message
        # is ordinary text and passes through single-lined and bounded.
        log.warning("Webhook %s failed: %s (%s)", name,
                    scrub_urls(str(e), 200) or "-", type(e).__name__)
    finally:
        # ``async with`` closes on every path it owns; the explicit close also
        # covers cancellation while the context manager is exiting. httpx
        # ``aclose`` is idempotent.
        if resp is not None:
            await resp.aclose()


# ── Degradation detection ───────────────────────────────────────────────────

def _detect_transition(current_tier: int | None, prev_tier: int | None, degraded_tier: int) -> str | None:
    if current_tier is None or current_tier < 0 or prev_tier is None or prev_tier < 0:
        if current_tier is not None and current_tier >= degraded_tier:
            return "initial"
        return None
    if prev_tier >= degraded_tier and current_tier < degraded_tier:
        return "recovery"
    if current_tier >= degraded_tier:
        if prev_tier < degraded_tier:
            return "initial"
        if current_tier > prev_tier:
            return "further"
    return None


# Cooldown for repeated "initial" degradation notifications (per model+metric),
# configured by notifications.metric_cooldown_seconds. "further" and "recovery"
# transitions always fire - only "initial" is rate-limited. 0 disables the
# cooldown entirely and leaves this map empty.
_METRIC_NOTIF_COOLDOWN: dict[str, float] = {}
# Cooldown for repeated status-change notifications per model, configured by
# notifications.status_cooldown_seconds. 0 disables it; offline events bypass
# the gate entirely.
_STATUS_NOTIF_COOLDOWN: dict[str, float] = {}

# The only events the status cooldown governs. Metric degradation/recovery
# events carry their own cooldown inside _check_metric_degradation; running
# them through the status gate dropped a metric recovery after any recent
# status change, and because _check_metric_degradation clears the metric's
# ``*_degraded_since`` when it emits a recovery, the dropped dispatch was
# permanent. Offline is absent on purpose: it always bypasses the gate.
_STATUS_CHANGE_EVENTS = frozenset({
    "degraded",
    "recovered",
    "partially_recovered",
    "recovered_offline",
    "recovered_degraded",
})


def _prune_cooldown(entries: dict[str, float], now: float, window: float) -> None:
    """Keep a cooldown map inside notifications.cooldown_max_entries.

    Entries older than the window can never suppress a notification, so they go
    first. A burst that still exceeds the configured bound evicts the oldest
    entries: the cap is a memory guarantee, not a promise to remember every key
    forever.
    """
    max_entries = c.notif_cooldown_max_entries
    if len(entries) <= max_entries:
        return
    stale = [k for k, v in entries.items() if now - v >= window]
    for k in stale:
        del entries[k]
    while len(entries) > max_entries:
        oldest = min(entries, key=entries.__getitem__)
        del entries[oldest]


def _status_cooldown_allows(model_key: str) -> bool:
    """Apply the configured per-model status-change cooldown.

    Offline events bypass this gate at the call site. A value of 0 allows every
    transition and leaves the map untouched.
    """
    cooldown = c.notif_status_cooldown_seconds
    if cooldown <= 0:
        return True
    now = time.time()
    last = _STATUS_NOTIF_COOLDOWN.get(model_key, 0)
    if now - last < cooldown:
        return False
    _STATUS_NOTIF_COOLDOWN[model_key] = now
    _prune_cooldown(_STATUS_NOTIF_COOLDOWN, now, cooldown)
    return True


def _check_metric_degradation(
    metric: str,
    model_key: str,
    current_value: float,
    degraded_event: str,
    recovered_event: str,
) -> dict | None:
    """Detect degradation/recovery transitions for a metric (TPS or TTFT).

    Only considers benchmark records when looking up the previous metric
    value - health TTFT is excluded from the comparison baseline. The search
    starts at index len(history)-2 because the current result has already
    been appended to recent_history by record_result_async() before this
    is called. When no previous benchmark record exists, prev_tier defaults
    to 0 (best tier) so first-ever degradation is always detected.
    Returns dict with event info if a transition is detected, else None.
    """
    if not c.notif_events.get(degraded_event, True) and not c.notif_events.get(recovered_event, True):
        return None
    degraded_tier = effective_degraded_tier(metric)
    ct = c.color_thresholds
    metric_cfg = ct.get(metric, {})
    thresholds = metric_cfg.get("thresholds", [])
    if not thresholds or degraded_tier >= len(thresholds):
        return None
    # Config validation requires the direction on every configured metric; a
    # missing key must raise instead of silently assuming "higher is better".
    higher_is_better = metric_cfg["higher_is_better"]

    current_tier = tier_idx(current_value, thresholds, higher_is_better, metric=metric)

    mc = st.model_cache.get(model_key, {})
    history = mc.get("recent_history", [])
    metric_key = "ttft_ms" if metric == "ttft" else "tps"

    prev_record = None
    for i in range(len(history) - 2, -1, -1):
        candidate = history[i]
        if not candidate or not candidate.get("success", False):
            continue
        if candidate.get("retry_attempt") is not None:
            continue
        tt = candidate.get("test_type", "benchmark")
        if tt != "benchmark":
            continue
        v = candidate.get(metric_key)
        if v is not None and v > 0:
            prev_record = candidate
            break

    prev_val = prev_record.get(metric_key) if prev_record else None
    prev_tier = tier_idx(prev_val, thresholds, higher_is_better, metric=metric) if prev_record else 0

    # A metric enters the degraded tier when it crosses the boundary BETWEEN
    # degraded_tier-1 and degraded_tier. Reporting thresholds[degraded_tier]
    # would name the next (worse) boundary, one tier away from what fired.
    threshold = thresholds[degraded_tier - 1] if degraded_tier > 0 else thresholds[0]
    base_result = {"current_value": current_value, "current_tier": current_tier, "threshold": threshold, "prev_value": prev_val, "prev_tier": prev_tier, "degraded_tier": degraded_tier}

    transition = _detect_transition(current_tier, prev_tier, degraded_tier)
    now = time.time()
    cooldown = c.notif_metric_cooldown_seconds
    if transition == "recovery" and c.notif_events.get(recovered_event, True):
        degraded_since_key = f"{metric}_degraded_since"
        result = {**base_result, "event_type": recovered_event}
        degraded_since_val = mc.get(degraded_since_key)
        if degraded_since_val:
            result["degraded_since"] = degraded_since_val
            mc[degraded_since_key] = None
        if cooldown > 0:
            _METRIC_NOTIF_COOLDOWN[f"{model_key}:{metric}"] = now
            _prune_cooldown(_METRIC_NOTIF_COOLDOWN, now, cooldown)
        return result
    if transition == "initial" and c.notif_events.get(degraded_event, True):
        ck = f"{model_key}:{metric}"
        if cooldown > 0:
            last = _METRIC_NOTIF_COOLDOWN.get(ck, 0)
            if now - last < cooldown:
                mc[f"{metric}_degraded_since"] = now
                return None
            _METRIC_NOTIF_COOLDOWN[ck] = now
            _prune_cooldown(_METRIC_NOTIF_COOLDOWN, now, cooldown)
        mc[f"{metric}_degraded_since"] = now
        return {**base_result, "event_type": degraded_event}
    if transition == "further" and c.notif_events.get(degraded_event, True):
        return {**base_result, "event_type": degraded_event}
    return None


def check_tps_degradation(model_key: str, current_tps: float) -> dict | None:
    """Check TPS degradation/recovery transitions."""
    return _check_metric_degradation("tps", model_key, current_tps, "degraded_tps", "recovered_tps")


def check_ttft_degradation(model_key: str, current_ttft_ms: float) -> dict | None:
    """Check TTFT degradation/recovery transitions."""
    return _check_metric_degradation("ttft", model_key, current_ttft_ms, "degraded_ttft", "recovered_ttft")


# ── Notification dispatch ────────────────────────────────────────────────────

_notif_history: collections.deque[dict] = collections.deque()
_notif_history_lock = threading.Lock()  # sole cross-thread owner of the deque
# Notification ids are read-state keys that outlive this process: the client
# keeps the ids it has seen in localStorage. A counter that restarted at 1 on
# every boot let a new "n1" be suppressed as already read by a previous process
# (and a push delivered while a tab was closed could be missing from the
# history merge). The boot token makes the id namespace disjoint across boots;
# `itertools.count` keeps it unique within one and increments atomically in
# CPython, so a cross-thread writer cannot mint a duplicate. Format stays opaque.
_NOTIF_BOOT_ID: str = uuid.uuid4().hex
_notif_id_counter = itertools.count(1)


def _next_notification_id() -> str:
    """The single owner of notification ids (WS broadcast and history share it)."""
    return f"n{_NOTIF_BOOT_ID}-{next(_notif_id_counter)}"

_EVENT_LABELS = EVENT_LABELS
_METRIC_LABELS = METRIC_LABELS
_STATUS_LABELS = STATUS_LABELS


def _fmt_tps(val):
    """TPS as the console prints it: display_precision, one decimal."""
    return f"{display_value('tps', val):.1f} t/s"


def _fmt_ms_number(v: float) -> str:
    """Millisecond text with sub-millisecond signal, mirroring the frontend.

    At or above 1 ms the value is already at display precision (0.1 ms); below
    it, the raw 2-3 decimal signal is kept (0.02 ms is real), and a positive
    value below resolution never collapses to "0".

    Rounding matches ``format.js::_fmtMsNumber`` (``Math.round``): half-up, not
    Python's half-even ``round``. The two disagreed on values that were not
    already pre-rounded by ``display_value`` (1.25 -> "1.2" vs "1.3", 29.95 ->
    "29.9" vs "30.0"), and the executed parity table in
    ``test_measurement_parity.py`` now holds them together.
    """
    if v is None or not math.isfinite(v) or v < 0:
        return "--"
    if v == 0:
        return "0"
    if v >= 1:
        scaled = v * 10
        # A finite value can still overflow the one-decimal scaling; print the
        # same placeholder as a non-finite input instead of "Infinity".
        if not math.isfinite(scaled):
            return "--"
        rounded = math.floor(scaled + 0.5) / 10
        return str(int(rounded)) if float(rounded).is_integer() else f"{rounded:.1f}"
    if v < 0.001:
        return "<0.001"
    trimmed = f"{v:.3f}".rstrip("0").rstrip(".")
    decimals = len(trimmed.split(".")[1]) if "." in trimmed else 0
    return trimmed if decimals >= 2 else f"{v:.2f}"


def _fmt_seconds(seconds: float) -> str:
    """Seconds at the classified value's own resolution (four decimals, trimmed).

    Four decimals round-trip the 0.1 ms display resolution, so 4996 ms prints
    "4.996", not "5.00": the reader's number still classifies as the tier the
    label names. Trailing zeros are trimmed but at least two decimals stay.
    """
    trimmed = f"{seconds:.4f}".rstrip("0").rstrip(".")
    decimals = len(trimmed.split(".")[1]) if "." in trimmed else 0
    return trimmed if decimals >= 2 else f"{seconds:.2f}"


def _fmt_ttft(ms, metric="ttft"):
    """TTFT as the console prints it, at a precision that keeps its tier.

    ``metric`` is the display-spec key; every latency metric shares the
    millisecond rule (format.js::_fmtMs), so the default covers TTFT and the
    raw_*_ms family resolves through its own identical spec.
    """
    if ms is None:
        return None
    value = display_value(metric, ms)
    if value < 1000:
        return f"{_fmt_ms_number(value)}ms"
    return f"{_fmt_seconds(value / 1000)}s"


def _fmt_metric_value(metric: str, value, *, estimated: bool = False) -> str:
    """Format a critical metric exactly as the card tooltip prints it.

    One precision owner: ``stats.display_value`` (the mirror of
    format.js::displayValue) decides the printed number and the metric's
    configured unit decides the suffix, so the notification body and the
    dashboard cannot disagree about the value that triggered a degradation.
    ``estimated`` only applies to ``effective_itl_tail_ratio``: a ratio whose
    median fell below 1 ms is printed with the same ``~`` marker the tooltip
    uses. No other metric carries that flag.
    """
    label = _METRIC_LABELS.get(metric, metric)
    if value is None:
        return label
    shown = display_value(metric, value)
    if metric == "tps":
        return f"{label}: {_fmt_tps(value)}"
    if metric == "ttft" or metric.endswith("_ms"):
        formatted = _fmt_ttft(value, metric)
        return f"{label}: {formatted}" if formatted else label
    if metric == "effective_itl_tail_ratio":
        return f"{label}: {'~' if estimated else ''}{shown:.1f}×"
    if metric == "chunk_token_ratio":
        return f"{label}: {shown:.1f}×"
    if metric == "chunk_token_cv":
        return f"{label}: {shown:.2f}"
    if metric == "burst_arrival_pct":
        return f"{label}: {shown:.1f}%"
    if metric == "stall_count":
        return f"{label}: {int(shown)}"
    return f"{label}: {shown}"


def _fmt_duration(seconds: float) -> str:
    """Format elapsed seconds as compact human-readable duration (e.g. '2h 15m', '1d 3h')."""
    s = max(0, int(seconds))
    if s < 60:
        return "<1m"
    m, _ = divmod(s, 60)
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m}m" if m else f"{h}h"
    d, h = divmod(h, 24)
    if d < 7:
        return f"{d}d {h}h" if h else f"{d}d"
    w, d = divmod(d, 7)
    if w < 4:
        return f"{w}w {d}d" if d else f"{w}w"
    mo, w = divmod(w, 4)
    return f"{mo}mo {w}w" if w else f"{mo}mo"


def _fmt_transition(before: str, after: str) -> str:
    """Format a before→after transition for notification bodies."""
    if before and after:
        return f"Before: {before} → Current: {after}"
    if after:
        return f"Current: {after}"
    return ""


def _build_status_body(degradation: dict | None) -> str:
    """Build notification body for a status transition event (recovered/offline/degraded)."""
    deg = degradation or {}
    prev_raw = deg.get("prev_status") or ""
    cur_raw = deg.get("new_status") or ""
    prev = _STATUS_LABELS.get(prev_raw, prev_raw)
    cur = _STATUS_LABELS.get(cur_raw, cur_raw)
    since = deg.get("degraded_since")
    if since and prev:
        elapsed = _fmt_duration(time.time() - since)
        prev = f"{prev} ({elapsed})"
    return _fmt_transition(prev, cur)



def _build_notif_title(provider_name: str, model_name: str, event_type: str) -> str:
    """Standardized notification title: 'Provider - ModelName - ShortDesc'."""
    label = _EVENT_LABELS.get(event_type, event_type)
    parts = [p for p in (provider_name, model_name) if p]
    model_str = " - ".join(parts) or "Unknown"
    return f"{model_str} - {label}"


def _build_degradation_body(degradation: dict | None, fmt_val, tier_labels: list[str]) -> str:
    """Build notification body for a metric degradation/recovery event.

    fmt_val formats current/previous values (e.g. _fmt_tps or _fmt_ttft).
    tier_labels are the configured tier label strings
    (e.g. ['Excellent', 'Good', 'OK', 'Bad', 'Critical']).
    """
    if not degradation:
        return ""

    def _format_val(val, tier_idx):
        f = fmt_val(val) if val is not None else None
        lbl = tier_labels[tier_idx] if tier_idx is not None and tier_idx < len(tier_labels) else None
        return f"{f} ({lbl})" if f and lbl else (f or "")

    prev_str = _format_val(degradation.get("prev_value"), degradation.get("prev_tier"))
    cur_str = _format_val(degradation.get("current_value"), degradation.get("current_tier"))
    return _fmt_transition(prev_str, cur_str)


def _build_notif_body(event_type: str, degradation: dict | None, tier_labels: list[str]) -> str:
    """Build notification body text for any event type."""
    deg = degradation or {}
    if event_type == "degraded":
        transition = _build_status_body(deg)
        reason = deg.get("degraded_reason") or ""
        if "critical_tier" in reason:
            critical_metrics = deg.get("critical_metrics") or []
            metric_values = deg.get("metric_values") or {}
            tail_estimated = bool(deg.get("effective_itl_tail_ratio_estimated"))
            parts = [
                _fmt_metric_value(
                    m, metric_values.get(m),
                    estimated=tail_estimated and m == "effective_itl_tail_ratio",
                )
                for m in critical_metrics if metric_values.get(m) is not None
            ]
            detail = ("Critical metrics: " + ", ".join(parts)) if parts else "Critical metrics reached."
        elif "stream_error" in reason:
            detail = "Stream interrupted after tokens were received. Metrics are computed from partial output."
        elif "insufficient_output" in reason:
            detail = "Output below minimum threshold for reliable metrics. Too few tokens or chunks received."
        elif "test_retry" in reason:
            detail = "Test failed, retrying."
        else:
            detail = "Performance below acceptable thresholds."
        return f"{transition}. {detail}" if transition else detail

    if event_type in ("degraded_tps", "recovered_tps", "degraded_ttft", "recovered_ttft"):
        fmt_fn = _fmt_tps if "tps" in event_type else _fmt_ttft
        return _build_degradation_body(degradation, fmt_fn, tier_labels)

    if event_type == "offline":
        transition = _build_status_body(deg)
        err = deg.get("error") or ""
        detail = err[:200] if err else "Failed its most recent test."
        return f"{transition}. {detail}" if transition else detail

    if event_type in ("recovered", "recovered_offline", "recovered_degraded", "partially_recovered"):
        return _build_status_body(deg)

    if event_type == "provider_changed":
        action = deg.get("action", "added")
        models = deg.get("models") or []
        if action == "removed":
            return "Provider removed." + (f" Models: {', '.join(models)}" if models else "")
        if models:
            return "Models: " + ", ".join(models)
        return "New provider configured."

    if event_type == "model_changed":
        action = deg.get("action", "added")
        model_name = deg.get("model_name") or ""
        if action == "removed":
            return f"Model removed: {model_name}" if model_name else "Model removed."
        return f"New model: {model_name}" if model_name else "New model added."

    return ""


def _dispatch_webhooks(event_type: str, model_key: str, provider_name: str, model_name: str, uptime_pct: float | None, degradation: dict | None):
    payload = {
        "event": event_type,
        "model_key": model_key,
        "model_name": model_name,
        "provider": provider_name,
        "timestamp": utc_now_iso(),
        "uptime_pct": uptime_pct,
        "url": c.site_url,
    }
    _attach_degradation(payload, degradation)
    for wh in c.notif_webhooks:
        wh_events = wh.get("events", {})
        # Split recovery events inherit the webhook's coarse `recovered` toggle
        # when they have no explicit entry; see push_service.event_toggle.
        if not event_toggle(wh_events, event_type):
            continue
        if not should_notify_model(wh, model_key):
            continue
        st.create_task(send_webhook(wh, payload), name=f"webhook:{wh.get('name','?')}")


def _dispatch_push(title: str, body: str, tag: str, event_type: str,
                   model_key: str, degradation: dict | None) -> None:
    """Schedule one push fan-out without blocking the result pipeline.

    Push is the only notification channel with a network budget
    (``notifications.push.dispatch_timeout``). Awaiting it inside
    ``BroadcastBatcher.flush`` made the next ``result_batch`` wait behind five
    changed models' deliveries, and awaiting it inside ``run_test`` held the
    global + provider gates for the whole budget. It follows the webhook
    channel's contract: fire-and-forget through the tracked task set, so
    shutdown drains it before the push pools close.
    """
    st.create_task(
        send_push(title, body, tag=tag, event_type=event_type,
                  model_key=model_key, degradation=degradation),
        name=f"push:{model_key}",
    )


def _record_in_app_history(notif_id: str, event_type: str, model_key: str, title: str, body: str, degradation: dict | None, display_type: str | None = None) -> dict:
    entry = {"id": notif_id, "timestamp": utc_now_iso(), "model_key": model_key,
             "event_type": event_type, "message": title, "body": body}
    _attach_degradation(entry, degradation)
    if display_type and display_type != event_type:  # complete before publish
        entry["display_type"] = display_type
    with _notif_history_lock:  # append + cap-pop are one publication
        _notif_history.append(entry)
        while len(_notif_history) > c.notif_in_app_history_size:
            _notif_history.popleft()
    return entry


def history_snapshot() -> list[dict]:
    with _notif_history_lock:
        return list(_notif_history)


async def _broadcast_ws_notification(event_type: str, model_key: str, degradation: dict | None, entry: dict):
    if not c.notif_in_app_enabled:
        return
    def notif_filter(prefs):
        # should_notify grounds an absent anchor at the observation instant;
        # same rule push and history apply after their durable-row projection.
        return should_notify(prefs, event_type, model_key, degradation)
    await ws_mgr.broadcast({"type": "notification", "notification": entry}, filter_fn=notif_filter)


async def notify_status_change(model_key: str, event_type: str, uptime_pct: float | None = None, degradation: dict | None = None):
    """Central notification dispatcher for status changes.

    Handles push, webhooks, in-app history, and WS broadcast. Splits
    "recovered" into recovered_offline / recovered_degraded for per-subscriber
    prefs while the server config uses a single "recovered" toggle. Applies the
    status-change cooldown to the status-event family only (offline bypasses it;
    metric degradation/recovery events carry their own cooldown). Enriches
    degradation with degraded_since for recovery grounding.
    """
    try:
        if not c.notif_enabled:
            log.info("Notification for %s (%s) skipped: notifications disabled", model_key, event_type)
            return

        if event_type in ("recovered", "partially_recovered"):
            prev_status = (degradation or {}).get("prev_status")
            split_event = "recovered_offline" if prev_status == "error" else "recovered_degraded"
        else:
            split_event = event_type

        # Server config uses a single "recovered" toggle for all recovery
        # variants; per-subscriber prefs support the split
        # (recovered_offline/recovered_degraded).
        config_event = "recovered" if split_event in ("recovered_offline", "recovered_degraded") else split_event
        if not c.notif_events.get(config_event, True):
            log.info("Notification for %s (%s) skipped: event type disabled in config", model_key, event_type)
            return

        if event_type in _STATUS_CHANGE_EVENTS and not _status_cooldown_allows(model_key):
            log.info("Notification for %s (%s) skipped: status cooldown", model_key, event_type)
            return

        if split_event in ("recovered", "recovered_offline", "recovered_degraded", "partially_recovered", "recovered_tps", "recovered_ttft"):
            mc = st.model_cache.get(model_key, {})
            degraded_since = mc.get("degraded_since") or mc.get("tps_degraded_since") or mc.get("ttft_degraded_since")
            if degraded_since:
                if degradation is None:
                    degradation = {}
                degradation.setdefault("degraded_since", degraded_since)

        notif_id = _next_notification_id()
        provider_name, model_id = parse_model_key(model_key)
        reg_entry = _registry_by_id.get(model_key)
        model_name = reg_entry["name"] if reg_entry else model_id

        # No subscriber count here: building it called push_subscribers() on the
        # event loop, and a cache miss turned one log field into a blocking
        # SQLite read on the scheduler loop (51 ms measured cold). The push
        # fan-out logs sent/skipped/failed of N subs at DEBUG on its own thread.
        log.info("Notification: %s (%s) %s", split_event, event_type, model_key)

        tier_labels = [t.get("label", str(i)) for i, t in enumerate(c.color_thresholds.get("tiers", []))]
        # A recovery into degraded is titled by what the body says; the
        # delivery, toggle, and grounding event stays the split recovery.
        partial = (event_type in ("recovered", "partially_recovered")
                   and (degradation or {}).get("new_status") == "degraded")
        display_event = "partially_recovered" if partial else split_event
        title = _build_notif_title(provider_name, model_name, display_event)
        body = _build_notif_body(split_event, degradation, tier_labels)

        _dispatch_push(title, body, tag=f"mw-{model_key}", event_type=split_event,
                       model_key=model_key, degradation=degradation)
        _dispatch_webhooks(split_event, model_key, provider_name, model_name, uptime_pct, degradation)
        entry = _record_in_app_history(notif_id, split_event, model_key, title, body, degradation, display_event)
        await _broadcast_ws_notification(split_event, model_key, degradation, entry)
    except Exception as e:
        log_error(f"Notification dispatch failed for {model_key}", e)


async def _dispatch_registry_notification(
    event_type: str,
    model_key: str,
    provider: str,
    model_name: str,
    degradation: dict,
):
    """Shared dispatch for registry change notifications (push + webhooks + history + WS)."""
    if not c.notif_events.get(event_type, True):
        return
    notif_id = _next_notification_id()
    tier_labels = [t.get("label", str(i)) for i, t in enumerate(c.color_thresholds.get("tiers", []))]
    action = degradation.get("action", "added")
    action_label = action.capitalize()
    if event_type == "provider_changed":
        title = f"{provider} - Provider {action_label}"
    else:
        title = f"{provider} - {model_name} - Model {action_label}"
    body = _build_notif_body(event_type, degradation, tier_labels)
    tag = f"mw-{model_key}-{action}"
    log.info("Notification: %s(%s) %s", event_type, action, model_key)
    _dispatch_push(title, body, tag=tag, event_type=event_type,
                   model_key=model_key, degradation=degradation)
    _dispatch_webhooks(event_type, model_key, provider, model_name, None, degradation)
    entry = _record_in_app_history(notif_id, event_type, model_key, title, body, degradation)
    await _broadcast_ws_notification(event_type, model_key, degradation, entry)


async def notify_registry_changes(
    added_model_keys: list[str],
    removed_model_keys: list[str],
    old_provider_names: set[str],
    current_provider_names: set[str],
    old_model_names: dict[str, str],
):
    """Dispatch notifications for provider/model additions and removals.

    - New provider (not in old_provider_names): provider_changed action=added
    - Removed provider (in old but not current): provider_changed action=removed
    - Model added to existing provider: model_changed action=added
    - Model removed from existing provider: model_changed action=removed
    """
    if not c.notif_enabled or not st.scheduler_running:
        log.debug("Registry notification skipped: enabled=%s scheduler=%s added=%d removed=%d", c.notif_enabled, st.scheduler_running, len(added_model_keys), len(removed_model_keys))
        return
    if not added_model_keys and not removed_model_keys:
        return
    log.info("Registry changes: %d added, %d removed", len(added_model_keys), len(removed_model_keys))
    removed_by_provider: dict[str, list[tuple[str, str]]] = {}
    new_provider_models: dict[str, list[str]] = {}

    for mk in removed_model_keys:
        provider, model_id = parse_model_key(mk)
        removed_by_provider.setdefault(provider, []).append((mk, old_model_names.get(mk, model_id)))

    fully_removed_providers = old_provider_names - current_provider_names

    for provider in fully_removed_providers:
        try:
            model_names = [name for _, name in removed_by_provider.get(provider, [])]
            await _dispatch_registry_notification(
                "provider_changed", f"{provider}::", provider, "",
                {"provider": provider, "models": model_names, "action": "removed"},
            )
        except Exception as e:
            log_error(f"Registry notification failed for {provider}", e)

    for mk in added_model_keys:
        provider, model_id = parse_model_key(mk)
        reg_entry = _registry_by_id.get(mk)
        model_name = reg_entry["name"] if reg_entry else model_id
        is_new_provider = provider not in old_provider_names
        try:
            if is_new_provider:
                new_provider_models.setdefault(provider, []).append(model_name)
            else:
                await _dispatch_registry_notification(
                    "model_changed", mk, provider, model_name,
                    {"provider": provider, "model_name": model_name, "action": "added"},
                )
        except Exception as e:
            log_error(f"Registry notification failed for {mk}", e)

    for provider, model_names in new_provider_models.items():
        try:
            await _dispatch_registry_notification(
                "provider_changed", f"{provider}::", provider, "",
                {"provider": provider, "models": model_names, "action": "added"},
            )
        except Exception as e:
            log_error(f"Registry notification failed for {provider}", e)

    for provider, models in removed_by_provider.items():
        if provider in fully_removed_providers:
            continue
        for mk, model_name in models:
            try:
                await _dispatch_registry_notification(
                    "model_changed", mk, provider, model_name,
                    {"provider": provider, "model_name": model_name, "action": "removed"},
                )
            except Exception as e:
                log_error(f"Registry notification failed for {mk}", e)


def build_notifications_payload(since: str | None = None, client_id: str | None = None) -> dict:
    """Build the /api/notifications payload (config + scoped history).

    Pure domain payload: the HTTP adapter owns status codes and serialisation,
    so this module never imports a transport helper.

    History is scoped by the client's **first** subscription (transparent - a
    resubscribe must not hide notifications the subscriber already received)
    and by the optional ``since`` instant. The prefs used to filter it come
    from the client's **newest** row, so current choices govern while scope
    stays at the earliest ``created_at``. Server-side config is stripped to
    app_name, enabled, and in_app settings to prevent information leakage.

    Raises ``ValueError`` describing the invalid input for ``client_id`` or
    ``since``; the route maps that to a 400. The client-identifier rule is
    ``push_service.client_id_error`` - the same grammar and the same cause
    strings ``/api/push/validate`` answers, so one value cannot be a 200 here
    and a 400 there.
    """
    cause = client_id_error(client_id) if client_id is not None else None
    if cause:
        raise ValueError(cause)
    cutoff = datetime.now(UTC) - timedelta(days=c.notif_in_app_retention_days)
    min_ts = cutoff
    if since:
        try:
            min_ts = max(parse_instant(since), cutoff)
        except (ValueError, TypeError):
            raise ValueError(ERR_SINCE) from None
    client_sub = db_push.get_push_sub_by_client(client_id) if client_id else None
    created_scope = db_push.get_push_history_created_at(client_id) if client_sub else None
    if created_scope:
        try:
            min_ts = max(min_ts, datetime.fromtimestamp(created_scope, tz=UTC))
        except (ValueError, TypeError, OSError, OverflowError):
            log.debug("Notification history: invalid subscription created_at")
    history = []
    for n in history_snapshot():  # cross-thread copy; never iterate the deque
        try:
            if parse_instant(n.get("timestamp", "")) > min_ts:
                history.append(n)
        except (ValueError, TypeError):
            log.debug("Notification history: skipping an unparsable timestamp")
    history = history[-c.notif_in_app_api_response_cap:]
    prefs = db_push.prefs_with_grounding(
        client_sub.get("prefs"), client_sub.get("created_at")) if client_sub else None
    if prefs:
        def _history_filter(n):
            _std_keys = {"id", "timestamp", "model_key", "event_type", "message", "body", "display_type"}
            deg = {k: v for k, v in n.items() if k not in _std_keys and v is not None} or None
            return should_notify(prefs, n.get("event_type", ""), n.get("model_key", ""), deg)
        history = [n for n in history if _history_filter(n)]
    return {
        "app_name": c.app_name,
        "enabled": c.notif_enabled,
        "in_app": {
            "enabled": c.notif_in_app_enabled,
            "toast_duration_ms": c.notif_in_app_toast_ms,
            "history_size": c.notif_in_app_history_size,
        },
        "history": history,
    }
