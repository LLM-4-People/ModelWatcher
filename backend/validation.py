"""Push subscription key validation.

Validates base64url-encoded P-256 public keys and auth secrets against
the Web Push spec. Uses cryptography's curve-point decoding to reject
points that are well-formed but NOT on the P-256 curve.
"""

import base64
import hmac
import re

MAX_PUSH_KEY_LEN = 256  # longest accepted base64url push key text
_B64URL_RE = re.compile(r"[A-Za-z0-9_-]+")


def is_on_p256_curve(raw: bytes) -> bool:
    """Verify a 65-byte uncompressed point is actually on the P-256 curve.

    A 0x04 prefix + 64-byte coordinates can encode a point NOT on the curve;
    cryptography's from_encoded_point() raises ValueError for such inputs.
    """
    try:
        from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, EllipticCurvePublicKey
        EllipticCurvePublicKey.from_encoded_point(SECP256R1(), raw)
        return True
    except Exception as e:
        from backend.state import log
        log.debug("P-256 curve validation rejected a client key: %s", e)
        return False


def validate_push_key(key: str, expected_bytes: int, label: str) -> str | None:
    """Validate a base64url-encoded push key. Returns an error message or None if valid.

    For p256dh keys, verifies the 0x04 prefix and curve membership in addition
    to length. auth keys are length-checked only (16 bytes per Web Push spec).
    Non-base64url characters are rejected explicitly: ``urlsafe_b64decode``
    silently ignores them, which would otherwise accept a key with junk appended.
    """
    from backend.state import log

    if not key:
        return f"Missing {label} key"
    if len(key) > MAX_PUSH_KEY_LEN:
        return f"{label} key too long"

    unpadded = key.rstrip("=")
    if "=" in unpadded or not _B64URL_RE.fullmatch(unpadded):
        log.debug("Rejected %s key with non-base64url characters", label)
        return f"Invalid {label} key encoding"

    try:
        raw = base64.urlsafe_b64decode(unpadded + "=" * (-len(unpadded) % 4))
    except Exception as e:
        log.debug("Invalid base64 in %s key: %s", label, e)
        return f"Invalid {label} key encoding"
    if len(raw) != expected_bytes:
        return f"Invalid {label} key length"
    if label == "p256dh":
        if raw[0] != 0x04:
            return "Invalid p256dh key - not an uncompressed P-256 point"
        if not is_on_p256_curve(raw):
            return "Invalid p256dh key - point not on P-256 curve"
    return None


def canonical_b64url(key: str, expected_bytes: int, label: str) -> tuple[str, str | None]:
    """Validate a push key and return its single canonical spelling.

    Base64url permits optional trailing padding, so the same 16 bytes can arrive
    as ``abc…`` or ``abc…==``. Stored and compared values must use one spelling:
    validate first, then re-encode the decoded bytes without padding.

    Returns ``(canonical, None)`` on success or ``("", error_message)``.
    """
    err = validate_push_key(key, expected_bytes, label)
    if err:
        return "", err
    unpadded = key.rstrip("=")
    raw = base64.urlsafe_b64decode(unpadded + "=" * (-len(unpadded) % 4))
    return base64.urlsafe_b64encode(raw).decode().rstrip("="), None


def canonical_key_matches(stored: str, canonical: str, expected_bytes: int, label: str) -> bool:
    """True when stored key material equals the presented canonical value.

    Padding is not identity, and a legacy row may still carry it, so the stored
    value is validated and re-encoded before comparison. ``canonical`` is the
    caller's already-canonical incoming value (``canonical_b64url`` output).
    Used where key possession is the proof of ownership of an existing row.

    The comparison is constant-time: ``auth`` is a per-subscription secret, so
    an ownership proof must not leak a matching prefix through comparison time.
    Both values are canonical base64url (ASCII), which is what
    ``hmac.compare_digest`` requires.
    """
    if not stored:
        return False
    stored_canonical, err = canonical_b64url(stored, expected_bytes, label)
    return err is None and hmac.compare_digest(stored_canonical, canonical)
