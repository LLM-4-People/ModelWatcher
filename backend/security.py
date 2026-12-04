"""PII scrubbing and API error formatting for security.

Template-based error messages are the primary PII defense: they replace raw
error.message (which may contain names, org IDs, billing URLs) with safe,
standardized text derived from error.code / error.type.  Regex scrubbing
(scrub_pii) is retained as defense-in-depth for stack traces and exception
messages from httpx/Python (which are not provider API errors).
"""

import json
import math
import re
import unicodedata
from urllib.parse import urlsplit

from backend.state import log

_TRACE_KEYS = ("stack_trace", "trace", "stack")

# Client- and provider-supplied text that reaches a log line, an error body, or
# a stored message is bounded and stripped of every character that can split or
# forge that line. This is the natural owner: security.py already owns the
# "no external text escapes unchanged" policy (PII scrubbing, error templates),
# and it is a domain module, so transport modules import the rule from here
# instead of the other way round.
#
# Every text budget below is in **UTF-8 bytes**, not characters. The deployment
# bound these fields feed is process RSS: a 512-character budget admitted 2,048
# bytes of four-byte characters in ``error``, which the history admission owner
# had priced at 512 B and which reached 544.7 MiB of RSS at the accepted 93 x
# 720 shape (over the 512 MiB container before any cache or chart). A byte
# budget is the only spelling that survives an arbitrary provider string.
MAX_SINGLE_LINE_LEN = 512

# An error trace is multi-line by nature and is stored as diagnostic text, so it
# has its own budget. One owner: the scrubber truncates to it and the result
# validator applies the same bound to a trace that arrived another way, through
# ``bound_diagnostic_text`` (the one consumer that keeps its line breaks).
MAX_ERROR_TRACE_LEN = 2000

# A provider request id is retained in every ``recent_history`` record, so it
# crosses the same byte budget as ``error``: the extraction regex can only
# bound characters, and the final clip is in bytes.
MAX_REQUEST_ID_LEN = 256

# Characters in these Unicode categories can split a log line (Zl/Zp), hide or
# reorder text (Cf), drive a terminal (Cc: ESC, NUL, C1), or make the value
# unstorable/unserialisable (Cs: a lone surrogate, which ``json.loads`` accepts
# but sqlite3 and orjson reject).
UNSAFE_TEXT_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def clip_utf8_bytes(text: str, limit_bytes: int) -> str:
    """The longest prefix of ``text`` that fits in ``limit_bytes`` UTF-8 bytes.

    The one owner of every byte-budget clip. UTF-8 is self-synchronising, so
    cutting the encoded form at ``limit_bytes`` can only split the final code
    point; ``errors="ignore"`` drops that incomplete tail and never yields an
    invalid string. The encode is also tolerant on purpose: a lone surrogate
    (``json.loads`` accepts one from provider JSON, and ``str(exc)`` can carry
    it) is unstorable in SQLite and orjson, so it is dropped here instead of
    raising ``UnicodeEncodeError`` on an error path. Splitting a code point with
    ``text[:limit]`` is what stored 2,048 bytes for a 512-character budget and
    priced the history bound in the wrong unit.
    """
    if limit_bytes <= 0:
        return ""
    encoded = text.encode("utf-8", "ignore")
    if len(encoded) > limit_bytes:
        encoded = encoded[:limit_bytes]
    return encoded.decode("utf-8", "ignore")


def single_line(text: str, limit_bytes: int = MAX_SINGLE_LINE_LEN) -> str:
    """Collapse externally supplied text into exactly one bounded log line.

    Replaces whitespace controls with spaces and drops every character in
    ``UNSAFE_TEXT_CATEGORIES`` (Cc/Cf/Cs/Zl/Zp) so U+2028, U+2029, NUL, ESC, a
    lone surrogate, and C1 controls cannot forge extra lines, drive a terminal,
    or reach a storage layer that rejects them. ``limit_bytes`` bounds the
    rendered line's UTF-8 length, and therefore the work: the scan visits at
    most ``limit_bytes`` characters because every character is at least one
    byte. The category rule is unchanged; only the unit of the budget is.
    """
    out = []
    for ch in text[:limit_bytes]:
        if ch in "\r\n\t":
            out.append(" ")
        elif unicodedata.category(ch) not in UNSAFE_TEXT_CATEGORIES:
            out.append(ch)
    return clip_utf8_bytes("".join(out), limit_bytes)


def has_unsafe_text(text: str) -> bool:
    """True when ``text`` carries a character that must not be stored or logged.

    The trust-boundary predicate that pairs with ``single_line``: a value the
    server would have to rewrite to log safely is rejected instead of accepted
    and silently altered.
    """
    return any(unicodedata.category(ch) in UNSAFE_TEXT_CATEGORIES for ch in text)


def bound_provider_text(value: object, limit_bytes: int) -> object:
    """One bounded, single-line rendering of provider-controlled text.

    Every provider-supplied string that is stored, served, or logged passes
    through here, so ``single_line``'s category rule and the caller's byte
    budget cannot drift apart at one sink. Non-strings are returned unchanged:
    their own validator owns the type, and this rule is about text.
    """
    if not isinstance(value, str):
        return value
    return single_line(value, limit_bytes)


def bound_diagnostic_text(value: object, limit_bytes: int) -> object:
    """One bounded, multi-line rendering of *stored* diagnostic text.

    ``single_line``'s category rule with exactly one exception: a line feed is
    kept, because an error trace is multi-line by nature and its only consumer
    is an operator reading SQLite. Every other Cc/Cf/Cs/Zl/Zp character is
    still dropped, so CRLF becomes LF, and NUL, ESC, U+2028/9, a tab, or a lone
    surrogate cannot be stored; ``limit_bytes`` bounds the stored UTF-8 text
    like ``single_line``.

    For stored diagnostic text only - never a log line, an error body, or an
    HTML surface, all of which must use ``single_line``/``bound_provider_text``.
    """
    if not isinstance(value, str):
        return value
    out = []
    for ch in value[:limit_bytes]:
        if ch == "\n" or unicodedata.category(ch) not in UNSAFE_TEXT_CATEGORIES:
            out.append(ch)
    return clip_utf8_bytes("".join(out), limit_bytes)


# A stored or published JSON payload can carry provider-controlled strings and
# numbers at any depth. These bound one sanitization pass: the recursion depth,
# each rendered key's length, and the signed 64-bit range SQLite and orjson both
# accept (a provider JSON value can carry arbitrary precision, and one unusable
# scalar must not cost the whole row or the whole broadcast).
_JSON_MAX_DEPTH = 8
_JSON_KEY_LEN = 64
_JSON_INT_MAX = 2**63 - 1


def sanitize_json_text(value, limit_bytes: int):
    """Make one JSON-shaped provider payload storable and safe to serve.

    The one rule for a provider payload that reaches SQLite or a WebSocket
    broadcast: only JSON scalars and containers survive, strings lose
    line-splitting/format characters and are bounded by ``limit_bytes`` UTF-8
    bytes, non-finite floats become ``None`` (orjson writes them as null, but a
    NaN is not a measurement), an integer outside the signed 64-bit range
    becomes ``None``, and anything that is not a JSON value is dropped.
    ``limit_bytes`` is the caller's string budget (the limits live in
    ``state.py``); recursion stops at a fixed depth so a hostile nesting cannot
    turn one payload into unbounded work.

    Both persistence (``db_probe``) and ingestion (``probe``) call this, so the
    stored row and the live broadcast cannot be two different spellings.
    """
    return _sanitize_json_value(value, limit_bytes, 0)


def _sanitize_json_value(value, limit_bytes: int, depth: int):
    """``sanitize_json_text`` for one node at ``depth``."""
    if isinstance(value, str):
        return single_line(value, limit_bytes)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, int) and not (-_JSON_INT_MAX - 1 <= value <= _JSON_INT_MAX):
            return None
        return value
    if depth >= _JSON_MAX_DEPTH:
        return None
    if isinstance(value, dict):
        return {
            single_line(str(k), _JSON_KEY_LEN): _sanitize_json_value(v, limit_bytes, depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(v, limit_bytes, depth + 1) for v in value]
    return None

# A log line never needs the full request URL: scheme + host + path is enough
# to identify the endpoint, and the bound keeps a hostile URL from flooding
# the log. Credentials and query strings are stripped entirely.
MAX_LOG_URL_LEN = 200


def safe_url(url: object) -> str:
    """Render a URL for logs without credentials, query string, or fragment.

    Provider URLs can carry API keys in the query (``?key=SECRET``) and
    userinfo (``https://user:pass@host``). Neither may reach a log line, error
    report, or support bundle. ``urlsplit`` only removes the ASCII newline
    controls, so the surviving path can still carry ESC, BEL, U+2028, or a
    bidi override; the rendered value therefore passes through the shared
    single-line rule and is bounded by ``MAX_LOG_URL_LEN``.

    The path is kept on purpose: it identifies the provider endpoint. When the
    path itself is a credential (a webhook URL, a push endpoint), use
    ``url_origin`` instead.
    """
    if not isinstance(url, str) or not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid url>"
    netloc = parts.netloc.rsplit("@", 1)[-1]
    path = parts.path
    if netloc:
        rendered = f"{parts.scheme}://{netloc}{path}" if parts.scheme else f"{netloc}{path}"
    else:
        rendered = path or url.split("?", 1)[0].split("#", 1)[0]
    return single_line(rendered, MAX_LOG_URL_LEN)


def url_origin(value: object, placeholder: str = "<invalid url>") -> str:
    """Render only ``scheme://host[:port]`` of a URL for one log line; never raises.

    A webhook URL's path is a bearer token (Slack and Discord put the secret
    there) and a push endpoint can carry one in its path or query, so neither
    may reach a log, an exception message, or a stored diagnostic. This is the
    one origin renderer: ``push_service.ep_origin`` and
    ``notifications.send_webhook`` both use it, so the rule has one owner
    (``safe_url`` is the other renderer, and keeps the path on purpose).

    Userinfo, path, query, and fragment are dropped; the value is parsed once,
    stripped of Cc/Cf/Cs/Zl/Zp through ``single_line``, bounded by
    ``MAX_LOG_URL_LEN``, and a non-string, a malformed authority
    (``https://[::1``), a missing scheme/host, or a host that becomes empty
    after single-lining (an all-Cc/Cf/Zl/Zp authority) returns ``placeholder``
    instead of raising on an error path. The host is validated **before** the
    port is appended, so a port can never survive without its host
    (``https://:8443`` used to render an authority that names no endpoint).
    """
    if not isinstance(value, str) or not value:
        return placeholder
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except (TypeError, ValueError):
        return placeholder
    if not parts.scheme or not host:
        return placeholder
    # ``single_line`` is also the host validator: an authority made only of the
    # characters it removes would otherwise render a scheme-only ``https://``
    # (or ``https://:8443``) with no endpoint identity.
    host = single_line(host, MAX_LOG_URL_LEN)
    if not host.strip():
        return placeholder
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    return single_line(f"{parts.scheme}://{authority}", MAX_LOG_URL_LEN) or placeholder


# An http(s) URL inside free text (an exception message or an upstream body).
# Space, line breaks, quotes, angle brackets, and backticks end the run because
# that is how a log line or a quoted error delimits one. Tabs and other control
# characters are consumed *inside* the run on purpose: splitting there would
# leave the tail of the path after the control character in the record.
_URL_IN_TEXT_RE = re.compile(r"https?://[^ \r\n\"'<>`]+", re.IGNORECASE)
# Punctuation that commonly follows a URL in prose or a log line. It is peeled
# off before rendering and re-appended, so the origin replaces the URL and the
# surrounding sentence is not silently shortened.
_URL_TRAILING_PUNCT = ".,;:!?)]}"


def scrub_urls(text: object, limit_bytes: int = MAX_SINGLE_LINE_LEN) -> str:
    """Replace every http(s) URL in ``text`` with its origin; never raises.

    The one URL scrubber for free text that reaches a log line: a webhook
    exception message or an upstream response body can echo the request URL,
    whose path/query/userinfo is a bearer capability. Each run is rendered by
    ``url_origin`` - the same origin parser the label uses - so no second URL
    parser appears. Text outside a run is untouched; trailing punctuation is
    preserved; a non-string has no text to scrub and returns ``""``. The
    result passes through ``single_line`` (Cc/Cf/Cs/Zl/Zp removed) and is
    bounded by ``limit_bytes`` UTF-8 bytes, matching every other log-rendering
    rule here.
    """
    if not isinstance(text, str):
        return ""

    def _origin_for(match: re.Match[str]) -> str:
        raw = match.group(0)
        trailing = ""
        while raw and raw[-1] in _URL_TRAILING_PUNCT:
            trailing = raw[-1] + trailing
            raw = raw[:-1]
        return url_origin(raw) + trailing

    return single_line(_URL_IN_TEXT_RE.sub(_origin_for, text), limit_bytes)


# Defense-in-depth PII scrubbing for stack traces and httpx/Python exception
# messages. NOT used for provider error.message (template messages replace those).
#
# The value class is RFC 6750's ``b64token`` alphabet - ALPHA / DIGIT /
# "-" / "." / "_" / "~" / "+" / "/" then trailing "=" padding - so a dotted
# JWT or Google OAuth ``ya29.`` token is consumed whole instead of losing only
# its first segment. ``*`` stays in the class so an already-scrubbed value is
# matched as a unit (scrubbing is idempotent) rather than re-redacted from a
# shorter prefix. The leading lookbehind keeps short prefixes such as ``sk-``,
# ``ak-`` and ``AIza`` from matching inside ordinary words ("task-force").
_PII_RE = re.compile(
    r'(?<![A-Za-z0-9_-])'
    r'(sk-ant-|sk-proj-|sk-svcacct-|sk-None-|sk-|wfr_|gsk_|ak-|AIza|xai-|hf_|pplx-|Bearer\s+)'
    r'([A-Za-z0-9\-._~+/*]{4,}=*)'            # g1+g2: key prefix + value
    r'|'
    r'(org-[A-Za-z0-9]{20,})'                 # g3: OpenAI org IDs
    r'|'
    r'(proj_[A-Za-z0-9]{20,})'                # g4: OpenAI project IDs
    r'|'
    r'organization\s*\(([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\)'  # g5: Anthropic UUID
    r'|'
    r'(?<=/)([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?=[^\w.-]|$)',  # g6: UUID in URL path
    re.IGNORECASE,
)


def scrub_pii(text: str) -> str:
    """Redact PII from text: API keys, org/project IDs, bearer tokens, and UUIDs in URLs.

    Recognised key prefixes are the shipped providers (OpenAI, Anthropic,
    Google ``AIza``, xAI ``xai-``, Hugging Face, Perplexity, and the existing
    generic set) plus any RFC 6750 bearer token value; a key shape without one
    of those prefixes is not recognised and remains a documented residual.
    """
    def _replace(m):
        if m.group(1):
            return m.group(1) + '****'
        if m.group(3):
            return 'org-****'
        if m.group(4):
            return 'proj_****'
        if m.group(5):
            return 'organization(redacted)'
        if m.group(6):
            return '(redacted)'
        return '****'
    return _PII_RE.sub(_replace, text)


# Template-based safe error messages keyed by (status_code, error_code_or_type).
# status_code=None covers stream errors that have no HTTP status.
# Lookup chain: (status, code) -> (status, type) -> (None, code) -> (None, type)
#   -> _STATUS_MESSAGES -> generic.
_ERROR_TEMPLATES = {
    # --- OpenAI error codes (error.code) ---
    (401, "invalid_api_key"):                        "Invalid API key",
    (402, "insufficient_quota"):                     "Monthly quota exceeded",
    (403, "unsupported_country_region_territory"):  "Region not supported",
    (400, "model_not_found"):                        "Model not found",
    (404, "model_not_found"):                        "Model not found",
    (400, "context_length_exceeded"):                "Context length exceeded",
    (429, "rate_limit_exceeded"):                    "Rate limit exceeded",
    (429, "insufficient_quota"):                     "Monthly quota exceeded",
    (500, "server_error"):                            "Internal server error",
    (503, "server_error"):                            "Service unavailable",
    # --- Anthropic / shared error types (error.type) ---
    (401, "authentication_error"):                   "Authentication failed",
    (403, "permission_error"):                        "Permission denied",
    (403, "unsupported_country"):                     "Region not supported",
    (404, "not_found_error"):                         "Resource not found",
    (400, "invalid_request_error"):                   "Invalid request",
    (429, "rate_limit_error"):                        "Rate limit exceeded",
    (500, "api_error"):                                "Server error",
    (504, "timeout_error"):                            "Request timed out",
    (529, "overloaded_error"):                        "Server overloaded",
    # --- NanoGPT / smaller providers ---
    (429, "model_overloaded"):                        "Server overloaded",
    (503, "all_fallbacks_failed"):                    "Service unavailable",
    (402, "insufficient_credits"):                    "Insufficient credits",
    # --- Google / Gemini (error.status) ---
    (429, "RESOURCE_EXHAUSTED"):                     "Rate limit exceeded",
    (403, "PERMISSION_DENIED"):                      "Permission denied",
    (404, "NOT_FOUND"):                               "Resource not found",
    (400, "INVALID_ARGUMENT"):                        "Invalid request",
    (500, "INTERNAL"):                                 "Server error",
    # --- Stream errors (no HTTP status) ---
    (None, "overloaded_error"):                       "Server overloaded",
    (None, "rate_limit_error"):                       "Rate limit exceeded",
    (None, "rate_limit_exceeded"):                    "Rate limit exceeded",
    (None, "api_error"):                               "Server error",
    (None, "timeout_error"):                           "Request timed out",
    (None, "model_overloaded"):                        "Server overloaded",
    (None, "authentication_error"):                   "Authentication failed",
    (None, "invalid_request_error"):                   "Invalid request",
    (None, "permission_error"):                        "Permission denied",
}

# The only tags this module will publish. Provider-supplied error.code /
# error.type is attacker-controlled text: it can carry credentials, PII, or
# newlines, and its value reaches /api/metrics, notification bodies, and logs.
# An allowlist of the enum values already listed in _ERROR_TEMPLATES keeps the
# "no provider text escapes" guarantee true for every field of the error
# object. Case-sensitive, because providers send these exact spellings.
_KNOWN_ERROR_TAGS = frozenset(tag for (_status, tag) in _ERROR_TEMPLATES)

_STATUS_MESSAGES = {
    400: "Bad request",       401: "Authentication failed",
    402: "Billing issue",     403: "Permission denied",
    404: "Not found",         408: "Request timed out",
    409: "Conflict",          413: "Request too large",
    415: "Unsupported media type", 422: "Invalid request",
    429: "Rate limit exceeded",
    500: "Internal server error",      502: "Bad gateway",
    503: "Service unavailable", 504: "Gateway timeout",
    529: "Server overloaded",
}


def _extract_and_scrub_trace(err_obj) -> str | None:
    """Extract a trace/stack from an error object, scrub PII, and bound it."""
    raw = next((err_obj.get(k) for k in _TRACE_KEYS if err_obj.get(k)), None)
    return clip_utf8_bytes(scrub_pii(str(raw)), MAX_ERROR_TRACE_LEN) if raw else None


def _safe_error_msg(status_code: int | None, err: dict) -> str:
    """Build a safe, standardized error message from structured error fields.

    Never passes through error.message - uses template lookup from
    error.code / error.type / error.status, falling back to generic
    status-code messages. The suffix tag is published (API, notifications,
    logs), so only the allowlisted enum values may appear there.
    """
    def _safe_tag(value):
        """Return a tag only for a known enum value, never provider text.

        Anything else is dropped rather than sanitized: an unknown code is not
        useful to the reader anyway, and dropping it means no provider-supplied
        character can reach a stored, served, or logged message. ``single_line``
        is belt-and-suspenders for the accepted values.
        """
        if not isinstance(value, str):
            return None
        tag = single_line(value)
        return tag if tag in _KNOWN_ERROR_TAGS else None

    err_code = _safe_tag(err.get("code"))
    err_type = _safe_tag(err.get("type")) or _safe_tag(err.get("status"))
    safe_msg = None
    if status_code is not None:
        safe_msg = (
            _ERROR_TEMPLATES.get((status_code, err_code))
            or _ERROR_TEMPLATES.get((status_code, err_type))
        )
    if not safe_msg:
        safe_msg = (
            _ERROR_TEMPLATES.get((None, err_code))
            or _ERROR_TEMPLATES.get((None, err_type))
        )
    if not safe_msg and status_code is not None:
        safe_msg = _STATUS_MESSAGES.get(status_code)
    if not safe_msg:
        safe_msg = _generic(status_code or 0)
    tag = err_code or err_type
    suffix = f" [{tag}]" if tag else ""
    return f"{safe_msg}{suffix}"


def format_api_error(status_code: int, body: str) -> tuple[str, str | None]:
    """Parse API error response into a safe, standardized error string.

    For JSON responses, uses template-based safe messages derived from
    error.code / error.type - never passes through error.message (which may
    contain PII like names, org IDs, billing URLs).  For non-JSON or
    unparseable bodies, uses the status-code message directly.  Returns
    (message, trace) tuple.

    A body this parser cannot read is a malformed provider body, not an
    internal failure: ``json.loads`` raises ``RecursionError`` for deeply
    nested JSON, and letting that escape classified the whole failure as a
    code bug and dropped its row. Both parse failures take the same
    status-code fallback, and no provider text is returned.
    """
    prefix = f"HTTP {status_code}"
    status_msg = _STATUS_MESSAGES.get(status_code) or _generic(status_code)
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            err = data.get("error", {})
            if isinstance(err, dict):
                return f"{prefix}: {_safe_error_msg(status_code, err)}", _extract_and_scrub_trace(err)
            # Non-standard JSON (top-level detail/message) carries the same PII
            # risk as error.message - use the status-code fallback.
            if data.get("detail") or data.get("message"):
                return f"{prefix}: {status_msg}", None
        # Array or other non-dict JSON
        return f"{prefix}: {status_msg}", None
    except (json.JSONDecodeError, RecursionError):
        log.debug("Unparseable API error body (HTTP %d)", status_code)
    # Non-JSON: status code message only (no HTML parsing, no raw text passthrough)
    return f"{prefix}: {status_msg}", None


def _generic(status_code: int) -> str:
    return "Request error" if status_code < 500 else "Server error"


def extract_stream_error(chunk, is_anthropic=False) -> tuple[str, str | None]:
    """Extract error message and trace from an in-stream error chunk.

    Uses template-based messages when the error object has structured fields
    (error.type / error.code).  Falls back to generic "Stream error" for
    unstructured errors.  Never passes through error.message.
    Returns (error_str, error_trace_str) tuple.
    """
    err_obj = chunk.get("error", chunk) if is_anthropic else chunk.get("error", {})
    trace = _extract_and_scrub_trace(err_obj) if isinstance(err_obj, dict) else None
    # Only use the template when structured fields (type/code/status) are present.
    if isinstance(err_obj, dict) and (err_obj.get("type") or err_obj.get("code") or err_obj.get("status")):
        return f"Stream error: {_safe_error_msg(None, err_obj)}", trace
    # No structured fields - generic fallback
    return "Stream error", trace


# Maps Python exception types to safe user-facing messages. Internal errors
# (NameError, AttributeError, KeyError, etc.) must never reach the UI or affect
# model status - they're code bugs, not endpoint failures.  is_internal_error()
# distinguishes model-availability exceptions (genuine endpoint failures) from
# code bugs that should not affect model status, uptime, or trigger notifications.

# Exception types indicating the MODEL ENDPOINT is unreachable, or answered in
# a way this client cannot read. Only these cause status="error", uptime impact,
# and notifications.
#
# The httpx half is every exported ``httpx.TransportError`` subclass except the
# two that describe *our* request instead of the peer's answer:
# ``LocalProtocolError`` (this code built a malformed request) and
# ``UnsupportedProtocol`` (this client's configuration cannot speak the
# scheme). Both stay internal on purpose; the contract test derives the
# installed hierarchy and fails when a new transport class is neither
# classified nor explicitly listed as internal. ``DecodingError`` is a
# ``RequestError`` rather than a ``TransportError`` and is listed too: an
# undecodable body is the provider's failure, not a bug in this code.
_MODEL_AVAILABILITY_EXCEPTIONS = frozenset({
    # httpx - genuine network/API failures
    "ConnectTimeout", "ConnectError", "ReadTimeout", "WriteTimeout",
    "PoolTimeout", "TimeoutException",
    # httpx - the peer closed, reset, proxied, or broke the connection
    # mid-exchange, or sent a body this client cannot decode. These are wire
    # failures: the model is reachable but the response did not complete, so
    # they must become a durable failure record. Left out, the generic stream
    # handler classified them as code bugs and dropped the test without a row,
    # retry, status change, or alert. ``CloseError`` is a ``NetworkError``
    # sibling and ``ProtocolError`` is the base of the two protocol subclasses;
    # naming them keeps a broader raise target classified.
    "RemoteProtocolError", "ReadError", "WriteError", "NetworkError",
    "CloseError", "ProxyError", "ProtocolError", "DecodingError",
    # stdlib - genuine connection/timeout failures
    "ConnectionError", "ConnectionRefusedError", "ConnectionResetError",
    "ConnectionAbortedError", "TimeoutError", "OSError",
    # domain - stream stalled, or a provider response shape we cannot read
    "StreamStalledError", "ProviderProtocolError",
})

# Maps exception type names to user-facing messages.
# Covers both availability exceptions and some internal ones (for logging).
_KNOWN_EXCEPTION_MESSAGES = {
    # httpx
    "ConnectTimeout": "Connection timed out",
    "ConnectError": "Connection failed",
    "ReadTimeout": "Request timed out",
    "WriteTimeout": "Request timed out",
    "PoolTimeout": "Request timed out",
    "TimeoutException": "Request timed out",
    # stdlib
    "ConnectionError": "Connection failed",
    "TimeoutError": "Request timed out",
    "ConnectionRefusedError": "Connection refused",
    "ConnectionResetError": "Connection reset",
    "ConnectionAbortedError": "Connection aborted",
    "OSError": "Network error",
    # httpx wire failures - the peer accepted the connection and then broke it
    "RemoteProtocolError": "Connection closed",
    "ReadError": "Connection reset",
    "WriteError": "Connection failed",
    "NetworkError": "Network error",
    "CloseError": "Connection closed",
    "ProxyError": "Proxy connection failed",
    "ProtocolError": "Protocol error",
    # domain
    "StreamStalledError": "Stream stalled",
    # provider protocol/data - a body or chunk this system cannot decode is a
    # provider failure, not a bug in our code. Caught at the streaming call
    # site (A1-3), where it becomes a durable failure record.
    "DecodingError": "Malformed response",
    "UnicodeDecodeError": "Malformed response",
    "UnicodeError": "Malformed response",
    "ProviderProtocolError": "Malformed response",
}


def is_internal_error(exc: BaseException) -> bool:
    """True if the exception is a code bug, not a model availability issue.

    Internal errors (NameError, AttributeError, KeyError, etc.) should never
    affect model status, uptime, or trigger notifications - they're problems
    in our code, not the model endpoint being down.
    """
    return type(exc).__name__ not in _MODEL_AVAILABILITY_EXCEPTIONS


def safe_internal_error(exc: BaseException) -> str:
    """Return a safe, user-facing message for a Python exception.

    Maps known exception type names to standard messages; returns a generic
    fallback for anything else (including NameError, AttributeError, KeyError,
    and all other internal/breakage exceptions).  The real exception is always
    logged server-side - this function only controls what reaches the UI.
    """
    name = type(exc).__name__
    return _KNOWN_EXCEPTION_MESSAGES.get(name, "Internal error")
