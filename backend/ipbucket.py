"""The canonical per-source address bucket, a stdlib-only shared leaf.

Every address-keyed limit and cap in the app - HTTP rate limits, the push
per-source subscription cap, and the WebSocket admission caps - must agree about
whether a caller is one source or many. This module owns that one decision so a
domain module can import it without depending on the HTTP transport layer.

It depends only on the standard library and imports no other backend module.
"""

import ipaddress


def ip_bucket(host: str | None) -> str:
    """Return the one per-source key used by address-keyed limits and caps.

    IPv4 is one bucket per address. IPv6 is one bucket per /64: a single
    residential allocation is normally a /64 (often larger), so rotating the
    interface identifier must not grant a fresh budget. IPv4-mapped IPv6
    addresses collapse to their IPv4 bucket instead of sharing one
    ``::ffff:0:0/64`` bucket.

    An absent or empty peer is the single shared ``raw:`` bucket. Any other
    text that is not a parseable address is its own ``raw:<text>`` bucket: the
    leaf does not normalise an unparseable spelling, because it cannot decide
    which unknown spellings are the same caller. Real socket peers always
    parse; a distinct raw bucket therefore only appears when a caller supplies
    an untrusted string, and the caller (not this leaf) owns that trust
    boundary. The raw address is kept separately as a log word.
    """
    text = (host or "").strip()
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return f"raw:{text}"
    if address.version == 4:
        return f"v4:{address}"
    mapped = address.ipv4_mapped
    if mapped is not None:
        return f"v4:{mapped}"
    return f"v6:{ipaddress.ip_network((address, 64), strict=False)}"
