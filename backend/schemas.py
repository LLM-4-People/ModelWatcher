"""Pydantic request body models - single source of truth for API body schemas.

FastAPI auto-generates OpenAPI request body schemas from these models,
so handlers receive validated instances instead of raw dicts.
"""
import orjson
from pydantic import BaseModel, Field, field_validator

# Bound on every free-text field of a client error report. The 1 MB request
# middleware cap alone let one report make the server scan ~1 MB of text.
MAX_CLIENT_ERROR_TEXT_LEN = 4096

# Client coordinates are non-negative and fit a signed 32-bit integer. The
# bound keeps `source:line:col` (and therefore the one composed WARNING record)
# small: an unbounded integer echoed ~8.6 KB into a single log line.
MAX_CLIENT_ERROR_COORD = 2**31 - 1

# One subscription's stored prefs are re-parsed and scanned on every
# notification; 32 KB is far beyond any real preference set.
MAX_PREFS_JSON_BYTES = 32 * 1024


def _bounded_prefs(value):
    if value is not None:
        try:
            size = len(orjson.dumps(value))
        except TypeError as e:
            raise ValueError("prefs must be a JSON object") from e
        if size > MAX_PREFS_JSON_BYTES:
            raise ValueError(f"prefs exceeds {MAX_PREFS_JSON_BYTES} bytes")
    return value


class PushKeys(BaseModel):
    p256dh: str = Field(description="P-256 public key (base64url, 65 bytes)")
    auth: str = Field(description="Auth secret (base64url, 16 bytes)")


class PushSubscribeBody(BaseModel):
    endpoint: str = Field(description="Push endpoint URL from PushSubscription")
    keys: PushKeys = Field(description="Subscription encryption keys")
    client_id: str = Field(description="Client identifier (from localStorage)")
    prefs: dict | None = Field(default=None, description="Notification preferences dict (validated server-side via sanitize_prefs)")

    @field_validator("prefs")
    @classmethod
    def _validate_prefs(cls, value):
        return _bounded_prefs(value)


class PushUnsubscribeBody(BaseModel):
    endpoint: str | None = Field(default=None, description="Push endpoint URL to remove")
    client_id: str | None = Field(default=None, description="Client identifier - if present, removes the subscriptions this auth secret proves ownership of")
    auth: str | None = Field(default=None, description="Subscription auth secret (base64url) - required with client_id as ownership proof")


class PushUpdatePrefsBody(BaseModel):
    prefs: dict = Field(description="Notification preferences (validated server-side via sanitize_prefs)")
    client_id: str | None = Field(default=None, description="Client identifier - if present, updates the subscriptions this auth secret proves ownership of")
    auth: str | None = Field(default=None, description="Subscription auth secret (base64url) - required with client_id as ownership proof")
    endpoint: str | None = Field(default=None, description="Push endpoint URL (used if client_id is absent)")

    @field_validator("prefs")
    @classmethod
    def _validate_prefs(cls, value):
        return _bounded_prefs(value)


class PushTestBody(BaseModel):
    endpoint: str = Field(description="Push endpoint URL to send the test to")


class ClientErrorBody(BaseModel):
    message: str = Field(max_length=MAX_CLIENT_ERROR_TEXT_LEN, description="Error message")
    source: str = Field(default="", max_length=MAX_CLIENT_ERROR_TEXT_LEN, description="Source script URL")
    line: int | None = Field(default=None, ge=0, le=MAX_CLIENT_ERROR_COORD, description="Line number")
    col: int | None = Field(default=None, ge=0, le=MAX_CLIENT_ERROR_COORD, description="Column number")
    stack: str = Field(default="", max_length=MAX_CLIENT_ERROR_TEXT_LEN, description="Stack trace")
    type: str = Field(default="", max_length=MAX_CLIENT_ERROR_TEXT_LEN, description="Error type: 'error' or 'rejection'")
    url: str = Field(default="", max_length=MAX_CLIENT_ERROR_TEXT_LEN, description="Page URL")
    ua: str = Field(default="", max_length=MAX_CLIENT_ERROR_TEXT_LEN, description="User agent string")


class StatusResponse(BaseModel):
    """Body of the ``/health`` and ``/livez`` 503 responses."""

    status: str = Field(description="Current service state.")
