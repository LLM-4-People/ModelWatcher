"""Capability probe for LLM models.

Sends lightweight non-streaming completion requests to detect model
features: tool calling, vision/image input, JSON structured output,
reasoning/thinking, and prompt caching. Also extracts the inference
engine, version, tensor parallelism (from system_fingerprint), and
the actual served model name (from the response model field).

Probes run concurrently (tools, vision, json_mode in parallel) and are
informational only - they do not affect model status.
"""

import asyncio
import json
import math
import time

import backend.state as st
from backend.security import bound_provider_text, safe_url, sanitize_json_text
from backend.state import MAX_PROBE_META_LEN, log_error, parse_fingerprint
from backend.streaming import REASONING_FIELDS

_VISION_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAADIAAAAyCAIAAACRXR/mAAACh0lEQVR4nO2WPWvyUBSAb8TFoVWKtGNHhYJCSmoMWCxqBd0cRIqCP8AWRUQcXEs7ZOwg/gJRQXAKloKD34KKdLFUEBdXP7CI2vMOF0KhCl544X2H+0znnHvPzZPkBMIAAPr/UPxrgd1QLRKoFglUiwSqRQLVImGHlkql8nq9cur3+1UqFUIoGAxms1lcNBqNkUgEx+FwOJfL+Xw+q9VqtVoFQdBqtQghSZI8Hg/e8/7+fnV1td1uD/WCX6jVaoPBsNlsAOD7+5vnebVaDQCpVCoWiwHAbDZjWdZsNuP9PM9PJhO5PZ1OJ5NJHLvd7nK5DAAOh6NWq/2+1j52v0SWZVutFkKo2+0aDAZcFASh3W4jhOr1usvlWi6Xq9VqvV4vl8uzszP5Jl9eXkKhEE5FUYzH4/l8/vz8nOf5Qx/VvtlyOp2SJCGEJElyOp24eHFxMRwOAaBarVoslsvLy06n0+12OY6TG4vFIsdxp6enONXpdCaTKRKJPD09He60V+v29vb19RUh9Pb2ZrfbcZFhGL1ePxgMms2m2WwWBKFerzcajevra7lRFMVoNPrzqNlsplQqF4vFX9A6OTlRKBTj8RghdHx8LNcFQWg2m19fX0dHR7KWxWLBq41GQ6PR6HQ6eX+lUplOp6lU6uHhgUhr98gDwOPjYyAQeH5+lisAUCqVbDbb/f09/hpYlr25uZEbPR4PHnDMer3mOO7z8xMvFQqFw0d+r1av12MYpt/v/9Saz+dKpTKTyeDU7Xbf3d3h+OPjg+f5n+eIophIJHA8Go30ev1isThQiwH6L384VIsEqkUC1SKBapFAtUigWiRQLRKoFglUiwSqRQLVIoFqkUC1SKBaJPwBQwUAFsynccUAAAAASUVORK5CYII="

_VISION_SECRET = "MW7X"  # embedded in _VISION_PNG_B64; the model must read this to pass
_VISION_PNG_URI = f"data:image/png;base64,{_VISION_PNG_B64}"

_BASIC_TOOL = {
    "type": "function",
    "function": {
        "name": "get_time",
        "description": "Return the current time",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}

_ANTHROPIC_BASIC_TOOL = {
    "name": "get_time",
    "description": "Return the current time",
    "input_schema": {"type": "object", "properties": {}, "required": []},
}

# The JSON-mode probe may report "unsupported" only when the provider rejected
# the request shape itself. 401/403/404/408/429 describe the account, the route,
# or the moment; a False for those overwrote a declared capability and left a
# durable supports_structured_output=false row.
_JSON_SHAPE_REJECTED_STATUSES = frozenset((400, 422))

# Anthropic message content block types the capability parsers can read. A
# `content` list holding none of these shapes (for example `[]`, `[{}]`, or
# `["text"]` from a broken proxy) proves nothing: every parser would report
# the absence of its own signal, turning one degenerate 200 into a false
# negative for reasoning, vision, and structured output at once.
_ANTHROPIC_INSPECTABLE_BLOCK_TYPES = frozenset(
    {"text", "image", "tool_use", "thinking", "redacted_thinking"}
)

# Anthropic block types that carry reasoning. `redacted_thinking` is a
# reasoning block whose text the provider withheld (encrypted), so its
# presence is evidence that the model reasons, not evidence that it does not.
_ANTHROPIC_REASONING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


def _is_anthropic(api_url: str) -> bool:
    return "anthropic" in api_url.lower()


def _build_headers(api_key: str, is_anthropic: bool, custom_headers: dict | None = None) -> dict:
    if is_anthropic:
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
    else:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "content-type": "application/json",
        }
    if custom_headers:
        headers.update(custom_headers)
    return headers


def _resolve_token_param(provider_cfg: dict) -> str:
    req_opts = {**provider_cfg.get("request_options", {})}
    model_opts = provider_cfg.get("_model_request_options")
    if model_opts:
        req_opts.update(model_opts)
    return req_opts.get("token_param", "both")


def _resolve_max_tokens(provider_cfg: dict, default: int) -> int:
    """Resolve the output-token budget, honoring a per-model/per-provider
    `request_options.max_tokens` override. Used by probes so reasoning models
    with a larger budget requirement (NanoGPT-style gateways refuse tiny
    ceilings with `empty_response`) don't fail detection probes.
    """
    req_opts = {**provider_cfg.get("request_options", {})}
    model_opts = provider_cfg.get("_model_request_options")
    if model_opts:
        req_opts.update(model_opts)
    override = req_opts.get("max_tokens")
    return override if override else default


def _apply_token_params(body: dict, max_tokens: int, token_param: str) -> None:
    if token_param != "legacy":
        body["max_completion_tokens"] = max_tokens
    if token_param != "completion":
        body["max_tokens"] = max_tokens


def _provider_for(model_key: str) -> dict | None:
    import backend.models as models
    return models.get_provider_for(model_key)


async def _probe_request(client, url: str, headers: dict, body: dict, timeout: float) -> tuple[dict | None, int | None]:
    """Send one probe request and read its body under the shared byte cap.

    The response is streamed through ``state.read_capped_body``: a non-streaming
    ``client.post()`` buffered whatever a provider sent (64 MB of body cost
    +128 MB of resident memory, and three overlapping probes are an OOM risk
    under the deployed 512 MB limit). A body over the cap, invalid JSON, or
    undecodable bytes is a failed probe with a returned status, so the caller
    records an ordinary failure and the schedule advances.
    """
    status = None
    try:
        async with client.stream("POST", url, headers=headers, json=body, timeout=timeout) as resp:
            status = resp.status_code
            if status != 200:
                return None, status
            raw = await st.read_capped_body(resp, st.MAX_METADATA_BODY_BYTES)
        return json.loads(raw), status
    except asyncio.CancelledError:
        raise
    except st.BodyTooLargeError as e:
        log_error(f"Probe response too large for {safe_url(url)}", e)
        return None, status
    except (ValueError, TypeError) as e:
        # ValueError covers invalid JSON and undecodable UTF-8 in a 200 body:
        # the provider answered with something this parser cannot read.
        log_error(f"Probe response unreadable for {safe_url(url)}", e)
        return None, status
    except Exception as e:
        log_error(f"Probe request failed for {safe_url(url)}", e)
        return None, None


def _probe_failure_reason(statuses: list[int]) -> str:
    """Describe a probe run that received no response at all.

    Only HTTP status codes are included - never exception text or URLs, which
    can carry provider account identifiers.
    """
    if statuses:
        return "no probe responses (HTTP " + ", ".join(str(s) for s in statuses) + ")"
    return "no probe responses"


def _anthropic_content_is_inspectable(content: object) -> bool:
    """Whether an Anthropic ``content`` list holds at least one readable block.

    ``[]``, ``[{}]``, and non-dict entries are degenerate answers: no parser
    can read them, so they must leave every capability undecided instead of
    becoming a simultaneous "no reasoning", "no vision", and "no structured
    output" verdict. A block counts when it is a dict carrying a known
    content-block type, a text field, or an image/document source shape.
    """
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if isinstance(block_type, str) and block_type in _ANTHROPIC_INSPECTABLE_BLOCK_TYPES:
            return True
        if isinstance(block.get("text"), str):
            return True
        if isinstance(block.get("source"), dict):
            return True
    return False


def _inspectable_payload(resp: object, is_anthropic: bool) -> bool:
    """Whether a parsed 200 body has a shape the capability parsers can read.

    A degenerate payload (``{}``, ``{"choices": []}``, ``{"choices": [{}]}``,
    or an Anthropic body whose ``content`` is empty or blockless) proves
    nothing: returning ``False`` for it would turn a broken proxy into a
    negative capability verdict and overwrite a declared capability. Only a
    real message/content shape may yield ``False``.
    """
    if not isinstance(resp, dict):
        return False
    if is_anthropic:
        return _anthropic_content_is_inspectable(resp.get("content"))
    choices = resp.get("choices")
    return (
        isinstance(choices, list)
        and bool(choices)
        and isinstance(choices[0], dict)
        and isinstance(choices[0].get("message"), dict)
    )


def _reasoning_text_observed(value: object) -> bool:
    """A reasoning field is evidence only when it carries visible text."""
    return isinstance(value, str) and bool(value.strip())


def _positive_count_observed(value: object) -> bool:
    """A provider token count is evidence only when it is a positive finite number.

    ``bool`` is an ``int`` subclass, so a flag (``True``) must never be read as
    a one-token count: it would claim a cache hit or a reasoning budget the
    provider never reported. An int is finite by construction; ``math.isfinite``
    is only asked about a float, because it raises ``OverflowError`` for an
    integer beyond float range (a JSON number a provider can send).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return value > 0
    return math.isfinite(value) and value > 0


def _reasoning_tokens_observed(value: object) -> bool:
    """A reasoning-token count is evidence only when it is a positive finite number."""
    return _positive_count_observed(value)


def _first_reasoning_field(msg: dict) -> str | None:
    """The reasoning field this message actually carries, in parser precedence.

    The vocabulary is ``streaming.REASONING_FIELDS`` — the same one
    ``parse_openai_chunk`` reads from a stream delta. A model that spells its
    reasoning ``thinking_content`` must not be "reasoning" while streaming and
    "no reasoning" to the probe: the probe's verdict vetoes a declared Thinking
    badge and makes the audit skip reasoning evals.
    """
    for name in REASONING_FIELDS:
        if _reasoning_text_observed(msg.get(name)):
            return name
    return None


def _cap_meta(value: str) -> str:
    """Bound and sanitize one provider-controlled metadata string at extraction.

    The stored value is served on every history response and is also logged by
    the scheduler, so the same single-line rule applies at both sinks: a
    newline, ESC, U+2028, or lone surrogate cannot forge a record or make the
    value unstorable.
    """
    return bound_provider_text(value, MAX_PROBE_META_LEN)


def _response_exposes_reasoning_fields(resp: dict, is_anthropic: bool) -> bool:
    """Whether a parsed response has the shape needed for a thinking verdict.

    ``False`` is only reported when a real response was inspected and carried
    no reasoning field. A response without an inspectable message/content
    shape proves nothing and must leave thinking undecided (``None``).
    """
    return _inspectable_payload(resp, is_anthropic)


async def _probe_tools(client, base_url: str, headers: dict, model_id: str,
                       timeout: float, max_tokens: int, is_anthropic: bool,
                       token_param: str) -> tuple[bool | None, dict | None, int | None]:
    """Detect tool calling. Absence is "not observed" (None), never False.

    A tool-capable model can legitimately answer the probe in prose, so a
    response without a tool call is not evidence that tools are unsupported.
    Only an observed tool call asserts support.
    """
    if is_anthropic:
        body = {
            "model": model_id,
            "max_tokens": max_tokens,
            "tools": [_ANTHROPIC_BASIC_TOOL],
            "messages": [{"role": "user", "content": "What time is it?"}],
        }
        resp, status = await _probe_request(client, st.join_endpoint(base_url, "/messages"), headers, body, timeout)
    else:
        body = {
            "model": model_id,
            "messages": [{"role": "user", "content": "What time is it?"}],
            "tools": [_BASIC_TOOL],
        }
        _apply_token_params(body, max_tokens, token_param)
        resp, status = await _probe_request(client, st.join_endpoint(base_url, "/chat/completions"), headers, body, timeout)
    if resp is None:
        return None, None, status
    if not _inspectable_payload(resp, is_anthropic):
        return None, resp, status
    if is_anthropic:
        content = resp.get("content", [])
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                return True, resp, status
        return None, resp, status
    tool_calls = None
    choices = resp.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message", {}) if isinstance(choices[0], dict) else {}
        tool_calls = msg.get("tool_calls")
    return (True if tool_calls else None), resp, status


def _vision_response_text(resp: dict, is_anthropic: bool) -> str:
    if not isinstance(resp, dict):
        return ""
    if is_anthropic:
        parts = []
        for block in resp.get("content", []):
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                t = block.get("text", "")
            elif block_type == "thinking":
                # A gateway can deliver the image description in the same
                # block it uses for reasoning. `redacted_thinking` is
                # deliberately not read: its text is withheld, so its `data`
                # field is an opaque provider payload, not an answer.
                t = block.get("thinking", "")
            else:
                continue
            if isinstance(t, str):
                parts.append(t)
        return " ".join(parts).lower()
    choices = resp.get("choices")
    if isinstance(choices, list) and choices:
        c0 = choices[0]
        if isinstance(c0, dict):
            msg = c0.get("message", {})
            if isinstance(msg, dict):
                # The answer and every reasoning spelling are inspected: a
                # model can deliver the image text in the field it also uses
                # for reasoning, and the verdict must still see it.
                parts = []
                content = msg.get("content", "")
                if isinstance(content, str):
                    parts.append(content)
                for name in REASONING_FIELDS:
                    value = msg.get(name, "")
                    if isinstance(value, str):
                        parts.append(value)
                return " ".join(parts).lower()
    return ""


async def _probe_vision(client, base_url: str, headers: dict, model_id: str,
                        timeout: float, max_tokens: int, is_anthropic: bool,
                        token_param: str) -> tuple[bool | None, dict | None, int | None]:
    prompt = "Read the text in this image. Output only the text, nothing else."
    if is_anthropic:
        body = {
            "model": model_id,
            "max_tokens": max_tokens,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _VISION_PNG_B64}},
                ],
            }],
        }
        resp, status = await _probe_request(client, st.join_endpoint(base_url, "/messages"), headers, body, timeout)
    else:
        body = {
            "model": model_id,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": _VISION_PNG_URI}},
                ],
            }],
        }
        _apply_token_params(body, max_tokens, token_param)
        resp, status = await _probe_request(client, st.join_endpoint(base_url, "/chat/completions"), headers, body, timeout)
    if resp is None:
        return None, None, status
    if not _inspectable_payload(resp, is_anthropic):
        return None, resp, status
    text = _vision_response_text(resp, is_anthropic)
    if _VISION_SECRET.lower() in text:
        return True, resp, status
    # Only readable evidence may assert a negative. A body whose only blocks
    # carry no text (for example `redacted_thinking`, whose content the provider
    # withheld) proves nothing about vision, so the probe makes no capability
    # claim instead of writing a durable False from absent text.
    if not text.strip():
        return None, resp, status
    return False, resp, status


def _looks_like_json(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except (json.JSONDecodeError, TypeError, ValueError):
        return False


async def _probe_json_mode(client, base_url: str, headers: dict, model_id: str,
                           timeout: float, max_tokens: int, is_anthropic: bool,
                           token_param: str) -> tuple[bool | None, dict | None, int | None]:
    if is_anthropic:
        body = {
            "model": model_id,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": "Return a JSON object with key ok set to true. Output ONLY valid JSON."}],
            "tools": [{
                "name": "json_output",
                "description": "Return structured JSON output",
                "input_schema": {
                    "type": "object",
                    "properties": {"ok": {"type": "boolean"}},
                    "required": ["ok"],
                },
            }],
        }
        resp, status = await _probe_request(client, st.join_endpoint(base_url, "/messages"), headers, body, timeout)
    else:
        body = {
            "model": model_id,
            "messages": [{"role": "user", "content": "Return a JSON object with key 'ok' set to true."}],
            "response_format": {"type": "json_object"},
        }
        _apply_token_params(body, max_tokens, token_param)
        resp, status = await _probe_request(client, st.join_endpoint(base_url, "/chat/completions"), headers, body, timeout)
    if resp is None:
        if status in _JSON_SHAPE_REJECTED_STATUSES:
            return False, None, status
        return None, None, status
    if not _inspectable_payload(resp, is_anthropic):
        return None, resp, status
    if is_anthropic:
        blocks = resp.get("content", [])
        has_tool = any(b.get("type") == "tool_use" for b in blocks if isinstance(b, dict))
        has_json = any(b.get("type") == "text" and _looks_like_json(b.get("text", "")) for b in blocks if isinstance(b, dict))
        return has_tool or has_json, resp, status
    try:
        content = resp.get("choices", [{}])[0].get("message", {}).get("content", "")
        return _looks_like_json(content), resp, status
    except (IndexError, KeyError, TypeError):
        return False, resp, status


def _detect_reasoning(resp: dict, is_anthropic: bool = False) -> str | None:
    if not _inspectable_payload(resp, is_anthropic):
        return None
    if is_anthropic:
        content = resp.get("content", [])
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if isinstance(block_type, str) and block_type in _ANTHROPIC_REASONING_BLOCK_TYPES:
                return block_type
        return None
    msg = resp["choices"][0]["message"]
    field = _first_reasoning_field(msg)
    if field is not None:
        return field
    usage = resp.get("usage", {})
    if isinstance(usage, dict):
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict) and _reasoning_tokens_observed(details.get("reasoning_tokens")):
            return "hidden"
    return None


def _detect_cache(resp: dict, is_anthropic: bool = False) -> bool | None:
    usage = resp.get("usage", {})
    if not isinstance(usage, dict):
        return None
    if is_anthropic:
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            if _positive_count_observed(usage.get(key)):
                return True
        return None
    ptd = usage.get("prompt_tokens_details")
    if isinstance(ptd, dict) and _positive_count_observed(ptd.get("cached_tokens")):
        return True
    if _positive_count_observed(usage.get("cache_read_input_tokens")):
        return True
    if _positive_count_observed(usage.get("prompt_cache_hit_tokens")):
        return True
    return None


def _extract_response_meta(resp: dict, is_anthropic: bool = False) -> dict:
    """The response metadata a probe publishes, sanitized at ingestion.

    One exit for every branch: the field collection below copies provider
    numbers (cached-token counts, and the fingerprint that ``parse_fingerprint``
    parses), and a value beyond int64 would otherwise make the live
    ``probe_result`` broadcast and the SQLite write raise. ``sanitize_json_text``
    is the same shape rule the row is stored with, so the served and stored
    ``response_meta`` cannot differ.
    """
    return sanitize_json_text(_response_meta_fields(resp, is_anthropic), MAX_PROBE_META_LEN)


def _response_meta_fields(resp: dict, is_anthropic: bool = False) -> dict:
    meta = {}
    if not isinstance(resp, dict):
        return meta
    if is_anthropic:
        usage = resp.get("usage", {})
        if isinstance(usage, dict):
            for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
                v = usage.get(key)
                if _positive_count_observed(v):
                    meta[key] = v
        model = resp.get("model")
        if isinstance(model, str) and model:
            meta["response_model"] = _cap_meta(model)
        return meta
    sf = resp.get("system_fingerprint")
    if isinstance(sf, str) and sf:
        meta["system_fingerprint"] = _cap_meta(sf)
    model = resp.get("model")
    if isinstance(model, str) and model:
        meta["response_model"] = _cap_meta(model)
    choices = resp.get("choices")
    if isinstance(choices, list) and choices:
        c0 = choices[0]
        if isinstance(c0, dict):
            fr = c0.get("finish_reason")
            if isinstance(fr, str):
                meta["finish_reason"] = _cap_meta(fr)
            msg = c0.get("message", {})
            if isinstance(msg, dict):
                # Mirror _detect_reasoning through the same helper: a key that
                # is present but null, empty, whitespace, or non-string
                # observed nothing. Presence alone must not assert reasoning.
                reasoning_field = _first_reasoning_field(msg)
                if reasoning_field is not None:
                    meta["reasoning_field"] = reasoning_field
    usage = resp.get("usage", {})
    if isinstance(usage, dict):
        ptd = usage.get("prompt_tokens_details")
        if isinstance(ptd, dict):
            ct = ptd.get("cached_tokens")
            if _positive_count_observed(ct):
                meta["cached_tokens"] = ct
        cr = usage.get("cache_read_input_tokens")
        if _positive_count_observed(cr):
            meta["cache_read_input_tokens"] = cr
        ph = usage.get("prompt_cache_hit_tokens")
        if _positive_count_observed(ph):
            meta["prompt_cache_hit_tokens"] = ph
    return meta


async def run_probe_test(model_key: str) -> dict:
    """Run all capability probes for a model and return the aggregated result.

    Returns a dict with success flag, detected capabilities (supports_tools,
    supports_vision, supports_structured_output, supports_cache, thinking),
    response metadata (system_fingerprint, served_model), and duration_ms.
    Returns early with an error dict if no provider config or api_url exists.
    """
    provider_cfg = _provider_for(model_key)
    if not provider_cfg:
        return {"error": "no provider config", "success": False}

    api_url = provider_cfg.get("api_url", "")
    if not api_url:
        return {"error": "no api_url", "success": False}

    api_key = provider_cfg.get("api_key", "")
    model_id = provider_cfg.get("model_id", "")
    custom_headers = provider_cfg.get("headers")
    base = api_url
    is_a = _is_anthropic(api_url)
    headers = _build_headers(api_key, is_a, custom_headers)
    client = st.get_http_client()
    timeout = st.c.test_timeout
    max_tokens = _resolve_max_tokens(provider_cfg, st.c.probe_max_tokens)
    token_param = _resolve_token_param(provider_cfg)

    t0 = time.monotonic()
    result = {
        "model_key": model_key,
        "provider": provider_cfg.get("name", ""),
        "success": True,
        "error": None,
    }

    supports_tools = None
    supports_vision = None
    supports_json = None
    detected_reasoning = None
    supports_cache = None
    system_fingerprint = None
    response_meta = {}
    served_model = None

    tools_r, vision_r, json_r = await asyncio.gather(
        _probe_tools(client, base, headers, model_id, timeout, max_tokens, is_a, token_param),
        _probe_vision(client, base, headers, model_id, timeout, max_tokens, is_a, token_param),
        _probe_json_mode(client, base, headers, model_id, timeout, max_tokens, is_a, token_param),
        return_exceptions=True,
    )

    _names = ("tools", "vision", "json_mode")
    _unwrapped = []
    for _name, _r in zip(_names, (tools_r, vision_r, json_r), strict=False):
        if isinstance(_r, Exception):
            log_error(f"Probe {_name} failed for {model_key}", _r)
            _unwrapped.append((None, None, None))
        elif isinstance(_r, BaseException):
            raise _r
        else:
            _unwrapped.append(_r)
    (tools_ok, tools_resp, tools_status), (vision_ok, vision_resp, vision_status), \
        (json_ok, json_resp, json_status) = _unwrapped

    # A probe only "succeeded" when at least one request produced a parsed
    # response. HTTP errors and transport exceptions leave resp=None, so a
    # fully failed run cannot be recorded as a successful probe.
    responses = [r for r in (tools_resp, vision_resp, json_resp) if isinstance(r, dict)]
    if not responses:
        statuses = sorted({s for s in (tools_status, vision_status, json_status) if s is not None})
        result["success"] = False
        result["error"] = _probe_failure_reason(statuses)

    supports_tools = tools_ok
    supports_json = json_ok
    supports_vision = vision_ok

    # One pass over the parsed responses, in the existing precedence order
    # (tools, json_mode, vision). Detection and metadata extraction read the
    # same responses here, so the two can no longer disagree: the old
    # per-probe chain never visited the vision branch, and a reasoning-only
    # vision answer published thinking=False beside
    # response_meta.reasoning_field="reasoning" (hiding the badge, vetoing a
    # declared thinking value, and making the audit skip reasoning evals).
    for resp in (tools_resp, json_resp, vision_resp):
        if not isinstance(resp, dict):
            continue
        meta = _extract_response_meta(resp, is_a)
        for key, value in meta.items():
            response_meta.setdefault(key, value)
        if detected_reasoning is None:
            detected_reasoning = _detect_reasoning(resp, is_a)
        if supports_cache is None:
            supports_cache = _detect_cache(resp, is_a)
        if system_fingerprint is None:
            system_fingerprint = meta.get("system_fingerprint")
        if served_model is None:
            served_model = meta.get("response_model")

    elapsed = time.monotonic() - t0

    result["supports_tools"] = supports_tools
    result["supports_vision"] = supports_vision
    result["supports_structured_output"] = supports_json
    result["supports_cache"] = supports_cache
    # No parsed response -> no opinion. A real response that was inspected and
    # carried no reasoning field is positive evidence of "no reasoning".
    if detected_reasoning is not None:
        thinking_value = True
    elif any(_response_exposes_reasoning_fields(r, is_a) for r in responses):
        thinking_value = False
    else:
        thinking_value = None
    result["thinking"] = thinking_value
    result["reasoning_field"] = detected_reasoning
    result["system_fingerprint"] = system_fingerprint
    result["response_meta"] = response_meta or None
    result["duration_ms"] = round(elapsed * 1000, 1)

    fp = parse_fingerprint(system_fingerprint)
    if fp:
        result["served_by"] = fp.get("engine")
        if "engine_version" in fp:
            result["engine_version"] = fp["engine_version"]
        if "tensor_parallel" in fp:
            result["tensor_parallel"] = fp["tensor_parallel"]
        if "quantization" in fp:
            result["quantization"] = fp["quantization"]
        if "fp_server" in fp:
            result["fp_server"] = fp["fp_server"]
        if "fp_features" in fp:
            result["fp_features"] = fp["fp_features"]

    if served_model and served_model != model_id:
        result["served_model"] = served_model

    return result

