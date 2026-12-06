"""FastAPI application factory, lifespan, middleware wiring, and route registration."""

import asyncio
import html
import math
import os
import re
import time
from contextlib import asynccontextmanager, suppress

import orjson
from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match
from starlette.staticfiles import StaticFiles

import backend.db as db
import backend.db_probe as db_probe
import backend.db_push
import backend.push_service as push_service
import backend.state as st
from backend import favicons, notifications, push_routes, routes
from backend.config import (
    apply_db_changes,
    config_watcher,
    reload_config,
    warn_if_ws_origins_empty,
)
from backend.http_utils import (
    GZIP_COMPRESS_LEVEL,
    PUSH_AUTH_HEADER,
    ConditionalStaticFiles,
)
from backend.metrics import make_cache_entry
from backend.middleware import (
    DOCS_OAUTH2_REDIRECT_PATH,
    DOCS_REDOC_PATH,
    DOCS_SWAGGER_PATH,
    LIVENESS_PATH,
    REDOC_JS_URL,
    SWAGGER_UI_CSS_URL,
    SWAGGER_UI_JS_URL,
    ConnectionLimiterMiddleware,
    HeadMethodMiddleware,
    QValueGZipMiddleware,
    RequestSizeLimitMiddleware,
    SecurityHeadersMiddleware,
    ServerTimingMiddleware,
    apply_security_headers,
)
from backend.scheduler import probe_epoch_for_attempt, scheduler
from backend.schemas import (
    ClientErrorBody,
    PushSubscribeBody,
    PushTestBody,
    PushUnsubscribeBody,
    PushUpdatePrefsBody,
    StatusResponse,
)
from backend.state import (
    CARD_BUCKETS,
    MAX_BUCKETS,
    MAX_CLIENT_ID_LEN,
    MAX_HISTORY_LIMIT,
    MAX_MODEL_KEY_LEN,
    MAX_PROVIDER_FILTER_LEN,
)
from backend.stats import compute_reliability_score, entry_trends
from backend.websocket import (
    WS_MIN_TRANSPORT_FRAME_BYTES,
    websocket_endpoint,
    ws_mgr,
)

# Load config at import time so st.c is populated before module-level
# code that references st.c.app_name, st.c.static_url_prefix, etc.
# If this fails, the app cannot start - fail fast with a clear error.
try:
    reload_config()
except Exception as _config_err:
    raise SystemExit(f"FATAL: config load failed at import time: {_config_err}") from _config_err


# Generated surfaces: the history sort keys and chart views have one owner
# (db.sort_keys() / state.CHART_VIEWS); the OpenAPI parameter descriptions are
# derived, so a key cannot be documented here but rejected by the handler.
_HISTORY_SORT_KEYS = db.sort_keys()
_HISTORY_SORT_DESCRIPTION = (
    "Comma-separated sort keys for `type=history`. Valid keys: "
    + ", ".join(f"`{key}`" for key in _HISTORY_SORT_KEYS)
    + ". Prefix with `-` for descending (e.g. `-tps`)."
)
_CHART_VIEW_ENUM = list(st.CHART_VIEWS)
_CHART_VIEW_LIST = ", ".join(f"`{view}`" for view in st.CHART_VIEWS)


def _cause_list(causes) -> str:
    """Sorted, backticked rendering of a handler-owned 400 cause table."""
    return ", ".join(f"`{cause}`" for cause in sorted(causes))


def _query_400_description(owner: str, causes) -> str:
    """'Invalid query' description generated from the named cause table."""
    return f"Invalid query. The handler returns exactly these 400 causes (`{owner}`): {_cause_list(causes)}."


# F7: the OpenAPI 400 lists are generated from the tables next to the validators.
_METRICS_400_DESCRIPTION = _query_400_description("routes.METRICS_PARAM_ERRORS", routes.METRICS_PARAM_ERRORS)
_AUDIT_400_DESCRIPTION = _query_400_description("routes.AUDIT_PARAM_ERRORS", routes.AUDIT_PARAM_ERRORS)
# FastAPI's pre-handler JSON-parse 400 is not a handler cause; docs/API.md quotes
# this text. ``BODY_PARSE_400_MESSAGE`` is the one owner of the wording the
# framework answers with; the contract test drives a real undecodable body and
# requires the response body to equal it, so a framework reword fails here
# instead of silently rotting this sentence.
BODY_PARSE_400_MESSAGE = "There was an error parsing the body"
_BODY_PARSE_400 = (
    "A body the JSON parser cannot decode at all (for example an integer past "
    f"CPython's digit limit) is answered before the handler runs with the "
    f"generic 400 `{BODY_PARSE_400_MESSAGE}`, which is not a handler cause."
)
_PUSH_400_DESCRIPTION = (
    "Invalid push request. Each push route returns the subset of these shared causes that applies to the fields it accepts "
    f"(`push_routes.PUSH_REQUEST_ERRORS`, including the endpoint grammar in `push_service.PUSH_ENDPOINT_ERRORS`): {_cause_list(push_routes.PUSH_REQUEST_ERRORS)}. {_BODY_PARSE_400}"
)
# The durable-write refusals are one class: db.run_write() returns False when
# the store cannot accept the write (shutdown, or a failed transaction), and
# every write route answers the same 500 in the shared body shape. One sentence,
# interpolated into each route's declared 500.
_PUSH_WRITE_REFUSED = (
    "The durable store refused the write (for example while shutting down or "
    "after a failed transaction); the request can be retried."
)
# /api/push/validate takes `client_id` from the query string, where the declared
# max_length owns the length bound (422), so only the character checks are
# reachable 400 causes there. The body routes keep the shared table.
_PUSH_VALIDATE_400_DESCRIPTION = _query_400_description("push_routes.PUSH_VALIDATE_ERRORS", push_routes.PUSH_VALIDATE_ERRORS)
# /api/notifications spends the same client-id grammar (one cause set, one
# message per cause) and adds the `since` parser's cause, which notifications.py
# owns. Generating both from their owners keeps this description exact.
_NOTIFICATIONS_400_DESCRIPTION = (
    _PUSH_VALIDATE_400_DESCRIPTION
    + f" The `since` parser adds `{notifications.ERR_SINCE}`."
)
# The one source wording for every address-keyed served operation. The bucket
# is one IPv4 address or one IPv6 /64 (backend.ipbucket.ip_bucket), never the
# raw spelling; the OpenAPI sentences and the adapters' docstrings use it.
_PER_SOURCE_RATE_LIMIT = "Rate-limited per client source (IPv4 address or IPv6 /64)."
# The served OpenAPI declares the proof header on both push read routes; the
# handler threads that declared parameter to the one proof resolver.
_PUSH_AUTH_HEADER_DESCRIPTION = (
    "Subscription auth secret. With `client_id`, it proves push authority: only "
    "a row matching both values supplies notification prefs, history scope, or "
    "a true `/api/push/validate` answer. Optional; an absent or non-matching "
    "proof grants no authority and is never a 400."
)
# /api/model-info's only handler 400 is an explicitly empty key; the declared
# query bound answers an over-long key with 422 before the handler runs.
_MODEL_INFO_400_DESCRIPTION = (
    "Invalid model (empty `?model=`). A longer key is rejected by the declared "
    f"{MAX_MODEL_KEY_LEN}-character query bound with 422."
)


def _async_exception_handler(loop, context):
    msg = context.get("message", "Unhandled exception in async task")
    exc = context.get("exception")
    st.log_error(msg, exc)


def _probe_epoch_from_row(lpr):
    """The probe schedule epoch a restarted process seeds from a DB row.

    Delegates to ``scheduler.probe_epoch_for_attempt`` (imported here as a
    module function) so a restart and a live
    run schedule the next probe identically: a successful row seeds its own
    timestamp (next attempt one interval later), a failed row seeds
    ``ts - interval + retry_backoff`` (next attempt one backoff later, already
    due if the restart took longer than that). ``last_probe_result`` is seeded
    regardless so the failure stays visible in the UI.
    """
    if not lpr:
        return None
    return probe_epoch_for_attempt(lpr.get("ts_epoch"), lpr.get("success") is not False)


async def _persist_startup_analysis(invalid_trends=frozenset()):
    """Recompute and persist trends + reliability for the loaded cache.

    A restart must persist the same trend map the write path would: the metric
    windows are benchmark finals and the R trend splits every final check, so
    the stored reliability arrow cannot disagree with the badge after a
    restart. Extracted from ``_startup`` so the restart computation is directly
    testable.

    ``invalid_trends`` names entries whose stored ``trends_json`` was not a
    JSON object. Their durable columns are cleared unless the history just
    produced a fresh valid map. A model with no retained row at all is cleared
    too; a model whose recent window is empty only because its history is
    folded into cold chunks keeps its valid durable map/score.
    """
    trends_to_persist: dict[str, str | None] = {}
    reliability_to_persist: dict[str, float | None] = {}
    # The startup loaders are the row-existence evidence: a model with any raw
    # or cold row has a first start, a non-empty window, or a last result.
    # This distinguishes "no rows at all, clear the stale map" from "the
    # recent window is empty only because history is folded into a cold
    # chunk", without a second SQL read on the loop.
    retained = {mk for mk, entry in st.model_cache.items()
                if st.entry_has_retained_rows(entry)}
    for mk, entry in st.model_cache.items():
        new_trends = entry_trends(entry)
        if new_trends is not None:
            entry["trends"] = new_trends
        trends = entry.get("trends")
        if new_trends is not None:
            trends_to_persist[mk] = orjson.dumps(new_trends).decode()
        elif (mk in retained and isinstance(trends, dict) and trends
              and mk not in invalid_trends):
            # Empty recent window, but raw/cold rows still exist: the loaded
            # map describes retained history, not deleted rows. Rewriting the
            # same value is harmless; clearing it here would lose a valid map.
            trends_to_persist[mk] = orjson.dumps(trends).decode()
        else:
            # No surviving row (or an invalid stored shape with no history to
            # recompute from): express the clear as an explicit NULL.
            trends_to_persist[mk] = None
        rs = compute_reliability_score(mk)
        if rs is not None:
            entry["reliability_score"] = rs
            reliability_to_persist[mk] = rs
        elif mk in retained and entry.get("reliability_score") is not None:
            reliability_to_persist[mk] = entry["reliability_score"]
        else:
            reliability_to_persist[mk] = None

    if trends_to_persist or reliability_to_persist:
        persisted, cancelled = await db.run_write(
            db.persist_trends, trends_to_persist, reliability_to_persist
        )
        if cancelled:
            raise asyncio.CancelledError
        if persisted is False:
            # The replay is the restart contract: serving with unpersisted
            # trends would show a different arrow after the next restart.
            raise RuntimeError("startup trend persistence did not commit")


def _publish_model_info(all_model_info: dict) -> None:
    """Publish only the loaded metadata rows the registry still owns.

    A removed model's rows are retained on purpose
    (``metrics.purge_removed_models: false``), so the store can return a key
    the registry no longer contains. The cache bounds the API's membership:
    startup loads a row only for a registered key, and clears entries from a
    previous in-process generation first.
    """
    registered = {entry["id"] for entry in st.model_registry if entry.get("id")}
    st.model_info_cache.clear()
    st.model_info_cache.update(
        {key: row for key, row in all_model_info.items() if key in registered})
    st.log.info("Loaded model info for %d models (%d retained outside the registry)",
                len(st.model_info_cache), len(all_model_info) - len(st.model_info_cache))


def _load_entry_trends(model_key: str, state: dict, cache_entry: dict,
                       invalid_trends: set[str]) -> None:
    """Install a stored trend map only when it is a JSON object.

    A syntactically valid array/string/number is not a trend map. Leave the
    entry at its default ``{}``, remember the key so the startup analysis
    persists an explicit NULL, and log once per bad row; /api/metrics must
    never receive a non-mapping here.
    """
    trends_json = state.get("trends_json")
    if not trends_json:
        return
    try:
        loaded = orjson.loads(trends_json)
    except Exception as e:
        st.log_error(f"Corrupt trends_json in model_state for {model_key}", e)
        invalid_trends.add(model_key)
        return
    if isinstance(loaded, dict):
        cache_entry["trends"] = loaded
        return
    invalid_trends.add(model_key)
    st.log_error(
        f"Invalid trends_json shape in model_state for {model_key} "
        f"(expected an object, got {type(loaded).__name__}); "
        "the stored map was cleared",
        False,
    )


async def _startup():
    """Initialize DB, populate caches, start background tasks.

    Steps: config reload, DB init/sync, model_cache population from SQLite,
    auto-archive, trend computation, WriteBatcher start, VAPID init, push sub
    cleanup, and scheduler, BroadcastBatcher, config_watcher, favicons,
    model_info, and cold_fold task startup.
    Skips test-related tasks when MW_DISABLE_TESTS is set.
    """
    asyncio.get_running_loop().set_exception_handler(_async_exception_handler)
    # A second lifespan in the same process (tests, in-process reload) must not
    # inherit the previous shutdown: get_http_client() refuses to create a
    # client while this is set.
    st._shutting_down = False

    result = reload_config()

    # A build artifact may legitimately be absent in bare-metal development;
    # say so once at startup instead of failing the first page view (the serving
    # route answers 404) or serving an unstyled dashboard silently.
    if not st.BUILT_CSS_PATH.is_file() and not (st.FRONTEND_DIR / "tailwind.min.css").is_file():
        st.log.warning(
            "Built CSS is missing (checked BUILT_CSS_PATH and frontend/tailwind.min.css) - "
            "pages will load without styles; rebuild with `npm run build:css`"
        )

    # Opens the store and creates the db-owned write executor, so it cannot
    # run on that executor: the boot sequence stays on the default one.
    await asyncio.to_thread(db.init)
    if not await apply_db_changes(result):
        # The runtime registry is live but SQLite is not. Serving would publish
        # providers/models the durable store does not know about, so startup is
        # fatal. apply_db_changes() already logged the cause; this line adds
        # only the decision, never the DB text.
        st.log_error(
            "FATAL: database registry sync failed at startup - refusing to "
            "serve a registry that disagrees with SQLite",
            False,
        )
        raise SystemExit("FATAL: database registry sync failed at startup")
    # A durable replay that rewrites model_state rows: it must not queue behind
    # the default executor's read work, and a refusal must abort startup.
    reconciled, cancelled = await db.run_write(db.reconcile_model_state)
    if cancelled:
        raise asyncio.CancelledError
    if reconciled is False:
        raise RuntimeError("FATAL: startup state reconciliation did not commit")

    # Save reset_epoch keys - applied after model_cache is populated
    pending_reset_keys = result.get("reset_keys", set())

    # Only registered models are served or cached. Retained rows for models
    # removed from models.yaml stay durable (purge_removed_models defaults to
    # false) but must not be loaded: the history admission prices the registry,
    # not every retained key in the window.
    served_keys = {entry["id"] for entry in st.model_registry}

    (last_results, last_benchmark_results, last_successful_benchmarks,
     last_health_results, last_successful_health, latest_audit_results,
     latest_probe_results, recent_history, model_states) = await asyncio.gather(
        asyncio.to_thread(db.load_all_last_results, model_keys=served_keys),
        asyncio.to_thread(db.load_all_last_benchmark_results, model_keys=served_keys),
        asyncio.to_thread(db.load_all_last_successful_benchmarks, model_keys=served_keys),
        asyncio.to_thread(db.load_all_last_health_results, model_keys=served_keys),
        asyncio.to_thread(db.load_all_last_successful_health_results, model_keys=served_keys),
        asyncio.to_thread(db_probe.get_latest_audit_results),
        asyncio.to_thread(db_probe.get_latest_probe_results),
        asyncio.to_thread(db.load_all_recent_history, model_keys=served_keys),
        asyncio.to_thread(db.get_all_model_states),
    )

    invalid_trends: set[str] = set()
    for entry in st.model_registry:
        mk = entry["id"]
        lr = last_results.get(mk)
        lbr = last_benchmark_results.get(mk)
        lsb = last_successful_benchmarks.get(mk)
        lhr = last_health_results.get(mk)
        lsh = last_successful_health.get(mk)
        lar = latest_audit_results.get(mk)
        lpr = latest_probe_results.get(mk)
        rh = recent_history.get(mk, [])
        ms = model_states.get(mk, {})
        if lr:
            status = ms.get("status", "unknown")
            uptime_pct = ms.get("uptime_pct")
        else:
            status = "unknown"
            uptime_pct = None
        last_benchmark_epoch = lbr.get("ts_epoch") if lbr else None
        cache_entry = make_cache_entry(
            status=status,
            degraded_source=ms.get("degraded_source"),
            uptime_pct=uptime_pct,
            last_test=lbr if lbr else None,
            last_success_test=lsb if lsb else None,
            last_success_epoch=lsb.get("ts_epoch") if lsb else None,
            last_benchmark_epoch=last_benchmark_epoch,
            last_health_epoch=lhr.get("ts_epoch") if lhr else None,
            last_health_success=bool(lhr.get("available", False) and lhr.get("success", False)) if lhr else None,
            last_health_error=lhr.get("error") if lhr and not (lhr.get("available", False) and lhr.get("success", False)) else None,
            last_health_ttft_ms=lhr.get("ttft_ms") if lhr else None,
            last_health_request_id=lhr.get("request_id") if lhr else None,
            last_health_success_epoch=lsh.get("ts_epoch") if lsh else None,
            last_audit_epoch=lar.get("ts_epoch") if lar else None,
            last_audit_result=lar if lar else None,
            last_probe_epoch=_probe_epoch_from_row(lpr),
            last_probe_result=lpr if lpr else None,
            first_ts_epoch=db._known_ts(ms.get("first_ts_epoch")),
            degraded_since=db._known_ts(ms.get("degraded_since")),
            total_tests=ms.get("total_tests", 0),
            total_success=ms.get("total_success", 0),
            recent_history=rh,
            reliability_score=ms.get("reliability_score"),
            _scores_version=len(rh),
        )
        # Projection marker: presence means "this entry's sequence is the
        # durable one" (the adoption rule lives in _seed_entry_from_db). A
        # model with retained rows but no state row (a refused/quarantined
        # reconcile) has no durable sequence, so it must adopt on the first
        # write instead of stamping lifetime counters from the factory zeros.
        db._install_projection_marker(
            cache_entry, ms, has_result=bool(lr), history=rh)
        _load_entry_trends(mk, ms, cache_entry, invalid_trends)
        memo = db._pending_retry_memo(lr)
        if memo is not None:
            cache_entry["_pending_retry"] = memo
            st.log.debug(
                "%s: pending retry detected (attempt %d/%d, %.0fs ago) - "
                "will resume", mk, memo["attempt"], memo["total"],
                time.time() - (lr.get("ts_epoch") or 0))
        st.model_cache[mk] = cache_entry

    for mk, entry in st.model_cache.items():
        if entry.get("status") not in ("error", "degraded"):
            continue
        if entry.get("degraded_since") is not None:
            # Persisted by the writer (model_state.degraded_since): the single
            # owner of the outage start across restarts.
            continue
        # Legacy row (the column was added in migration v35): derive the
        # outage start from the newest result that is NOT a clean success.
        # last_test is the most recent BENCHMARK and is usually an earlier
        # success, so using it (the old behavior) overstated a fresh outage by
        # hours - startup auto-archive then archived the model immediately and
        # pruned the failures that documented the outage. A successful
        # benchmark is never allowed to define the start.
        candidates = []
        for rec in (last_benchmark_results.get(mk), last_health_results.get(mk)):
            if not rec:
                continue
            clean_success = bool(rec.get("available", False) and rec.get("success", False))
            if rec.get("degraded") or not clean_success:
                candidates.append(rec.get("ts_epoch"))
        candidates = [ts for ts in candidates if ts]
        if candidates:
            entry["degraded_since"] = max(candidates)

    from backend.scheduler import apply_auto_archive
    await apply_auto_archive()

    st.update_healthy_model_count()

    if pending_reset_keys:
        from backend.config import apply_reset_epochs
        apply_reset_epochs(pending_reset_keys)

    await _persist_startup_analysis(invalid_trends)

    st.invalidate_metrics_cache()

    db.write_batcher = db.WriteBatcher(
        flush_interval=st.c.write_batch_interval,
        max_buffer=st.c.write_batch_max_buffer,
        max_pending=st.c.write_batch_max_pending,
    )
    db.write_batcher.start()
    st.log.info(
        "WriteBatcher started (interval=%.1fs, max_buffer=%d, max_pending=%d)",
        st.c.write_batch_interval, st.c.write_batch_max_buffer, st.c.write_batch_max_pending,
    )

    all_model_info = await asyncio.to_thread(db.load_all_model_info)
    _publish_model_info(all_model_info)

    push_service.init_vapid()

    cleaned, cancelled = await db.run_write(push_service.cleanup_invalid_push_subs)
    if cancelled:
        raise asyncio.CancelledError
    if cleaned is False:
        raise RuntimeError("FATAL: push subscription cleanup did not commit")

    stale_push_subs, cancelled = await db.run_write(
        backend.db_push.delete_stale_push_subs, st.c.notif_push_retention_days)
    if cancelled:
        raise asyncio.CancelledError
    if stale_push_subs is False:
        raise RuntimeError("FATAL: stale push-subscription purge did not commit")
    if stale_push_subs:
        st.log.info("Startup: deleted %d stale push subscriptions (retention=%dd)",
                    stale_push_subs, st.c.notif_push_retention_days)

    push_subs = await asyncio.to_thread(backend.db_push.all_push_subs)
    if push_subs:
        for ps in push_subs:
            st.log.debug("Push sub: hash=%s prefs=%s created=%s", push_service.sub_hash(ps.get("endpoint", "")), ps.get("prefs", {}), ps.get("created_at"))

    warn_if_ws_origins_empty(st.c.allowed_ws_origins)

    _disable_tests = bool(os.environ.get("MW_DISABLE_TESTS"))
    if _disable_tests:
        st.log.info(
            "MW_DISABLE_TESTS set - scheduler, BroadcastBatcher, "
            "config_watcher, favicons, model_info, and cold_fold disabled")
    else:
        st._scheduler_task = st.create_task(scheduler(), name="scheduler")
        import backend.scheduler as _sched
        from backend.scheduler import BroadcastBatcher
        _sched.broadcast_batcher = BroadcastBatcher(flush_interval=st.c.write_batch_interval)
        _sched.broadcast_batcher.start()
        st.log.info("BroadcastBatcher started (interval=%.1fs)", st.c.write_batch_interval)
        if st.awatch:
            st._config_watcher_task = st.create_task(config_watcher(), name="config_watcher")
        favicons.start_favicon_fetch()
        from backend import model_info as _mi
        _mi.start_model_info_fetch()
        # Lossless cold tier: fold complete periods older than the raw window
        # into compressed chunks. Tracked like every background task, so
        # shutdown drains it; it runs on the db write executor, never on the
        # event loop and never inside the scheduler's cleanup block.
        st.create_task(db.cold_fold_loop(), name="cold_fold")

    st.log.info("Startup complete - %d models registered", len(st.model_registry))


async def _stop_write_batcher():
    """Drain the write batcher; a still-failing final flush is fatal.

    ``main`` clears the module reference first so late records take the
    synchronous path while this flush is in flight. ``WriteBatcher.stop()``
    retries its final flush; if accepted rows remain, shutting down silently
    would discard them after ``db.close``. Log the count and a bounded model
    set at CRITICAL and raise so the shutdown step reports a hard failure.
    """
    write_batcher = db.write_batcher
    db.write_batcher = None
    if write_batcher and not await write_batcher.stop():
        pending = write_batcher.pending_count()
        models = write_batcher.pending_models()
        st.log.critical(
            "WriteBatcher: final flush failed after %d attempt(s) - "
            "%d accepted row(s) lost at shutdown for models: %s",
            db._STOP_FLUSH_ATTEMPTS, pending, ", ".join(models) or "none",
        )
        raise RuntimeError(
            f"FATAL: write batcher final flush failed with {pending} "
            "accepted row(s) still buffered"
        )


async def _shutdown():
    """Graceful shutdown: notify WS clients, cancel tasks, close DB and HTTP client.

    Every step is isolated: a failing batcher stop, task cancellation, or client
    close is logged with context and must not skip the remaining steps. The DB
    close runs in a ``finally`` so the write connection and read pool are always
    released. Order: notify, cancel producers, drain both batchers, close WebSockets,
    drain tasks, then client, the model-read worker, and DB - a stalled close
    cannot delay durable work.
    """
    st._shutting_down = True

    async def step(label, fn):
        try:
            await fn()
        except Exception as e:
            st.log_error(f"Shutdown step failed: {label}", e)

    async def _notify_clients():
        await ws_mgr.shutdown_notify("restart")
        await asyncio.sleep(0.1)

    async def _cancel_task(label, task):
        if not task or task.done():
            return
        task.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await task
        except Exception as e:
            st.log_error(f"Shutdown step failed: cancel {label}", e)

    async def _drain_background_tasks():
        # Repeat because a finishing task can enqueue another. Exceptions are
        # already logged by the tracked-task done callback in state.create_task.
        for _ in range(3):
            pending = [t for t in st._background_tasks if not t.done()]
            if not pending:
                break
            _, still = await asyncio.wait(pending, timeout=2.0)
            for task in still:
                task.cancel()
            # Bounded: a task that swallows CancelledError must not hold
            # shutdown open indefinitely. Survivors are left to the interpreter.
            for task in pending:
                if task.done():
                    continue
                with suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait({task}, timeout=1.0)

    async def _stop_broadcast_batcher():
        import backend.scheduler as _sched2
        broadcast_batcher = _sched2.broadcast_batcher
        _sched2.broadcast_batcher = None
        if broadcast_batcher:
            await broadcast_batcher.stop()

    async def _close_http_client():
        if st._http_client and not st._http_client.is_closed:
            await st._http_client.aclose()

    async def _stop_push_executor():
        push_service.shutdown_push_executor()

    try:
        await step("ws shutdown notify", _notify_clients)

        for name, task in (("scheduler", st._scheduler_task),
                           ("config_watcher", st._config_watcher_task)):
            await step(f"cancel {name}", lambda t=task, n=name: _cancel_task(n, t))

        # The reference is cleared BEFORE the await: stop() snapshots the buffer
        # and awaits a thread write, and a test still finishing during that
        # window would otherwise add() to a batcher that is already stopping,
        # leaving the row in an orphaned buffer forever. With the reference
        # gone, late records take the immediate-write path while the DB is open.
        await step("write batcher stop", _stop_write_batcher)
        await step("broadcast batcher stop", _stop_broadcast_batcher)
        await step("ws close_all", lambda: ws_mgr.close_all(code=1001, reason="server restarting"))
        await step("background task drain", _drain_background_tasks)
        await step("push executor stop", _stop_push_executor)
        await step("http client close", _close_http_client)
    finally:
        await step("model read executor stop", routes.shutdown_model_reads)
        await step("db close", lambda: asyncio.to_thread(db.close))  # closes store, retires executor


@asynccontextmanager
async def lifespan(app: FastAPI):
    await _startup()
    yield
    await _shutdown()


class _HeadAwareApp(FastAPI):
    """FastAPI whose outermost boundary serves HEAD for every GET resource."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._head_shim = HeadMethodMiddleware(super().__call__)

    async def __call__(self, scope, receive, send):
        await self._head_shim(scope, receive, send)


_TAGS = [
    {"name": "Metrics", "description": "Model metrics, chart data, and history queries."},
    {"name": "Providers", "description": "Provider and model registry listings."},
    {"name": "Config", "description": "Runtime configuration and deployment version."},
    {"name": "Audit", "description": "SynBad-based audit test results."},
    {"name": "Model Info", "description": "Model capability and metadata (vision, tools, pricing, etc.)."},
    {"name": "Notifications", "description": "In-app notification history and push subscription management."},
    {"name": "Health", "description": "Service health check."},
]

# The docs pages are registered below, not by FastAPI: the stock handlers emit a
# bare inline <script> (no place for the per-request CSP nonce) and load floating
# CDN majors. `docs_url=None`/`redoc_url=None` suppress FastAPI's copies, and the
# OAuth2 redirect route is registered below because FastAPI only adds it while
# `docs_url` is set. `openapi_url` stays FastAPI's, unchanged.
app = _HeadAwareApp(
    title=st.c.app_name,
    lifespan=lifespan,
    default_response_class=JSONResponse,
    docs_url=None,
    redoc_url=None,
    swagger_ui_oauth2_redirect_url=DOCS_OAUTH2_REDIRECT_PATH,
    openapi_url="/api/openapi.json",
    openapi_tags=_TAGS,
)


class ErrorResponse(BaseModel):
    """Error body: ``{"error": "<message>"}``."""

    error: str = Field(description="Human-readable error message.")


class DeployVersion(BaseModel):
    """Body of ``/api/deploy-version``: an opaque stamp over served assets."""

    version: float = Field(
        description="Digest-derived change stamp over each served frontend "
                    "asset's path, modification time, size, and ctime.")


# Every 400/404/422/429/500 response is built from that shape
# (``http_utils.error_response`` and the three exception handlers below), so the
# served OpenAPI document declares this model for every operation's 422 and
# generated clients parse the real body instead of FastAPI's stock detail[].


def _is_declared_error_response(code) -> bool:
    """Whether an OpenAPI response key declares a 4xx/5xx response."""
    if not isinstance(code, str):
        return False
    if code in ("4XX", "5XX"):
        return True
    return len(code) == 3 and code[0] in ("4", "5") and code.isdigit()


def _install_error_response_schema(target: FastAPI) -> None:
    """Rewrite the generated document so every error response declares a body.

    FastAPI generates its stock ``HTTPValidationError`` for any operation that
    declares parameters or a body, but ``_validation_exception_handler`` rewrites
    every 422 into ``{"error": ...}``. Every other 4xx/5xx declaration defaults
    to a description with no ``content`` even though the handlers return the
    shared error object, so a generated client cannot parse 400/404/429/500/503.

    Post-processing the finished document once here keeps one owner for the
    shape: no route can publish a different body, and the generator, the
    handlers, and ``docs/API.md`` read the same declaration. A response that
    already declares content (or a component ``$ref``) is preserved untouched.
    ``/health`` and ``/livez`` answer a 503 with ``{"status": ...}``, so their
    503 gets the minimal status schema instead of the error object.
    """
    original_openapi = target.openapi

    def openapi_with_error_contract():
        schema = original_openapi()
        components = schema.setdefault("components", {}).setdefault("schemas", {})
        components[ErrorResponse.__name__] = ErrorResponse.model_json_schema()
        components[StatusResponse.__name__] = StatusResponse.model_json_schema()
        error_ref = {"$ref": f"#/components/schemas/{ErrorResponse.__name__}"}
        status_ref = {"$ref": f"#/components/schemas/{StatusResponse.__name__}"}
        for path, path_item in schema.get("paths", {}).items():
            if not isinstance(path_item, dict):
                continue
            is_status_path = path.rstrip("/") in ("/health", "/livez")
            for operation in path_item.values():
                if not isinstance(operation, dict):
                    continue
                responses = operation.get("responses")
                if not isinstance(responses, dict):
                    continue
                if "422" in responses:
                    responses["422"] = {
                        "description": "Validation error",
                        "content": {"application/json": {"schema": error_ref}},
                    }
                for code, response in responses.items():
                    if not _is_declared_error_response(code):
                        continue
                    if not isinstance(response, dict):
                        continue
                    if response.get("content") or "$ref" in response:
                        continue
                    response["content"] = {
                        "application/json": {
                            "schema": (
                                status_ref
                                if code == "503" and is_status_path
                                else error_ref
                            ),
                        },
                    }
        # Unreferenced now; leaving them would advertise a shape nothing returns.
        components.pop("HTTPValidationError", None)
        components.pop("ValidationError", None)
        return schema

    target.openapi = openapi_with_error_contract


_install_error_response_schema(app)


@app.exception_handler(Exception)
async def _global_exception_handler(request: Request, exc: Exception):
    st.log_error("Unhandled exception", exc)
    # Starlette registers this handler with ServerErrorMiddleware, which wraps
    # the app ABOVE SecurityHeadersMiddleware: this response never passes through
    # the middleware. Apply the shared header builder here so an unhandled 500
    # carries the same security and cache headers as every other response.
    headers = apply_security_headers(
        (),
        path=request.url.path,
        query_string=request.scope.get("query_string", b""),
        status_code=500,
        nonce=getattr(request.state, "csp_nonce", ""),
    )
    return JSONResponse(
        status_code=500,
        content={"error": "Internal Server Error"},
        headers={name.decode("latin-1"): value.decode("latin-1") for name, value in headers},
    )


def _allowed_methods(scope) -> set[str]:
    """Every method the route table serves for this path.

    Starlette keeps only the first PARTIAL match, so a 405 on a path with
    sibling routes (``/api/push/subscribe`` is POST + DELETE) advertised one
    method. ``route.matches`` is the router's own predicate, so the union cannot
    drift; HEAD is included because ``HeadMethodMiddleware`` serves it for
    every GET resource.
    """
    methods: set[str] = set()
    # Route matching happens at the app root: a 405 raised inside a Mount
    # carries that mount's root_path, which would hide the route from itself.
    probe = {**scope, "method": "GET", "root_path": scope.get("app_root_path", scope.get("root_path", ""))}
    for route in app.router.routes:
        route_methods = getattr(route, "methods", None)
        if route.matches(probe)[0] is Match.NONE:
            continue
        if not route_methods and isinstance(getattr(route, "app", None), StaticFiles):
            # StaticFiles serves GET and HEAD for every file; releases before
            # Starlette 1.10 raise their 405 without publishing that.
            route_methods = ("GET", "HEAD")
        methods.update(route_methods or ())
    if "GET" in methods:
        methods.add("HEAD")
    return methods


@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
    # Forward the raise site's headers: RFC 9110 requires Allow on a 405, and
    # Starlette's partial route match already sets it there. That value names
    # only the ONE partial route it kept, so merge it with every sibling route
    # for the path and sort, giving clients and tests a stable set. An empty
    # union never erases a header the raise site produced (StaticFiles mounts).
    headers = dict(exc.headers) if exc.headers else {}
    if exc.status_code == 405:
        existing = {token.strip().upper() for token in headers.get("Allow", "").split(",") if token.strip()}
        merged = sorted(existing | _allowed_methods(request.scope))
        if merged:
            headers["Allow"] = ", ".join(merged)
    return JSONResponse(status_code=exc.status_code, content={"error": str(exc.detail)}, headers=headers or None)


_LOCATION_CONTAINERS = frozenset({"query", "body", "path", "header", "cookie"})


def _validation_detail(errors) -> str:
    """One-line 422 message from Pydantic's first error.

    Only string ``loc`` parts name a field. A ``json_invalid`` error's ``loc``
    is ``("body", <byte offset>)``, so stringifying every part published the
    offset as a field name ("Invalid 15: ...") and changed with the malformed
    input. A body-level failure (non-object JSON) has no field part at all, so
    it is described as a body failure instead of printing the bare sentence.
    """
    if not errors:
        return "Validation error"
    first = errors[0]
    loc = first.get("loc", ())
    parts = [part for part in loc
             if isinstance(part, str) and part not in _LOCATION_CONTAINERS]
    msg = first.get("msg", "Validation error")
    if parts:
        return f"Invalid {'.'.join(parts)}: {msg}"
    if loc:
        return f"Invalid request body: {msg}"
    return msg


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(status_code=422, content={"error": _validation_detail(exc.errors())})


# ── Middleware (outer → inner) ────────────────────────────────────────────────

# add_middleware() prepends, so the LAST registration is the OUTERMOST wrapper.
# Security headers must be outermost: every response, including the 413 from the
# body limiter and the 503 from the connection limiter, must carry
# nosniff/frame-options/cache policy. Server-Timing is registered just inside
# it so the timing header is added after every other header decision and still
# covers the whole handler stack (it only appends a header, never removes one).
app.add_middleware(QValueGZipMiddleware, minimum_size=500, compresslevel=GZIP_COMPRESS_LEVEL)
app.add_middleware(RequestSizeLimitMiddleware)
app.add_middleware(ConnectionLimiterMiddleware)
app.add_middleware(ServerTimingMiddleware)
app.add_middleware(SecurityHeadersMiddleware)


# ── Frontend assets (excluded from OpenAPI schema) ──────────────────────────

@app.get(f"{st.c.static_url_prefix}/tailwind.min.css", include_in_schema=False)
def _built_css(request: Request):
    return routes.built_css(request)


@app.get(f"{st.c.static_url_prefix}/manifest.json", include_in_schema=False)
def _manifest():
    return routes.manifest()


@app.get(f"{st.c.static_url_prefix}/js/{{filepath:path}}", include_in_schema=False)
def _serve_js_file(request: Request, filepath: str):
    return routes.serve_js(request, f"js/{filepath}")


# The mount shares the conditional-GET owner with every ETagged route: Starlette's
# own comparison ignored `*` and repeated field lines, and its 304 dropped the
# Vary the 200 carries.
app.mount(st.c.static_url_prefix,
          ConditionalStaticFiles(directory=str(st.FRONTEND_DIR),
                                 version_resolver=routes._file_version),
          name="frontend")


# ── HTML & service worker (excluded from OpenAPI schema) ────────────────────

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def _index(request: Request):
    return routes.index(request)


@app.get("/sw.js", include_in_schema=False)
def _service_worker():
    return routes.service_worker()


# ── API documentation pages (excluded from OpenAPI schema) ──────────────────
#
# The only HTML that runs third-party code. Both pages are built here so the
# inline bootstrap carries the SecurityHeadersMiddleware nonce (FastAPI's
# helpers accept no nonce parameter) and the assets stay pinned to the exact
# versions `backend.middleware` uses for the CSP allow-list.

# An inline script has no ``src``; a ``src`` script is authorised by the pinned
# CDN origin rather than the nonce, so it must not be rewritten. The body is
# captured too: the nonce is granted by content, not by tag shape.
_INLINE_SCRIPT_RE = re.compile(
    r"<script\b(?![^>]*\bsrc\s*=)(?![^>]*\bnonce\s*=)([^>]*)>(.*?)</script\s*>",
    re.IGNORECASE | re.DOTALL,
)
# The reviewed bootstrap each generated page ships. FastAPI's builders splice
# ``title`` into <title> unescaped, so the routes escape it first; these bodies
# are what the templates emit after that, and they are the only scripts a nonce
# may authorise.
_DOCS_SWAGGER_BOOTSTRAP = ("const ui = SwaggerUIBundle(",)
_DOCS_OAUTH2_BOOTSTRAP = ("'use strict';",)

# ── Subresource Integrity for the pinned docs assets ────────────────────────
#
# The docs CSP pins the origin (``backend.middleware`` owns those URLs and the
# policy); SRI pins the exact bytes served at them. The digests below were
# computed once from the pinned jsDelivr assets and each was fetched twice
# with the same result (2026-12-04):
#
#   curl -fsSL <url> | openssl dgst -sha384 -binary | openssl base64 -A
#
# jsDelivr sends ``access-control-allow-origin: *``, so ``crossorigin=
# "anonymous"`` is what makes the digest check possible. A CDN that changes
# the bytes at a pinned path now fails the browser's check instead of running.
DOCS_ASSET_INTEGRITY: dict[str, str] = {
    SWAGGER_UI_CSS_URL: (
        "sha384-z/AtSaOHGn5MJ5auAHXUypohywlIWLBZo1jeGmhdpVIbCnFhxAH92cwdV41oyINc"
    ),
    SWAGGER_UI_JS_URL: (
        "sha384-fUpRgC19yPykTqzdrUbdAg8NTiu16NEKf9U12J+IJWCg8/1mEI8f2+PEIz60Wyd+"
    ),
    REDOC_JS_URL: (
        "sha384-w447zOpYfw/1Tv/5AK9NfHTlQIqE3RVR6KY62jCyy9zNDgO64cMwGGP1Fj0zJVf5"
    ),
}

# The one declaration of what each docs page loads. The route, the SRI step
# and the contract test all read this mapping, so a page cannot silently drop
# an expected asset or gain an undeclared cross-origin one.
_DOCS_PAGE_ASSETS: dict[str, tuple[str, ...]] = {
    DOCS_SWAGGER_PATH: (SWAGGER_UI_CSS_URL, SWAGGER_UI_JS_URL),
    DOCS_REDOC_PATH: (REDOC_JS_URL,),
}

_SRI_DIGEST_RE = re.compile(r"sha384-[A-Za-z0-9+/]{64}")
_DOCS_ASSET_TAG_RE = re.compile(r"<(?:script|link)\b[^>]*>", re.IGNORECASE)
_DOCS_ASSET_URL_RE = re.compile(r'\b(?:src|href)="([^"]+)"', re.IGNORECASE)
_SRI_ATTRIBUTE_RE = re.compile(r'\bintegrity="([^"]*)"', re.IGNORECASE)
_CROSSORIGIN_ATTRIBUTE_RE = re.compile(r'\bcrossorigin="([^"]*)"', re.IGNORECASE)
_CROSSORIGIN_VALUE = "anonymous"


def _validate_docs_asset_integrity() -> None:
    """Refuse to start with a page asset that has no pinned sha384 digest."""
    for url, digest in DOCS_ASSET_INTEGRITY.items():
        if not _SRI_DIGEST_RE.fullmatch(digest):
            raise RuntimeError(f"malformed docs asset digest for {url}: {digest!r}")
    for page, urls in _DOCS_PAGE_ASSETS.items():
        missing = [url for url in urls if url not in DOCS_ASSET_INTEGRITY]
        if missing:
            raise RuntimeError(f"{page} pins assets without a digest: {', '.join(missing)}")


_validate_docs_asset_integrity()


def _docs_url(request: Request, path: str) -> str:
    """A root-relative URL under the app's mount point (FastAPI's own rule)."""
    return request.scope.get("root_path", "").rstrip("/") + path


def _apply_docs_sri(page: HTMLResponse, assets: tuple[str, ...]) -> HTMLResponse:
    """Pin every third-party asset the page loads to its declared digest.

    ``assets`` is the page's entry in ``_DOCS_PAGE_ASSETS``. The rewrite
    fails closed: an expected asset the template stopped emitting, a digest
    missing from ``DOCS_ASSET_INTEGRITY``, an asset its route did not declare,
    or any other absolute script/stylesheet URL raises instead of serving
    browser-executable code that only the origin-level CSP constrains.
    """
    expected = set(assets)
    seen: set[str] = set()

    def _tag(match: re.Match[str]) -> str:
        tag = match.group(0)
        url_match = _DOCS_ASSET_URL_RE.search(tag)
        if not url_match:
            return tag
        url = url_match.group(1)
        if url not in DOCS_ASSET_INTEGRITY:
            if url.startswith(("http://", "https://")):
                raise RuntimeError(f"docs page loads an asset without a pinned digest: {url}")
            return tag
        if url not in expected:
            raise RuntimeError(f"docs page loads an asset its route did not declare: {url}")
        digest = DOCS_ASSET_INTEGRITY[url]
        seen.add(url)
        existing = _SRI_ATTRIBUTE_RE.search(tag)
        if existing:
            if existing.group(1) != digest:
                raise RuntimeError(f"docs page carries a stale digest for {url}")
            crossorigin = _CROSSORIGIN_ATTRIBUTE_RE.search(tag)
            if not crossorigin or crossorigin.group(1) != _CROSSORIGIN_VALUE:
                raise RuntimeError(f"docs page carries integrity without crossorigin for {url}")
            return tag
        closing = "/>" if tag.endswith("/>") else ">"
        inner = tag[:-len(closing)].rstrip()
        return f'{inner} integrity="{digest}" crossorigin="{_CROSSORIGIN_VALUE}"{closing}'

    body = page.body.decode("utf-8")
    rewritten = _DOCS_ASSET_TAG_RE.sub(_tag, body)
    missing = expected - seen
    if missing:
        raise RuntimeError(f"docs page is missing its pinned assets: {', '.join(sorted(missing))}")
    if rewritten == body:
        return page
    return HTMLResponse(rewritten, status_code=page.status_code)


def _nonce_inline_scripts(page: HTMLResponse, nonce: str, bootstraps=()) -> HTMLResponse:
    """Authorise only the generated page's own bootstrap script.

    ``bootstraps`` is the reviewed tuple of script-body prefixes FastAPI's
    template emits for this page. A body that does not start with one of them
    keeps no nonce attribute and is therefore blocked by the docs CSP: a future
    template change fails closed here instead of turning this into a generic
    script authorizer. An empty nonce means SecurityHeadersMiddleware did not
    issue one, and the page is returned unchanged.
    """
    if not nonce:
        return page
    value = html.escape(nonce, quote=True)

    def _authorised(match: re.Match) -> str:
        if not match.group(2).lstrip().startswith(bootstraps):
            return match.group(0)
        return f'<script nonce="{value}"{match.group(1)}>{match.group(2)}</script>'

    body = page.body.decode("utf-8")
    rewritten = _INLINE_SCRIPT_RE.sub(_authorised, body)
    if rewritten == body:
        return page
    return HTMLResponse(rewritten, status_code=page.status_code)


@app.get(DOCS_SWAGGER_PATH, response_class=HTMLResponse, include_in_schema=False)
def _swagger_ui(request: Request):
    page = get_swagger_ui_html(
        openapi_url=_docs_url(request, app.openapi_url),
        # The builder splices the title raw into <title>; escape before it sees
        # the value so a hostile configured app name is text, never markup.
        title=html.escape(f"{app.title} - Swagger UI", quote=True),
        swagger_js_url=SWAGGER_UI_JS_URL,
        swagger_css_url=SWAGGER_UI_CSS_URL,
        swagger_favicon_url=routes.static_asset_url(
            "icon-32.png", request.scope.get("root_path", "")),
        oauth2_redirect_url=_docs_url(request, DOCS_OAUTH2_REDIRECT_PATH),
        swagger_ui_parameters=app.swagger_ui_parameters,
        init_oauth=app.swagger_ui_init_oauth,
    )
    page = _apply_docs_sri(page, _DOCS_PAGE_ASSETS[DOCS_SWAGGER_PATH])
    return _nonce_inline_scripts(
        page, getattr(request.state, "csp_nonce", ""), _DOCS_SWAGGER_BOOTSTRAP)


@app.get(DOCS_REDOC_PATH, response_class=HTMLResponse, include_in_schema=False)
def _redoc(request: Request):
    page = get_redoc_html(
        openapi_url=_docs_url(request, app.openapi_url),
        title=html.escape(f"{app.title} - ReDoc", quote=True),
        redoc_js_url=REDOC_JS_URL,
        redoc_favicon_url=routes.static_asset_url(
            "icon-32.png", request.scope.get("root_path", "")),
        with_google_fonts=False,
    )
    page = _apply_docs_sri(page, _DOCS_PAGE_ASSETS[DOCS_REDOC_PATH])
    return _nonce_inline_scripts(page, getattr(request.state, "csp_nonce", ""))


@app.get(DOCS_OAUTH2_REDIRECT_PATH, response_class=HTMLResponse, include_in_schema=False)
def _swagger_ui_oauth2_redirect(request: Request):
    return _nonce_inline_scripts(
        get_swagger_ui_oauth2_redirect_html(),
        getattr(request.state, "csp_nonce", ""),
        _DOCS_OAUTH2_BOOTSTRAP,
    )


# ── Core API routes ──────────────────────────────────────────────────────────

@app.get("/api/providers", tags=["Providers"], summary="List providers and models",
         description="Returns all providers with their models. Optional `providers` filter to limit results to specific providers. ETag-cached when unfiltered.")
async def _list_providers(request: Request, providers: str = Query(default=None, max_length=MAX_PROVIDER_FILTER_LEN, description="Comma-separated provider name filter")):
    return await routes.list_providers(request, providers)


@app.get("/api/config", tags=["Config"], summary="Get runtime configuration",
         description="Returns color thresholds, time ranges and their defaults, intervals, and labels.")
def _get_config(request: Request):
    return routes.get_config(request)


@app.get("/api/deploy-version", tags=["Config"], summary="Get deployment version",
         description="Returns the deployment change stamp as a number, derived from each served frontend asset's path, modification time, size, and ctime (including a `MW_BUILT_CSS_PATH` stylesheet outside the frontend tree); an unchanged set is stable. Polled by the frontend to detect updates.",
         response_model=DeployVersion)
def _deploy_version():
    return routes.deploy_version()


@app.post("/api/client-error", tags=["Config"], summary="Report a client-side error",
         description="Receives error reports from the browser's `window.onerror` and `unhandledrejection` handlers. "
                     + _PER_SOURCE_RATE_LIMIT,
         responses={
             400: {"description": "Blank message (a missing `message` field is rejected by request validation with 422). " + _BODY_PARSE_400},
             429: {"description": "Rate limited"},
         })
async def _client_error(request: Request, body: ClientErrorBody):
    return await routes.handle_client_error(request, body)


@app.get("/api/metrics", tags=["Metrics"], summary="Get model metrics and chart data",
         description="**Collection mode** (no `model` param): returns all models' status, scores, trends, and optional card chart buckets. "
                     "ETag-cached. **Single-model mode** (with `model`): returns chart data (`type=card|modal`), "
                     "history table (`type=history`), or individual model detail. "
                     f"Filter by test type (`benchmark` or `health`) and chart view ({_CHART_VIEW_LIST}).",
         responses={
             400: {"description": _METRICS_400_DESCRIPTION},
             404: {"description": "Model not found"},
             503: {"description": "Too many whole-window reads in progress"},
         })
async def _get_metrics(request: Request,
                      model: str = Query(default=None, max_length=MAX_MODEL_KEY_LEN, description="Model key (`Provider::model_id`). Triggers single-model mode."),
                      type: str = Query(default=None, description="Response type (requires `model`).", json_schema_extra={"enum": ["card", "modal", "history"]}),
                      since: float = Query(default=None, ge=0, allow_inf_nan=False, description="Unix epoch (float) - only results at or after this timestamp."),
                      until: float = Query(default=None, ge=0, allow_inf_nan=False, description="Unix epoch (float) - only results at or before this timestamp."),
                      before: float = Query(default=None, ge=0, allow_inf_nan=False, description="Unix epoch (float) - history pagination cursor: rows that follow this position in the active sort direction (older for a descending time sort such as `-time`, newer for an ascending `time`)."),
                      before_id: int = Query(default=None, ge=1, le=2**63 - 1, description="Row id of the last row on the previous history page (its `row_id`). The second half of the `(before, before_id)` cursor, so rows sharing one timestamp are neither skipped nor repeated."),
                      buckets: int = Query(default=CARD_BUCKETS, ge=1, le=MAX_BUCKETS, description="Number of chart buckets for `card`/`modal` types (single-model mode)."),
                      test_type: str = Query(default="benchmark", description="Filter chart data by test type. `type=card` is benchmark-only; `modal` and `history` accept both.", json_schema_extra={"enum": ["benchmark", "health"]}),
                      view: str = Query(default="speed", description="Chart view for `card`/`modal` types. `health` requires `test_type=health`.", json_schema_extra={"enum": _CHART_VIEW_ENUM}),
                      providers: str = Query(default=None, max_length=MAX_PROVIDER_FILTER_LEN, description="Comma-separated provider names to filter collection-mode results. Tokens are trimmed; an empty filter means all providers."),
                      detail_providers: str = Query(default=None, description=f"Comma-separated provider names for per-model detail filtering (collection mode). Max {MAX_PROVIDER_FILTER_LEN} chars; a longer value returns 400 `Invalid detail_providers`. Tokens are trimmed; an empty value means summaries only."),
                      card_buckets: str = Query(default=None, description="Set to `1` to include pre-computed card chart buckets in collection-mode response. `1` is the only accepted value; any other value returns 400 `Invalid card_buckets`.", json_schema_extra={"enum": ["1"]}),
                      limit: int = Query(default=50, ge=1, le=MAX_HISTORY_LIMIT, description="Maximum history rows to return (`type=history` only). Values above `metrics.history_query_limit` are clamped to it; `has_more` reports that more rows remain."),
                      sort: str = Query(default=None, description=_HISTORY_SORT_DESCRIPTION)):
    return await routes.get_metrics(
        request, model=model, type_=type, since=since, until=until,
        before=before, before_id=before_id, buckets=buckets,
        test_type=test_type, view=view, providers=providers,
        detail_providers=detail_providers, card_buckets=card_buckets,
        limit=limit, sort=sort,
    )


@app.get("/health", tags=["Health"], summary="Service health check",
         description="Returns `200 {\"status\":\"healthy\"}` if the scheduler is alive and at least one model is online or degraded. "
                     "Returns `503` otherwise. Server-side details are omitted to prevent information leakage.",
         responses={503: {"description": "Service degraded or unhealthy"}})
def _health_check():
    return routes.health_check()


@app.get(LIVENESS_PATH, tags=["Health"], summary="Process liveness probe",
         description="Returns `200 {\"status\":\"alive\"}` while the process can serve requests, "
                     "and `503` once shutdown has begun. Never depends on provider state, so an "
                     "orchestrator will not restart the container during an upstream outage.",
         responses={503: {"description": "Shutting down"}})
def _liveness_check():
    return routes.liveness_check()


@app.get("/api/audit", tags=["Audit"], summary="Get audit test results",
         description="Without `model`: returns all models' latest audit results. "
                     "With `model`: returns latest result plus history for that model.",
         responses={400: {"description": _AUDIT_400_DESCRIPTION}})
async def _get_audit(request: Request,
                     model: str = Query(default=None, max_length=MAX_MODEL_KEY_LEN, description="Model key (`Provider::model_id`). Triggers single-model mode with history."),
                     limit: int = Query(default=50, ge=1, le=MAX_HISTORY_LIMIT, description="Maximum history rows to return (single-model mode)."),
                     since: float = Query(default=None, ge=0, allow_inf_nan=False, description="Unix epoch (float) - only return results at or after this timestamp. Single-model mode only: supplying it without `model` returns 400 `since parameter requires model parameter`.")):
    return await routes.get_audit(request, model=model, limit=limit, since=since)


@app.get("/api/model-info", tags=["Model Info"], summary="Get model capability and metadata",
         description="No params: lightweight capability summary for all models (ETag-cached). "
                     "`?model=X`: full model_info detail for a single model. "
                     "`?model=X&history=1`: same + probe history.",
         responses={
             400: {"description": _MODEL_INFO_400_DESCRIPTION},
             404: {"description": "Model not found"},
         })
async def _get_model_info(request: Request, model: str = Query(default=None, max_length=MAX_MODEL_KEY_LEN, description="Model key (`Provider::model_id`). Triggers single-model detail mode."),
                          history: int = Query(default=0, ge=0, le=1, description="Set to `1` to include probe history (single-model mode).")):
    return await routes.get_model_info(request, model, history)


# ── Notification / push routes ───────────────────────────────────────────────

@app.get("/api/vapid-key", tags=["Notifications"], summary="Get VAPID public key",
         description="Returns the VAPID public key for web push subscriptions.",
         responses={503: {"description": push_routes.ERR_PUSH_UNAVAILABLE}})
def _vapid_key():
    return push_routes.handle_vapid_key()


@app.post("/api/push/subscribe", tags=["Notifications"], summary="Subscribe to web push",
         description="Subscribe to web push notifications. " + _PER_SOURCE_RATE_LIMIT
                     + " Returns 409 if endpoint already registered to a different client.",
         responses={
             400: {"description": _PUSH_400_DESCRIPTION},
             409: {"description": push_routes.ERR_ENDPOINT_CONFLICT},
             429: {"description": f"Rate limited, or this client source already holds `notifications.push.max_per_source` subscriptions ({push_routes.ERR_SOURCE_SUB_LIMIT})"},
             500: {"description": f"{push_routes.ERR_SAVE_SUB_FAILED}. {_PUSH_WRITE_REFUSED}"},
             503: {"description": f"{push_routes.ERR_PUSH_UNAVAILABLE}, or a NEW endpoint cannot be admitted while the table is at `notifications.push.max_total` with no stale row old enough to evict ({push_routes.ERR_SUB_LIMIT}). Re-subscribing an endpoint that already exists is always accepted."},
         })
async def _push_subscribe(request: Request, body: PushSubscribeBody):
    return await push_routes.handle_push_subscribe(request, body)


@app.delete("/api/push/subscribe", tags=["Notifications"], summary="Unsubscribe from web push",
         description="Unsubscribe. With `client_id`, the request must also carry that subscription's "
                     "`auth` secret and deletes the matching subscription(s); without `client_id` the "
                     "endpoint URL itself is the bearer secret. " + _PER_SOURCE_RATE_LIMIT,
         responses={
             400: {"description": _PUSH_400_DESCRIPTION},
             429: {"description": "Rate limited"},
             500: {"description": f"{push_routes.ERR_REMOVE_SUB_FAILED}. {_PUSH_WRITE_REFUSED}"},
         })
async def _push_unsubscribe(request: Request, body: PushUnsubscribeBody):
    return await push_routes.handle_push_unsubscribe(request, body)


@app.put("/api/push/preferences", tags=["Notifications"], summary="Update notification preferences",
         description="Update notification prefs for a push subscriber. With `client_id`, the request "
                     "must also carry the subscription's `auth` secret and updates the matching "
                     "subscription(s) for that client (sync across tabs/devices). "
                     + _PER_SOURCE_RATE_LIMIT +
                     " Unknown subscriptions and mismatched credentials get the same `{\"ok\": true}` response, "
                     "so this route is not an existence oracle and never returns 404.",
         responses={
             400: {"description": _PUSH_400_DESCRIPTION + " A non-object `prefs` body is rejected by request validation with 422."},
             429: {"description": "Rate limited"},
             500: {"description": f"{push_routes.ERR_UPDATE_PREFS_FAILED}. {_PUSH_WRITE_REFUSED}"},
         })
async def _push_update_prefs(request: Request, body: PushUpdatePrefsBody):
    return await push_routes.handle_push_update_prefs(request, body)


@app.post("/api/push/test", tags=["Notifications"], summary="Send a test push notification",
         description="Sends a test push to verify the subscription works. Rate-limited globally.",
         responses={
             400: {"description": _PUSH_400_DESCRIPTION},
             429: {"description": "Rate limited"},
             502: {"description": push_routes.ERR_DELIVERY_FAILED},
             503: {"description": push_routes.ERR_PUSH_UNAVAILABLE},
         })
async def _push_test(request: Request, body: PushTestBody):
    return await push_routes.handle_push_test(request, body)


@app.get("/api/push/validate", tags=["Notifications"], summary="Validate push subscription for a client",
         description="Check whether this client still has a push subscription. Requires `client_id` plus "
                     "the subscription's `auth` secret in the `X-Push-Auth` header; every absent or "
                     "non-matching proof answers `{valid: false}` (blocks enumeration and is never a 400). "
                     "The push endpoint is a bearer capability and is never accepted or read by this route. "
                     "A `client_id` longer than "
                     + str(MAX_CLIENT_ID_LEN) +
                     " characters is rejected by the declared query bound as a 422. "
                     + _PER_SOURCE_RATE_LIMIT +
                     " Shares the per-client-source client-id lookup budget with "
                     "`/api/notifications` (`notifications.rate_limits.validate_per_minute`), "
                     "so mixed traffic cannot double the ceiling.",
         responses={
             400: {"description": _PUSH_VALIDATE_400_DESCRIPTION},
             429: {"description": "Rate limited"},
         })
async def _push_validate(request: Request,
                         client_id: str = Query(default="", max_length=MAX_CLIENT_ID_LEN, description="Client identifier (generated by the frontend, stored in localStorage)."),
                         x_push_auth: str | None = Header(default=None, alias=PUSH_AUTH_HEADER,
                                                          description=_PUSH_AUTH_HEADER_DESCRIPTION)):
    return await push_routes.handle_push_validate(request, client_id, x_push_auth)


@app.get("/api/notifications", tags=["Notifications"], summary="Get notification config and history",
         description="Returns notification config (`app_name`, `enabled`, `in_app`) and in-app notification history. "
                     "History is scoped by `client_id` **only with a matching `X-Push-Auth` proof** (the "
                     "subscription's `auth` secret): that proof supplies the preference filter and the "
                     "history scope, so without it history stays unfiltered and unscoped. `since` bounds "
                     "the returned instants. " + _PER_SOURCE_RATE_LIMIT +
                     " This route shares the client-id lookup budget (`validate_per_minute`) with "
                     "`/api/push/validate`, so alternating the two cannot double it.",
         responses={
             400: {"description": _NOTIFICATIONS_400_DESCRIPTION},
             429: {"description": "Rate limited"},
         })
def _get_notifications(request: Request,
                      since: str = Query(default=None, description="ISO 8601 datetime string - only return notifications after this timestamp."),
                      client_id: str = Query(default=None, max_length=MAX_CLIENT_ID_LEN, description="Client identifier. With a matching `X-Push-Auth` proof, scopes history to notifications after the client's subscription `created_at`."),
                      x_push_auth: str | None = Header(default=None, alias=PUSH_AUTH_HEADER,
                                                       description=_PUSH_AUTH_HEADER_DESCRIPTION)):
    return routes.get_notifications(request, since, client_id, x_push_auth)


# ── WebSocket endpoint ───────────────────────────────────────────────────────

app.websocket("/ws")(websocket_endpoint)


# ── CLI entry point ──────────────────────────────────────────────────────────

# The bare-metal runner binds loopback by default. The reverse proxy is the hard
# deployment requirement for any non-loopback exposure (see docs/DEPLOYMENT.md),
# and the container passes HOST explicitly, so this default never changes the
# image's `--host ${HOST:-0.0.0.0}` behaviour.
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080


def _runner_bind_port(environ=None) -> int:
    """The one bind-port resolver for the bare-metal runner.

    The container CMD defaults with ``${PORT:-8080}``; the bare-metal path must
    not convert an empty/whitespace value with a bare ``int()`` (an unhandled
    traceback) or pass 0/out-of-range values to uvicorn (an ephemeral or
    impossible bind). An absent ``PORT`` is the documented 8080 default; any
    present value must be an ASCII decimal port in ``1..65535``, or the runner
    exits with a named message. An empty/whitespace value is a named error too,
    never a silent fallback or an ephemeral bind. A numeric value long enough to
    hit CPython's integer-string digit limit is out of range and gets the same
    named range error instead of a raw ``ValueError``.
    """
    env = os.environ if environ is None else environ
    raw = env.get("PORT")
    if raw is None:
        return DEFAULT_PORT
    text = raw.strip()
    digits = text[1:] if text.startswith("-") else text
    if not digits or not digits.isascii() or not digits.isdigit():
        raise SystemExit("PORT must be an integer")
    try:
        port = int(text)
    except ValueError:
        # CPython refuses to convert a decimal string above its configured
        # digit limit. Such a value is unambiguously outside 1..65535, so map
        # the conversion refusal to the same named range error.
        raise SystemExit("PORT must be between 1 and 65535") from None
    if not 1 <= port <= 65535:
        raise SystemExit("PORT must be between 1 and 65535")
    return port


def _runner_bind_host(environ=None) -> str:
    """The one bind-host resolver for the bare-metal runner.

    ``HOST`` is a deployment control, so an empty or whitespace-only value is
    an unset value, never ``""``: uvicorn resolves an empty bind host to every
    interface, which would silently bypass the documented loopback default and
    the mandatory reverse proxy. An explicit ``HOST=0.0.0.0`` still passes
    through for the container's all-interface opt-in.
    """
    env = os.environ if environ is None else environ
    return (env.get("HOST") or "").strip() or DEFAULT_HOST


# (env name, uvicorn option, converter, strict lower bound, exclusive bound).
# Ping interval 0 is uvicorn's documented "disable keepalive"; a zero pong
# timeout is not a disable (it arms an immediate timeout), so it is exclusive.
# The frame ceiling floor is the app owner's worst-case UTF-8 width.
_WS_ENV_OPTIONS = (
    ("UVICORN_WS_PING_INTERVAL", "ws_ping_interval", float, 0.0, False),
    ("UVICORN_WS_PING_TIMEOUT", "ws_ping_timeout", float, 0.0, True),
    ("UVICORN_WS_MAX_SIZE", "ws_max_size", int,
     WS_MIN_TRANSPORT_FRAME_BYTES, False),
)


def _ws_options(environ=None) -> dict:
    """Validate and convert the three WS transport overrides, or exit loudly."""
    env = os.environ if environ is None else environ
    options = {}
    for env_name, option, convert, minimum, exclusive in _WS_ENV_OPTIONS:
        raw = env.get(env_name)
        if raw is None:
            continue
        try:
            value = convert(raw)
        except ValueError:
            raise SystemExit(f"{env_name} must be a valid {convert.__name__}") from None
        if convert is float and not math.isfinite(value):
            raise SystemExit(f"{env_name} must be a finite number")
        if value < minimum or (exclusive and value == minimum):
            bound = "greater than" if exclusive else "at least"
            raise SystemExit(f"{env_name} must be {bound} {minimum:g}")
        options[option] = value
    return options


if __name__ == "__main__":
    import uvicorn
    try:
        import uvloop
        uvloop.install()
    except ImportError:
        st.log.info("uvloop not available, using default event loop")
    # WS transport bounds are owned by the launch environment (the Dockerfile
    # ENV block). Read the same UVICORN_* names the CLI reads and pass them
    # only when set; absent means uvicorn's own default, never a second literal
    # here. The runner forwards the whole image-owned set: ping interval, pong
    # timeout, and the inbound frame ceiling.
    ws_options = _ws_options()
    uvicorn.run(
        "backend.main:app",
        host=_runner_bind_host(),
        port=_runner_bind_port(),
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        reload=st.c.debug,
        log_level="warning",
        **ws_options,
    )
