"""API route handlers (non-notification) and static file serving."""

import asyncio
import gzip
import hashlib
import re
import time

import orjson
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

import backend.state as st
from backend.db import sort_keys
from backend.http_utils import (
    check_client_id_lookup,
    check_rate_limit,
    client_ip,
    compute_etag,
    error_response,
    etag_response,
    orjson_response,
    short_hash,
)
from backend.models import get_providers_grouped, parse_provider_filter
from backend.schemas import ClientErrorBody
from backend.security import single_line
from backend.stats import (
    build_chart_response,
    build_history_response,
    build_model_info_detail,
    build_model_info_summary,
    build_summary_response,
    cached_card_buckets,
    lightweight_audit,
)

# ── Shared utilities (used by push_routes, notifications, etc.) ────────────

_client_error_times: dict[str, list[float]] = {}
# /api/notifications resolves a client_id to a push subscription exactly like
# /api/push/validate, so both consume the one per-IP lookup budget owned by
# http_utils.check_client_id_lookup.
_metrics_rebuild_lock = asyncio.Lock()
_model_info_rebuild_lock = asyncio.Lock()
_config_cache: dict = {"raw": None, "etag": None, "expires": 0.0}
# Filtered /api/metrics responses: serialising and hashing the filtered body on
# every poll (including 304s) cost ~5 ms. Keyed by filter shape + cache version.
_FILTERED_METRICS_MAX = 8
_filtered_metrics_cache: dict[tuple, tuple[int, bytes, str]] = {}
# The version whose bodies the filtered cache holds. Version changes are
# observed here, at the single reader, so writers only signal `dirty`
# (invalidate_metrics_cache) and never have to remember to clear this cache.
_filtered_metrics_version = -1


def _observe_metrics_version(version: int) -> None:
    """Drop every filtered body built from a superseded response version."""
    global _filtered_metrics_version
    if version != _filtered_metrics_version:
        _filtered_metrics_cache.clear()
        _filtered_metrics_version = version


def _all_provider_names(data: dict) -> set[str]:
    """Providers a full metrics body covers: summaries plus model-key prefixes."""
    names = set(data.get("providers") or ())
    names.update(st.parse_model_key(k)[0] for k in data if k != "providers")
    return names


# ── Placeholders ───────────────────────────────────────────────────────────

_PLACEHOLDER_PREFIX = "__STATIC_PREFIX__"
_PLACEHOLDER_NAME = "__APP_NAME__"
_PLACEHOLDER_DESC = "__APP_DESCRIPTION__"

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


_file_version_cache: dict[str, tuple[float, str, float]] = {}
# (tree mtime, fingerprint): the mtime is the cheap change signal, so a
# long-lived process notices a deploy instead of freezing the SW cache version.
_asset_fingerprint_cache: tuple[float, str] | None = None


def _frontend_tree_mtime() -> float:
    """Mtime of the most recently modified file in FRONTEND_DIR (live signal)."""
    try:
        return max(f.stat().st_mtime for f in st.FRONTEND_DIR.rglob("*") if f.is_file())
    except (OSError, ValueError):
        return 0.0


def _static_version() -> float:
    """Mtime of the most recently modified file in FRONTEND_DIR."""
    return _frontend_tree_mtime()


def _asset_fingerprint() -> str:
    """Content-hash fingerprint for all frontend assets (sw.js cache versioning)."""
    global _asset_fingerprint_cache
    mtime = _frontend_tree_mtime()
    if _asset_fingerprint_cache is not None and _asset_fingerprint_cache[0] == mtime:
        return _asset_fingerprint_cache[1]
    h = hashlib.sha1()
    for f in sorted(st.FRONTEND_DIR.rglob("*")):
        if not f.is_file():
            continue
        try:
            h.update(f.relative_to(st.FRONTEND_DIR).as_posix().encode())
            h.update(f.read_bytes())
        except OSError as e:
            # A file that vanished or is unreadable must not change the
            # fingerprint silently: the asset would keep an old ?v= value.
            st.log.debug("Asset fingerprint skipped %s: %s", f.name, e)
    fp = h.hexdigest()[:16]
    _asset_fingerprint_cache = (mtime, fp)
    return fp


def _file_version(path_suffix: str, js_mtime: float | None = None) -> str:
    """Content-based version hash for a frontend file, cached by mtime.

    Returns a short SHA1 hex digest that changes only when the file's
    content changes, enabling effective browser caching via ?v= params.
    Falls back to global mtime for missing files.

    For JS files under js/, the hash also incorporates _js_max_mtime()
    so that when ANY JS file changes, ALL JS ?v= values change in the
    HTML. This prevents stale browser ES module caches: without it, a
    file like app.js whose own content didn't change keeps its old ?v=,
    and the browser reuses its cached module which contains outdated
    import rewrite hashes (e.g. from './modal.js?v=old' despite modal.js
    having changed).
    """
    f = st.FRONTEND_DIR / path_suffix
    if not f.is_file() and path_suffix == "tailwind.min.css":
        f = st.BUILT_CSS_PATH
    is_js = path_suffix.startswith("js/") and path_suffix.endswith(".js")
    try:
        mt = f.stat().st_mtime
    except (OSError, FileNotFoundError):
        return str(_static_version())
    jmt = (js_mtime if js_mtime is not None else _js_max_mtime()) if is_js else 0.0
    cached = _file_version_cache.get(path_suffix)
    if cached and cached[0] == mt and cached[2] == jmt:
        return cached[1]
    try:
        h = short_hash(f.read_bytes())
    except (FileNotFoundError, OSError):
        return str(_static_version())
    if is_js and jmt:
        h = short_hash((h + str(jmt)).encode())
    _file_version_cache[path_suffix] = (mt, h, jmt)
    return h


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
_js_rewrite_cache: dict[str, tuple[float, float, bytes]] = {}


def _scan_js_tree() -> float:
    """One walk of ``frontend/js``: the newest ``.js`` mtime in the tree."""
    root = st.FRONTEND_DIR / "js"
    newest = 0.0
    try:
        for f in root.rglob("*.js"):
            try:
                mt = f.stat().st_mtime
            except OSError:
                continue
            if mt > newest:
                newest = mt
    except (OSError, ValueError):
        return 0.0
    return newest


def _js_max_mtime() -> float:
    """Newest mtime in ``frontend/js``, scanned once per request.

    Every JS ``?v=`` hash incorporates this value, so a structural change (file
    added or removed) and an in-place content edit both refresh every module
    URL. It is deliberately NOT memoized across requests: a directory-mtime key
    cannot see an in-place rewrite, so the memo left a parent module's URL (and
    the child import URLs inside the cached rewrite) immutable for a year
    while the edited module never got fetched. Callers resolve it once and
    thread it through ``_rewrite_js_imports``/``_file_version``, so one request
    still costs exactly one walk regardless of how many imports it rewrites.
    """
    return _scan_js_tree()


def _rewrite_js_imports(content: bytes, path_suffix: str, js_mtime: float) -> bytes:
    """Rewrite ES module import specifiers to add ?v= content-hash params.

    Transforms e.g. `from './chart.js'` → `from './chart.js?v=abc123'`.
    This ensures that when any transitive dependency changes, the browser
    fetches the new version instead of serving the stale module from its
    ES module cache. ``js_mtime`` is resolved once by the caller and threaded
    through, so a module with many imports costs no tree walks.
    """
    file_dir = (st.FRONTEND_DIR / path_suffix).parent

    def _replacer(m):
        prefix = m.group(1)
        quote = m.group(2)
        specifier = m.group(3)
        target = (file_dir / specifier).resolve()
        try:
            rel = target.relative_to(st.FRONTEND_DIR)
        except ValueError:
            return m.group(0)
        target_suffix = str(rel).replace("\\", "/")
        v = _file_version(target_suffix, js_mtime)
        return f"{prefix}{quote}{specifier}?v={v}{quote}"

    text = content.decode("utf-8")
    text = _JS_FROM_RE.sub(_replacer, text)
    text = _JS_DYNAMIC_RE.sub(_replacer, text)
    return text.encode("utf-8")


def serve_js(request: Request, path_suffix: str) -> Response:
    """Serve a JS file with ?v= params added to ES module import specifiers.

    Cache key is (file_mtime, js_max_mtime) - any JS file change on disk
    invalidates all cached rewrites so import ?v= hashes stay fresh.
    """
    f = _safe_frontend_file(
        path_suffix,
        required_root=st.FRONTEND_DIR / "js",
        suffixes=frozenset({".js", ".mjs"}),
    )
    if f is None:
        return Response(status_code=404)
    try:
        mt = f.stat().st_mtime
    except OSError:
        mt = 0
    jmt = _js_max_mtime()
    cached = _js_rewrite_cache.get(path_suffix)
    if cached and cached[0] == mt and cached[1] == jmt:
        body = cached[2]
    else:
        body = _rewrite_js_imports(f.read_bytes(), path_suffix, jmt)
        _js_rewrite_cache[path_suffix] = (mt, jmt, body)

    etag = compute_etag(body)
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return Response(content=body, media_type="application/javascript", headers={"ETag": etag, "Cache-Control": "no-cache"})


_CACHE_VER_PLACEHOLDER = '__CACHE_VERSION__'


def _replace_placeholders(text: str) -> str:
    """Replace shared template placeholders with configured values."""
    site_url = st.c.site_url.rstrip("/")
    text = text.replace(_PLACEHOLDER_PREFIX, st.c.static_url_prefix)
    text = text.replace(_PLACEHOLDER_NAME, st.c.app_name)
    text = text.replace(_PLACEHOLDER_DESC, st.c.app_description)
    text = text.replace("__SITE_URL__", site_url)
    # Crawlers require an absolute social-card URL.
    text = text.replace(
        "__OG_IMAGE_URL__",
        f"{site_url}{st.c.static_url_prefix}/og-image.jpg?v={_file_version('og-image.jpg')}",
    )
    return text


_CONSOLE_LEVELS = {"debug": 0, "info": 1, "warning": 2, "error": 3}
_METRICS_RESPONSE_TYPES = frozenset({"card", "modal", "history"})
_TEST_TYPES = frozenset((st.TEST_BENCHMARK, st.TEST_HEALTH))
# One vocabulary owner: state.CHART_VIEWS. Derived here, never restated.
_CHART_VIEWS = frozenset(st.CHART_VIEWS)
# History sort keys are owned by db._SORT_COLUMNS via sort_keys(); validation
# and SQL generation therefore read the same map.
_SORT_KEYS = frozenset(sort_keys())


def _query_error(message: str) -> JSONResponse:
    return error_response(message)


def _model_result_response(result):
    """Map a single-model builder result to a JSON HTTP response.

    Builders return either a payload or ``(body, status)``. A missing model is
    constructed through the shared error helper with the literal 404 so the
    served OpenAPI document and the handler-code contract gate can both see the
    status the handler really returns.
    """
    if not isinstance(result, tuple):
        return orjson_response(result)
    body, status = result
    if status == 404:
        return error_response(body.get("error") or "Model not found", 404)
    return JSONResponse(status_code=status, content=body)


def _validate_model_key(model_key: str | None) -> JSONResponse | None:
    """Validate a model_key query param. Returns error response or None if valid."""
    if model_key is None:
        return None
    if not model_key or len(model_key) > st.MAX_MODEL_KEY_LEN:
        return _query_error("Invalid model")
    return None


def _validate_metrics_query(type_: str, test_type: str, view: str,
                            since: float | None, until: float | None,
                            sort: str | None) -> JSONResponse | None:
    """Enum and cross-field rules for a single-model metrics request.

    FastAPI owns numeric parsing and bounds (422); this owns only the
    vocabulary and combination rules, which are 400 with the shared error
    shape. It never reads the request.
    """
    if type_ not in _METRICS_RESPONSE_TYPES:
        return _query_error("Invalid type")
    if test_type not in _TEST_TYPES:
        return _query_error("Invalid test_type")
    if view not in _CHART_VIEWS:
        return _query_error("Invalid view")
    if since is not None and until is not None and since > until:
        return _query_error("Invalid time range")
    # Card charts aggregate benchmark history only; health is a modal view
    # and card buckets have no health series. Reject the combination here,
    # before any cache/DB work, instead of returning empty buckets.
    # Acceptance matrix (mirrored in docs/API.md): `card` is benchmark-only;
    # `modal` and `history` accept both test types; the health view is the
    # health dataset and cannot be served from a benchmark series.
    if type_ == "card" and (test_type == st.TEST_HEALTH or view == "health"):
        return _query_error("card charts are benchmark-only; use type=modal for health")
    if view == "health" and test_type != st.TEST_HEALTH:
        return _query_error("view=health requires test_type=health")
    if type_ == "history" and sort:
        for part in sort.split(","):
            key = part.strip().lstrip("-")
            if key and key not in _SORT_KEYS:
                return _query_error("Invalid sort")
    return None


# ── Route handler functions ──────────────────────────────────────────────────

def index(request: Request):
    """Serve index.html with placeholder replacement, asset versioning, and CSP nonce injection.

    Replaces __STATIC_PREFIX__/__APP_NAME__/__APP_DESCRIPTION__, appends per-file
    content-hash ?v= params to asset URLs, injects modulepreload tags, and adds the
    FOUC + CSP nonce scripts. Version caches are mtime-keyed and self-invalidate.
    """
    nonce = getattr(request.state, 'csp_nonce', '')
    prefix = st.c.static_url_prefix
    # The version/rewrite/fingerprint caches are mtime-keyed and self-invalidate.
    # Clearing them per request forced a full re-read, re-hash, and re-splice of
    # every frontend file on every page view. Leave them warm.
    html = (st.FRONTEND_DIR / "index.html").read_text()
    html = _replace_placeholders(html)
    # One stat pass for the whole page: each JS version needs the shared JS mtime,
    # and recomputing it per file made a page view glob the js/ tree 17 times.
    js_mtime = _js_max_mtime()

    def _version_replacer(m):
        prefix_part = m.group(1)
        file_path = m.group(2)
        v = _file_version(file_path, js_mtime)
        return f"{prefix_part}{prefix}/{file_path}?v={v}\""

    html = _get_prefix_re(r'((?:href|src)="){}/([^"]+)"').sub(_version_replacer, html)

    _MODULE_PRELOAD_ORDER = [
        "state", "utils",
        "format", "api",
        "tooltips", "cache",
        "chart", "dom",
        "modal-loader",
        "prefs", "notifications",
        "help", "ws",
        "frame", "theme",
        "app",
    ]
    preload_tags = []
    for m in _MODULE_PRELOAD_ORDER:
        v = _file_version(f"js/{m}.js", js_mtime)
        preload_tags.append(f'<link rel="modulepreload" href="{prefix}/js/{m}.js?v={v}">')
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
        _console_level = _CONSOLE_LEVELS.get(st.c.log_level, 2)
        html = html.replace(
            '</head>',
            f'<script nonce="{nonce}">window.__STATIC_PREFIX__="{prefix}";window.__APP_NAME__={orjson.dumps(st.c.app_name).decode()};window.__LOG_LEVEL__={_console_level}</script></head>',
            1,
        )
        html = html.replace('<script type="module"', f'<script type="module" nonce="{nonce}"', 1)
    return html


def service_worker():
    content = _replace_placeholders((st.FRONTEND_DIR / "sw.js").read_text())
    content = content.replace(_CACHE_VER_PLACEHOLDER, _asset_fingerprint())
    return Response(content=content, media_type="application/javascript")


def manifest():
    content = _replace_placeholders((st.FRONTEND_DIR / "manifest.json").read_text())
    # Add content-hash ?v= params to icon URLs so browsers re-fetch when icons change
    def _icon_version(m):
        prefix_part = m.group(1)
        file_path = m.group(2)
        v = _file_version(file_path)
        return f'{prefix_part}{st.c.static_url_prefix}/{file_path}?v={v}"'
    content = _get_prefix_re(r'("src":\s*"){}/([^"]+\.png)"').sub(_icon_version, content)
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
            st.providers_cache["data"] = data
            st.providers_cache["etag"] = compute_etag(body)
            st.providers_cache["raw"] = body
            st.providers_cache["dirty"] = st.providers_cache.get("version", 0) != cache_version
        return etag_response(request, body=st.providers_cache["raw"], etag=st.providers_cache["etag"])
    return orjson_response(await asyncio.to_thread(get_providers_grouped, prov_set))


def deploy_version():
    return orjson_response({"version": _static_version()})


async def get_metrics(request: Request, model: str | None, type_: str | None,
                      since: float | None, until: float | None,
                      before: float | None, before_id: int | None,
                      buckets: int, test_type: str, view: str,
                      providers: str | None, detail_providers: str | None,
                      card_buckets: str | None, limit: int,
                      sort: str | None):
    """Handle /api/metrics in collection mode (all models) or single-model mode.

    Collection mode: ETag-cached, rebuilt from model_cache when dirty. Supports
    providers/detail_providers filters and card_buckets=1 for pre-computed chart data.
    Single-model mode (model=): returns chart data (type=card|modal), history
    (type=history), filtered by test_type and view.

    Numeric parameters arrive already parsed and bounded by the FastAPI route
    (422 on violation); this handler keeps only the enum/cross-field rules that
    answer 400 with the shared ``{"error": ...}`` shape.
    """
    if model is not None:
        err = _validate_model_key(model)
        if err:
            return err
        # Single-model mode
        type_ = type_ or "card"
        err = _validate_metrics_query(type_, test_type, view, since, until, sort)
        if err:
            return err
        if type_ == "history":
            result = await asyncio.to_thread(build_history_response, model, before, limit, test_type, since, until, sort, before_id)
            return _model_result_response(result)
        result = await asyncio.to_thread(build_chart_response, model, since, buckets, type_, test_type, view, until)
        return _model_result_response(result)
    # Collection mode
    if type_ is not None:
        if type_ not in _METRICS_RESPONSE_TYPES:
            return _query_error("Invalid type")
        return _query_error("type parameter requires model parameter")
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
    if st.metrics_cache["dirty"] or st.metrics_cache["data"] is None:
        async with _metrics_rebuild_lock:
            if st.metrics_cache["dirty"] or st.metrics_cache["data"] is None:
                # Cache keys are owned by state.response_cache(); writers only
                # populate them, never invent a parallel shape.
                cache_version = st.metrics_cache.get("version", 0)
                data = await asyncio.to_thread(build_summary_response, include_card_buckets=True)
                body = orjson.dumps(data)
                st.metrics_cache["data"] = data
                st.metrics_cache["etag"] = compute_etag(body)
                st.metrics_cache["raw"] = body
                stripped = {}
                for k, v in data.items():
                    if k == "providers":
                        stripped[k] = v
                    else:
                        stripped[k] = {mk: mv for mk, mv in v.items() if mk != "card_buckets"}
                stripped_body = orjson.dumps(stripped)
                st.metrics_cache["stripped_raw"] = stripped_body
                st.metrics_cache["stripped_etag"] = compute_etag(stripped_body)
                # Compress once here rather than letting GZipMiddleware redo it
                # synchronously on every poll (level 6 matches the middleware).
                st.metrics_cache["gzip_raw"] = gzip.compress(body, 6)
                st.metrics_cache["gzip_stripped"] = gzip.compress(stripped_body, 6)
                st.metrics_cache["dirty"] = st.metrics_cache.get("version", 0) != cache_version
    version = st.metrics_cache.get("version", 0)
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
                return etag_response(request, body=st.metrics_cache["raw"],
                                     etag=st.metrics_cache["etag"],
                                     gzip_body=st.metrics_cache.get("gzip_raw"))
            return etag_response(request, body=st.metrics_cache["stripped_raw"],
                                 etag=st.metrics_cache["stripped_etag"],
                                 gzip_body=st.metrics_cache.get("gzip_stripped"))
        model_filter_set = set(detail_selected) if detail_selected is not None else provider_set
        skip_models = detail_selected is not None and not detail_selected
        filtered = {}
        for k, v in cached_data.items():
            if k == "providers":
                if provider_set:
                    filtered["providers"] = {pn: ps for pn, ps in v.items() if pn in provider_set}
                else:
                    filtered["providers"] = v
                continue
            if skip_models:
                continue
            if model_filter_set:
                pname, _ = st.parse_model_key(k)
                if pname not in model_filter_set:
                    continue
            if include_card_buckets:
                if "card_buckets" not in v:
                    entry = st.model_cache.get(k)
                    cb = cached_card_buckets(entry) if entry else {}
                    filtered[k] = {**v, "card_buckets": cb}
                else:
                    filtered[k] = v
            else:
                filtered[k] = {mk: mv for mk, mv in v.items() if mk != "card_buckets"}
        cache_key = (tuple(sorted(provider_set or ())),
                     tuple(sorted(model_filter_set or ())),
                     skip_models, bool(include_card_buckets))
        hit = _filtered_metrics_cache.get(cache_key)
        if hit and hit[0] == version:
            return etag_response(request, body=hit[1], etag=hit[2])
        body = orjson.dumps(filtered)
        etag = compute_etag(body)
        if len(_filtered_metrics_cache) >= _FILTERED_METRICS_MAX:
            # Evict the oldest entry: a clear() made a round-robin over more
            # keys than the cap degenerate to a 0% hit rate.
            _filtered_metrics_cache.pop(next(iter(_filtered_metrics_cache)))
        _filtered_metrics_cache[cache_key] = (version, body, etag)
        return etag_response(request, body=body, etag=etag)
    if not include_card_buckets:
        return etag_response(request, body=st.metrics_cache["stripped_raw"],
                             etag=st.metrics_cache["stripped_etag"],
                             gzip_body=st.metrics_cache.get("gzip_stripped"))
    return etag_response(request, body=st.metrics_cache["raw"],
                         etag=st.metrics_cache["etag"],
                         gzip_body=st.metrics_cache.get("gzip_raw"))


def get_config(request: Request):
    """Merged config endpoint - intervals, thresholds, labels, time ranges. ETag-cached (10s TTL)."""
    now = time.monotonic()
    if _config_cache["raw"] is None or now >= _config_cache["expires"]:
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
            "last_run_ago_seconds": last_ago,
            "next_run_in_seconds": max(next_in, 0) if next_in is not None else None,
            "color_thresholds": st.c.color_thresholds,
            "time_ranges": st.c.time_ranges,
            "time_range_defaults": st.c.time_range_defaults,
            "event_labels": st.EVENT_LABELS,
            "metric_labels": st.METRIC_LABELS,
        })
        _config_cache["raw"] = raw
        _config_cache["etag"] = compute_etag(raw)
        _config_cache["expires"] = now + 10
    return etag_response(request, body=_config_cache["raw"], etag=_config_cache["etag"])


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
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={"status": "healthy" if healthy else "degraded"},
    )


def liveness_check():
    """Return 200 while the process can serve requests; 503 once shutting down.

    Liveness must never depend on provider state: an orchestrator that restarts the
    container because every upstream is down would turn an outage into a crash loop.
    Readiness (are models answering?) is ``/health``.
    """
    alive = not st._shutting_down
    return JSONResponse(
        status_code=200 if alive else 503,
        content={"status": "alive" if alive else "shutting_down"},
    )


async def get_audit(request: Request, model: str | None, limit: int,
                    since: float | None):
    """GET /api/audit - Audit test results for models.

    Without ?model= returns all models' latest results.
    With ?model= returns the latest result (with suites) plus a bounded,
    suites-less history for that model.

    ``limit``/``since`` arrive parsed and bounded from the FastAPI route.
    """
    import backend.db_probe as db_probe
    # Bound the query by the operator's history budget instead of rejecting a
    # limit the documented API accepts.
    limit = min(limit, st.c.history_query_limit)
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
    ?model=X: full model_info detail for a single model.
    ?model=X&history=1: same + probe history.
    An explicitly empty `model` is invalid, exactly like /api/metrics and
    /api/audit: a client that interpolates an empty variable gets the error it
    handles instead of the whole collection.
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
            # Probe history is raw observation data: keep thinking as the
            # tri-state boolean it was recorded as (True = reasoning observed,
            # False = a parsed response was inspected and had none, absent =
            # no opinion). Only the merged summary/detail expose the canonical
            # "enabled"/rich display string. Collapsing False to absent here
            # would erase the one positive no-reasoning verdict.
            history = [st.strip_internal(r) for r in probe_history]
            response_data["history"] = history
        return orjson_response(response_data)
    if st.model_info_response_cache["dirty"] or st.model_info_response_cache["data"] is None:
        async with _model_info_rebuild_lock:
            if st.model_info_response_cache["dirty"] or st.model_info_response_cache["data"] is None:
                cache_version = st.model_info_response_cache.get("version", 0)
                data = build_model_info_summary()
                body = orjson.dumps(data)
                st.model_info_response_cache["data"] = data
                st.model_info_response_cache["etag"] = compute_etag(body)
                st.model_info_response_cache["raw"] = body
                st.model_info_response_cache["dirty"] = st.model_info_response_cache.get("version", 0) != cache_version
    return etag_response(request, body=st.model_info_response_cache["raw"], etag=st.model_info_response_cache["etag"])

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


def built_css():
    """Serve the compiled Tailwind bundle, or 404 when it was never built.

    ``BUILT_CSS_PATH`` (the production image) is resolved first, then the
    in-repo ``frontend/tailwind.min.css`` from npm run build:css. A missing
    artifact is a 404 for a static asset, not an unhandled FileNotFoundError on
    every page view; a stale one warns once per mtime pair.
    """
    path = st.BUILT_CSS_PATH
    if not path.is_file():
        path = st.FRONTEND_DIR / "tailwind.min.css"
    if not path.is_file():
        return error_response("Built CSS not found", 404)
    _warn_if_css_stale(path)
    return Response(content=path.read_bytes(), media_type="text/css")


async def handle_client_error(request: Request, body: ClientErrorBody):
    """POST /api/client-error - Receive client-side error reports.

    Rate limited per-IP (10/min). Logs the error with context for server-side
    observability.
    """
    rl = check_rate_limit(_client_error_times, client_ip(request), 60, st.c.notif_rate_limit_client_error)
    if rl:
        return rl
    msg = single_line(body.message)
    if not msg.strip():
        return _query_error("Missing message")
    source = single_line(body.source)
    line = body.line
    col = body.col
    stack = single_line(body.stack)
    err_type = single_line(body.type)
    url = single_line(body.url)
    ua = single_line(body.ua)
    ip = client_ip(request)
    loc_parts = [source, line, col]
    loc = ":".join(str(p) for p in loc_parts if p is not None) if any(p is not None for p in loc_parts) else ""
    st.log.error("[CLIENT] %s %s%s ip=%s%s url=%s ua=%s",
                err_type or "error", msg,
                f" at {loc}" if loc else "",
                ip,
                f" stack={stack}" if stack else "",
                url, ua)
    return orjson_response({"ok": True})


def get_notifications(request: Request, since: str | None = None, client_id: str | None = None):
    """GET /api/notifications - history + config, rate-limited per IP.

    Resolving ``client_id`` consumes the shared client-id lookup budget owned by
    ``http_utils.check_client_id_lookup`` (the same budget and configured ceiling
    as ``/api/push/validate``): alternating between history polling and a
    subscription check cannot double the per-IP allowance.

    ``notifications.build_notifications_payload`` owns the domain answer (which
    entries an instant selects) and returns a plain dict; this adapter owns the
    HTTP mapping, so the domain module never imports a transport helper.
    """
    rl = check_client_id_lookup(request, st.c.notif_rate_limit_validate)
    if rl:
        return rl
    from backend.notifications import build_notifications_payload
    try:
        payload = build_notifications_payload(since, client_id)
    except ValueError as e:
        return _query_error(str(e))
    return orjson_response(payload)
