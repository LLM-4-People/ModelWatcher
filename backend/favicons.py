"""Provider favicon extraction, processing, caching, and serving.

On startup/reload, fetches favicons and page titles from provider api_urls by
extracting the root domain. Always fetches the homepage for the page title,
then tries /favicon.ico first, falling back to <link rel="icon"> from the
homepage HTML. Skips providers that already have a cached file.

Raster icons are processed with Pillow: alpha-composited onto a white matte,
resized to 32×32, and saved as PNG. SVGs get a white matte background rect
injected. Logos are served inline as base64 data URIs via /api/providers.
Titles are cached in memory and exposed via /api/providers.
"""

import asyncio
import base64
import hashlib
import ipaddress
import re
import socket
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunsplit
from xml.etree import ElementTree

import httpx

import backend.db as db
import backend.state as st
from backend.security import bound_provider_text, safe_url, single_line

FAVICON_DIR = st.DATA_DIR / "favicons"
FAVICON_DIR.mkdir(exist_ok=True)

_MAX_ICON_BYTES = 500_000
_MAX_HTML_BYTES = 500_000
# Decoded pixel ceiling, checked from the header before `convert`. The deployed
# container limit is 512 MB and Pillow's own MAX_IMAGE_PIXELS (89M px) is far too
# generous: a 202 KB 8000×8000 PNG peaked at +732 MB, i.e. an OOM kill.
_MAX_ICON_PIXELS = 4_000_000
# Stored-SVG ceiling (A3-7). The download cap is a different fact: a 460 KB SVG
# fit under _MAX_ICON_BYTES and became a ~614 KB data URI in every response.
_MAX_STORED_SVG_BYTES = 64 * 1024
_FETCH_TIMEOUT = 15
_CONCURRENCY = 2
_LOGO_SIZE = 32
_MATTE_COLOR = (255, 255, 255)
_ICON_EXTS = (".svg", ".png")
_UNSAFE_SLUG_CHARS = re.compile(r"[^A-Za-z0-9._-]")

# Outbound policy: every GET in this module (homepage, icon, every redirect
# hop) passes through _outbound_addresses() first, and the request then
# connects to one of the addresses that check returned - never a second DNS
# answer for the same name.
_OUTBOUND_SCHEMES = frozenset(("http", "https"))
_MAX_REDIRECTS = 3
_REDIRECT_CODES = frozenset((301, 302, 303, 307, 308))
# Leading labels that name an API endpoint rather than the organisation's
# site: "api.foo.co.uk" and "www.foo.co.uk" are the same web property.
_ENDPOINT_LABELS = frozenset(("api", "www"))
_SLUG_SUFFIX_RE = re.compile(r"-[0-9a-f]{8}$")
_SLUG_CHARS_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_HOST_PORT_RE = re.compile(r":\d+$")


def _host_scope(host: str) -> str:
    """Normalize a host to its web-property scope.

    Accepts a hostname, an authority, or a full URL, and strips userinfo and a
    ``:port`` suffix before comparing labels: the allowlist and the outbound
    check must key on the same ``.hostname`` identity, or a provider declared on
    a non-default port (``api.example.com:8443``) keeps the port in its scope
    and can never match a request whose scope has none.

    Lowercases, drops a trailing root dot, and removes ONE leading ``api.`` or
    ``www.`` label (``api.foo.co.uk`` and ``www.foo.co.uk`` both scope to
    ``foo.co.uk``). Every other label is kept, so ``inference.api.novita.ai``
    stays itself - the scope is a property, not a registrable-domain guess.
    """
    value = (host or "").strip()
    if "://" in value:
        value = urlparse(value).hostname or ""
    else:
        value = value.rsplit("@", 1)[-1]
        # Bracketed IPv6 literal: keep the address, drop the port.
        value = (value[1:].split("]", 1)[0] if value.startswith("[")
                 else (_HOST_PORT_RE.sub("", value) if value.count(":") == 1 else value))
    labels = value.lower().rstrip(".").split(".")
    if len(labels) > 2 and labels[0] in _ENDPOINT_LABELS:
        labels = labels[1:]
    return ".".join(labels)


def _declared_host(value: str) -> str:
    """The hostname of one configured URL, whether or not it declares a scheme."""
    parsed = urlparse(value if "://" in value else f"https://{value}")
    return parsed.hostname or value


def _resolve_addresses(host: str) -> list[str]:
    """Every address a hostname resolves to (both families). Raises on failure."""
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return [info[4][0] for info in infos]


def _address_is_public(address: str) -> bool:
    """Whether one resolved address is a global unicast address.

    ``ipaddress.is_global`` rejects loopback, RFC1918, link-local (including
    the 169.254.169.254 metadata service), CGNAT, multicast, reserved and the
    unspecified address. IPv4-mapped IPv6 forms are unwrapped and checked as
    the IPv4 address they carry, so ``::ffff:127.0.0.1`` cannot slip through
    and IPv6 loopback/link-local are rejected by the same rule.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False
    if getattr(ip, "is_site_local", False):
        return False
    return ip.is_global


def _validate_outbound_url(url: str, allowed_hosts) -> str | None:
    """The single outbound-request policy for this module.

    Returns ``None`` when the URL may be fetched, otherwise a short reason.
    Thin wrapper over ``_outbound_addresses``; the fetcher uses that function
    directly so it can connect to the exact addresses the policy approved.

    Rules:
    1. Absolute ``http``/``https`` URL only - ``file:``, ``ftp:``, ``data:``,
       ``javascript:`` and relative forms are rejected. No userinfo, because
       ``http://trusted@10.0.0.1/`` would otherwise pass a host-scope check.
    2. The host must stay in scope: its ``_host_scope()`` must equal, or be a
       subdomain of, one of ``allowed_hosts`` (the provider's own homepage/API/
       declared URLs), so ``app.umans.ai`` follows from ``umans.ai`` but
       ``example.com.evil.net`` does not. Every redirect hop re-checks this.
    3. Every address the hostname resolves to must be public. Resolution
       failure is a rejection (fail closed) - a name that does not resolve
       cannot be fetched anyway, and rebinding to an internal address is the
       attack this rule exists to stop.
    """
    return _outbound_addresses(url, allowed_hosts)[1]


def _outbound_addresses(url: str, allowed_hosts) -> tuple[list[str], str | None]:
    """Validate ``url`` and return the resolved addresses it may connect to.

    Returns ``(addresses, None)`` when the URL may be fetched, otherwise
    ``([], reason)``. The addresses are the ones resolved during THIS check,
    and the fetcher must connect to one of them without resolving the name
    again: httpx resolving the hostname a second time is exactly how a
    rebinding name (public answer for validation, loopback answer for the
    connection) used to bypass the policy.
    """
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return [], "unparseable url"
    if parsed.scheme.lower() not in _OUTBOUND_SCHEMES:
        return [], f"scheme {parsed.scheme or '(none)'} not allowed"
    if parsed.username or parsed.password:
        return [], "userinfo not allowed"
    host = parsed.hostname
    if not host:
        return [], "no host"
    if port is not None and not 0 < port < 65536:
        return [], "invalid port"
    scope = _host_scope(host)
    if not scope:
        return [], "no host"
    # Same web property: the host itself, or a subdomain of one. ``app.umans.ai``
    # stays inside ``umans.ai`` (the documented homepage-redirect case) while
    # ``example.com.evil.net`` does not.
    allowed_scopes = {_host_scope(h) for h in allowed_hosts if h}
    if not any(scope == s or scope.endswith("." + s) for s in allowed_scopes):
        return [], f"host {scope} outside provider scope"
    try:
        addresses = _resolve_addresses(host)
    except (OSError, UnicodeError):
        return [], f"host {host} does not resolve"
    if not addresses:
        return [], f"host {host} does not resolve"
    for address in addresses:
        if not _address_is_public(address):
            return [], f"host {host} resolves to a non-public address"
    return list(dict.fromkeys(addresses)), None


def _ascii_host(host: str) -> str:
    """Punycode an internationalized hostname for the Host header / TLS SNI."""
    if host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def _pin_request(url: str, address: str) -> tuple[str, str]:
    """Rewrite a validated URL so the socket connects to one validated address.

    Returns ``(request_url, host_header)``. The request URL carries the IP that
    the policy checked; the original host stays the HTTP identity (``Host``)
    and the TLS identity (the ``sni_hostname`` extension), so certificate
    verification still checks the site's certificate for its real name.
    """
    parsed = urlparse(url)
    host = _ascii_host(parsed.hostname or "")
    port = parsed.port
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    authority = f"[{address}]" if ":" in address else address
    if port is not None and port != default_port:
        authority = f"{authority}:{port}"
    host_header = host if port in (None, default_port) else f"{host}:{port}"
    return urlunsplit((parsed.scheme, authority, parsed.path, parsed.query, "")), host_header


def _provider_slug(provider_name: str) -> str:
    """Map a config-validated provider name to a unique filename stem.

    ``_validate_provider_name()`` already rejected control characters, path
    separators, glob metacharacters, commas, and ``..``. This mapping only
    folds printable characters outside ``[A-Za-z0-9._-]`` (spaces, mostly)
    into the filename charset; the name hash keeps ``A B`` and ``A_B``
    distinct instead of colliding on one file.
    """
    stem = _UNSAFE_SLUG_CHARS.sub("_", provider_name)
    stem = stem.strip("._") or "provider"
    digest = hashlib.sha1(provider_name.encode("utf-8")).hexdigest()[:8]
    return f"{stem[:48].rstrip('._') or 'provider'}-{digest}"


def _favicon_path(slug: str, ext: str) -> Path:
    """Resolve one cached icon path, refusing anything outside FAVICON_DIR."""
    root = FAVICON_DIR.resolve()
    path = (root / f"{slug}{ext}").resolve()
    if path.parent != root:
        raise ValueError("favicon path escapes FAVICON_DIR")
    return path


def _remove_cached_icons(slug: str) -> None:
    """Delete only this provider's known icon candidates.

    Explicit candidates (never a glob) mean a provider name can never match or
    delete another provider's cached file.
    """
    for ext in _ICON_EXTS:
        _favicon_path(slug, ext).unlink(missing_ok=True)


_favicon_task: asyncio.Task | None = None

_ICON_LINK_RE = re.compile(r'<link\s[^>]*?rel\s*=\s*["\'](?:shortcut\s+)?icon["\'][^>]*?>', re.IGNORECASE)
_HREF_RE = re.compile(r'href\s*=\s*(?:["\']([^"\']*)["\']|([^\s>]+))', re.IGNORECASE)
_SIZES_RE = re.compile(r'sizes\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_TITLE_RE = re.compile(r'<title[^>]*>(.*?)</title>', re.IGNORECASE | re.DOTALL)


def root_url(base_url: str) -> str:
    """Extract the provider's web-property URL from an API URL.

    Drops only a leading ``api.``/``www.`` label (via ``_host_scope``) instead
    of discarding everything left of the last two labels, so multi-part public
    suffixes keep their owner: ``https://api.foo.co.uk/v1`` → ``https://foo.co.uk``.
    Deeper subdomains are preserved (``inference.api.novita.ai`` is its own
    host); callers that need a shared scope compare ``_host_scope`` values.

    Examples: https://api.deepseek.com/v1 → https://deepseek.com
              https://nano-gpt.com/api/v1 → https://nano-gpt.com
              https://api.foo.co.uk/v1 → https://foo.co.uk
    """
    # Defense-in-depth: config.py normalizes scheme at load, but root_url()
    # may be called from other paths that skip that normalization.
    if "://" not in base_url:
        base_url = f"https://{base_url}"
    parsed = urlparse(base_url)
    return f"{parsed.scheme}://{_host_scope(parsed.hostname or parsed.netloc)}"


def _is_svg(content: bytes) -> bool:
    """Whether bytes are a parseable SVG document with an <svg> root.

    An XML declaration alone is not evidence (an XML error page starts with
    ``<?xml`` too), so the document is parsed and the root element checked.
    """
    if not content or len(content) > _MAX_ICON_BYTES:
        return False
    head = content.lstrip(b"\xef\xbb\xbf \t\r\n")
    if not head.startswith((b"<?xml", b"<svg")):
        return False
    # No DTDs: an icon never needs one, and it removes entity expansion from
    # the untrusted response body.
    if b"<!DOCTYPE" in head[:2048] or b"<!ENTITY" in head[:2048]:
        return False
    try:
        root = ElementTree.fromstring(content)
    except (ElementTree.ParseError, ValueError, LookupError, UnicodeError):
        return False
    return root.tag == "svg" or root.tag.endswith("}svg")


def _process_raster(content: bytes) -> bytes | None:
    """Composite a raster icon onto a white matte, resize to 32×32, export PNG.

    The pixel count is checked from the header before ``convert``: decoding is
    what allocates, so a cap afterwards is too late. Every caller runs this in
    ``asyncio.to_thread`` (a large allowed icon otherwise stalls the loop).
    """
    if not st.pillow_available:
        return None
    img = None
    try:
        with st.Image.open(BytesIO(content)) as src:
            width, height = src.size
            if width * height > _MAX_ICON_PIXELS:
                st.log.info("Favicon: raster rejected (%dx%d pixels, limit %d)",
                            width, height, _MAX_ICON_PIXELS)
                return None
            img = src.convert("RGBA")
        bg = st.Image.new("RGBA", img.size, (*_MATTE_COLOR, 255))
        bg.paste(img, mask=img.split()[3])
        img.close()
        img = bg
        if img.size != (_LOGO_SIZE, _LOGO_SIZE):
            resized = img.resize((_LOGO_SIZE, _LOGO_SIZE), st.Image.LANCZOS)
            img.close()
            img = resized
        buf = BytesIO()
        img.save(buf, "PNG", optimize=True)
        return buf.getvalue()
    except st.Image.DecompressionBombError as e:
        st.log.info("Favicon: raster rejected as a decompression bomb (%s)", type(e).__name__)
        return None
    except Exception as e:
        st.log_error("Favicon: raster processing failed", e)
        return None
    finally:
        if img is not None:
            img.close()


def _process_svg(content: bytes) -> bytes:
    """Inject a white matte background rect into an SVG.

    Finds the opening <svg> tag and inserts a <rect> right after it,
    ensuring it paints behind all other elements (SVG paints in document order).
    Handles XML declarations and self-closing SVGs.
    """
    svg = content.decode("utf-8", errors="replace")
    svg_start = svg.find("<svg")
    if svg_start < 0:
        return content
    tag_end = svg.find(">", svg_start)
    if tag_end < 0:
        return content
    r, g, b = _MATTE_COLOR
    bg_rect = f'<rect width="100%" height="100%" fill="rgb({r},{g},{b})"/>'
    insert_pos = tag_end + 1
    if svg[tag_end - 1:tag_end] == "/":
        svg = svg[:tag_end - 1] + ">" + svg[tag_end + 1:]
        insert_pos = tag_end
    return (svg[:insert_pos] + bg_rect + svg[insert_pos:]).encode("utf-8")


def _icon_priority(tag: str, href: str) -> int:
    """Rank icon links: SVG (0, ideal at any size) < PNG near 32px < large PNG < ICO."""
    ext = Path(urlparse(href).path).suffix.lower()
    if ext == ".svg":
        return 0
    sizes = _SIZES_RE.search(tag)
    if sizes:
        try:
            w = int(sizes.group(1).split("x")[0])
            return abs(w - 32) + 1
        except (ValueError, IndexError):
            # Tolerant per-item parse guard: a malformed sizes attribute only
            # loses its ranking hint, not favicon detection.
            st.log.debug(
                "Favicon: malformed icon sizes attribute (href path %s)",
                safe_url(urlparse(href).path or "?"),
            )
    if ext in (".png", ".webp"):
        return 50
    return 100


def _extract_title(html: str) -> str | None:
    """Extract the <title> text, unescaped and under the provider-text rule.

    Bounding alone was not enough: Cc/Cf/Zl/Zp characters (ESC, bidi overrides,
    U+2028) survived into stored and served text. Returns None if empty.
    """
    m = _TITLE_RE.search(html)
    if not m:
        return None
    from html import unescape
    title = unescape(m.group(1)).strip()
    if not title:
        return None
    return bound_provider_text(title, st.MAX_PROVIDER_TEXT_LEN) or None


def _extract_icon_url(html: str, base_url: str) -> str | None:
    """Extract the best favicon URL from <link rel="icon"> tags in the HTML head.

    Prefers SVG (resolution-independent), then the PNG closest to 32×32.
    Skips data: URIs. Returns None if no suitable link is found.
    """
    head_end = html.lower().find("</head>")
    head = html[:head_end] if head_end > 0 else html
    candidates: list[tuple[int, str]] = []
    for match in _ICON_LINK_RE.finditer(head):
        href = _HREF_RE.search(match.group(0))
        href_val = href.group(1) or href.group(2)
        if href_val and not href_val.startswith("data:"):
            url = urljoin(base_url, href_val)
            candidates.append((_icon_priority(match.group(0), url), url))
    if not candidates:
        return None
    candidates.sort(key=lambda c: c[0])
    return candidates[0][1]


class _Fetched:
    """A bounded response body plus the few headers this module reads."""

    __slots__ = ("content", "headers", "status_code", "url")

    def __init__(self, status_code: int, headers: dict, content: bytes, url: str):
        self.status_code = status_code
        self.headers = headers
        self.content = content
        self.url = url


async def _request_pinned(client, url: str, host: str, addresses: list[str],
                          timeout, max_bytes: int,
                          headers: dict | None) -> tuple[tuple[int, dict, bytes] | None, str | None]:
    """GET one validated URL, connecting only to its validated addresses.

    Each attempt rewrites the request to one address, keeps the original host
    as the ``Host`` header and TLS ``sni_hostname``, and never resolves the
    name again. A connection failure on one address falls through to the next
    (all of them passed the public-address check); the body is decoded
    incrementally and cut at ``max_bytes`` of decoded bytes (no expansion first).

    Returns ``((status, headers, body), None)`` or ``(None, reason)``.
    """
    reason = "no address to connect to"
    for address in addresses:
        request_url, host_header = _pin_request(url, address)
        request_headers = {**(headers or {}), "Host": host_header}
        try:
            async with client.stream(
                "GET", request_url, timeout=timeout, headers=request_headers,
                follow_redirects=False, extensions={"sni_hostname": host},
            ) as resp:
                if resp.status_code in _REDIRECT_CODES:
                    return (resp.status_code, dict(resp.headers), b""), None
                body = bytearray()
                piece_cap = max(1, min(max_bytes, st.BODY_PIECE_CAP))
                async for chunk in st.iter_decoded_pieces(resp, piece_cap):
                    if len(body) + len(chunk) > max_bytes:
                        return None, "body exceeds size cap"
                    body.extend(chunk)
                return (resp.status_code, dict(resp.headers), bytes(body)), None
        except (httpx.HTTPError, OSError) as e:
            reason = f"connection to {address} failed"
            st.log.debug("Favicon: %s (%s)", reason, type(e).__name__)
    return None, reason


async def _fetch_bounded(client, url: str, allowed_hosts, timeout, max_bytes: int,
                         headers: dict | None = None) -> tuple[_Fetched | None, str | None]:
    """GET ``url`` following redirects manually, validating every hop.

    ``_outbound_addresses`` runs before each request and its result is pinned:
    the socket connects to the exact address that was checked, so a hostname
    that answers a public address for validation and an internal one for the
    connection is never followed. Each redirect hop repeats resolution +
    validation + pinning. The body is decoded incrementally and charged against
    ``max_bytes``; neither the expansion nor the full response is buffered first.

    Returns ``(response, None)`` or ``(None, reason)``.
    """
    current = url
    for _hop in range(_MAX_REDIRECTS + 1):
        addresses, reason = await asyncio.to_thread(_outbound_addresses, current, allowed_hosts)  # blocking DNS
        if reason:
            st.log.debug("Favicon: refused %s - %s", safe_url(current), single_line(reason))
            return None, reason
        host = _ascii_host(urlparse(current).hostname or "")
        result, reason = await _request_pinned(client, current, host, addresses,
                                               timeout, max_bytes, headers)
        if result is None:
            return None, reason
        status, resp_headers, body = result
        if status in _REDIRECT_CODES:
            location = resp_headers.get("location") or ""
            if not location:
                return None, "redirect without location"
            current = urljoin(current, location)
            continue
        return _Fetched(status, resp_headers, body, current), None
    return None, "too many redirects"


async def _fetch_homepage(client: httpx.AsyncClient, domain: str, timeout: httpx.Timeout,
                          allowed_hosts) -> tuple[str | None, str | None]:
    """Fetch the homepage HTML at domain. Returns (html, final_url).

    final_url is the URL after the validated redirect chain - may be a
    different host inside the provider's scope (e.g. umans.ai → app.umans.ai).
    Every hop passes ``_validate_outbound_url``, so the homepage can never be
    followed to an internal or third-party address. The body is decoded
    incrementally and cut at _MAX_HTML_BYTES; larger pages are no homepage.
    """
    try:
        resp, reason = await _fetch_bounded(client, domain, allowed_hosts, timeout, _MAX_HTML_BYTES,
                                            headers={"Accept": "text/html"})
        if resp is None:
            st.log.debug("Favicon: homepage %s refused - %s", safe_url(domain), single_line(reason or ""))
            return None, None
        if resp.status_code != 200:
            return None, None
        ct = (resp.headers.get("content-type", "") or "").lower()
        if "html" not in ct:
            return None, None
        return resp.content.decode("utf-8", errors="replace"), resp.url
    except Exception as e:
        st.log_error(f"Favicon: homepage fetch failed for {safe_url(domain)}", e)
        return None, None


def _looks_like_icon(resp: httpx.Response) -> bool:
    """Check if a response is a valid icon image.

    Uses Content-Type first, falls back to magic-byte sniffing for servers
    that don't send a content-type header (e.g., kimi.com via Cloudflare).
    """
    ct = (resp.headers.get("content-type", "") or "").lower()
    if ct.startswith("image/"):
        return True
    if resp.status_code != 200 or not resp.content:
        return False
    content = resp.content
    if _is_svg(content):
        return True
    if content[:4] == b"\x00\x00\x01\x00":
        return True
    if content[:3] == b"\x89PN":
        return True
    if content[:2] == b"\xff\xd8":
        return True
    return content[:6] in (b"GIF87a", b"GIF89a")


def _icon_rejection_detail(resp, reason: str | None) -> str:
    """One log-safe reason an icon response was rejected.

    ``reason`` can name an externally supplied host, and the content-type
    header is attacker-controlled: both are collapsed to one bounded line here,
    at the call site that formats them.
    """
    if reason:
        return single_line(reason)
    content_type = single_line((resp.headers.get("content-type", "") or "").strip())
    return f"{resp.status_code} ct={content_type or 'empty'}"


async def _fetch_icon(client: httpx.AsyncClient, domain: str, timeout: httpx.Timeout,
                      provider_name: str, allowed_hosts) -> tuple[_Fetched | None, str | None, str | None]:
    """Fetch homepage for title, then try HTML <link rel="icon">, then /favicon.ico.

    Returns (response, url, title). When no icon is found, response and url are None
    but title may still be present. The homepage is always fetched for the page title.

    Every request - homepage, discovered icon, fallback icon, and each redirect
    hop - passes the outbound policy before it is made and connects only to the
    address that policy validated; bodies are streamed under
    ``_MAX_ICON_BYTES`` / ``_MAX_HTML_BYTES``.

    If the homepage redirects to a different host inside the provider's scope
    (e.g. umans.ai → app.umans.ai), the favicon is fetched from the redirected
    host, not the original domain.

    Icon URLs are extracted from the homepage HTML first (no extra discovery
    request - we already have the HTML). /favicon.ico is tried as a fallback
    only when no <link rel="icon"> tags are found or the extracted URL fails.
    """
    homepage, final_url = await _fetch_homepage(client, domain, timeout, allowed_hosts)
    title = _extract_title(homepage) if homepage else None

    # Use the redirected host for favicon fetching - static assets live on the
    # final host, which may differ from the root_url() derived domain. It stays
    # inside allowed_hosts by construction (that hop was validated).
    if final_url:
        parsed_final = urlparse(final_url)
        base_domain = f"{parsed_final.scheme}://{parsed_final.netloc}"
    else:
        base_domain = domain

    # Try icon URLs discovered from the homepage HTML first (free - we already
    # have the HTML), then fall back to the /favicon.ico convention.
    tried: set[str] = set()
    if homepage:
        icon_url = _extract_icon_url(homepage, base_domain)
        if icon_url and icon_url not in tried:
            tried.add(icon_url)
            resp, reason = await _fetch_bounded(client, icon_url, allowed_hosts, timeout, _MAX_ICON_BYTES)
            if resp is not None and _looks_like_icon(resp):
                return resp, icon_url, title
            st.log.debug("Favicon: %s - HTML <link rel=icon> %s not usable (%s)",
                         provider_name, safe_url(icon_url),
                         _icon_rejection_detail(resp, reason))

    # Fall back to the standard /favicon.ico convention
    icon_url = f"{base_domain}/favicon.ico"
    if icon_url not in tried:
        resp, reason = await _fetch_bounded(client, icon_url, allowed_hosts, timeout, _MAX_ICON_BYTES)
        if resp is not None and _looks_like_icon(resp):
            return resp, icon_url, title
        st.log.debug("Favicon: %s - /favicon.ico not usable (%s)", provider_name,
                     _icon_rejection_detail(resp, reason))

    st.log.debug("Favicon: %s - no favicon found", provider_name)
    return None, None, title


def _declared_hosts(provider_name: str, base_url: str) -> set[str]:
    """Every host scope this provider declared in models.yaml, plus base_url.

    Scope comes from ``.hostname`` (never ``.netloc``): a declared URL may carry
    a port or userinfo, and those are not part of the host identity that
    ``_outbound_addresses`` compares against.
    """
    hosts = {_host_scope(_declared_host(base_url))}
    for provider in st.models_cfg.get("providers", []):
        if provider.get("name") != provider_name:
            continue
        for key in ("api_url", "provider_url", "models_url", "model_info_url"):
            value = provider.get(key)
            if isinstance(value, str) and value:
                hosts.add(_host_scope(_declared_host(value)))
        for model in provider.get("models", []):
            value = model.get("api_url") if isinstance(model, dict) else None
            if isinstance(value, str) and value:
                hosts.add(_host_scope(_declared_host(value)))
    hosts.discard("")
    return hosts


def prune_orphan_favicons(valid_provider_names) -> int:
    """Delete cached icons (and logo-cache entries) for providers that are gone.

    A provider rename or removal deletes its DB row but used to leave the file
    behind forever. Only files matching this module's own
    ``<slug>-<8 hex>.<svg|png>`` naming are candidates, and a candidate is kept
    when its slug still belongs to a configured provider - unrelated files in
    the directory are never touched. Returns the number of files deleted.
    """
    valid_slugs = {_provider_slug(name) for name in valid_provider_names if name}
    root = FAVICON_DIR.resolve()
    removed = 0
    try:
        entries = list(FAVICON_DIR.iterdir())
    except OSError as e:
        st.log_error("Favicon: cannot list cache directory for pruning", e)
        return 0
    for path in entries:
        if not path.is_file() or path.suffix.lower() not in _ICON_EXTS:
            continue
        stem = path.stem  # the slug IS the whole stem, hash suffix included
        if not _SLUG_SUFFIX_RE.search(stem) or not _SLUG_CHARS_RE.match(stem):
            continue
        if stem in valid_slugs:
            continue
        try:
            if path.resolve().parent != root:
                continue
            path.unlink(missing_ok=True)
            removed += 1
        except OSError as e:
            st.log_error(f"Favicon: cannot remove orphan icon {path.name}", e)
    for name in list(_logo_data_cache):
        if name not in set(valid_provider_names):
            _logo_data_cache.pop(name, None)
    if removed:
        st.log.info("Favicon: pruned %d orphan icon(s)", removed)
    return removed


def _client_and_domain(base_url: str) -> tuple[httpx.AsyncClient, str, httpx.Timeout]:
    """Return (client, root_url, timeout) for a provider base URL."""
    return st.get_http_client(), root_url(base_url), httpx.Timeout(_FETCH_TIMEOUT, connect=5)


async def _persist_provider_row(provider_name: str, api_url: str | None = None, *,
                                page_title: str | None = None,
                                logo_path: str | None = None) -> None:
    """Write one provider row on the db-owned executor; a refusal raises."""
    committed, cancelled = await db.run_write(
        db.upsert_provider, provider_name, api_url,
        page_title=page_title, logo_path=logo_path, last_fetched_at=time.time(),
    )
    if cancelled:
        raise asyncio.CancelledError
    if committed is False:
        raise RuntimeError("provider metadata write did not commit")
    if page_title or logo_path:
        st.invalidate_providers_cache()
        st.invalidate_model_info_response_cache()


async def fetch_provider_favicon(provider_name: str, base_url: str) -> str | None:
    """Fetch a provider favicon, process it, and cache it. Returns the local filename or None.

    Raster icons are composited onto a white matte, resized to 32×32, saved as PNG.
    SVGs get a white matte background rect injected. Tries HTML <link rel="icon">
    first, then /favicon.ico. Also extracts and caches the page title.
    """
    try:
        client, domain, timeout = _client_and_domain(base_url)
        allowed_hosts = _declared_hosts(provider_name, base_url)

        resp, icon_url, title = await _fetch_icon(client, domain, timeout, provider_name, allowed_hosts)

        if resp is None:
            await _persist_provider_row(provider_name, base_url, page_title=title)
            return None

        if len(resp.content) > _MAX_ICON_BYTES:
            st.log.info("Favicon: %s too large (%d bytes, limit %d)", provider_name, len(resp.content), _MAX_ICON_BYTES)
            await _persist_provider_row(provider_name, base_url, page_title=title)
            return None

        content = resp.content
        is_svg = _is_svg(content)
        slug = _provider_slug(provider_name)

        filepath = None
        if is_svg:
            processed = _process_svg(content)
            if len(processed) > _MAX_STORED_SVG_BYTES:
                st.log.info("Favicon: %s SVG too large to store (%d bytes, limit %d)", provider_name,
                            len(processed), _MAX_STORED_SVG_BYTES)
                await _persist_provider_row(provider_name, base_url, page_title=title)
                return None
            # The candidate is storable: only now replace the previous variants,
            # so a refused fetch cannot leave the provider with no icon at all.
            _remove_cached_icons(slug)
            filepath = _favicon_path(slug, ".svg")
            filepath.write_bytes(processed)
            st.log.debug("Favicon: saved %s (svg, %d bytes)%s", provider_name, len(processed),
                         "" if icon_url == f"{domain}/favicon.ico" else f" [from {safe_url(icon_url or '')}]")
        else:
            # Decode/downscale off the event loop: a 4000×4000 icon took 0.29 s
            # of synchronous Pillow work, which froze every dashboard update.
            processed = await asyncio.to_thread(_process_raster, content)
            if not processed:
                st.log.warning("Favicon: %s - Pillow unavailable or processing failed, skipping", provider_name)
                await _persist_provider_row(provider_name, base_url, page_title=title)
                return None
            _remove_cached_icons(slug)
            filepath = _favicon_path(slug, ".png")
            filepath.write_bytes(processed)
            st.log.debug("Favicon: saved %s (png, %d→%d bytes)%s", provider_name, len(content), len(processed),
                         "" if icon_url == f"{domain}/favicon.ico" else f" [from {safe_url(icon_url or '')}]")

        await _persist_provider_row(provider_name, base_url, page_title=title,
                                    logo_path=filepath.name if filepath else None)
        return filepath.name if filepath else None

    except Exception as e:
        st.log_error(f"Favicon: failed for {provider_name}", e)
        try:
            await _persist_provider_row(provider_name)
        except asyncio.CancelledError:
            raise
        except Exception as e2:
            st.log_error(f"Favicon: failed to update provider fetch time for {provider_name}", e2)
        return None


async def fetch_all_favicons():
    """Fetch favicons for providers with stale or missing metadata."""
    try:
        providers = st.models_cfg.get("providers", [])
        # Providers removed or renamed since the last run leave their icon file
        # and logo-cache entry behind; prune them against the current registry.
        await asyncio.to_thread(prune_orphan_favicons, [p.get("name", "") for p in providers])
        stale_providers = await asyncio.to_thread(db.providers_needing_fetch, st.c.provider_fetch_ttl)
        stale_set = set(stale_providers)
        favicon_tasks = []
        title_tasks = []
        sem = asyncio.Semaphore(_CONCURRENCY)

        async def _limited_favicon(name, url):
            async with sem:
                await fetch_provider_favicon(name, url)

        async def _limited_title(name, url):
            async with sem:
                await _fetch_provider_title(name, url)

        # One batch read instead of two synchronous get_provider() calls per
        # provider on the event loop, and one pass instead of two (the second
        # pass previously queued duplicate title fetches).
        candidate_names = [
            p.get("name", "") for p in providers
            if p.get("name") and (p.get("provider_url") or p.get("api_url", ""))
        ]
        provider_rows = await asyncio.to_thread(db.get_providers_batch, candidate_names)

        for p in providers:
            name = p.get("name", "")
            url = p.get("provider_url") or p.get("api_url", "")
            if not name or not url:
                continue
            if name in stale_set or not provider_logo_path(name):
                favicon_tasks.append(_limited_favicon(name, url))
            prov = provider_rows.get(name)
            if not prov or not prov.get("page_title"):
                title_tasks.append(_limited_title(name, url))

        if favicon_tasks:
            st.log.info("Favicon: fetching for %d providers", len(favicon_tasks))
            await asyncio.gather(*favicon_tasks)

        if title_tasks:
            st.log.info("Favicon: fetching titles for %d providers", len(title_tasks))
            await asyncio.gather(*title_tasks)
    except Exception as e:
        st.log_error("Favicon: fetch_all_favicons failed", e)


async def _fetch_provider_title(provider_name: str, base_url: str) -> None:
    """Fetch and cache the page title for a provider."""
    try:
        client, domain, timeout = _client_and_domain(base_url)
        homepage, _ = await _fetch_homepage(client, domain, timeout,
                                            _declared_hosts(provider_name, base_url))
        title = _extract_title(homepage) if homepage else None
        await _persist_provider_row(provider_name, page_title=title)
    except Exception as e:
        st.log_error(f"Favicon: title fetch failed for {provider_name}", e)


def provider_logo_path(provider_name: str) -> Path | None:
    """Find the cached favicon file for a provider. Returns Path or None."""
    slug = _provider_slug(provider_name)
    for ext in _ICON_EXTS:
        f = _favicon_path(slug, ext)
        if f.is_file() and f.stat().st_size > 0:
            return f
    return None


_logo_data_cache: dict[str, tuple[float, str]] = {}


def provider_logo_data_uri(provider_name: str) -> str | None:
    """Return a base64 data URI for a provider's logo, cached by mtime.

    Returns None if no logo file exists. The data URI includes the full
    image content inline, eliminating separate HTTP requests for logos.
    """
    path = provider_logo_path(provider_name)
    if path is None:
        return None
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return None
    cached = _logo_data_cache.get(provider_name)
    if cached and cached[0] == mtime:
        return cached[1]
    body = path.read_bytes()
    ct = "image/svg+xml" if path.suffix == ".svg" else "image/png"
    b64 = base64.b64encode(body).decode()
    data_uri = f"data:{ct};base64,{b64}"
    _logo_data_cache[provider_name] = (mtime, data_uri)
    return data_uri


def start_favicon_fetch():
    """Start the favicon fetch as a fire-and-forget background task."""
    global _favicon_task
    if _favicon_task and not _favicon_task.done():
        _favicon_task.cancel()
    _favicon_task = st.create_task(fetch_all_favicons(), name="fetch_all_favicons")
