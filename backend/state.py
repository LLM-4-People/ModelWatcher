"""Shared mutable state, paths, and core constants.

Root of the dependency tree - no imports from other backend modules.
All domain modules import from here.
"""

import asyncio
import logging
import math
import sys
import threading
import time
import traceback
import zlib
from collections import OrderedDict, deque
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

if sys.platform == "win32":
    import mimetypes
    mimetypes.add_type("application/javascript", ".js")
    mimetypes.add_type("application/javascript", ".mjs")

import os as _os

if _os.environ.get("TZ"):
    import time as _time
    _time.tzset()

# ── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("modelwatcher")

# Suppress framework loggers at import time (before uvicorn starts).
# uvicorn.error at ERROR suppresses WatchFiles reload messages (WARNING level).
for _fw_name, _fw_level in [("uvicorn", logging.WARNING), ("uvicorn.error", logging.ERROR),
                             ("uvicorn.access", logging.WARNING), ("httpx", logging.WARNING), ("httpcore", logging.WARNING)]:
    logging.getLogger(_fw_name).setLevel(_fw_level)


# ── Shared log flood guard ───────────────────────────────────────────────────
#
# One guard at the logging choke point, keyed on the message TEMPLATE
# (``record.msg`` with formatting args excluded) and level. A public probe such
# as /health, or an unauthenticated WS peer, can emit one template tens of
# thousands of times per second while its rendered args differ per event (host,
# length, counter); keying on the formatted text would defeat the guard. The
# first occurrence in each window is always kept, the next ``LOG_FLOOD_BURST``
# occurrences are kept, and the rest are counted. When the window rolls, the
# next emitted record of that template carries one
# ``(suppressed N similar in the previous Xs)`` suffix. ERROR and CRITICAL are
# never suppressed: the failure that explains an outage must never be lost.
# The key table is a bounded LRU, so a stream of distinct templates costs at
# most ``LOG_FLOOD_MAX_KEYS`` entries.
#
# These are fixed safety invariants, not per-deployment settings. The guard is
# what keeps the log path bounded while a public endpoint is abused; the values
# preserve ordinary one-off warnings while turning a burst of thousands of
# lines into a handful. Making them app.yaml keys would add mandatory config
# and repeat the v1.2.x rollback hazard, and an operator cannot calibrate them
# from the deployment.
LOG_FLOOD_WINDOW_SECONDS = 5.0
LOG_FLOOD_BURST = 3
LOG_FLOOD_MAX_KEYS = 1024


class _FloodGuard(logging.Filter):
    """Collapse repeated non-error records; see the constants above.

    ``clock`` is injectable so tests can drive window rolls without sleeping.
    One lock protects the table because logging can run from worker threads.
    ``reset()`` clears it for test isolation.

    ERROR/CRITICAL always pass because they report process failures that must
    not be hidden. A log sink whose template and text are controlled by an
    unauthenticated client therefore logs at WARNING, so this budget applies
    (``routes.handle_client_error`` is the shipped example).
    """

    def __init__(self, clock=time.monotonic):
        super().__init__()
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, int, str], list] = OrderedDict()

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.levelno >= logging.ERROR:
                return True
            key = (record.name, record.levelno, str(record.msg))
            now = self._clock()
            with self._lock:
                entry = self._entries.get(key)
                if entry is None or now - entry[0] >= LOG_FLOOD_WINDOW_SECONDS:
                    suppressed = entry[2] if entry is not None else 0
                    if entry is None and len(self._entries) >= LOG_FLOOD_MAX_KEYS:
                        self._entries.popitem(last=False)
                    self._entries[key] = [now, 1, 0]
                    self._entries.move_to_end(key)
                    if suppressed:
                        self._append_summary(record, suppressed)
                    return True
                self._entries.move_to_end(key)
                entry[1] += 1
                if entry[1] <= LOG_FLOOD_BURST:
                    return True
                entry[2] += 1
                return False
        except Exception:
            # A logging filter must never break the caller or hide the record.
            return True

    @staticmethod
    def _append_summary(record: logging.LogRecord, suppressed: int) -> None:
        """Attach the one summary suffix without touching the caller's args.

        Appending to the template (instead of rendering the record) leaves
        ``record.args`` intact, so handlers still format the original values;
        the extra suffix carries no placeholders. The mutation is confined to
        this record, which is already being emitted by the guard.
        """
        suffix = (f" (suppressed {suppressed} similar in the previous "
                  f"{LOG_FLOOD_WINDOW_SECONDS:g}s)")
        try:
            record.msg = f"{record.msg}{suffix}"
        except Exception:
            # Never emit an unformattable record; the summary is best-effort.
            record.msg = "<log message omitted: flood summary failed>"


def _scrub_log_value(value, scrub):
    """Apply ``scrub`` to every string inside one log argument, preserving shape.

    ``logging`` accepts a mapping for ``%``-style formatting and callers pass
    lists/tuples/dicts as single args, so the rule has to reach nested strings.
    Non-strings are returned unchanged; containers keep their type. A scrubber
    failure propagates to ``_ScrubExceptionUrls.filter``, which fails closed.
    """
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, tuple):
        return tuple(_scrub_log_value(item, scrub) for item in value)
    if isinstance(value, list):
        return [_scrub_log_value(item, scrub) for item in value]
    if isinstance(value, dict):
        return {_scrub_log_value(key, scrub): _scrub_log_value(item, scrub)
                for key, item in value.items()}
    return value


class _ScrubExceptionUrls(logging.Filter):
    """Render every log record's external text through the shared scrubbers.

    ``log_error(msg, exc)`` keeps ``exc_info`` for structured diagnostics, but
    a formatter renders ``str(exc)`` from it - and a transport or subprocess
    error can embed the request URL whose path/query/userinfo is a bearer
    capability, or a provider key/token in its message. Computing ``exc_text``
    here, before any handler formats it, means every formatter uses the
    scrubbed traceback while the original exception object stays available to
    callers. ``scrub_pii`` runs first (it redacts key/token shapes), then
    ``scrub_urls`` replaces each URL with its origin and bounds the line. One
    line is scrubbed at a time so the traceback keeps its shape.

    The same PII rule covers the record's own text: every string ``msg`` and
    every string in ``args`` (recursively, without changing non-strings) is
    scrubbed. That closes the sinks which pass external response bodies or
    origins as formatting arguments and only reduced URLs, not key/token
    shapes. ``scrub_urls`` stays at those sinks because a URL's origin is still
    their diagnostic label; this filter adds the PII rule they did not own.
    This filter is the logging-layer choke point.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # security imports state, so this dependency stays lazy.
        from backend.security import MAX_ERROR_TRACE_LEN, scrub_pii, scrub_urls

        if record.exc_info and not record.exc_text:
            try:
                raw = "".join(traceback.format_exception(*record.exc_info))
                # Split on the record boundary only. str.splitlines() also
                # breaks on U+2028/U+2029, vertical tab, form feed, NEL, and
                # carriage return, so a provider string carrying one of those
                # became a real newline here, after which single_line could no
                # longer keep the record on one line - a forged log line.
                lines = raw.split("\n")
                if lines and lines[-1] == "":
                    # format_exception ends with one LF; drop the same trailing
                    # empty element splitlines() removed, so normal tracebacks
                    # keep their exact shipped shape.
                    lines.pop()
                record.exc_text = "\n".join(
                    scrub_urls(scrub_pii(line), MAX_ERROR_TRACE_LEN)
                    for line in lines
                )
            except Exception:
                # A logging filter must never break the caller, and an
                # unscrubbed traceback would defeat the rule: replace the
                # rendering with a fixed line instead of leaking it.
                record.exc_text = "Traceback omitted: log scrubbing failed"
        try:
            # Scrub the template even when it has args: an f-string can embed
            # a token in the template while formatting a safe value later.
            if isinstance(record.msg, str):
                record.msg = scrub_pii(record.msg)
            if record.args:
                record.args = _scrub_log_value(record.args, scrub_pii)
        except Exception:
            # Fail closed: a scrubber failure must never publish raw text.
            record.msg = "<log message omitted: log scrubbing failed>"
            record.args = ()
        return True


# Keep the scrubber first, exactly where it was: every record (including the
# ERROR/CRITICAL records the flood guard never drops) is scrubbed before the
# guard can append a summary or suppress a repeat.
log.addFilter(_ScrubExceptionUrls())
_flood_guard = _FloodGuard()
log.addFilter(_flood_guard)


def entry_has_retained_rows(entry: Mapping) -> bool:
    """Whether a cache entry is backed by any raw or cold history.

    The startup loaders are the one evidence owner: a model with any raw or
    cold row has a first start, a non-empty recent window, or a last result.
    An empty recent window alone does not mean the model was fully purged: a
    cold-only model can have no RAM rows while its durable trend map still
    describes retained history. Retention/reload analysis uses this same
    predicate so an empty RAM window cannot clear a valid cold-only map.
    """
    return (
        entry.get("first_ts_epoch") is not None
        or bool(entry.get("recent_history"))
        or entry.get("last_test") is not None
    )


def log_error(msg: str, exc: BaseException | Literal[False] | None = None):
    """Log an error with optional exception. Use in every except block instead of bare pass.

    When ``exc`` is ``None``, automatically captures the current exception via
    ``sys.exc_info()``, so callers inside except blocks don't need to pass it
    explicitly. Pass ``False`` to log without exception context even inside an
    ``except`` block; this is the explicit suppress-the-traceback form.

    ``msg`` can embed provider or subprocess text (``... for {e}``), so it goes
    through the shared PII and URL rules before formatting; the exception
    traceback is scrubbed once by ``_ScrubExceptionUrls``. Ordinary text is
    untouched.
    """
    if exc is False:
        exc = None
    elif exc is None:
        exc = sys.exc_info()[1]
    if isinstance(msg, str):
        try:
            # security imports state, so this dependency stays lazy.
            from backend.security import MAX_ERROR_TRACE_LEN, scrub_pii, scrub_urls
            msg = scrub_urls(scrub_pii(msg), MAX_ERROR_TRACE_LEN)
        except Exception:
            # Never emit the raw message when the scrubber is unavailable.
            msg = "<log message omitted: log scrubbing failed>"
    if exc is not None:
        log.error("%s", msg, exc_info=exc)
    else:
        log.error("%s", msg)


# One owner for the accepted log-level names (ordered) and their browser
# console indexes. ``_LOG_LEVELS`` is derived from the same keys, so the
# backend logger and the injected window.__LOG_LEVEL__ cannot drift.
CONSOLE_LOG_LEVELS = {"debug": 0, "info": 1, "warning": 2, "error": 3}
_LOG_LEVELS = {name: getattr(logging, name.upper()) for name in CONSOLE_LOG_LEVELS}


def apply_log_level(level: str):
    """Apply the configured log level to the modelwatcher logger."""
    log.setLevel(_LOG_LEVELS.get(level, logging.WARNING))


# ── Paths ────────────────────────────────────────────────────────────────────

# backend/ → project root (where config/, data/, frontend/ live)
_BASE_DIR = Path(__file__).resolve().parent.parent

CONFIG_DIR = _BASE_DIR / "config"
# MW_DATA_DIR redirects all mutable state (SQLite, VAPID keys, favicons) so
# tests and secondary instances never touch the deployment's data directory.
_data_dir_env = _os.environ.get("MW_DATA_DIR")
DATA_DIR = Path(_data_dir_env).expanduser() if _data_dir_env else _BASE_DIR / "data"
if not DATA_DIR.is_absolute():
    DATA_DIR = _BASE_DIR / DATA_DIR


def _ensure_private_dir(path: Path, label: str = "data directory") -> None:
    """Create ``path`` (and parents) and force its mode to 0700.

    A private directory holds the SQLite database, the VAPID signing key, or the
    token cache, so the access boundary is the directory itself: a 0755
    directory makes every current and future file inside it readable by every
    local account no matter what mode each file has. ``mkdir(mode=...)`` alone
    is not enough because the process umask masks it, and an existing directory
    is never re-moded by mkdir, so the explicit chmod also makes a pre-existing
    0755 directory converge at startup.
    """
    try:
        _os.makedirs(path, mode=0o700, exist_ok=True)
        _os.chmod(path, 0o700)
    except OSError:
        log_error(f"Cannot restrict permissions on {label} {path}")


_ensure_private_dir(DATA_DIR)


def _default_tiktoken_cache_dir() -> Path | None:
    """The shared per-user cache used when ``TIKTOKEN_CACHE_DIR`` is unset.

    A per-run directory (``DATA_DIR``) would re-download the 3.6 MB encoding
    for every isolated test process, so the default is a persistent user cache.
    The environment variable stays authoritative when present.
    """
    base = _os.environ.get("XDG_CACHE_HOME")
    if base:
        return Path(base).expanduser() / "modelwatcher" / "tiktoken"
    home = _os.environ.get("HOME")
    if home:
        return Path(home).expanduser() / ".cache" / "modelwatcher" / "tiktoken"
    return None


if "TIKTOKEN_CACHE_DIR" not in _os.environ:
    _tiktoken_cache = _default_tiktoken_cache_dir()
    if _tiktoken_cache is None:
        log.warning(
            "TIKTOKEN_CACHE_DIR is unset and neither XDG_CACHE_HOME nor HOME is "
            "available; tiktoken will use its default cache and may need network access"
        )
    else:
        _ensure_private_dir(_tiktoken_cache, "tiktoken cache directory")
        _os.environ["TIKTOKEN_CACHE_DIR"] = str(_tiktoken_cache)
TIKTOKEN_CACHE_DIR = _os.environ.get("TIKTOKEN_CACHE_DIR")

VAPID_KEY_FILE = DATA_DIR / "vapid_private.pem"
VAPID_PUB_FILE = DATA_DIR / "vapid_public.txt"
FRONTEND_DIR = _BASE_DIR / "frontend"
BUILT_CSS_PATH = Path(_os.environ.get("MW_BUILT_CSS_PATH", "/opt/frontend/tailwind.min.css"))

# ── Runtime config namespace ──────────────────────────────────────────────────
# Populated by config.reload_config() - no defaults here; app.yaml is the sole source of truth.

c = SimpleNamespace()


# ── Raw config dicts (populated by config.reload_config) ─────────────────────

app_cfg: dict = {}
models_cfg: dict = {}


# ── Model registry (populated by config.reload_config) ───────────────────────

model_registry: list = []

# Set of model keys marked archived - persisted in SQLite (model_state.archived)
# and loaded into memory by config.apply_db_changes on startup and config reload.
# Three sources of archival:
# 1. Manual archive:  `archived: true` in models.yaml (force-archive via DB)
# 2. Manual unarchive: `archived: false` in models.yaml (force-unarchive via DB)
# 3. Auto:   models offline for >= auto_archive.offline_duration (added by
#            scheduler.apply_auto_archive, persisted to DB)
# Archived models stay in the registry (preserving historical data) but are skipped
# by the scheduler and excluded from provider summary counts.
# Disabling auto-archive stops NEW auto-archiving but does NOT unarchive existing
# auto-archived models - use `archived: false` in models.yaml to explicitly unarchive.
# Per-model opt-out: `auto_archive: false` in models.yaml exempts from auto-archiving.
# Maps model_key -> archive source: 'manual' (models.yaml directive),
# 'auto' (scheduler auto-archive), or None (archived before source tracking).
# Membership checks (`key in _archived_model_keys`) work unchanged.
# Membership is written in place (readers hold this object) only through
# publish_archived_models() (reload replace, batch add) and
# unpublish_archived_model() (restore), whose refresh keeps readiness in step.
# The only values a served ``archived_by`` may carry; a stored value outside
# this set is corruption and is projected away instead of published.
ARCHIVED_BY_VALUES = frozenset(("manual", "auto"))
_archived_model_keys: dict = {}


# ── Provider RTT history (for jitter calculation) ──────────────────────────────
#
# Tracks the last N TCP+TLS RTT samples per provider, captured from httpx
# trace events on every streaming test (both health checks and benchmarks).
# This gives ~100+ RTT samples per hour per provider with health checks enabled,
# measured on the EXACT network path used for streaming (not a separate probe).
# Jitter (std dev of RTTs) helps users distinguish network-induced metric distortion
# from actual server-side inference performance issues.

_PROVIDER_RTT_MAXLEN = 50
provider_rtt_history: dict[str, deque] = {}


def update_provider_rtt(provider: str, rtt_ms: float | None):
    """Record a new RTT sample for a provider from httpx trace events."""
    if rtt_ms is None or rtt_ms <= 0:
        return
    if provider not in provider_rtt_history:
        provider_rtt_history[provider] = deque(maxlen=_PROVIDER_RTT_MAXLEN)
    provider_rtt_history[provider].append(rtt_ms)


def get_provider_jitter(provider: str) -> float | None:
    """Compute jitter (robust standard deviation) of recent RTTs for a provider.

    Uses MAD-based (Median Absolute Deviation) estimation instead of population
    stdev to resist occasional TCP+TLS setup outliers that would inflate the
    jitter estimate. MAD * 1.4826 gives a robust stdev consistent with the
    normal distribution.

    Returns None if fewer than 2 samples are available (insufficient data).
    """
    samples = list(provider_rtt_history.get(provider, []))
    if len(samples) < 2:
        return None

    def _median(vals: list[float]) -> float:
        s = sorted(vals)
        mid = len(s) // 2
        return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2

    med = _median(samples)
    mad = _median([abs(s - med) for s in samples])
    return round(mad * 1.4826, 1)


# ── Model cache (in-memory, populated from SQLite at startup) ────────────────
# _pending_retry: {"attempt": int, "total": int, "test_type": str} - set at startup when the last
#   result is a retry record with remaining attempts; consumed by run_test().
#   Cleared when the test completes or if too old (> interval).

model_cache: dict[str, dict] = {}


# ── Model info cache (in-memory, populated from SQLite at startup) ────────────
# Source: model_info SQLite table + API fetches. YAML values take precedence.

model_info_cache: dict[str, dict] = {}


# ── HTTP client singleton ───────────────────────────────────────────────────

_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    """Get or create the shared httpx client.

    Uses HTTP/1.1 (not HTTP/2) to guarantee fresh TCP+TLS connections per request.
    This is required for accurate network RTT measurement via trace events -
    HTTP/2 multiplexes over existing connections, skipping TCP connect/TLS handshake
    events and producing None RTT values.
    max_keepalive_connections=0 ensures connections are closed after each request.
    """
    global _http_client
    # Shutdown must still deliver the final batcher flush's webhooks. The
    # shared client is closed after that drain, so an already-open client is
    # reused; only CREATING one during shutdown is refused (nothing would ever
    # close it).
    if _http_client is not None and not _http_client.is_closed:
        return _http_client
    if _shutting_down:
        raise RuntimeError("HTTP client is unavailable during shutdown")
    _http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=float(c.http_connect_timeout)),
        limits=httpx.Limits(max_connections=c.http_pool_max, max_keepalive_connections=0),
        # Offer exactly the codings ``iter_decoded_pieces`` can decode. httpx's
        # default also advertises ``br``/``zstd`` when those optional packages
        # happen to be installed; the deployment lockfile has neither, and a
        # response in a coding this process cannot decode is refused, so asking
        # for it would only create a failure the provider did not cause.
        headers={"Accept-Encoding": ADVERTISED_CONTENT_ENCODINGS},
    )
    return _http_client


def reset_http_client():
    """Mark the HTTP client for recreation on next use (e.g. after config reload)."""
    global _http_client
    _http_client = None


# ── Tracked background tasks ─────────────────────────────────────────────────

_background_tasks: set[asyncio.Task] = set()


def create_task(coro, *, name: str | None = None) -> asyncio.Task:
    """Create a tracked background task with automatic error logging and cleanup.

    Every fire-and-forget task should use this instead of asyncio.create_task()
    to guarantee unhandled exceptions are logged even if the task is never awaited.
    """
    task = asyncio.create_task(coro, name=name)
    _background_tasks.add(task)
    task.add_done_callback(_task_done)
    return task


def _task_done(task: asyncio.Task):
    _background_tasks.discard(task)
    if task.cancelled():
        return
    if exc := task.exception():
        log_error(f"Background task failed: {task.get_name()}", exc)


# ── Scheduler state ──────────────────────────────────────────────────────────

scheduler_running: bool = False
last_run_time: float | None = None
next_run_time: float | None = None
config_changed: asyncio.Event | None = None
_wake_event: asyncio.Event | None = None

_scheduler_task = None
_config_watcher_task = None
_shutting_down: bool = False


# ── Response caches (ETag-based) ─────────────────────────────────────────────

# One publication/invalidation lock for every ``response_cache()`` instance.
# A rebuild publishes several fields plus the dirty flag from a worker thread;
# an invalidator bumps ``version`` and sets ``dirty`` from another thread. Both
# must be one critical section or a publisher can overwrite an invalidation that
# landed inside its window. Readers that only need a consistent generation take
# this lock (or read under the publisher's snapshot); ``invalidate_cache()``
# bumps ``version`` and sets ``dirty`` while holding it. Re-entrant so a
# publisher's own nested invalidation (and tests) cannot self-deadlock.
RESPONSE_CACHE_LOCK = threading.RLock()


def response_cache() -> dict:
    """Create one response-level ETag cache with the canonical key set.

    Every response cache in the process is an instance of this shape, so a
    reader or invalidator never has to know which route built it:

    - ``data``/``etag``/``raw``/``dirty``/``version``: the identity body and its
      dirty-version race guard;
    - ``stripped_*`` and ``gzip_*``: the optional projection and pre-compressed
      codings /api/metrics serves alongside the full body. They exist on every
      cache (as ``None``) so the key set never depends on which endpoint has
      been exercised.

    Writers assign these keys directly; a new cache must be an instance of this
    factory instead of inventing a parallel shape.
    """
    return {
        "data": None,
        "etag": None,
        "raw": None,
        "dirty": True,
        "version": 0,
        "stripped_etag": None,
        "stripped_raw": None,
        "gzip_raw": None,
        "gzip_stripped": None,
    }


def invalidate_cache(cache: dict) -> None:
    """Mark one response cache dirty and advance its version.

    The single invalidation primitive: bumping the version is what tells in-flight
    rebuilds that the body they are about to publish is already superseded. The
    dirty flag and the version bump are one critical section under
    ``RESPONSE_CACHE_LOCK``, the same lock a publisher holds while it derives and
    stores ``dirty``, so an invalidation cannot be overwritten by a superseded
    publish.
    """
    with RESPONSE_CACHE_LOCK:
        cache["dirty"] = True
        cache["version"] += 1


metrics_cache: dict = response_cache()
providers_cache: dict = response_cache()
model_info_response_cache: dict = response_cache()


def invalidate_providers_cache():
    """Mark the providers cache as needing rebuild."""
    invalidate_cache(providers_cache)


def invalidate_metrics_cache():
    """Mark /api/metrics ETag cache as dirty."""
    invalidate_cache(metrics_cache)


def invalidate_model_info_response_cache():
    """Mark the model-info response cache as needing rebuild."""
    invalidate_cache(model_info_response_cache)


# ── Aggregated model health counter (avoids o(n) scan in health_check endpoint) ──

_healthy_model_count: int = 0


def update_healthy_model_count():
    """Recompute the live-model count: online/degraded and not archived.

    ``stats._status_projection()`` serves an archived model as
    ``status: "unknown"``, so readiness must not count it either. The cached
    status is deliberately kept (a restore returns to the last known state);
    the key is excluded here instead. Every archive-map writer publishes
    through ``publish_archived_models``/``unpublish_archived_model`` below, so
    this counter cannot describe a membership the map no longer holds.
    """
    global _healthy_model_count
    _healthy_model_count = sum(
        1 for key, entry in model_cache.items()
        if key not in _archived_model_keys and entry.get("status") in ("online", "degraded")
    )


def publish_archived_models(models: dict, *, replace: bool = False) -> None:
    """Publish archive membership and refresh the readiness counter.

    The one writer for the map's add/replace shapes: a config reload passes
    ``replace=True`` with the whole durable map, while every archive batch
    (manual, auto, or a deferred retry) adds its keys and source. Runs on the
    event loop - publishing from the write executor would race the loop's
    ``model_cache`` iteration in ``update_healthy_model_count()``.
    """
    if replace:
        _archived_model_keys.clear()
    _archived_model_keys.update(models)
    update_healthy_model_count()


def unpublish_archived_model(model_key: str) -> None:
    """Remove one restored model from the archive map, then refresh readiness."""
    if model_key in _archived_model_keys:
        del _archived_model_keys[model_key]
        update_healthy_model_count()


# ── Input length limits (shared across routes) ───────────────────────────────

MAX_ENDPOINT_LEN = 2048
MAX_CLIENT_ID_LEN = 64
MAX_MODEL_KEY_LEN = 256
# Comma-separated provider-filter query values (`providers`, `/api/providers`
# and collection-mode `/api/metrics`). One bound for the FastAPI Query schema
# and any handler that reads the raw query value.
MAX_PROVIDER_FILTER_LEN = 512
MAX_REQUEST_BODY_BYTES = 1_048_576
# Single owner for provider-controlled probe metadata strings (fingerprint,
# served model, finish_reason, ...). They are stored, returned by the API, and
# retained until the retention purge, so an unbounded value amplifies into
# every history response.
MAX_PROBE_META_LEN = 256
# Provider-controlled title/description text (favicon page titles, model-info
# descriptions) is persisted and re-served until retention, so ingestion
# truncates it to this bound instead of storing an unbounded document.
MAX_PROVIDER_TEXT_LEN = 4096
# Every provider/HuggingFace metadata body (GET or POST) is parsed into a
# dict/list and never needs more than this. Unbounded, a 14 MB provider listing
# cost ~130 MB of peak RSS. One capped reader serves every metadata call site.
MAX_METADATA_BODY_BYTES = 2_000_000
# Absolute ceilings for the parsed representation of one cold chunk. The
# deployed container limit is 512 MB (compose.modelwatcher.yaml) with a
# measured ~154 MiB idle baseline; a scalar-dense JSON document amplifies
# ~14x during parse, and each decoded stored-row dict costs ~2 KiB. The row
# ceiling bounds those output dicts and the pre-parse container count; the
# byte ceiling is the container-safe decoded-byte bound derived from the
# nominal 5,000-row fold at 8 KiB/row (5,000 x 8 KiB = 40,960,000). It is
# intentionally independent of `max_retries`: retry rows are bounded by the
# row ceiling, and a period whose encoded document exceeds the byte ceiling
# is refused at fold time by the encode/read-consistency check, leaving its
# rows raw as an observed refusal rather than storing an unreadable chunk.
# `coldstore`, `config_validation`, and migration v42 read these one owners.
MAX_DECODE_ROWS = 64_000
MAX_DECODE_BYTES = 40_960_000
# Absolute cap on the JSON string values one cold chunk may carry. A decoded
# row dict costs ~300 MB at 64k rows even when every value is numeric; each
# distinct Python ``str`` adds ~50-100 B, so a 64k x 52-text chunk is
# ~500-730 MB and OOMs the 512 MB container. The shipped default period is at
# most 20k rows and the schema has ~10 text columns (200k strings); even an
# all-52-text 20k chunk is ~1.06M strings, so this admits every realistic
# default period while refusing the 64k-wide text shape before it is parsed.
# `coldstore` reads this one owner.
MAX_DECODE_STRINGS = 1_500_000
# Document floor for `metrics.cold_fold_max_rows`. `coldstore.decoded_limits()`
# decodes before a document may be loaded (a unit test or a direct module
# call), so it uses the same floor instead of inventing a second default; the
# validator rejects a smaller value in app.yaml.
COLD_FOLD_MAX_ROWS_FLOOR = 100
# Bound on the config watcher's wait for `db.cold_cap_lock`, the barrier a fold
# and a hot reload share so a chunk cannot commit between the stored-shape read
# and the candidate apply. A fold group can take seconds on a large period; a
# wedged one must not stop config reloads, so past this bound the guard is
# skipped for that save with one warning (the same bounded residual as a failed
# store read). A code constant, not an app.yaml key: a third mandatory key
# would repeat the v1.2.x rollback hazard and the value is not operator-tuned.
COLD_CAP_LOCK_TIMEOUT_SECONDS = 60.0


class BodyTooLargeError(ValueError):
    """An HTTP response body exceeded the caller's byte cap."""


# ── Bounded response decoding ───────────────────────────────────────────────

# Largest decoded piece ``iter_decoded_pieces`` hands a caller that asks for
# "any reasonable" granularity (metadata bodies, favicon/HTML fetches). SSE
# passes its own smaller bound, so the peak follows the configured caps rather
# than a wire read.
BODY_PIECE_CAP = 64 * 1024

# The codings this process can decode incrementally with the standard library.
# The deployment lockfile installs neither brotli nor zstandard, so these are
# exactly what ``get_http_client`` advertises. Anything else is refused at the
# boundary instead of being yielded as if it were identity.
_DECODABLE_CODINGS = frozenset(("identity", "gzip", "x-gzip", "deflate"))
_CODING_ALIASES = {"x-gzip": "gzip"}
# One owner for the header value: whatever the decoder accepts, the client asks
# for, minus identity/the gzip alias spelling.
ADVERTISED_CONTENT_ENCODINGS = ", ".join(
    sorted(_CODING_ALIASES.get(c, c) for c in _DECODABLE_CODINGS
           if c not in ("identity", "x-gzip"))
)


def _content_coding(resp) -> str:
    """Return the response's single non-identity coding.

    Raises ``httpx.DecodingError`` for an unsupported coding or a chain of
    codings. Yielding the raw bytes of an unknown coding as if they were
    identity is worse than failing: it parses compressed bytes as text and
    publishes a misleading provider error.
    """
    headers = getattr(resp, "headers", None) or {}
    raw = headers.get("content-encoding") or ""
    codings = []
    for token in raw.split(","):
        token = token.strip().lower()
        if not token or token == "identity":
            continue
        if token not in _DECODABLE_CODINGS:
            raise httpx.DecodingError("unsupported content-encoding")
        codings.append(_CODING_ALIASES.get(token, token))
    if len(codings) > 1:
        # Decoding a chain needs one bounded inflater per stage. Refusing is
        # safer than materialising an unbounded intermediate.
        raise httpx.DecodingError("unsupported content-encoding chain")
    return codings[0] if codings else "identity"


def _incremental_decoder(coding: str):
    """One zlib decoder for a supported coding (gzip is a zlib window)."""
    if coding == "gzip":
        return zlib.decompressobj(16 + zlib.MAX_WBITS)
    return zlib.decompressobj(zlib.MAX_WBITS)


async def iter_decoded_pieces(resp, piece_cap: int):
    """Yield decoded response bytes in pieces of at most ``piece_cap``.

    ``httpx.Response.aiter_bytes`` decodes a complete wire read first and only
    then slices it, so one 64 KiB gzip read can allocate its whole expansion
    (up to ~64 MiB) before any caller byte budget is charged. This helper
    inflates incrementally with an output cap per call and drains
    ``unconsumed_tail``, so a caller can charge each piece before the next one
    is allocated. It handles identity, gzip, and deflate; an unsupported coding
    (or a coding chain) raises ``httpx.DecodingError`` rather than yielding
    bytes it cannot decode.

    A response that already holds ``_content`` was decoded by httpx when it was
    read, so it is sliced directly. A response object without ``aiter_raw``
    (test doubles) is assumed to yield decoded bytes.
    """
    if piece_cap < 1:
        raise ValueError("piece_cap must be >= 1")
    buffered = getattr(resp, "_content", None)
    if buffered is not None:
        for i in range(0, len(buffered), piece_cap):
            yield buffered[i:i + piece_cap]
        return
    raw_iter = getattr(resp, "aiter_raw", None)
    if raw_iter is None:
        async for chunk in resp.aiter_bytes():
            for i in range(0, len(chunk), piece_cap):
                yield chunk[i:i + piece_cap]
        return
    coding = _content_coding(resp)
    if coding == "identity":
        async for raw in raw_iter():
            for i in range(0, len(raw), piece_cap):
                yield raw[i:i + piece_cap]
        return
    decoder = _incremental_decoder(coding)
    first = True
    async for raw in raw_iter():
        if not raw:
            continue
        data = raw
        while data:
            try:
                out = decoder.decompress(data, piece_cap)
            except zlib.error as exc:
                if coding == "deflate" and first:
                    # HTTP "deflate" is zlib-wrapped in the RFC, but some
                    # servers send a raw RFC 1951 stream.
                    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    try:
                        out = decoder.decompress(data, piece_cap)
                    except zlib.error as raw_exc:
                        raise httpx.DecodingError(
                            "malformed compressed body") from raw_exc
                else:
                    raise httpx.DecodingError(
                        "malformed compressed body") from exc
            first = False
            if out:
                yield out
            tail = decoder.unconsumed_tail
            if tail and not out and len(tail) == len(data):
                # zlib consumed no input and produced no output: a corrupt
                # stream must fail instead of spinning here.
                raise httpx.DecodingError("malformed compressed body")
            data = tail
    if not decoder.eof:
        # A stream cut at a valid boundary still inflates to a shorter body; the
        # decoder knows it never saw the end marker, so refuse instead of
        # publishing a truncated document as complete.
        raise httpx.DecodingError("truncated compressed body")
    tail = decoder.flush()
    for i in range(0, len(tail), piece_cap):
        yield tail[i:i + piece_cap]


async def read_capped_body(resp, limit: int, *, truncate: bool = False) -> bytes:
    """Read a streaming response body, refusing or truncating at ``limit``.

    ``truncate=False`` is the parser mode: a body over the cap raises
    ``BodyTooLargeError`` instead of handing a silently shortened document to
    ``resp.json()``. ``truncate=True`` is the bounded-text mode: iteration stops
    at the cap and at most ``limit`` bytes are returned. The caller owns closing
    the response; stopping early leaves the rest of the body unread.

    Decoding is incremental (``iter_decoded_pieces``): a compressed body cannot
    allocate its expansion before the cap is checked, so the cap bounds the peak
    as well as the retained bytes.
    """
    chunks: list[bytes] = []
    total = 0
    piece_cap = max(1, min(limit, BODY_PIECE_CAP))
    async for chunk in iter_decoded_pieces(resp, piece_cap):
        if not chunk:
            continue
        total += len(chunk)
        if total > limit:
            if not truncate:
                raise BodyTooLargeError(f"response body exceeds {limit} bytes")
            room = limit - (total - len(chunk))
            if room > 0:
                chunks.append(chunk[:room])
            break
        chunks.append(chunk)
    return b"".join(chunks)


# Query bounds shared by the FastAPI parameter declarations in main.py (the
# documented contract) and the request-side validators in routes.py (the
# enforced contract), so the two can never drift apart. They live in the
# transport-free leaf so domain modules (stats.py) can use them without
# importing the HTTP layer.
MAX_BUCKETS = 500
MAX_HISTORY_LIMIT = 5000
# Hard ceiling on the rows one chart/history read window may hold, counted
# before a single cold chunk is decoded. It is a DoS/latency bound, not a
# product knob: at the measured aggregation slopes (~30 us/row warm, ~50 us/row
# cold) 250k rows is about 7 s warm / 12 s cold, and it is more than twice a
# year of 5-minute health checks for one model. Deliberately a constant rather
# than an app.yaml key: a third mandatory key would repeat the v1.2.x rollback
# hazard, and the value is not operator-calibratable.
MAX_WINDOW_ROWS = 250_000
# Whole-window reads are page-less: a chart of either detail whose window
# `recent_history` does not cover, the SQL-only health view, or a history sort
# outside the timeline cursor order may aggregate the full MAX_WINDOW_ROWS
# budget, so the row ceiling alone does not bound memory. At the measured cost
# of one Max chart the container-bound reservation in config_validation prices
# exactly this many charts. It is one, not two: two concurrent legal charts
# measured +172.8 MiB and a same-database accepted-max process peaked at
# 597.5 MiB against the 512 MiB container. A second wide read therefore waits
# and answers WINDOW_READ_BUSY_ERROR after WINDOW_READ_WAIT_SECONDS. This is
# also the physical width of routes' shared single-model read executor: every
# timeline page and chart is built on those same workers, so their per-thread
# allocator arenas cannot stack beyond the chart term the reservation prices.
# A fixed safety constant, not an app.yaml key: a rollback to an image without
# a new mandatory key must still boot. config_validation._history_worst_model_limit
# multiplies its chart term by this value, so the gate, the worker pool, and
# the reservation cannot drift apart again.
WINDOW_READ_CONCURRENCY = 1
WINDOW_READ_WAIT_SECONDS = 10.0
WINDOW_READ_BUSY_ERROR = "Too many whole-window reads in progress; retry shortly"
# A timeline page bounds its chunk *count* by the direction-aware page budget,
# not the decoded size of one chunk: a 50-row page of a legal 20,000-row period
# used to materialise the whole chunk (measured +99.7 MiB VmHWM, four pages
# +357 MiB). The bridge now streams every decode, and a page whose selected
# chunk advertises a decoded ceiling above this byte bound takes the same
# heavy-chunk-operation owner as a whole-window chart and the cold fold, so it
# serializes with a fold/chart transient. That owner is not the memory bound:
# every page and chart shares the single model-read worker above, which limits
# the number of decode-thread arenas. The bound is the chunk's
# `coldstore.chunk_limits` byte ceiling (rows x 8 KiB, clamped to
# MAX_DECODE_BYTES), not its compressed payload size: compression ratio must
# never decide admission. A normal daily chunk (288 x 8 KiB = 2.25 MiB) stays
# outside the heavy owner; a 20k-row period (40,960,000 bytes = 39.06 MiB) is
# admitted. A fixed safety constant, not an app.yaml key, for the same
# rollback reason as WINDOW_READ_CONCURRENCY.
MAX_PAGE_DECODE_BYTES = 8 * 1024 * 1024
# One wording owner for the refusal. ``routes.METRICS_PARAM_ERRORS`` publishes
# this exact sentence (the OpenAPI 400 list and docs/API.md quote it) and
# stats.py returns it, so the enforced bound and the documented cause cannot
# describe different limits.
WINDOW_TOO_LARGE_ERROR = (
    f"Time range too large (limit {MAX_WINDOW_ROWS:,} rows); "
    "choose a narrower time range"
)

# Number of time cells a card sparkline is aggregated into. One owner shared by
# the request contract (the `card_buckets` default) and the response builder
# (stats.cached_card_buckets), rather than a literal repeated in both card
# bucket call sites.
CARD_BUCKETS = 20

# ── Core constants ───────────────────────────────────────────────────────────

# ── Shared helpers (DRY) ──────────────────────────────────────────────────────

MAX_PREF_LIST_ITEMS = 200
MAX_PREF_ITEM_LEN = 128


def clean_text(text: str) -> str:
    """Drop non-printable characters before text is persisted or logged.

    ``str.isprintable()`` excludes Cc/Cf/Zl/Zp (plus other separators), which
    covers line breaks, bidi overrides, NUL, ESC and C1 controls. http_utils
    owns the category set for log lines; this is the stdlib-only equivalent
    that keeps state.py a leaf module.
    """
    return "".join(ch for ch in text if ch.isprintable())

# Type-specific pref keys - a pref must be listed here to survive sanitization,
# so adding a new pref only requires updating the appropriate type set below.
_PREF_BOOL_KEYS = frozenset({
    "enabled", "offline", "recovered", "recovered_offline", "recovered_degraded", "degraded",
    "degraded_tps", "recovered_tps", "degraded_ttft", "recovered_ttft",
    "provider_changed", "model_changed",
})
_PREF_TIER_KEYS = frozenset({"degraded_tps_tier", "degraded_ttft_tier"})
_PREF_LIST_KEYS = frozenset({"providers"})
_PREF_STR_KEYS = frozenset({"enabled_at"})
# Derive VALID_PREFS from type sets - single source of truth
VALID_PREFS = _PREF_BOOL_KEYS | _PREF_TIER_KEYS | _PREF_LIST_KEYS | _PREF_STR_KEYS
def _tier_max() -> int:
    """Highest valid tier index, from the configured tier schema."""
    return max(0, len(c.color_thresholds["tiers"]) - 1)
# Explicit wire allowance for booleans rendered as strings. Anything else is
# dropped: bool("false") is True, which silently enabled notifications.
_PREF_BOOL_WIRE = {"true": True, "false": False}


def sanitize_prefs(prefs: dict) -> dict:
    """Keep only VALID_PREFS keys with values of the declared type.

    Booleans accept real booleans and the exact strings "true"/"false"
    (case-insensitive); tiers are clamped ints; provider entries must be
    non-empty strings after control-character removal. Nothing is minted from
    another type, so an invalid value is dropped instead of silently flipped.

    A non-finite number (``Infinity``/``-Infinity``, including the float an
    overflowing literal such as ``1e400`` decodes to) is invalid input, not a
    crash: JSON decoders accept those literals, and ``int(inf)`` raises
    ``OverflowError`` outside the int conversion's usual value/type failures.
    """
    if not isinstance(prefs, dict):
        return {}
    result = {}
    for k, v in prefs.items():
        if k not in VALID_PREFS:
            continue
        if k in _PREF_BOOL_KEYS:
            if isinstance(v, bool):
                result[k] = v
            elif isinstance(v, str) and v.lower() in _PREF_BOOL_WIRE:
                result[k] = _PREF_BOOL_WIRE[v.lower()]
        elif k in _PREF_TIER_KEYS:
            if v is None:
                continue
            if isinstance(v, float) and not math.isfinite(v):
                continue
            try:
                result[k] = max(0, min(int(v), _tier_max()))
            except (ValueError, TypeError, OverflowError):
                continue
        elif k in _PREF_LIST_KEYS:
            if isinstance(v, list):
                # Bound both the number of entries and each entry: this list is
                # persisted per subscriber and scanned on every notification.
                # Provider names are logged, so control characters are dropped.
                items = []
                for p in v[:MAX_PREF_LIST_ITEMS]:
                    if not isinstance(p, str):
                        continue
                    # Strip BEFORE the emptiness check: clean_text keeps spaces,
                    # so "  " used to survive as a provider filter that matches
                    # nothing.
                    item = clean_text(p).strip()[:MAX_PREF_ITEM_LEN]
                    if item:
                        items.append(item)
                result[k] = items
        elif k in _PREF_STR_KEYS and isinstance(v, str):
            # Every string pref is persisted and may be logged: bound it before
            # scanning, using the same limit items use, then strip controls.
            cleaned = clean_text(v[:MAX_PREF_ITEM_LEN])
            if cleaned:
                result[k] = cleaned
    return result


def utc_now_iso(now: datetime | None = None) -> str:
    """Current UTC time as an ISO format string (or ``now`` when supplied).

    The one owner of the persisted ``test_results.timestamp`` spelling: the
    writer stores ``utc_now_iso()`` and the legacy version-1 cold decoder spells
    a reconstructed row's text through the same formatter, so a v1 chunk
    round-trips byte for byte instead of re-implementing ``isoformat`` at the
    second call site. Version 2 stores the text literally and does not call it.
    """
    return (now or datetime.now(UTC)).isoformat()


def parse_instant(value: str) -> datetime:
    """Parse one ISO 8601 timestamp into an aware UTC ``datetime``.

    The one owner for every instant parsed from persisted or client-supplied
    text (notification history, a subscriber's ``enabled_at`` anchor). A naive
    value means UTC, not the server's local timezone: the same instant spelled
    ``Z``, ``+02:00``, or with no offset must compare identically, and
    ``should_notify`` used to read the naive spelling in local time.

    Raises ``ValueError`` (or ``TypeError``) for an unusable value; callers map
    that to their own contract (the notifications route answers 400).
    """
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_model_key(model_key: str) -> tuple[str, str]:
    """Split a model key into (provider_name, model_id)."""
    idx = model_key.find("::")
    if idx < 0:
        return "", model_key
    return model_key[:idx], model_key[idx + 2:]


TEST_HEALTH = "health"
TEST_BENCHMARK = "benchmark"
TEST_AUDIT = "audit"
TEST_PROBE = "probe"


def test_type_schedule(test_type: str) -> tuple[float, str]:
    """Return (interval, epoch_key) for a test type. Single source of truth."""
    if test_type == TEST_HEALTH:
        return c.health_interval, "last_health_epoch"
    if test_type == TEST_AUDIT:
        return c.audit_interval, "last_audit_epoch"
    if test_type == TEST_PROBE:
        return c.probe_interval, "last_probe_epoch"
    return c.benchmark_interval, "last_benchmark_epoch"


def test_type_allows_status(test_type: str, status: str | None) -> bool:
    """Whether a test type should run on a model with this status.

    Offline (error) models only get health checks - all other test types
    wait until a successful health check brings the model back online.
    """
    return status != "error" or test_type == TEST_HEALTH


def history_cap(seconds: float, health_interval: float, benchmark_interval: float,
                health_enabled: bool) -> int:
    """In-memory recent-history cap per model: both intervals' entries, 1.2x buffer.

    The one owner of the formula. ``db._effective_history_cap()`` passes the
    live ``c.*`` values, and ``config_validation`` proves the configured
    ``metrics.recent_history_max_records`` ceiling admits the computed cap
    before a document is applied, so the accepted window stays truthful for
    uptime and range eligibility instead of being silently clamped.
    """
    health_entries = seconds / max(health_interval, 1) if health_enabled else 0
    bench_entries = seconds / max(benchmark_interval, 1)
    return int((health_entries + bench_entries) * 1.2) or 1


# ── Canonical label / view vocabularies - single source of truth ────────────
# EVENT_LABELS/METRIC_LABELS are consumed by notifications.py and shipped to the
# frontend via /api/config; CHART_VIEWS is the one owner of the chart-view keys
# (routes.py validation, stats.py card-view dispatch, main.py OpenAPI enum).
# Do not duplicate.

CHART_VIEWS = ("speed", "consistency", "scores", "health")

# The `/api/metrics` collection envelope carries two keys beside the per-model
# entries: its provider summaries (`providers`) and the server build stamp
# (`_snapshot_ts`) the client orders the body against live events by. Every
# consumer that iterates the body as a model map (provider extraction, filtered
# projection, stripped representation) reads this set instead of spelling the
# envelope shape a second time.
METRICS_ENVELOPE_KEYS = frozenset(("providers", "_snapshot_ts"))

EVENT_LABELS = {
    "offline": "Offline",
    "recovered": "Recovered",
    "recovered_offline": "Recovered",
    "recovered_degraded": "Recovered",
    "partially_recovered": "Partially Recovered",
    "degraded": "Degraded",
    "degraded_tps": "TPS Degraded",
    "recovered_tps": "TPS Recovered",
    "degraded_ttft": "TTFT Degraded",
    "recovered_ttft": "TTFT Recovered",
    "provider_changed": "Provider Changed",
    "model_changed": "Model Changed",
}

METRIC_LABELS = {
    "tps": "TPS", "ttft": "TTFT", "stall_count": "Stalls",
    "raw_p99_itl_ms": "P99 ITL (raw)", "raw_median_itl_ms": "Med ITL (raw)",
    "raw_avg_itl_ms": "Avg ITL (raw)", "raw_max_itl_ms": "Max ITL (raw)",
    "effective_median_itl_ms": "Med ITL (eff.)", "effective_avg_itl_ms": "Avg ITL (eff.)",
    "effective_p99_itl_ms": "P99 ITL (eff.)", "effective_itl_tail_ratio": "Tail ratio (eff.)",
    "chunk_token_ratio": "Batching", "chunk_token_max": "Max chunk",
    "chunk_token_cv": "Chunk CV",
    "network_jitter_ms": "Net jitter", "burst_arrival_pct": "Burst %",
    "burst_arrivals": "Burst arrivals",
    "consistency_score": "Consistency", "speed_score": "Speed",
    "reliability": "Reliability", "tpot_ms": "TPOT",
    "uptime": "Uptime", "completion_tokens": "Completion tokens",
    "token_count": "Chunks observed", "reasoning_tokens": "Reasoning tokens",
    "finish_reason": "Finish reason", "hiccup_count": "Hiccups",
    "total_latency_ms": "Total latency", "thinking_duration_ms": "Thinking duration",
    "shrinkage_factor": "Shrinkage", "frame_batch_pct": "Frame batch",
    "stall_first_pct": "First stall", "stall_last_pct": "Last stall",
    "stall_clusters": "Stall clusters", "stall_ratio": "Stall ratio",
    "request_id": "Request ID",
}

# Status is a server-owned vocabulary: the server derives the key and writes it
# into notification bodies, so the display words ship beside it. The frontend
# adds presentation (dot, glyph, legend, filter membership), never a second word.
STATUS_LABELS = {
    "online": "Online",
    "degraded": "Degraded",
    "error": "Offline",
    "unknown": "Not tested yet",
}


# ── Test concurrency guard ───────────────────────────────────────────────────

running_tests: set[str] = set()
running_health: set[str] = set()
running_audit: set[str] = set()
running_probe: set[str] = set()


# ── Core constants ───────────────────────────────────────────────────────────

VALID_PUSH_HOSTS = frozenset({
    "android.googleapis.com",
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    "updates-autopush.stage.mozaws.net",
    "updates-autopush.dev.mozaws.net",
})

# Wildcard suffixes - any subdomain of these domains is accepted
VALID_PUSH_SUFFIXES = (
    ".notify.windows.com",
    ".push.apple.com",
)

INTERNAL_KEYS = frozenset(("error_trace", "_ts_epoch", "id", "rn", "trends_json", "retryable"))

MODEL_INFO_FIELDS = frozenset((
    "context_window", "output_context", "supports_vision", "supports_tools",
    "supports_cache", "supports_structured_output", "input_price", "output_price",
    "cache_price", "display_name", "description", "modalities", "tokenizer",
    "reasoning_price", "image_price", "created", "owner", "license",
    "thinking", "quantization", "served_by", "architecture", "param_count",
    "num_experts", "num_experts_per_tok", "num_shared_experts", "moe_intermediate_size",
    "fingerprint", "engine_version", "tensor_parallel", "served_model",
    "fp_server", "fp_features",
))

MODEL_INFO_BOOL_FIELDS = frozenset((
    "supports_vision", "supports_tools", "supports_cache", "supports_structured_output",
))

_FALSEY_THINKING = frozenset(("", "0", "false", "disabled", "none", "no", "off"))
_TRUTHY_THINKING = frozenset(("1", "true", "yes"))


def normalize_thinking(v) -> str | None:
    """Normalize a thinking value to canonical form.

    Accepts strings ("enabled", "1", "0", etc.), booleans, or None.
    Returns "enabled", a rich string ("effort", "budget:N"), or None.
    """
    if isinstance(v, bool):
        return "enabled" if v else None
    if isinstance(v, str):
        if v.lower() in _FALSEY_THINKING:
            return None
        if v.lower() in _TRUTHY_THINKING:
            return "enabled"
        return v
    if isinstance(v, (int, float)):
        return "enabled" if v else None
    return None


def strip_internal(record: dict) -> dict:
    """Return a copy of record with INTERNAL_KEYS and null-valued fields removed."""
    return {k: v for k, v in record.items() if k not in INTERNAL_KEYS and v is not None}


_fp_ds_re = None

# A tensor-parallel degree is a small topology dimension, not a measurement.
# The ceiling is the parser's own rule: a provider-controlled fingerprint must
# not mint an integer that SQLite and orjson refuse (which would break the probe
# write and the live broadcast), so anything outside 1..4096 is omitted.
_MAX_TENSOR_PARALLEL = 4096


def _parse_tensor_parallel(digits: str | None) -> int | None:
    """The tensor-parallel degree in a fingerprint, or None when implausible.

    The length check runs before ``int()``: CPython refuses a decimal string
    longer than its int-conversion limit (4300 digits by default) with
    ``ValueError``, and this parser must never raise on provider text. Leading
    zeros are the only long in-range spelling (``tp0002``), so they are trimmed
    rather than rejected.
    """
    trimmed = (digits or "").lstrip("0")
    if not trimmed or len(trimmed) > 4:
        return None
    n = int(trimmed)
    return n if n <= _MAX_TENSOR_PARALLEL else None


def parse_fingerprint(raw: str | None) -> dict:
    """Parse system_fingerprint into structured fields.

    Supports:
      vllm:    vllm-<version>[-tp<N>][-ep]-<hash>
      deepseek: fp_<hash>_<server>_<quant>[_<feat>...][_YYYYMMDD]
      ollama:   fp_ollama
      triton:   *triton* (case-insensitive)
    """
    if not raw:
        return {}
    r: dict = {}
    if raw.startswith("vllm-"):
        r["engine"] = "vllm"
        rest = raw[5:]
        import re as _re
        m = _re.match(r'^(.+?)(?:-tp(\d+))?(?:-ep)?-([a-f0-9]{7,40})$', rest)
        if m:
            r["engine_version"] = m.group(1)
            tp = _parse_tensor_parallel(m.group(2))
            if tp is not None:
                r["tensor_parallel"] = tp
        else:
            m2 = _re.match(r'^(.+?)(?:-tp(\d+))?(?:-ep)?$', rest)
            if m2:
                r["engine_version"] = m2.group(1)
                tp = _parse_tensor_parallel(m2.group(2))
                if tp is not None:
                    r["tensor_parallel"] = tp
            else:
                r["engine_version"] = rest
    elif raw == "fp_ollama":
        r["engine"] = "ollama"
    elif raw.startswith("fp_"):
        import re as _re
        global _fp_ds_re
        if _fp_ds_re is None:
            _fp_ds_re = _re.compile(
                r'^fp_([0-9a-f]+)_([^_]+)_([^_]+)(?:_([^_\d][^_]*))*(?:_(\d{8}))?$'
            )
        m = _fp_ds_re.match(raw)
        if m:
            r["engine"] = "deepseek"
            r["fp_server"] = m.group(2)
            quant = m.group(3)
            if quant:
                r["quantization"] = quant
            remain = raw[m.end(3):]
            if remain:
                parts = [p for p in remain.split('_') if p and not p.isdigit() and p != quant]
                if parts:
                    r["fp_features"] = ",".join(parts)
        else:
            r["engine"] = "deepseek"
    elif "triton" in raw.lower():
        r["engine"] = "triton"
    return r


THINK_END = "\n\n\n\n\n\n\n\n\n\n\n\n"  # Qwen separates reasoning from content in the same delta with 12 newlines


def ensure_scheme(url: str) -> str:
    """Ensure a URL has an https:// scheme. Handles bare hostnames like 'api.example.com/v1'."""
    if not url:
        return url
    if "://" not in url.split("?")[0].split("#")[0]:
        return f"https://{url}"
    return url


def _query_string(query: Mapping[str, object] | str | None) -> str:
    """Normalize one optional query argument to bare ``k=v&...`` text."""
    if not query:
        return ""
    if isinstance(query, str):
        return query[1:] if query.startswith("?") else query
    return urlencode(query, doseq=True)


def join_endpoint(
    base_url: str,
    endpoint: str,
    *,
    query: Mapping[str, object] | str | None = None,
) -> str:
    """Join an API base with its endpoint path, keeping and merging the base query.

    The defect this replaces: ``f"{base_url}{endpoint}"`` treated a query string
    as part of the path, so ``https://host/v1?api-version=2024`` became
    ``https://host/v1?api-version=2024/chat/completions`` - the request went to
    ``/v1`` with a corrupted ``api-version`` value instead of
    ``/v1/chat/completions``. Parse the base, append the endpoint to its *path*
    after trimming a trailing slash (an empty path lets the endpoint begin the
    path), preserve the base query verbatim, merge any extra ``query`` (a mapping
    is encoded exactly once, a raw string loses its optional leading ``?``,
    key order is preserved), and drop the fragment - a fragment is never part of
    a request target. An empty base is returned unchanged, never raised.
    """
    if not base_url:
        return base_url
    parts = urlsplit(base_url)
    path = f"{parts.path.rstrip('/')}{endpoint}"
    extra = _query_string(query)
    merged = "&".join(part for part in (parts.query, extra) if part)
    return urlunsplit((parts.scheme, parts.netloc, path, merged, ""))


# ── Optional dependencies ───────────────────────────────────────────────────

try:
    from watchfiles import Change, awatch
except ImportError:
    awatch = None
    Change = None

try:
    from pywebpush import webpush  # noqa: F401 - re-exported for push helpers
    push_available = True
except ImportError:
    push_available = False

try:
    from PIL import Image
    pillow_available = True
except ImportError:
    Image = None
    pillow_available = False
