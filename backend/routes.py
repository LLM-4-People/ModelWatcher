"""API route handlers (non-notification) and static file serving."""

import asyncio
import hashlib
import html
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import orjson
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

import backend.state as st
from backend import cold_db, http_cache
from backend.db import (
    CURSOR_BEFORE_ID_ERROR,
    CURSOR_TIME_SORT_ERROR,
    history_sort_is_wide,
    sort_keys,
)
from backend.http_utils import (
    check_client_id_lookup,
    check_rate_limit,
    client_ip,
    compute_etag,
    error_response,
    etag_response,
    is_canonical_asset_path,
    mark_static_version,
    orjson_response,
    push_auth_proof,
    short_hash,
)
from backend.models import get_providers_grouped, parse_provider_filter
from backend.schemas import ClientErrorBody
from backend.security import scrub_urls
from backend.stats import (
    build_chart_response,
    build_history_response,
    build_model_info_detail,
    build_model_info_summary,
    build_summary_response,
    lightweight_audit,
    plan_chart_read,
)

# ── Shared utilities (used by push_routes, notifications, etc.) ────────────

_client_error_times: dict[str, list[float]] = {}
# /api/notifications resolves a client_id exactly like /api/push/validate:
# both spend the one per-client-source lookup budget owned by http_utils.
_metrics_rebuild_lock = asyncio.Lock()
_model_info_rebuild_lock = asyncio.Lock()
# The process-wide admission gate for page-less whole-window reads. One chart
# or non-timeline history page can hold the full state.MAX_WINDOW_ROWS budget
# (~98 MiB measured at the worst legal text shape), so the row ceiling alone
# does not bound memory. Admission follows the read shape, not the request
# label: a chart is wide when stats.plan_chart_read resolves a window
# recent_history does not cover (or the SQL-only health view), so a card chart
# with an old `since` is admitted exactly like a modal, while a RAM-covered
# chart of either detail takes no slot.
# Timeline history pages carry a direction-aware page budget, so they do not
# take a whole-window slot. Every single-model builder - a timeline page, a
# RAM-covered chart, or an admitted wide chart - runs on the one shared worker
# pool below. Its width is the same state.WINDOW_READ_CONCURRENCY that owns the
# semaphore, so the physical builder-thread count and the container reserve's
# chart term cannot drift apart: pages and charts reuse the same workers and
# their per-thread allocator arenas cannot stack beyond that term. A heavy page
# still takes the shared heavy-chunk-operation owner inside its worker so it
# serializes with the cold fold.
_window_reads = asyncio.Semaphore(st.WINDOW_READ_CONCURRENCY)
_model_reads: ThreadPoolExecutor | None = None
_model_reads_lock = threading.Lock()
_config_cache: dict = {"body": None, "expires": 0.0}  # body = (raw, etag), one pair
_CONFIG_TTL_SECONDS = 10.0


def invalidate_config_cache() -> None:
    """Mark the /api/config body stale under the publication lock.

    `get_config` compares and publishes under `state.RESPONSE_CACHE_LOCK`, so
    the invalidation must take the same lock: a bare write could land between
    the comparison and the publication and be overwritten by the older body
    for the full TTL.
    """
    with st.RESPONSE_CACHE_LOCK:
        _config_cache["expires"] = 0.0
# Filtered /api/metrics bodies, keyed by filter shape + cache version:
# re-serialising on every poll (including 304s) cost ~5 ms.
_FILTERED_METRICS_MAX = 8
_filtered_metrics_cache: dict[tuple, tuple[int, bytes, str]] = {}
# Version changes are observed here, at the single reader, so writers only
# signal `dirty` and never have to remember to clear this cache.
_filtered_metrics_version = -1


def _observe_metrics_version(version: int) -> None:
    """Drop every filtered body built from a superseded response version."""
    global _filtered_metrics_version
    if version != _filtered_metrics_version:
        _filtered_metrics_cache.clear()
        _filtered_metrics_version = version


def _build_metrics_body(version: int) -> int:
    """Worker-thread rebuild: build the summary, publish its representations.

    Build, both serialisations, both ETag hashes, and the eagerly compressed
    stripped coding stay in this one ``asyncio.to_thread`` hop; re-entering the
    event loop between them was the cost A3-3 removed. ``http_cache`` owns the
    representation work, so the full body's gzip coding is left lazy. Returns
    the generation it published: the caller must label the data with this value,
    never with a version read after the ``await`` (a writer can invalidate
    between the publication and the read).
    """
    data = build_summary_response(include_card_buckets=True)
    http_cache.rebuild_metrics_body(st.metrics_cache, data, version=version)
    return version


async def _metrics_generation() -> tuple[int, bool, bool]:
    """Ensure the full metrics body is built; return its generation label.

    Returns ``(version, dirty, rebuilt)``: the generation the cached data
    belongs to, whether the cache was dirty when it was read, and whether this
    call built it. The pair is one locked read, so a writer invalidating
    between the fields cannot relabel a body that predates it.
    """
    version, dirty = http_cache.read_generation(st.metrics_cache)
    if not dirty and st.metrics_cache.get("data") is not None:
        return version, dirty, False
    async with _metrics_rebuild_lock:
        version, dirty = http_cache.read_generation(st.metrics_cache)
        if dirty or st.metrics_cache.get("data") is None:
            # Cache keys are owned by state.response_cache(); writers only
            # populate them, never invent a parallel shape.
            version = await asyncio.to_thread(_build_metrics_body, version)
            return version, True, True
        return version, dirty, False


def _all_provider_names(data: dict) -> set[str]:
    """Providers a full metrics body covers: summaries plus model-key prefixes."""
    names = set(data.get("providers") or ())
    names.update(st.parse_model_key(k)[0] for k in data if k not in st.METRICS_ENVELOPE_KEYS)
    return names


# ── Placeholders ───────────────────────────────────────────────────────────

_PLACEHOLDER_PREFIX = "__STATIC_PREFIX__"
_PLACEHOLDER_NAME = "__APP_NAME__"
_PLACEHOLDER_DESC = "__APP_DESCRIPTION__"
_PLACEHOLDER_SITE = "__SITE_URL__"
_PLACEHOLDER_OG_IMAGE = "__OG_IMAGE_URL__"
_PLACEHOLDER_CACHE_VERSION = "__CACHE_VERSION__"
# The service worker's quoted literals are whole tokens: replacing the complete
# literal (quotes included) makes the configured value JS data, never source.
_SW_VERSIONED_ASSETS = ("icon-192.png", "badge-96.png")


def _placeholder_re(tokens) -> re.Pattern:
    """One single-pass alternation for a destination's placeholder vocabulary.

    Longest token first, so a placeholder containing another one cannot win the
    match. ``re.sub`` never rescans replacement text, which is what makes every
    configured value expand exactly once: a name equal to a later token stays
    that literal instead of being expanded again.
    """
    ordered = sorted(tokens, key=len, reverse=True)
    return re.compile("|".join(re.escape(token) for token in ordered))


# Pre-compiled regex patterns - rebuilt when static_url_prefix changes
_prefix_re_cache: dict[str, re.Pattern] = {}
_prefix_re_key: str = ""


def _get_prefix_re(pattern_template: str) -> re.Pattern:
    """Get or compile a regex with the current static_url_prefix escaped."""
    global _prefix_re_key
    prefix = st.c.static_url_prefix
    if prefix != _prefix_re_key:
        _prefix_re_cache.clear()
        _prefix_re_key = prefix
    cached = _prefix_re_cache.get(pattern_template)
    if cached:
        return cached
    compiled = re.compile(pattern_template.format(re.escape(prefix)))
    _prefix_re_cache[pattern_template] = compiled
    return compiled


_file_version_cache: dict[str, tuple[tuple[int, int, int], str, tuple]] = {}
# (served-asset stamp, fingerprint): the stamp is the cheap change signal, so a
# long-lived process notices a deploy instead of freezing the SW cache version.
_asset_fingerprint_cache: tuple[float, str] | None = None


def _frontend_asset_paths() -> list[Path]:
    """Every file whose bytes the frontend can serve, not only the source tree.

    ``_built_css_path`` resolves the stylesheet the CSS route actually serves;
    the shipped image points ``MW_BUILT_CSS_PATH`` outside ``FRONTEND_DIR``, so
    walking the tree alone misses a CSS-only deploy.
    """
    try:
        paths = [f for f in st.FRONTEND_DIR.rglob("*") if f.is_file()]
    except (OSError, ValueError):
        paths = []
    css = _built_css_path()
    if css.is_file():
        paths.append(css)
    return paths


def _frontend_asset_entries() -> tuple[tuple[str, int, int, int, Path], ...]:
    """Sorted ``(key, st_mtime_ns, st_size, st_ctime_ns, path)`` per served asset.

    The identity is the set, not its newest timestamp: adding or deleting a
    non-newest file changes it, and a future-dated mtime cannot pin it. The
    served stylesheet takes one logical ``built-css`` key, while tree files keep
    their relative path, so the value does not depend on the deployment's
    absolute directory.
    """
    root = st.FRONTEND_DIR.resolve()
    entries: dict[str, tuple[str, int, int, int, Path]] = {}
    for path in _frontend_asset_paths():
        try:
            stat = path.stat()
            resolved = path.resolve()
        except OSError:
            continue
        try:
            key = "asset:" + resolved.relative_to(root).as_posix()
        except ValueError:
            key = "built-css"
        entries[key] = (key, stat.st_mtime_ns, stat.st_size,
                        stat.st_ctime_ns, path)
    return tuple(entries[key] for key in sorted(entries))


def _frontend_asset_identity() -> tuple[tuple[str, int, int, int], ...]:
    """Sorted change identity of every served frontend asset (one owner)."""
    return tuple(entry[:4] for entry in _frontend_asset_entries())


def _frontend_asset_stamp() -> float:
    """Opaque numeric change stamp for the served frontend asset identity.

    A digest of the sorted identity set, so an unchanged tree returns the same
    number while an add, delete, mtime change, ctime-only metadata change
    (including a chmod), or an mtime+size-preserving replacement moves it. The
    low 52 bits are an exact binary64 integer, so the value crosses JSON and
    the frontend's strict equality without rounding.
    """
    digest = hashlib.blake2b(
        repr(_frontend_asset_identity()).encode(), digest_size=8).digest()
    return float((int.from_bytes(digest, "big") & ((1 << 52) - 1)) + 1)


def _asset_fingerprint() -> str:
    """Content-hash fingerprint for all served assets (sw.js cache versioning)."""
    global _asset_fingerprint_cache
    stamp = _frontend_asset_stamp()
    if _asset_fingerprint_cache is not None and _asset_fingerprint_cache[0] == stamp:
        return _asset_fingerprint_cache[1]
    h = hashlib.sha1()
    for key, _mtime, _size, _ctime, path in _frontend_asset_entries():
        try:
            h.update(key.encode())
            h.update(b"\0")
            h.update(path.read_bytes())
            h.update(b"\0")
        except OSError as e:
            # A file that vanished or is unreadable must not change the
            # fingerprint silently: the asset would keep an old ?v= value.
            st.log.debug("Asset fingerprint skipped %s: %s", path.name, e)
    fp = h.hexdigest()[:16]
    _asset_fingerprint_cache = (stamp, fp)
    return fp


def _built_css_path() -> Path:
    """The stylesheet body ``built_css`` serves: image path first, repo fallback.

    One resolver owns the served file so the body and its ``?v=`` version can
    never name different bundles. ``BUILT_CSS_PATH`` wins whenever it exists;
    otherwise the in-repo build is the fallback.
    """
    path = st.BUILT_CSS_PATH
    if not path.is_file():
        path = st.FRONTEND_DIR / "tailwind.min.css"
    return path


def _file_version(path_suffix: str, js_identity: tuple | None = None) -> str:
    """Content-based version hash for a frontend file, cached by file identity.

    A JS hash also incorporates ``_js_tree_identity()``: an unchanged app.js
    must get a new ``?v=`` when any module changes, or the browser reuses a
    cached module whose rewritten child imports point at superseded URLs. The
    tree identity carries ctime and size per module as well as mtime, so an
    mtime-preserving replacement is visible at both the parent and child URL.
    The tailwind suffix resolves through ``_built_css_path`` so the hash always
    names the bundle the handler serves, including a custom ``MW_BUILT_CSS_PATH``
    override.
    """
    f = _built_css_path() if path_suffix == "tailwind.min.css" else st.FRONTEND_DIR / path_suffix
    is_js = path_suffix.startswith("js/") and path_suffix.endswith(".js")
    try:
        stat = f.stat()
    except (OSError, FileNotFoundError):
        return str(_frontend_asset_stamp())
    # Identity includes ctime and size, not just mtime: an operator can replace
    # the served bundle in place while preserving its mtime (cp -p, rsync -t,
    # reproducible builds), and an immutable ?v= must still name the bytes.
    identity = (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
    jit = ((js_identity if js_identity is not None else _js_tree_identity())
           if is_js else ())
    cache_key = str(f)
    cached = _file_version_cache.get(cache_key)
    if cached and cached[0] == identity and cached[2] == jit:
        return cached[1]
    try:
        h = short_hash(f.read_bytes())
    except (FileNotFoundError, OSError):
        return str(_frontend_asset_stamp())
    if is_js and jit:
        h = short_hash((h + repr(jit)).encode())
    _file_version_cache[cache_key] = (identity, h, jit)
    return h


def static_asset_url(path_suffix: str, root_path: str = "") -> str:
    """Root-relative URL for one frontend asset, versioned by its content hash.

    The one owner of the ``?v=`` URL shape outside the index.html rewrite: a
    long-cached asset referenced from generated HTML (the docs favicon) changes
    URL when the file does, instead of staying stale for the asset cache
    lifetime. ``root_path`` is the ASGI mount the request arrived under, so the
    result stays root-relative under it.
    """
    rel = path_suffix.lstrip("/")
    return (f"{root_path.rstrip('/')}{st.c.static_url_prefix}"
            f"/{rel}?v={_file_version(rel)}")


def _safe_frontend_file(path_suffix: str, *, required_root=None, suffixes: frozenset[str] | None = None):
    """Resolve a frontend-relative path and reject traversal outside required_root."""
    root = (required_root or st.FRONTEND_DIR).resolve()
    try:
        path = (st.FRONTEND_DIR / path_suffix).resolve()
        path.relative_to(root)
    except (OSError, ValueError):
        return None
    if suffixes and path.suffix.lower() not in suffixes:
        return None
    return path if path.is_file() else None


# ── JS import rewriting (adds ?v= to eS module import specifiers) ───────────

_JS_FROM_RE = re.compile(r"""(from\s+)(['"])(\.[^'"]+\.js)\2""")
_JS_DYNAMIC_RE = re.compile(r"""(import\(\s*)(['"])(\.[^'"]+\.js)\2""")
_js_rewrite_cache: dict[str, tuple[tuple[int, int, int], tuple, bytes]] = {}
_module_preload_cache: tuple[tuple, tuple[str, ...]] | None = None


def _scan_js_tree() -> tuple[tuple[str, int, int, int], ...]:
    """One walk of ``frontend/js``: every module's content identity.

    ``(relative path, st_mtime_ns, st_size, st_ctime_ns)`` per module, sorted.
    ctime and size are part of the identity so an in-place replacement that
    preserves mtime (cp -p, rsync -t, reproducible builds) still invalidates
    the parent rewrite and every versioned child import.
    """
    root = st.FRONTEND_DIR / "js"
    entries: list[tuple[str, int, int, int]] = []
    try:
        for f in sorted(root.rglob("*.js")):
            try:
                stat = f.stat()
                entries.append((str(f.relative_to(root)), stat.st_mtime_ns,
                                stat.st_size, stat.st_ctime_ns))
            except OSError:
                continue
    except (OSError, ValueError):
        return ()
    return tuple(entries)


def _js_tree_identity() -> tuple[tuple[str, int, int, int], ...]:
    """Identity of the whole ``frontend/js`` tree, scanned once per request.

    Deliberately NOT memoized across requests: a directory-mtime key cannot see
    an in-place rewrite, so the memo left a parent module's URL (and the child
    imports inside the cached rewrite) immutable for a year. Callers resolve it
    once and thread it through, so a request walks the tree exactly once.
    """
    return _scan_js_tree()


def _rewrite_js_imports(content: bytes, path_suffix: str,
                        js_identity: tuple) -> bytes:
    """Rewrite relative ES module imports to add each target's own ``?v=`` hash.

    ``js_identity`` is resolved once by the caller and threaded through, so a
    module with many imports costs no extra tree walks.
    """
    file_dir = (st.FRONTEND_DIR / path_suffix).parent

    def _replacer(m):
        prefix, quote, specifier = m.group(1), m.group(2), m.group(3)
        target = (file_dir / specifier).resolve()
        try:
            rel = target.relative_to(st.FRONTEND_DIR)
        except ValueError:
            return m.group(0)
        target_suffix = str(rel).replace("\\", "/")
        v = _file_version(target_suffix, js_identity)
        return f"{prefix}{quote}{specifier}?v={v}{quote}"

    text = content.decode("utf-8")
    text = _JS_FROM_RE.sub(_replacer, text)
    text = _JS_DYNAMIC_RE.sub(_replacer, text)
    return text.encode("utf-8")


def _module_preload_order(js_identity: tuple) -> list[str]:
    """Every statically imported module, dependencies first, entry excluded.

    The page preloads the graph it is about to execute, but the graph has one
    owner: ``app.js``'s static imports. A hand-written list drifted (it omitted
    ``filter.js`` and preloaded the entry module itself), so it is derived here
    from the same ``_JS_FROM_RE`` the server uses to rewrite those imports.
    Dynamic imports (the lazy modal and chart vendor) are deliberately absent.
    """
    global _module_preload_cache
    if _module_preload_cache is not None and _module_preload_cache[0] == js_identity:
        return list(_module_preload_cache[1])
    order: list[str] = []
    seen: set[str] = set()

    def visit(suffix: str) -> None:
        if suffix in seen:
            return
        seen.add(suffix)
        try:
            text = (st.FRONTEND_DIR / suffix).read_text(encoding="utf-8")
        except OSError:
            return
        parent = suffix.rsplit("/", 1)[0] if "/" in suffix else ""
        for match in _JS_FROM_RE.finditer(text):
            stack = parent.split("/") if parent else []
            for part in match.group(3).split("/"):
                if part == ".":
                    continue
                if part == "..":
                    if stack:
                        stack.pop()
                    continue
                stack.append(part)
            visit("/".join(stack))
        if suffix != "js/app.js":
            order.append(suffix)

    visit("js/app.js")
    _module_preload_cache = (js_identity, tuple(order))
    return order


def serve_js(request: Request, path_suffix: str) -> Response:
    """Serve a JS file with ?v= params added to ES module import specifiers.

    Cache key is the requested file's ``(mtime_ns, size, ctime_ns)`` plus the
    whole-tree identity, so any JS metadata change (including an
    mtime-preserving replacement) invalidates every rewrite. ``etag_response``
    owns the conditional GET and the 304 headers. Only the canonical
    ``/frontend/js/<path>.js`` spelling is served: ``_safe_frontend_file``
    resolves ``//``/``.``/trailing-slash variants to the same file, and each
    such URL would be a second cache entry for the same rewritten body.
    """
    if not is_canonical_asset_path("/" + path_suffix):
        return error_response("Not Found", 404)
    f = _safe_frontend_file(
        path_suffix,
        required_root=st.FRONTEND_DIR / "js",
        suffixes=frozenset({".js", ".mjs"}),
    )
    if f is None:
        return error_response("Not Found", 404)
    try:
        stat = f.stat()
    except OSError:
        file_identity = (0, 0, 0)
    else:
        file_identity = (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
    js_identity = _js_tree_identity()
    cached = _js_rewrite_cache.get(path_suffix)
    if cached and cached[0] == file_identity and cached[1] == js_identity:
        body = cached[2]
    else:
        body = _rewrite_js_imports(f.read_bytes(), path_suffix, js_identity)
        _js_rewrite_cache[path_suffix] = (file_identity, js_identity, body)

    # A dedicated static route is as much a version owner as the mount: record
    # whether the request's ?v= names this rewrite's version, so the shared
    # header policy grants immutable only to the canonical generated URL.
    mark_static_version(request.scope, path_suffix,
                        lambda suffix: _file_version(suffix, js_identity))
    return etag_response(request, body=body, media_type="application/javascript")


def _placeholder_values() -> dict[str, str]:
    """Configured values before a destination encodes them."""
    site_url = st.c.site_url.rstrip("/")
    # Crawlers require an absolute social-card URL.
    og_image = (f"{site_url}{st.c.static_url_prefix}"
                f"/og-image.jpg?v={_file_version('og-image.jpg')}")
    return {
        _PLACEHOLDER_PREFIX: st.c.static_url_prefix,
        _PLACEHOLDER_NAME: st.c.app_name,
        _PLACEHOLDER_DESC: st.c.app_description,
        _PLACEHOLDER_SITE: site_url,
        _PLACEHOLDER_OG_IMAGE: og_image,
    }


def _render_html(text: str) -> str:
    """HTML destination: escape each configured value exactly once."""
    values = _placeholder_values()
    escaped = {
        token: (value if token == _PLACEHOLDER_PREFIX
                else html.escape(value, quote=True))
        for token, value in values.items()
    }
    return _placeholder_re(escaped).sub(
        lambda match: escaped[match.group(0)], text)


def _render_manifest(text: str) -> bytes:
    """JSON destination: substitute inside parsed values, then serialise."""
    values = _placeholder_values()
    pattern = _placeholder_re(values)
    prefix = values[_PLACEHOLDER_PREFIX]

    def _sub(value):
        if isinstance(value, str):
            return pattern.sub(lambda match: values[match.group(0)], value)
        if isinstance(value, list):
            return [_sub(item) for item in value]
        if isinstance(value, dict):
            return {key: _sub(item) for key, item in value.items()}
        return value

    data = _sub(json.loads(text))
    for icon in data.get("icons", ()):
        src = icon.get("src")
        if isinstance(src, str) and src.startswith(prefix + "/"):
            rel = src[len(prefix) + 1:].split("?", 1)[0]
            icon["src"] = f"{prefix}/{rel}?v={_file_version(rel)}"
    return orjson.dumps(data)


def _render_service_worker(text: str) -> str:
    """JS destination: one pass, whole quoted literals become JSON strings."""
    prefix = st.c.static_url_prefix
    values = {
        _PLACEHOLDER_PREFIX: prefix,
        _PLACEHOLDER_CACHE_VERSION: _asset_fingerprint(),
        # The quotes are part of the token, so only the complete literal is
        # replaced and a hostile name cannot escape the string.
        f"'{_PLACEHOLDER_NAME}'": json.dumps(st.c.app_name),
    }
    for icon in _SW_VERSIONED_ASSETS:
        values[f"'{_PLACEHOLDER_PREFIX}/{icon}'"] = json.dumps(
            f"{prefix}/{icon}?v={_file_version(icon)}")
    return _placeholder_re(values).sub(
        lambda match: values[match.group(0)], text)


def _script_json(value: str) -> str:
    """JSON for an inline <script>: the value can never close the element."""
    return (json.dumps(value).replace("<", "\\u003c")
            .replace(">", "\\u003e").replace("&", "\\u0026"))


def _version_css_urls(markup: str) -> str:
    """Append each file's own ?v= to quoted same-prefix url(...) references."""
    prefix = st.c.static_url_prefix

    def _replacer(m):
        rel = m.group(3).split("?", 1)[0]
        return f"{m.group(1)}{prefix}/{rel}?v={_file_version(rel)}{m.group(2)}"

    return _get_prefix_re(r"""(url\(\s*(['"])){}/([^'")]+)\2""").sub(_replacer, markup)


_METRICS_RESPONSE_TYPES = frozenset({"card", "modal", "history"})
_TEST_TYPES = frozenset((st.TEST_BENCHMARK, st.TEST_HEALTH))
# One vocabulary owner: state.CHART_VIEWS. Derived here, never restated.
_CHART_VIEWS = frozenset(st.CHART_VIEWS)
# History sort keys are owned by db._SORT_COLUMNS via sort_keys(); validation
# and SQL generation therefore read the same map.
_SORT_KEYS = frozenset(sort_keys())


# Every 400 cause this module's query rules can emit, in one table. main.py's
# OpenAPI 400 descriptions and docs/API.md quote these causes, and the
# reachability test drives each branch and asserts nothing outside the table
# can reach a client.
_QUERY_ERRORS = {
    "type": "Invalid type",
    "type_mode": "type parameter requires model parameter",
    "test_type": "Invalid test_type",
    "view": "Invalid view",
    "range": "Invalid time range",
    "card_health": "card charts are benchmark-only; use type=modal for health",
    "health_view": "view=health requires test_type=health",
    "sort": "Invalid sort",
    "model": "Invalid model",
    "card_buckets": "Invalid card_buckets",
    "detail_providers": "Invalid detail_providers",
    # The window ceiling's refusal is owned by state (the bound and its one
    # sentence); this table publishes it so the OpenAPI 400 list, docs/API.md,
    # and the reachability contract carry exactly what the builder returns.
    "window": st.WINDOW_TOO_LARGE_ERROR,
}
# Single-model-only parameters. Presence decides, not value: several have
# non-None defaults, and a silently ignored collection filter looks like data.
_MODEL_ONLY_PARAMS = ("since", "until", "before", "before_id", "buckets",
                      "limit", "sort", "view", "test_type")
# db.cursor_sort_error() owns the pagination messages this table publishes.
_CURSOR_ERRORS = frozenset({CURSOR_TIME_SORT_ERROR, CURSOR_BEFORE_ID_ERROR})
METRICS_PARAM_ERRORS = frozenset(_QUERY_ERRORS.values()) | frozenset(
    f"{name} parameter requires model parameter" for name in _MODEL_ONLY_PARAMS) | _CURSOR_ERRORS
_ERR_SINCE_REQUIRES_MODEL = "since parameter requires model parameter"
AUDIT_PARAM_ERRORS = frozenset({_QUERY_ERRORS["model"], _ERR_SINCE_REQUIRES_MODEL})


def _query_error(message: str) -> JSONResponse:
    return error_response(message)


def _model_result_response(result):
    """Map a single-model builder result (payload or ``(body, status)``) to HTTP.

    A missing model is built through the shared error helper with the literal
    404, so the served OpenAPI document and the code-contract gate see it.
    """
    if not isinstance(result, tuple):
        return orjson_response(result)
    body, status = result
    if status == 404:
        return error_response(body.get("error") or "Model not found", 404)
    return JSONResponse(status_code=status, content=body)


def _build_under_heavy_operation(builder, *args):
    """Run one admitted whole-window builder under the shared heavy owner.

    The model-read worker already serializes every page and chart in time. This
    lock adds the cold fold, which runs on the db write executor: a chart (or a
    heavy page) must not stack its chunk decode beside a fold rewrite. It is
    acquired inside the worker, never on the event loop.
    """
    with cold_db.heavy_chunk_operation():
        return builder(*args)


def _model_read_executor() -> ThreadPoolExecutor:
    """Return the one shared single-model read worker, creating it on demand.

    The width is ``state.WINDOW_READ_CONCURRENCY`` - the same constant that
    sizes the wide-read semaphore - so at most that many page/chart builders
    exist and their allocator arenas cannot stack beyond the container's
    chart term. Lazy creation keeps import free of threads and lets a test
    lifespan recreate the pool after ``shutdown_model_reads``.
    """
    global _model_reads
    with _model_reads_lock:
        if _model_reads is None:
            _model_reads = ThreadPoolExecutor(
                max_workers=st.WINDOW_READ_CONCURRENCY,
                thread_name_prefix="mw-model-read")
        return _model_reads


async def shutdown_model_reads() -> None:
    """Retire the shared model-read worker; safe to call more than once.

    Clears the module reference before waiting, so a later lifespan (tests run
    several) creates a fresh pool instead of submitting to a retired executor.
    """
    global _model_reads
    with _model_reads_lock:
        executor, _model_reads = _model_reads, None
    if executor is not None:
        await asyncio.to_thread(executor.shutdown, wait=True)


async def _run_model_read(builder, *args):
    """Run one single-model builder on the shared worker thread."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_model_read_executor(), builder, *args)


async def _run_window_read(builder, *args):
    """Run one page-less whole-window builder under the shared admission gate.

    The slot is held across the shared-worker build **and** the
    ``_model_result_response`` serialization, so one admitted response's memory
    is still live while the next request is admitted. A waiter that cannot get
    a slot within ``state.WINDOW_READ_WAIT_SECONDS`` answers the shared 503;
    ``asyncio.Semaphore.acquire`` compensates its own grant/cancel race, so a
    cancelled waiter takes no permit, and the ``finally`` releases the slot on
    every other exit (including a builder exception or a cancellation while the
    build is in flight). The worker also takes the shared heavy-chunk-operation
    owner, which serializes it with the cold fold.
    """
    try:
        await asyncio.wait_for(_window_reads.acquire(), st.WINDOW_READ_WAIT_SECONDS)
    except TimeoutError:
        return error_response(st.WINDOW_READ_BUSY_ERROR, 503)
    try:
        result = await _run_model_read(
            _build_under_heavy_operation, builder, *args)
        return _model_result_response(result)
    finally:
        _window_reads.release()


def _validate_model_key(model_key: str | None) -> JSONResponse | None:
    """Reject an explicitly empty model key; returns an error response or None.

    Length is not checked here. Every wrapper declares
    ``Query(max_length=MAX_MODEL_KEY_LEN)``, so FastAPI answers an over-long
    value with 422 before the handler runs; a second length branch in this
    function was unreachable over HTTP. This function owns the one remaining
    handler rule: an absent value means "not supplied", a present empty one is
    a 400.
    """
    if model_key is not None and not model_key:
        return _query_error(_QUERY_ERRORS["model"])
    return None


def _validate_metrics_query(type_: str | None, test_type: str, view: str,
                            since: float | None, until: float | None,
                            sort: str | None, *, model_present: bool,
                            present: frozenset[str] = frozenset(),
                            card_buckets: str | None = None,
                            detail_providers: str | None = None) -> JSONResponse | None:
    """Enum, mode and cross-field rules for both /api/metrics modes.

    FastAPI owns numeric parsing and bounds (422); this owns the vocabulary,
    mode and combination rules (400, shared body) and never reads the request:
    ``present`` is the set of query parameter names the caller saw.
    """
    if type_ is not None and type_ not in _METRICS_RESPONSE_TYPES:
        return _query_error(_QUERY_ERRORS["type"])
    if not model_present:
        if type_ is not None:
            return _query_error(_QUERY_ERRORS["type_mode"])
        for name in _MODEL_ONLY_PARAMS:
            if name in present:
                return _query_error(f"{name} parameter requires model parameter")
        # card_buckets is a documented enum (`1`); it used to be a
        # documentation-only schema hint, so `2`/`true`/`01` silently returned
        # the stripped body a caller asked to have buckets in.
        if card_buckets is not None and card_buckets != "1":
            return _query_error(_QUERY_ERRORS["card_buckets"])
        if detail_providers is not None and len(detail_providers) > st.MAX_PROVIDER_FILTER_LEN:
            return _query_error(_QUERY_ERRORS["detail_providers"])
        return None
    if test_type not in _TEST_TYPES:
        return _query_error(_QUERY_ERRORS["test_type"])
    if view not in _CHART_VIEWS:
        return _query_error(_QUERY_ERRORS["view"])
    if since is not None and until is not None and since > until:
        return _query_error(_QUERY_ERRORS["range"])
    # Card charts aggregate benchmark history only; health is a modal view and
    # card buckets have no health series. Reject the combination before any
    # cache/DB work instead of returning empty buckets. Acceptance matrix
    # (mirrored in docs/API.md): `card` is benchmark-only; `modal` and
    # `history` accept both test types; the health view is the health dataset.
    if type_ == "card" and (test_type == st.TEST_HEALTH or view == "health"):
        return _query_error(_QUERY_ERRORS["card_health"])
    if view == "health" and test_type != st.TEST_HEALTH:
        return _query_error(_QUERY_ERRORS["health_view"])
    if type_ == "history" and sort:
        for part in sort.split(","):
            key = part.strip().lstrip("-")
            if key and key not in _SORT_KEYS:
                return _query_error(_QUERY_ERRORS["sort"])
    return None


# ── Route handler functions ──────────────────────────────────────────────────

def index(request: Request):
    """Serve index.html with placeholder replacement, asset versioning, and CSP nonce injection.

    Replaces __STATIC_PREFIX__/__APP_NAME__/__APP_DESCRIPTION__, appends per-file
    content-hash ?v= params to asset URLs, injects modulepreload tags, and adds the
    FOUC + CSP nonce scripts. Version caches are content-identity-keyed and
    self-invalidate.
    """
    nonce = getattr(request.state, 'csp_nonce', '')
    prefix = st.c.static_url_prefix
    # The version/rewrite/fingerprint caches key on content identity and
    # self-invalidate: clearing them per page view forced a full re-read,
    # re-hash, and re-splice.
    html = (st.FRONTEND_DIR / "index.html").read_text()
    html = _render_html(html)
    # One walk for the whole page: each JS version needs the shared tree
    # identity, and recomputing it per file made a page view glob the js/ tree
    # 17 times.
    js_identity = _js_tree_identity()

    def _version_replacer(m):
        prefix_part = m.group(1)
        file_path = m.group(2)
        v = _file_version(file_path, js_identity)
        return f"{prefix_part}{prefix}/{file_path}?v={v}\""

    html = _get_prefix_re(r'((?:href|src)="){}/([^"]+)"').sub(_version_replacer, html)

    # srcset is a second URL-bearing attribute. Without this pass the 2x mark
    # shipped unversioned and was served with the 30-day asset cache, so a
    # changed icon could survive a deploy in a retina browser.
    def _srcset_replacer(m):
        candidates = []
        for candidate in m.group(2).split(','):
            parts = candidate.strip().split()
            if not parts:
                continue
            url = parts[0]
            if url.startswith(prefix + '/'):
                rel = url[len(prefix) + 1:].split('?', 1)[0]
                url = f"{prefix}/{rel}?v={_file_version(rel, js_identity)}"
            candidates.append(' '.join([url, *parts[1:]]))
        return f'{m.group(1)}{", ".join(candidates)}"'

    html = _get_prefix_re(r'(srcset=")([^"]+)"').sub(_srcset_replacer, html)
    html = _version_css_urls(html)

    preload_tags = []
    for suffix in _module_preload_order(js_identity):
        v = _file_version(suffix, js_identity)
        preload_tags.append(f'<link rel="modulepreload" href="{prefix}/{suffix}?v={v}">')
    preload_block = "\n".join(preload_tags)
    html = html.replace('<script type="module"', preload_block + "\n<script type=\"module\"", 1)
    if nonce:
        # FOUC prevention - inject blocking script + style immediately after <head>
        # 1. Theme: reads localStorage, sets .dark before paint
        # 2. Bell icon: reads localStorage notif settings, sets bell-fouc-* class on <html>
        #    CSS uses hardcoded colors (not CSS vars) because the stylesheet may not be loaded yet
        #    initPush() removes the FOUC class when push init completes
        bell_fouc_css = (
            '<style>'
            'html.bell-fouc-on #notify-btn,html.bell-fouc-active #notify-btn{color:#2563eb}'
            'html.dark.bell-fouc-on #notify-btn,html.dark.bell-fouc-active #notify-btn{color:#60a5fa}'
            'html.bell-fouc-active #notify-btn #notify-icon-bell{fill:currentColor}'
            '</style>'
        )
        # Render-blocking: a throw here (blocked storage, corrupt JSON) leaves the
        # page in the wrong theme with no completed module to log it, because the
        # module logger and window.onerror are registered later. Every read is
        # guarded and the outer catch reports to the same console the app logger
        # uses.
        fouc_script = (
            f'<script nonce="{nonce}">'
            '(function(){'
            'function ls(k){try{return localStorage.getItem(k)}catch(e){return null}}'
            'try{'
            'var t=ls("mw_theme");'
            'var d=t==="dark"||(t!=="light"&&window.matchMedia("(prefers-color-scheme:dark)").matches);'
            'document.documentElement.classList.toggle("dark",d);'
            'var m=document.querySelector(\'meta[name="theme-color"]\');'
            'if(m)m.content=d?"#0c1220":"#f8fafc";'
            'var ns={};'
            'try{ns=JSON.parse(ls("mw_notif_settings")||"{}")||{}}catch(e){ns={}}'
            'if(ns.enabled){'
            'var nl=ls("mw_notif_local")==="1";'
            'var np=typeof Notification!=="undefined"&&Notification.permission==="granted";'
            'document.documentElement.classList.add((nl||np)?"bell-fouc-active":"bell-fouc-on");'
            '}'
            'try{localStorage.removeItem("mw_dh");localStorage.removeItem("mw_pf")}catch(e){console.warn("[ModelWatcher]","legacy-key cleanup",e)}'
            '}catch(e){console.error("[ModelWatcher]","fouc",e)}'
            '})()</script>'
        )
        html = html.replace('<head>', '<head>' + bell_fouc_css + fouc_script, 1)
        _console_level = st.CONSOLE_LOG_LEVELS.get(
            st.c.log_level, st.CONSOLE_LOG_LEVELS["warning"]
        )
        html = html.replace(
            '</head>',
            f'<script nonce="{nonce}">window.__STATIC_PREFIX__="{prefix}";window.__APP_NAME__={_script_json(st.c.app_name)};window.__LOG_LEVEL__={_console_level}</script></head>',
            1,
        )
        html = html.replace('<script type="module"', f'<script type="module" nonce="{nonce}"', 1)
    return html


def service_worker():
    content = _render_service_worker((st.FRONTEND_DIR / "sw.js").read_text())
    return Response(content=content, media_type="application/javascript")


def manifest():
    content = _render_manifest((st.FRONTEND_DIR / "manifest.json").read_text())
    return Response(content=content, media_type="application/manifest+json")


async def list_providers(request: Request, providers: str | None = None):
    # One parser for both routes that accept this filter: trim tokens, ignore
    # empty ones, and treat a filter with no tokens as "all providers".
    selected = parse_provider_filter(providers)
    prov_set = set(selected) if selected else None
    if prov_set is None:
        if st.providers_cache["dirty"] or st.providers_cache["data"] is None:
            cache_version = st.providers_cache.get("version", 0)
            data = await asyncio.to_thread(get_providers_grouped)
            body = orjson.dumps(data)
            etag = compute_etag(body)
            # One publication generation under the shared lock, like the metrics
            # rebuild: the dirty flag is derived against the captured version
            # inside the lock, so an invalidation cannot land between them.
            with st.RESPONSE_CACHE_LOCK:
                st.providers_cache.update({"data": data, "etag": etag, "raw": body})
                st.providers_cache["dirty"] = st.providers_cache.get("version", 0) != cache_version
        with st.RESPONSE_CACHE_LOCK:
            body, etag = st.providers_cache["raw"], st.providers_cache["etag"]
        return etag_response(request, body=body, etag=etag)
    return orjson_response(await asyncio.to_thread(get_providers_grouped, prov_set))


def deploy_version():
    return orjson_response({"version": _frontend_asset_stamp()})


async def get_metrics(request: Request, model: str | None, type_: str | None,
                      since: float | None, until: float | None,
                      before: float | None, before_id: int | None,
                      buckets: int, test_type: str, view: str,
                      providers: str | None, detail_providers: str | None,
                      card_buckets: str | None, limit: int,
                      sort: str | None):
    """Handle /api/metrics in collection mode (all models) or single-model mode.

    Collection mode: ETag-cached, rebuilt from model_cache when dirty, with the
    providers/detail_providers filters and card_buckets=1. Single-model mode
    (model=): chart data (type=card|modal) or history (type=history).
    Numeric parameters arrive already parsed and bounded by the FastAPI route
    (422 on violation); this handler keeps only the 400 rules.
    """
    present = frozenset(request.query_params)
    if model is not None:
        err = _validate_model_key(model)
        if err:
            return err
        # Only absence defaults: an empty `type=` is outside the enum (400).
        type_ = "card" if type_ is None else type_
        err = _validate_metrics_query(type_, test_type, view, since, until, sort,
                                      model_present=True, present=present)
        if err:
            return err
        if type_ == "history":
            builder = build_history_response
            builder_args = (model, before, limit, test_type, since, until, sort,
                            before_id)
            # A non-timeline sort has no cursor and no direction-aware page
            # budget: it may hold the whole window. Timeline pages keep that
            # budget; a byte-cap chunk takes the heavy owner inside the builder.
            # Either form is built on the shared single-model worker below.
            wide = history_sort_is_wide(sort)
        else:
            builder = build_chart_response
            # One cost model, computed before admission and handed to the
            # builder: a chart is wide when the plan says its range is not
            # covered by recent_history (or it is the SQL-only health view).
            # `detail` is response shape, not cost, so a card chart with an old
            # `since` takes the same slot as a modal; a modal range covered by
            # recent_history is a RAM read and takes none. A missing model plans
            # to None and is left to the builder's 404 without a slot.
            plan = plan_chart_read(model, since, until, type_, test_type)
            builder_args = (model, since, buckets, type_, test_type, view, until,
                            plan)
            wide = bool(plan and plan.wide)
        if wide:
            return await _run_window_read(builder, *builder_args)
        result = await _run_model_read(builder, *builder_args)
        return _model_result_response(result)
    # Collection mode: the same validator owns the collection-only rules.
    err = _validate_metrics_query(type_, test_type, view, since, until, sort,
                                  model_present=False, present=present,
                                  card_buckets=card_buckets, detail_providers=detail_providers)
    if err:
        return err
    # models.parse_provider_filter trims tokens and drops empties for both
    # parameters. No tokens means all for `providers`; an explicitly empty
    # `detail_providers` keeps its summaries-only contract.
    selected = parse_provider_filter(providers)
    provider_set = set(selected) if selected else None
    detail_selected = parse_provider_filter(detail_providers)
    include_card_buckets = card_buckets == "1"
    # The frontend always polls with ?providers=..., so the filtered path is the
    # hot path. Rebuild the full response first when it is dirty: filtering a
    # cold cache meant every conditional poll re-ran build_summary_response and
    # re-serialized ~1 MB only to compare ETags and discard the body.
    version, dirty, rebuilt = await _metrics_generation()
    _observe_metrics_version(version)
    # Filtered requests: filter the cached full response.
    if provider_set is not None or detail_selected is not None:
        cached_data = st.metrics_cache["data"]
        # Any shape whose provider/detail filter covers EVERY provider produces
        # the same object as the unfiltered body: the summaries map and the
        # per-model map are both complete, so there is nothing to remove. That
        # includes the frontend's `providers=<all>` poll (with or without card
        # buckets) and a `detail_providers=<all>` request. Serve the cached
        # bytes/ETag/gzip directly instead of re-serialising an ~850 KB copy
        # into `_filtered_metrics_cache`.
        all_providers = _all_provider_names(cached_data)
        covers_every_provider = (
            (provider_set is None or provider_set >= all_providers)
            and (detail_selected is None
                 or (bool(detail_selected) and set(detail_selected) >= all_providers))
        )
        if covers_every_provider:
            if include_card_buckets:
                return await http_cache.full_body_response(
                    request, st.metrics_cache, _metrics_rebuild_lock)
            return http_cache.stripped_response(request, st.metrics_cache)
        model_filter_set = set(detail_selected) if detail_selected is not None else provider_set
        skip_models = detail_selected is not None and not detail_selected
        filtered = {}
        for k, v in cached_data.items():
            if k in st.METRICS_ENVELOPE_KEYS:
                if k == "providers" and provider_set:
                    filtered["providers"] = {pn: ps for pn, ps in v.items() if pn in provider_set}
                else:
                    filtered[k] = v
                continue
            if skip_models:
                continue
            if model_filter_set:
                pname, _ = st.parse_model_key(k)
                if pname not in model_filter_set:
                    continue
            # The filtered body is a projection of the canonical one: copy the
            # entry unchanged. Never re-derive a per-model key (the archived
            # projection deliberately withholds card_buckets and live entries
            # always carry it from _build_metrics_body).
            filtered[k] = v if include_card_buckets else {
                mk: mv for mk, mv in v.items() if mk != "card_buckets"}
        cache_key = (tuple(sorted(provider_set or ())),
                     tuple(sorted(model_filter_set or ())),
                     skip_models, bool(include_card_buckets))
        hit = _filtered_metrics_cache.get(cache_key)
        if hit is not None and hit[0] == version and not dirty and not rebuilt:
            return etag_response(request, body=hit[1], etag=hit[2])
        body = orjson.dumps(filtered)
        etag = compute_etag(body)
        # File the body only while the generation it was built from is still
        # published and clean. A write that landed while the body was being
        # filtered leaves this response uncached instead of storing a body the
        # next poll could pair with the rebuilt version; serving it uncached is
        # one bounded build, not a retry loop.
        if http_cache.generation_is(st.metrics_cache, version):
            if len(_filtered_metrics_cache) >= _FILTERED_METRICS_MAX:
                # Evict the oldest entry: a clear() made a round-robin over more
                # keys than the cap degenerate to a 0% hit rate.
                _filtered_metrics_cache.pop(next(iter(_filtered_metrics_cache)))
            _filtered_metrics_cache[cache_key] = (version, body, etag)
        return etag_response(request, body=body, etag=etag)
    if not include_card_buckets:
        return http_cache.stripped_response(request, st.metrics_cache)
    return await http_cache.full_body_response(
        request, st.metrics_cache, _metrics_rebuild_lock)


def get_config(request: Request):
    """Merged config endpoint - intervals, thresholds, labels, time ranges. ETag-cached (10s TTL)."""
    now = time.monotonic()
    # One locked read of the published pair: no reader can pair one
    # generation's body with another generation's ETag, and the build below
    # knows exactly which entry it sampled.
    with st.RESPONSE_CACHE_LOCK:
        snap, expires = _config_cache["body"], _config_cache["expires"]
    if snap is None or now >= expires:
        last_ago = round(now - st.last_run_time) if st.last_run_time else None
        next_in = round(st.next_run_time - now) if st.next_run_time else None
        raw = orjson.dumps({
            "app_name": st.c.app_name,
            "benchmark_interval_seconds": st.c.benchmark_interval,
            "health_interval_seconds": st.c.health_interval,
            "health_enabled": st.c.health_enabled,
            "audit_enabled": st.c.audit_enabled,
            "audit_interval_seconds": st.c.audit_interval,
            "audit_suites": {k: {"enabled": v.get("enabled", False), "url": v.get("url")}
                             for k, v in st.c.audit_suites.items()} if st.c.audit_suites else {},
            "probe_enabled": st.c.probe_enabled,
            "probe_interval_seconds": st.c.probe_interval,
            "auto_archive_recheck_seconds": st.c.auto_archive_recheck_interval,
            "auto_archive_offline_seconds": st.c.auto_archive_offline_duration,
            "last_run_ago_seconds": last_ago,
            "next_run_in_seconds": max(next_in, 0) if next_in is not None else None,
            "color_thresholds": st.c.color_thresholds,
            "time_ranges": st.c.time_ranges,
            "time_range_defaults": st.c.time_range_defaults,
            "event_labels": st.EVENT_LABELS,
            "metric_labels": st.METRIC_LABELS, "status_labels": st.STATUS_LABELS,
        })
        etag = compute_etag(raw)
        # Compare-and-set publication. A build that sampled an older
        # generation, or whose invalidation (`invalidate_config_cache()` from
        # config.reload_config) landed while it built, must never replace the
        # entry it did not observe: last-writer-wins handed every later reader
        # that superseded body for the whole TTL. Losing the race only means
        # this answer is not cached; the request still gets the config it read.
        #
        # A build that sampled the sentinel cannot prove a reload did not land
        # while it ran, because the second invalidation writes the same 0. Its
        # publication is therefore left already due (negative TTL): the next
        # request revalidates instead of trusting an unobservable generation
        # for the full TTL. A normal build inherits the TTL.
        ttl = _CONFIG_TTL_SECONDS if expires else -1.0
        with st.RESPONSE_CACHE_LOCK:
            if _config_cache["body"] is snap and _config_cache["expires"] == expires:
                _config_cache["body"] = (raw, etag)
                _config_cache["expires"] = time.monotonic() + ttl
        snap = (raw, etag)
    return etag_response(request, body=snap[0], etag=snap[1])


def health_check():
    """Return 200 if scheduler is alive and at least one model is online/degraded, else 503.

    Strips server-side details to prevent information leakage.
    """
    alive = st.scheduler_running
    models_ok = st._healthy_model_count
    models_total = len(st.model_registry)
    healthy = alive and models_total > 0 and models_ok > 0
    if not healthy:
        st.log.warning("Health check failing: scheduler_running=%s, models_ok=%d, models_total=%d", alive, models_ok, models_total)
    return JSONResponse(status_code=200 if healthy else 503, content={"status": "healthy" if healthy else "degraded"})


def liveness_check():
    """Return 200 while the process can serve requests; 503 once shutting down.

    Never depends on provider state: an orchestrator that restarts on a failed
    probe would turn an upstream outage into a crash loop. Readiness is ``/health``.
    """
    alive = not st._shutting_down
    return JSONResponse(status_code=200 if alive else 503, content={"status": "alive" if alive else "shutting_down"})


async def get_audit(request: Request, model: str | None, limit: int,
                    since: float | None):
    """GET /api/audit - Audit test results for models.

    Without ``model``: every model's latest result. With ``model``: that
    model's latest result (full suites, from ``model_cache``) plus a bounded,
    suites-less history. ``since`` is single-model-only; without ``model`` it is
    a 400. ``limit`` defaults to 50, so its presence cannot be known and it is
    ignored where there is no history to bound.
    """
    import backend.db_probe as db_probe
    # Bound the query by the operator's history budget instead of rejecting a
    # limit the documented API accepts.
    limit = min(limit, st.c.history_query_limit)
    if since is not None and model is None:
        return _query_error(_ERR_SINCE_REQUIRES_MODEL)
    if model is not None:
        err = _validate_model_key(model)
        if err:
            return err
        rows = await asyncio.to_thread(db_probe.get_audit_history, model, limit, since)
        # History rows are summaries. Returning full suites here let one request
        # materialise tens of megabytes; the modal only reads ``latest``.
        history = [lightweight_audit(st.strip_internal(row)) for row in rows]
        # Latest from in-memory model_cache (already full with suites) — no DB hit.
        # Fall back to DB history tail only in the window before the first runtime
        # audit lands in cache (e.g. fresh process loading from DB at startup).
        latest = st.model_cache.get(model, {}).get("last_audit_result") or (history[-1] if history else None)
        return orjson_response({"latest": latest, "history": history})
    latest_all = await asyncio.to_thread(db_probe.get_latest_audit_results)
    return orjson_response(latest_all)


async def get_model_info(request: Request, model: str | None, history: int):
    """GET /api/model-info - Model capability and metadata.

    No params: lightweight capability summary for all models (ETag-cached).
    ``model`` selects full detail (``history=1`` adds probe history); an
    explicitly empty ``model`` is a 400, exactly like /api/metrics and
    /api/audit, so an interpolated empty variable never returns the collection.
    """
    if model is not None:
        err = _validate_model_key(model)
        if err:
            return err
        detail = build_model_info_detail(model)
        if detail is None:
            return error_response("Model not found", 404)
        response_data = {"latest": detail}
        if history:
            import backend.db_probe as db_probe
            probe_history = await asyncio.to_thread(db_probe.get_probe_history, model, 50)
            # Keep thinking as the recorded tri-state (True/False/absent): only
            # the merged summary exposes the canonical "enabled" display string,
            # and collapsing False to absent would erase the no-reasoning verdict.
            response_data["history"] = [st.strip_internal(r) for r in probe_history]
        return orjson_response(response_data)
    if st.model_info_response_cache["dirty"] or st.model_info_response_cache["data"] is None:
        async with _model_info_rebuild_lock:
            if st.model_info_response_cache["dirty"] or st.model_info_response_cache["data"] is None:
                cache_version = st.model_info_response_cache.get("version", 0)
                data = build_model_info_summary()
                body = orjson.dumps(data)
                etag = compute_etag(body)
                # Same locked publication contract as the metrics rebuild.
                with st.RESPONSE_CACHE_LOCK:
                    st.model_info_response_cache.update(
                        {"data": data, "etag": etag, "raw": body})
                    st.model_info_response_cache["dirty"] = (
                        st.model_info_response_cache.get("version", 0) != cache_version)
    with st.RESPONSE_CACHE_LOCK:
        body, etag = st.model_info_response_cache["raw"], st.model_info_response_cache["etag"]
    return etag_response(request, body=body, etag=etag)

# Newer inputs than the artifact mean the served CSS no longer describes the markup.
_CSS_SOURCE_FILES = ("index.html", "input.css", "tokens.css")
_css_stale_key: tuple[float, float] | None = None


def _css_source_mtime() -> float:
    """Newest mtime among the files the CSS bundle is built from."""
    newest = 0.0
    sources = [st.FRONTEND_DIR / rel for rel in _CSS_SOURCE_FILES]
    sources += list((st.FRONTEND_DIR / "js").rglob("*.js"))
    for f in sources:
        try:
            newest = max(newest, f.stat().st_mtime)
        except OSError as e:
            st.log.debug("CSS source stat skipped %s: %s", f.name, e)
    return newest


def _warn_if_css_stale(path) -> None:
    """Log one WARNING per observed (artifact, sources) mtime pair when stale."""
    global _css_stale_key
    try:
        key = (path.stat().st_mtime, _css_source_mtime())
    except OSError as e:
        st.log.debug("CSS artifact stat skipped %s: %s", path.name, e)
        return
    if key != _css_stale_key and key[0] < key[1]:
        st.log.warning(
            "Built CSS %s is older than its frontend sources - serving stale "
            "styles; rebuild with `npm run build:css`", path.name)
    _css_stale_key = key


def built_css(request: Request):
    """Serve the compiled Tailwind bundle, or 404 when it was never built.

    ``BUILT_CSS_PATH`` (the image) is tried first, then the in-repo
    ``frontend/tailwind.min.css``; a missing artifact is a 404, not an unhandled
    FileNotFoundError on every page view, and a stale one warns once. The body
    goes through the shared conditional-GET owner, so the ~56 KB bundle
    revalidates with an ETag instead of being re-downloaded on every page load.
    """
    path = _built_css_path()
    if not path.is_file():
        return error_response("Built CSS not found", 404)
    _warn_if_css_stale(path)
    mark_static_version(request.scope, "tailwind.min.css", _file_version)
    return etag_response(request, body=path.read_bytes(), media_type="text/css")


async def handle_client_error(request: Request, body: ClientErrorBody):
    """POST /api/client-error - Receive client-side error reports.

    Rate-limited per client source (one IPv4 address or one IPv6 /64).
    Logged at WARNING, not ERROR, because this text is entirely client-supplied:
    the template-keyed flood guard deliberately never suppresses ERROR, so an
    ERROR sink would let one source (or an IPv6 allocation larger than the /64
    rate-limit bucket) multiply full client texts past this route's per-source
    budget. WARNING keeps the guard's usual 3-per-window template budget while
    the per-source limiter below stays the first bound.
    """
    rl = check_rate_limit(_client_error_times, client_ip(request), 60, st.c.notif_rate_limit_client_error)
    if rl:
        return rl
    msg = scrub_urls(body.message)
    if not msg.strip():
        return _query_error("Missing message")
    source = scrub_urls(body.source)
    line = body.line
    col = body.col
    stack = scrub_urls(body.stack)
    err_type = scrub_urls(body.type)
    url = scrub_urls(body.url)
    ua = scrub_urls(body.ua)
    ip = client_ip(request)
    loc_parts = [source, line, col]
    loc = ":".join(str(p) for p in loc_parts if p is not None) if any(p is not None for p in loc_parts) else ""
    st.log.warning("[CLIENT] %s %s%s ip=%s%s url=%s ua=%s",
                   err_type or "error", msg,
                   f" at {loc}" if loc else "",
                   ip,
                   f" stack={stack}" if stack else "",
                   url, ua)
    return orjson_response({"ok": True})


def get_notifications(request: Request, since: str | None = None,
                      client_id: str | None = None,
                      x_push_auth: str | None = None):
    """GET /api/notifications - history + config, rate-limited per client source.

    The source is one IPv4 address or one IPv6 /64 (``ipbucket.ip_bucket``).
    Resolving ``client_id`` spends the shared lookup budget (same ceiling as
    ``/api/push/validate``). ``X-Push-Auth`` is the subscription auth proof:
    only its matching row supplies prefs and scope, so a guessed client_id
    cannot mute history. The route wrapper threads the declared header
    parameter here; ``push_auth_proof`` keeps direct callers working.
    ``build_notifications_payload`` owns the domain answer.
    """
    rl = check_client_id_lookup(request, st.c.notif_rate_limit_validate)
    if rl:
        return rl
    from backend.notifications import build_notifications_payload
    try:
        payload = build_notifications_payload(
            since, client_id, push_auth_proof(request, x_push_auth))
    except ValueError as e:
        return _query_error(str(e))
    return orjson_response(payload)
