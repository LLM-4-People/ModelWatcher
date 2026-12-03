"""Fetch and cache LLM model metadata from provider APIs and HuggingFace.

Provider-agnostic design: each model object from any provider API is flattened
into dotted field paths (e.g. ``metadata.pricing.input_per_million``), then
matched against a registry of known patterns that map to canonical field names
with optional transforms (unit conversion, type coercion, list-contains).

This eliminates per-provider parser functions and ``detect_provider_type()``.
New providers work automatically as long as their field paths match known
patterns; unknown paths are silently ignored.
"""

import asyncio
import contextlib
import contextvars
import functools
import json
import math
import re
import ssl
import time
from urllib.parse import urlsplit, urlunsplit

import httpx

import backend.state as st
from backend.security import (
    bound_provider_text,
    safe_url,
    scrub_urls,
    single_line,
    url_origin,
)
from backend.state import MODEL_INFO_FIELDS as _METADATA_FIELDS
from backend.state import log, log_error

# One owner for the HuggingFace origin. Every endpoint below is a path
# template resolved against it at call time, so a mirror, an enterprise
# endpoint, or a test server is a single value - no second host literal can
# drift from the first.
_HF_BASE = "https://huggingface.co"
_HF_SEARCH_PATH = "/api/models"
_HF_MODEL_PATH = "/api/models/{model_id}"
_HF_RAW_PATH = "/{model_id}/raw/main/{file}"


def _hf_url(path: str, **parts) -> str:
    """Resolve one HuggingFace endpoint against the single base owner."""
    return _HF_BASE.rstrip("/") + path.format(**parts)

_SERVED_BY_NAMES = frozenset({
    "vllm", "tgi", "triton", "ollama", "llamacpp", "llama.cpp",
    "text-generation-inference", "deepspeed", "tensorflow-serving",
    "torchserve", "kserve", "sagemaker", "modal", "lepton", "sglang",
})

_HF_FIELDS = frozenset((
    "description", "license", "owner", "context_window", "architecture",
    "quantization", "param_count", "tokenizer", "created",
))

# Identity columns name the row, not its content: a provider/model id is
# validated and bounded at its own trust boundary (registry / MAX_MODEL_KEY_LEN)
# and must never be shortened by the free-text metadata bound.
_METADATA_IDENTITY_FIELDS = frozenset({"model_key", "provider", "model_id"})


def _bound_text_fields(info: dict) -> dict:
    """Apply the one bounded provider-text rule to every free-text field.

    The bounded set is derived from the schema (``MODEL_INFO_FIELDS``) instead
    of restated: every string-valued canonical field except the identity
    columns is persisted and served to every client until retention. The rule is
    ``security.bound_provider_text`` on *every* string, not only the ones over
    the limit: a short value could still carry ESC, a bidi override, U+2028, or
    a lone surrogate, which sqlite3/orjson reject and which forged log lines.
    """
    for key, value in info.items():
        if (key in _METADATA_FIELDS and key not in _METADATA_IDENTITY_FIELDS
                and isinstance(value, str)):
            info[key] = bound_provider_text(value, st.MAX_PROVIDER_TEXT_LEN)
    return info


# Single numeric contract for canonical fields: (minimum, maximum), inclusive.
# Context/output windows and expert counts must be positive; prices may be zero
# but never negative. The price ceiling does two jobs: it keeps a value inside
# SQLite's int64 range after the integral-price rounding below, and it rejects
# prices no real model publishes (the most expensive published ones are in the
# hundreds of USD per million), so a unit mistake is dropped at ingestion
# instead of being displayed on the dashboard.
_MAX_PRICE = 10_000.0
_CANONICAL_NUMERIC_BOUNDS = {
    "context_window": (1, 100_000_000),
    "output_context": (1, 100_000_000),
    "input_price": (0.0, _MAX_PRICE),
    "output_price": (0.0, _MAX_PRICE),
    "cache_price": (0.0, _MAX_PRICE),
    "reasoning_price": (0.0, _MAX_PRICE),
    "image_price": (0.0, _MAX_PRICE),
    "created": (0.0, 4_102_444_800.0),
    "num_experts": (1, 1_000_000),
    "num_experts_per_tok": (1, 1_000_000),
    "num_shared_experts": (1, 1_000_000),
    "moe_intermediate_size": (1, 100_000_000),
}

# The price columns, derived from the one numeric contract. Ingestion rounds
# them, the read-path sanitiser drops them, and the v41 repair migration nulls
# them; all three read this tuple instead of restating a second price list.
PRICE_FIELDS = tuple(
    key for key in _CANONICAL_NUMERIC_BOUNDS if key.endswith("_price")
)
PRICE_BOUNDS = tuple(
    (key, *_CANONICAL_NUMERIC_BOUNDS[key]) for key in PRICE_FIELDS
)


def _valid_numeric(value, low, high) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if not math.isfinite(value):
        return False
    return low <= value <= high


def _out_of_bound_prices(info: dict) -> list[tuple[str, object]]:
    """Price entries in *info* that the canonical contract rejects.

    The comparison behind :func:`bounded_prices`: a finite number inside the
    inclusive bound. It never warns or repairs anything itself.
    """
    return [
        (key, info[key]) for key, low, high in PRICE_BOUNDS
        if key in info and not _valid_numeric(info[key], low, high)
    ]


# ``(model_key, field)`` pairs the serving projection has already reported.
# ``stats.build_model_info_detail()`` runs on every request, so without this a
# single warm cache entry would log on every poll. The set is bounded by the
# stored rows (one entry per model and price field) because only a row or a
# registered config override can put a price in front of the projection.
_served_price_warnings: set[tuple[str, str]] = set()


def bounded_prices(info: dict, *, model_key: str, warn_once: bool = False) -> dict:
    """Drop every canonical price in *info* that its bound rejects.

    One owner for the stored and served price rule. Ingestion drops an
    out-of-bound field through the same ``_CANONICAL_NUMERIC_BOUNDS`` table,
    ``db.load_all_model_info()`` applies it to a stored row, and
    ``stats.build_model_info_detail()`` applies it again at the serving
    projection: a hot code deploy never re-runs the lifespan, so a
    ``model_info_cache`` filled before the bound existed (and a row the v41
    repair migration has not reached yet) would otherwise publish the value.
    Fields are removed, never coerced or zeroed.

    ``warn_once`` is the serving behaviour: the pair ``(model_key, field)`` is
    reported at most once per process, because the projection runs per request.
    The loader runs once per process start and leaves it False, so a bad row is
    named on every boot until the migration repairs it.
    """
    rejected = _out_of_bound_prices(info)
    if not rejected:
        return info
    for key, _value in rejected:
        del info[key]
    if warn_once:
        reported = [
            (key, value) for key, value in rejected
            if (model_key, key) not in _served_price_warnings
        ]
        _served_price_warnings.update((model_key, key) for key, _ in rejected)
    else:
        reported = rejected
    if reported:
        log.warning(
            "Dropped out-of-bound price(s) for %s: %s",
            single_line(model_key),
            ", ".join(f"{key}={value!r}" for key, value in reported),
        )
    return info


_HF_ORG_PREFIXES = (
    "mistralai", "meta-llama", "google", "openai", "anthropic",
    "deepseek-ai", "Qwen", "CohereForAI", "mistral",
    "facebook", "microsoft", "stabilityai", "bigscience",
    "THUDM", "xiaomi", "minimaxai", "moonshotai", "zai-org",
    "deepseek", "nvidia", "NousResearch", "tencent", "Salesforce",
    "ibm-granite", "arcee-ai", "stepfun-ai", "amazon", "baidu",
    "upstage", "allenai", "Alibaba-NLP", "baseten",
)

_hf_canonical_cache: dict[str, dict] = {}
_hf_prefix_hint: dict[str, str] = {}

# A candidate probe is a network walk: `_hf_candidates` expands every dash
# prefix across every org prefix, which is 462 URLs for a long dashed model
# name. Only the first few are plausible, so the list is capped (bare and
# hinted candidates stay first).
_HF_MAX_CANDIDATES = 12
# Total wall-clock budget for one model's candidate loop. `http_connect_timeout`
# bounds one request, not a dozen of them; without this the loop can hold an
# enrichment slot for minutes. The search fallback is skipped after a timeout.
_HF_CANDIDATE_BUDGET_S = 30.0
# Canonical keys that resolved to no HuggingFace model, with the monotonic
# time they were remembered. Enrichment runs at every restart/reload, and a 404
# was never remembered, so each unresolved model re-probed the whole sequence
# forever. The entry expires: a transient network failure must not suppress
# enrichment for the rest of the process lifetime. Cleared by clear_hf_cache().
_HF_MISS_TTL_S = 3600.0
_hf_miss_cache: dict[str, float] = {}

_FETCH_CONCURRENCY = 6


def _fmt_params(n: int) -> str:
    if n >= 1_000_000_000_000:
        return f"{n / 1_000_000_000_000:.1f}T"
    if n >= 1_000_000_000:
        b = n / 1_000_000_000
        return f"{b:.0f}B" if b == int(b) else f"{b:.1f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.0f}M"
    return str(n)


# One plausibility bound for a parameter count. It is a bound on the *derived
# display text* (the field is formatted, not stored as a measurement), so it
# lives here rather than in _CANONICAL_NUMERIC_BOUNDS, whose entries are column
# values. 1e15 is already junk: the largest real models are ~1e13.
_MAX_PARAM_COUNT = 1_000_000_000_000_000


def _param_count_from_number(v) -> str | None:
    """Format a provider-supplied parameter count, or None when implausible.

    The bound is checked *before* ``int()`` and before any float conversion:
    ``_fmt_params(10**400)`` overflows float division, and even
    ``math.isfinite(10**400)`` raises ``OverflowError``, so a huge int must be
    rejected by an int-space comparison. A bool is an int subclass (``True``
    would become "1") and NaN/inf are not counts, so both are rejected too.
    """
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if not (1 <= v <= _MAX_PARAM_COUNT):
        return None
    return _fmt_params(int(v))


def _as_int(v) -> int | None:
    # bool is an int subclass: True would become context_window=1, a fake
    # measurement invented from a provider flag.
    if isinstance(v, bool):
        return None
    try:
        return int(v)
    except (ValueError, TypeError, OverflowError):
        return None


def _as_float(v) -> float | None:
    """Coerce to a finite float. NaN and +/-inf are not metadata values.

    ``bool`` is an ``int`` subclass, so ``float(True)`` is ``1.0``: a provider
    flag would become a real price or date. Every numeric field (the identity
    price rules, the unit-conversion transforms, and ``created``) goes through
    here, so the rejection is applied once at the owner rather than per rule.
    """
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (ValueError, TypeError, OverflowError):
        return None
    return f if math.isfinite(f) else None


_TRUE_BOOL_STRINGS = frozenset(("true", "1", "yes", "on", "enabled"))
_FALSE_BOOL_STRINGS = frozenset(("false", "0", "no", "off", "disabled"))


def _as_bool(v) -> bool | None:
    """Coerce a provider boolean. Unknown spellings are None, never False.

    A provider that sends ``"on"`` or ``"enabled"`` must not have a correct
    stored capability overwritten with an explicit negative.
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            return None
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in _TRUE_BOOL_STRINGS:
            return True
        if s in _FALSE_BOOL_STRINGS:
            return False
    return None


def _list_contains(haystack, needle: str) -> bool | None:
    if not isinstance(haystack, list):
        return None
    return needle in haystack


def _list_join(v) -> str | None:
    if isinstance(v, str):
        return v if v.strip() else None
    if isinstance(v, list):
        items = [str(x).strip() for x in v if str(x).strip()]
        # An empty list means "not declared", never an empty modalities string
        # that would overwrite a real declared value on an overwrite update.
        return ", ".join(items) if items else None
    return None


def _per_token_to_per_m(v) -> float | None:
    """Rescale a price the provider quoted per token.

    Only the fields whose documented unit is per token use this
    (`pricing.prompt`/`completion`/`input_cache_read`/`internal_reasoning`).
    The bare `pricing.input`/`output`/`cached_input` names are already per
    million and must keep `_as_float`.
    """
    f = _as_float(v)
    if f is not None:
        return f * 1_000_000
    return None


def _cents_to_dollar(v) -> float | None:
    f = _as_float(v)
    if f is not None:
        return f / 100
    return None


def _microcents_to_dollar(v) -> float | None:
    """Wafer quotes one millionth of a cent: 1,000,000 microcents = $0.01."""
    f = _as_float(v)
    if f is not None:
        return f / 100_000_000
    return None


def _per_1k_to_per_m(v) -> float | None:
    f = _as_float(v)
    if f is not None:
        return f * 1000
    return None


def _owned_by_to_served_by_or_owner(v) -> dict | None:
    if not isinstance(v, str) or not v:
        return None
    if v.lower() in _SERVED_BY_NAMES:
        return {"served_by": v}
    return {"owner": v}


def _list_contains_tools(v) -> bool | None:
    result = _list_contains(v, "tools")
    return result if result is True else None


def _input_modalities_contains_image(v) -> bool | None:
    result = _list_contains(v, "image")
    return result if result is True else None


def _capabilities_list_has_vision(v) -> bool | None:
    if isinstance(v, list) and "vision" in v:
        return True
    return None


def _capabilities_list_has_tools(v) -> bool | None:
    if isinstance(v, list) and "tools" in v:
        return True
    return None


def _capabilities_list_has_thinking(v) -> str | None:
    if isinstance(v, list) and "thinking" in v:
        return "enabled"
    return None


def _extract_modality_str(v) -> str | None:
    return _list_join(v)


def _thinking_from_bool(v) -> str | None:
    b = _as_bool(v)
    if b is True:
        return "enabled"
    return None


_QUANT_ALIASES = {
    "compressed-tensors": "CT",
    "compressed_tensors": "CT",
    "gptq": "GPTQ",
    "awq": "AWQ",
    "gguf": "GGUF",
    "bitsandbytes": "BnB",
    "bnb": "BnB",
    "fp8": "FP8",
    "int8": "INT8",
    "int4": "INT4",
    "nf4": "NF4",
    "marlin": "Marlin",
    "moe": "MoE",
    "aqlm": "AQLM",
    "hqq": "HQQ",
    "eetq": "EETQ",
    "quanto": "Quanto",
    "fbgemm": "FBGEMM",
    "bitblas": "BitBLAS",
}


def _quantization_from_str(v) -> str | None:
    if not isinstance(v, str) or not v:
        return None
    if v.lower() in ("none", "fp32", "fp16", "bf16", ""):
        return None
    return _QUANT_ALIASES.get(v.lower(), v)


def _param_count_from_str(v) -> str | None:
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip().replace(",", "")
    n = _as_int(s)
    if n is not None:
        # A 400-digit integer parses fine but is not a parameter count; it must
        # not reach _fmt_params (and must never fall through to float()).
        return _param_count_from_number(n)
    try:
        val = float(s)
    except (ValueError, TypeError):
        # Human-readable sizes such as "7.6B" stay verbatim. The value is
        # provider-controlled, so a URL it embeds is reduced to its origin.
        log.debug("Model info: parameter_size %r is not numeric - kept verbatim",
                  scrub_urls(s[:64]))
        return v if v.strip() else None
    except OverflowError:
        log.debug("Model info: parameter_size %r overflows a float - dropped",
                  scrub_urls(s[:64]))
        return None
    if not math.isfinite(val) or val <= 0 or val > _MAX_PARAM_COUNT:
        return None
    return _fmt_params(round(val))


def _flatten(obj, prefix: str = "") -> dict[str, object]:
    result = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            child_prefix = f"{prefix}{k}." if prefix else f"{k}."
            if isinstance(v, dict):
                result.update(_flatten(v, child_prefix))
            elif isinstance(v, list):
                for i, item in enumerate(v):
                    idx_prefix = f"{prefix}{k}[{i}]."
                    if isinstance(item, dict):
                        result.update(_flatten(item, idx_prefix))
                    else:
                        result[f"{prefix}{k}[{i}]"] = item
                result[f"{prefix}{k}"] = v
            else:
                result[f"{prefix}{k}"] = v
    return result


class FieldRule:
    __slots__ = ("canonical", "pattern", "priority", "transform")

    def __init__(self, pattern: str, canonical: str, transform=None, priority: int = 0):
        self.pattern = pattern
        self.canonical = canonical
        self.transform = transform
        self.priority = priority


# The payload-level unit aliases, declared once. Both spellings are the same
# observation and carry the same priority, so `_precedence()`'s pattern
# tie-break (not the provider's JSON key order) decides the winner when a
# payload declares both. The winning unit decides whether the winning
# per-token price rule's 1e6 multiplier is undone; an absent declaration is
# absent, never a fallback.
_PRICING_UNIT_RULES: tuple[FieldRule, ...] = (
    FieldRule("pricing.unit", "_pricing_unit", None),
    FieldRule("metadata.pricing.unit", "_pricing_unit", None),
)


_SUFFIX_RULES: list[FieldRule] = [
    FieldRule("context_length", "context_window", _as_int, 1),
    FieldRule("max_context_length", "context_window", _as_int, 1),
    FieldRule("max_output_tokens", "output_context", _as_int, 1),
    FieldRule("general.architecture", "architecture", None, 1),
    FieldRule("general.parameter_count", "param_count", _param_count_from_number, 1),
    FieldRule("embedding_length", "_skip", None, 0),
]


_RULES: list[FieldRule] = [
    FieldRule("context_length", "context_window", _as_int),
    FieldRule("context_window", "context_window", _as_int),
    FieldRule("context_size", "context_window", _as_int),
    FieldRule("max_model_len", "context_window", _as_int),
    FieldRule("top_provider.context_length", "context_window", _as_int, 1),
    FieldRule("metadata.limits.max_context_length", "context_window", _as_int, 1),
    FieldRule("wafer.context_length", "context_window", _as_int, 1),
    FieldRule("max_completion_tokens", "output_context", _as_int),
    FieldRule("max_output_tokens", "output_context", _as_int),
    # Autoloops nests the limits one level deeper (`max_context_length.value`,
    # `max_length.value`); the suffix rules above only see the bare names.
    FieldRule("max_context_length.value", "context_window", _as_int, 1),
    FieldRule("max_length.value", "output_context", _as_int, 1),
    FieldRule("top_provider.max_completion_tokens", "output_context", _as_int, 1),
    FieldRule("metadata.limits.max_output_tokens", "output_context", _as_int, 1),

    FieldRule("supports_vision", "supports_vision", _as_bool),
    FieldRule("supportsImageInput", "supports_vision", _as_bool),
    FieldRule("capabilities.vision", "supports_vision", _as_bool, 1),
    FieldRule("metadata.capabilities.vision", "supports_vision", _as_bool, 1),
    FieldRule("wafer.capabilities.vision", "supports_vision", _as_bool, 1),
    FieldRule("architecture.input_modalities", "supports_vision", _input_modalities_contains_image, 1),
    FieldRule("capabilities", "supports_vision", _capabilities_list_has_vision, 2),

    FieldRule("supports_tools", "supports_tools", _as_bool),
    FieldRule("supportsTools", "supports_tools", _as_bool),
    FieldRule("capabilities.function_calling", "supports_tools", _as_bool, 1),
    FieldRule("capabilities.tool_calling", "supports_tools", _as_bool, 1),
    FieldRule("capabilities.tools", "supports_tools", _as_bool, 1),
    FieldRule("capabilities.parallel_tool_calls", "supports_tools", _as_bool, 1),
    FieldRule("metadata.capabilities.tools", "supports_tools", _as_bool, 1),
    FieldRule("wafer.capabilities.tools", "supports_tools", _as_bool, 1),
    FieldRule("supported_features", "supports_tools", _list_contains_tools, 2),
    FieldRule("supported_parameters", "supports_tools", _list_contains_tools, 1),
    FieldRule("capabilities", "supports_tools", _capabilities_list_has_tools, 2),

    FieldRule("supports_cache", "supports_cache", _as_bool),
    FieldRule("supportsCache", "supports_cache", _as_bool),

    FieldRule("supports_structured_output", "supports_structured_output", _as_bool),
    FieldRule("capabilities.structured_output", "supports_structured_output", _as_bool, 1),
    FieldRule("metadata.capabilities.json_mode", "supports_structured_output", _as_bool, 1),
    FieldRule("supported_parameters", "supports_structured_output",
              lambda v: True if isinstance(v, list) and "response_format" in v else None, 1),

    # Two disjoint pricing families, and the field name carries the unit. The
    # bare `input`/`output`/`cached_input` names are quoted per MILLION tokens
    # (Aster, Umans, Inco); only `prompt`/`completion`/`input_cache_read` are
    # per token (Engy). Rescaling the bare names as per token published a $1/M
    # price as 1,000,000 and dropped every $4/M output through the bound above.
    # A unit-bearing spelling outranks both families, so a payload that states
    # its unit always wins. CoralBricks and RunInfra publish those unit-bearing
    # cache spellings too (`cached_input_per_m`, `cached_input_price_usd_per_mtok`).
    FieldRule("pricing.prompt", "input_price", _per_token_to_per_m),
    FieldRule("pricing.input", "input_price", _as_float),
    FieldRule("pricing.input_per_m", "input_price", _as_float, 2),
    FieldRule("pricing.input_per_million_tokens_usd", "input_price", _as_float, 2),
    FieldRule("metadata.pricing.input_per_million", "input_price", _as_float, 1),
    FieldRule("wafer.pricing.input_cents_per_million", "input_price", _cents_to_dollar, 1),

    FieldRule("pricing.completion", "output_price", _per_token_to_per_m),
    FieldRule("pricing.output", "output_price", _as_float),
    FieldRule("pricing.output_per_m", "output_price", _as_float, 2),
    FieldRule("pricing.output_per_million_tokens_usd", "output_price", _as_float, 2),
    FieldRule("metadata.pricing.output_per_million", "output_price", _as_float, 1),
    FieldRule("wafer.pricing.output_cents_per_million", "output_price", _cents_to_dollar, 1),

    FieldRule("pricing.input_cache_read", "cache_price", _per_token_to_per_m),
    FieldRule("pricing.cached_input", "cache_price", _as_float),
    FieldRule("pricing.cached_input_per_m", "cache_price", _as_float, 2),
    FieldRule("pricing.cached_input_price_usd_per_mtok", "cache_price", _as_float, 2),
    FieldRule("pricing.cached_input_price", "cache_price", _as_float, 1),
    FieldRule("pricing.cached_input_per_million_tokens_usd", "cache_price", _as_float, 2),
    FieldRule("pricing.cacheReadInputPer1kTokens", "cache_price", _per_1k_to_per_m),
    FieldRule("wafer.pricing.cache_read_cents_per_million", "cache_price", _cents_to_dollar, 1),
    # Wafer's precise field is one millionth of a cent per million tokens. It
    # outranks the cents field: DeepSeek publishes 800,000 microcents (0.008)
    # beside 1 cent (0.01), and the rounded cents price was 25% high.
    FieldRule("wafer.pricing.cache_read_microcents_per_million", "cache_price",
              _microcents_to_dollar, 2),
    FieldRule("metadata.pricing.cached_input_per_million", "cache_price", _as_float, 1),

    FieldRule("pricing.internal_reasoning", "reasoning_price", _per_token_to_per_m),
    FieldRule("pricing.image", "image_price", _as_float),

    FieldRule("display_name", "display_name", None),
    FieldRule("displayName", "display_name", None),
    FieldRule("name", "display_name", None, 1),
    FieldRule("metadata.display_name", "display_name", None, 1),
    FieldRule("wafer.display_name", "display_name", None, 1),

    FieldRule("description", "description", None),
    FieldRule("metadata.description", "description", None, 1),
    FieldRule("wafer.description", "description", None, 1),

    FieldRule("created", "created", _as_float),
    FieldRule("owned_by", "owned_by", None),

    FieldRule("architecture.modality", "modalities", _extract_modality_str, 1),
    FieldRule("architecture.output_modalities", "modalities", _extract_modality_str),
    FieldRule("modalities", "modalities", _list_join),
    FieldRule("modality", "modalities", _list_join),

    FieldRule("architecture.tokenizer", "tokenizer", None),
    FieldRule("tokenizer", "tokenizer", None),

    FieldRule("license", "license", None),

    FieldRule("capabilities.reasoning", "thinking", _thinking_from_bool, 1),
    FieldRule("metadata.capabilities.reasoning", "thinking", _thinking_from_bool, 1),
    FieldRule("metadata.capabilities.reasoning_effort", "thinking",
              lambda v: "effort" if _as_bool(v) is True else None, 1),
    FieldRule("wafer.capabilities.reasoning", "thinking", _thinking_from_bool, 1),
    FieldRule("thinking", "thinking", _thinking_from_bool),
    FieldRule("supports_reasoning", "thinking", _thinking_from_bool),
    FieldRule("reasoning", "thinking", _thinking_from_bool),
    FieldRule("capabilities", "thinking", _capabilities_list_has_thinking, 2),

    FieldRule("details.quantization_level", "quantization", _quantization_from_str, 1),
    FieldRule("quantization", "quantization", _quantization_from_str),
    FieldRule("quant", "quantization", _quantization_from_str),
    FieldRule("precision", "quantization", _quantization_from_str),
    FieldRule("weight_format", "quantization", _quantization_from_str),

    FieldRule("details.family", "architecture", None, 1),
    FieldRule("model_type", "architecture", None),
    FieldRule("wafer.provider", "owner", None, 1),
    FieldRule("metadata.provider", "owner", None, 1),

    FieldRule("details.parameter_size", "param_count", _param_count_from_str, 1),
    FieldRule("total_params", "param_count", _param_count_from_number),
    FieldRule("num_params", "param_count", _param_count_from_number),
    FieldRule("parameter_count", "param_count", _param_count_from_number),
    FieldRule("params", "param_count", _param_count_from_number),

    FieldRule("served_by", "served_by", None),
    FieldRule("server", "served_by", None),
    FieldRule("backend", "served_by", None),
    FieldRule("engine", "served_by", None),
    FieldRule("inference_engine", "served_by", None),

    *_PRICING_UNIT_RULES,
    FieldRule("pricing.currency", "_skip", None),
    FieldRule("metadata.pricing.currency", "_skip", None),
    FieldRule("wafer.pricing.currency", "_skip", None),

    FieldRule("hugging_face_id", "_huggingface_id", None),
    FieldRule("metadata.huggingface_id", "_huggingface_id", None),

    FieldRule("num_experts", "num_experts", _as_int),
    FieldRule("n_routed_experts", "num_experts", _as_int),
    FieldRule("num_local_experts", "num_experts", _as_int),
    FieldRule("num_experts_per_tok", "num_experts_per_tok", _as_int),
    FieldRule("n_shared_experts", "num_shared_experts", _as_int),
    FieldRule("moe_intermediate_size", "moe_intermediate_size", _as_int),
]

_RULE_INDEX: dict[str, list[FieldRule]] = {}
for _r in _RULES:
    _RULE_INDEX.setdefault(_r.pattern, []).append(_r)


# The undo half of the per-token -> per-million conversion. Derived from the
# rule table so a per-token price cannot be added without it: `reasoning_price`
# used to be missing here and published a $1/M provider price as 1,000,000
# (or dropped $3/M and above through the canonical bounds check). Membership is
# tested against the *winning* rule's own pattern, never against a set that
# outlives the rule that populated it.
_PER_TOKEN_PRICING_PATHS = frozenset(
    rule.pattern
    for rule in (*_RULES, *_SUFFIX_RULES)
    if rule.transform is _per_token_to_per_m
)

# The present-as-null probe set for cache pricing is derived from the same
# table: a payload that publishes a cache field as null still declares that the
# model has a cache, so the input price is used as its fallback below. A second
# hand-maintained list also missed every spelling added after it was written.
_CACHE_PRICING_PATHS = frozenset(
    rule.pattern
    for rule in (*_RULES, *_SUFFIX_RULES)
    if rule.canonical == "cache_price"
)


_SUFFIX_INDEX: dict[str, list[FieldRule]] = {}
for _sr in _SUFFIX_RULES:
    _SUFFIX_INDEX.setdefault(_sr.pattern, []).append(_sr)


def _precedence(priority: int, pattern: str) -> tuple[int, str]:
    """The total order that decides a canonical field when rules compete.

    Priority first (higher wins), then the rule's own pattern text. The pattern
    is the tie-break rather than ``flat`` insertion order because that order is
    the provider's JSON key order: a payload carrying both a per-token
    `pricing.prompt` and a per-million `pricing.input` used to publish whichever
    arrived first. An empty pattern is a derived mapping (``owned_by``) and
    ranks below every explicit rule.
    """
    return (-priority, pattern or "\uffff")


def _apply_rule(rule: FieldRule, value, best: dict) -> str | None:
    """Apply one rule to ``best``, keeping the winning priority and its source path.

    The source path is stored beside the value so a later consumer can ask which
    rule produced the surviving value (the per-million undo needs exactly that).
    A payload-level unit declaration is an observation like any price: it
    competes on the same priority table and keeps its provenance, so a
    conflicting alias cannot be decided by the provider's JSON key order.
    """
    canonical = rule.canonical

    if canonical == "_skip":
        return None
    if canonical == "_huggingface_id":
        return None
    if canonical == "owned_by":
        mapped = _owned_by_to_served_by_or_owner(value)
        if mapped:
            for k, v in mapped.items():
                existing = best.get(k)
                if existing is None or existing[0] < 0:
                    best[k] = (0, v, "")
        return None

    if rule.transform:
        transformed = rule.transform(value)
        # A transform can turn a present-but-empty input (e.g. modalities: [])
        # into "", which is not a declaration. Drop it after the transform as
        # well as before, so an overwrite update cannot erase a stored value.
        if transformed is None or (isinstance(transformed, str) and not transformed.strip()):
            return None
    else:
        transformed = value

    existing = best.get(canonical)
    if existing is None or _precedence(rule.priority, rule.pattern) < _precedence(
        existing[0], existing[2]
    ):
        # (priority, value, source pattern) travel together: replacing the value
        # replaces its provenance too, so the undo below can never act on a
        # rule that no longer owns the field.
        best[canonical] = (rule.priority, transformed, rule.pattern)
    return canonical


# Autoloops publishes each price inside a modality array entry, with the role
# and unit in sibling fields of the same entry:
#   "input_modalities": [{"type": "text", "pricing": [
#       {"type": "prompt", "unit": "token", "cost_usd": 1.41e-7}]}]
# `_flatten()` turns that into `input_modalities[0].pricing[0].cost_usd`, which
# names no role and no unit; a dotted-path rule cannot see the siblings, so this
# named extractor reads all three fields and feeds them through `_apply_rule`
# (the same competition, bounds, and provenance as every table rule). Only the
# `token` unit is accepted: a `cost_usd` in any other unit is left unmatched
# rather than guessed at. The entry's own `unit` is the authoritative
# declaration, so the payload-level `pricing.unit` undo does not apply here.
_MODALITY_PRICING_PATH_RE = re.compile(
    r"^(?P<entry>.+_modalities\[\d+\]\.pricing\[\d+\])\.cost_usd$"
)
_MODALITY_PRICING_ROLES = {
    "prompt": ("input_price", _per_token_to_per_m),
    "completion": ("output_price", _per_token_to_per_m),
    "cached_prompt": ("cache_price", _per_token_to_per_m),
}


def _apply_modality_pricing(flat: dict[str, object], best: dict) -> None:
    for path, value in flat.items():
        match = _MODALITY_PRICING_PATH_RE.match(path)
        if not match:
            continue
        entry = match.group("entry")
        role = flat.get(f"{entry}.type")
        unit = flat.get(f"{entry}.unit")
        if not isinstance(role, str) or not isinstance(unit, str):
            continue
        if unit.strip().lower() != "token" or value is None:
            continue
        mapping = _MODALITY_PRICING_ROLES.get(role)
        if mapping is None:
            continue
        canonical, transform = mapping
        # Priority 2: the entry states its own unit, like the other
        # unit-bearing pricing spellings.
        _apply_rule(FieldRule(path, canonical, transform, 2), value, best)


def _apply_pricing_unit(best: dict[str, tuple[int, object, str]], pricing_unit) -> dict[str, object]:
    """Project the winning values, undoing a per-token price once when declared.

    ``per_million_tokens`` says the provider already quoted per million, so a
    *per-token* rule's 1e6 multiplier has to be undone. The decision is made per
    field from the winning rule's own path: a set accumulated while a
    lower-priority per-token rule held the field outlived the per-million rule
    that replaced it and divided the survivor a second time (0.5 -> 0). A
    per-million winner was never multiplied, so it is published verbatim.
    ``pricing_unit`` is the value of the unit observation that won the
    ``_pricing_unit`` competition; an absent declaration is ``None``.
    """
    undo_per_million = pricing_unit == "per_million_tokens"
    info: dict[str, object] = {}
    for canonical, (_priority, value, source) in best.items():
        if undo_per_million and source in _PER_TOKEN_PRICING_PATHS and isinstance(value, (int, float)):
            value = value / 1_000_000
        info[canonical] = value
    return info


# The five canonical price columns; the rounding and the bound pass below both
# iterate this one tuple, so a new price column cannot be added to one and not
# the other.


def _finalize_prices(info: dict, cache_pricing_present_as_null: bool) -> None:
    """Apply the canonical bounds, the six-decimal rounding, and cache inference.

    One validation point for the numeric contract: transforms can overflow a
    finite input to inf (per-token multipliers), so the bounds run before the
    rounding that used to raise on NaN/inf. A payload that publishes a cache
    field as ``null`` still declares a cache, so the input price becomes its
    fallback and ``supports_cache`` follows.
    """
    for key, (low, high) in _CANONICAL_NUMERIC_BOUNDS.items():
        if key in info and not _valid_numeric(info[key], low, high):
            del info[key]

    for key in PRICE_FIELDS:
        if key in info and isinstance(info[key], float):
            rounded = round(info[key], 6)
            info[key] = int(rounded) if rounded == int(rounded) else rounded

    if "cache_price" in info and "supports_cache" not in info:
        info["supports_cache"] = 1

    if "cache_price" not in info and cache_pricing_present_as_null and "input_price" in info:
        info["cache_price"] = info["input_price"]
        if "supports_cache" not in info:
            info["supports_cache"] = 1


def extract_model_info(flat: dict[str, object]) -> dict:
    """Match flattened provider-API field paths against the rule registry and return canonical model info.

    Resolves competing field sources by priority, applies unit-conversion
    transforms, and infers supports_cache from cache pricing presence.
    """
    # canonical -> (winning priority, value, pattern of the rule that won)
    best: dict[str, tuple[int, object, str]] = {}
    cache_pricing_present_as_null = False

    for path, value in flat.items():
        if value is None:
            if path in _CACHE_PRICING_PATHS:
                cache_pricing_present_as_null = True
            continue
        if isinstance(value, str) and value == "":
            continue

        matched = False
        rules = _RULE_INDEX.get(path)
        if rules:
            for rule in rules:
                if rule.pattern == path:
                    _apply_rule(rule, value, best)
                    matched = True

        if not matched and "." in path:
            parts = path.rsplit(".", 1)
            tail = parts[-1]

            suffix_rules = _SUFFIX_INDEX.get(tail)
            if suffix_rules:
                for sr in suffix_rules:
                    if sr.pattern == tail:
                        _apply_rule(sr, value, best)
                        matched = True
                        break

            if not matched and path.count(".") >= 2:
                rparts = path.rsplit(".", 2)
                compound = ".".join(rparts[-2:])
                suffix_rules2 = _SUFFIX_INDEX.get(compound)
                if suffix_rules2:
                    for sr in suffix_rules2:
                        if sr.pattern == compound:
                            _apply_rule(sr, value, best)
                            break

    _apply_modality_pricing(flat, best)
    unit_observation = best.pop("_pricing_unit", None)
    pricing_unit = unit_observation[1] if unit_observation else None
    info = _apply_pricing_unit(best, pricing_unit)
    _finalize_prices(info, cache_pricing_present_as_null)

    # One ingestion choke point for the free-text contract: every FieldRule
    # (description/display_name at any path priority) is bounded here, before
    # the value can reach SQLite or an API response.
    _bound_text_fields(info)
    return {k: v for k, v in info.items() if k in _METADATA_FIELDS and v is not None}


def parse_model_object(model_obj: dict) -> dict:
    """Flatten a raw provider API model object and extract canonical model info."""
    flat = _flatten(model_obj)
    return extract_model_info(flat)


def _build_headers(api_key: str, custom_headers: dict | None = None) -> dict:
    headers = {"Authorization": f"Bearer {api_key}"}
    if custom_headers:
        headers.update(custom_headers)
    return headers


def _metadata_timeout() -> float:
    """The one owner of the metadata request budget.

    ``server.http_connect_timeout`` governs every listing, detail, Ollama, and
    HuggingFace request; no call site gets to invent a budget of its own.
    """
    return st.c.http_connect_timeout


# ── Expected external failures ──────────────────────────────────────────────
# The funnel below talks to provider APIs and HuggingFace over the public
# internet. A wrong-name certificate, a DNS blip, a peer that closes the
# connection, or the request budget expiring is an expected external
# condition, not a defect in this process. One enrichment pass can try
# hundreds of URLs (64 models x 12 HuggingFace candidates, plus every
# provider's listing), so one failed request prints exactly one bounded
# WARNING line - origin, request kind, exception class, first message line -
# and never a traceback. The caller keeps the exception contract it always
# had, so the fetch continues to the next candidate/model. Nothing is retried.
#
# The tables are the one owner of the classification (order matters:
# SSLCertVerificationError is an SSLError subclass, so the specific label
# wins). Anything not in either table is a defect in this process and keeps
# its ERROR traceback at the call site.
_METADATA_FAILURE_DETAIL_LEN = 200

_METADATA_TRANSPORT_FAILURES: tuple[tuple[type[BaseException], str], ...] = (
    (httpx.ConnectError, "connect"),
    (httpx.ConnectTimeout, "connect timeout"),
    (httpx.ReadTimeout, "read timeout"),
    (httpx.WriteTimeout, "write timeout"),
    (httpx.PoolTimeout, "pool timeout"),
    (httpx.RemoteProtocolError, "remote protocol"),
    (httpx.ReadError, "read"),
    (httpx.WriteError, "write"),
    (ssl.SSLCertVerificationError, "TLS certificate"),
    (ssl.SSLError, "TLS"),
    (TimeoutError, "timeout"),
)

# A body the peer sent but this process cannot decode: expected as well, but it
# is raised after the request succeeded, so the call site reports it.
_METADATA_DECODE_FAILURES: tuple[tuple[type[BaseException], str], ...] = (
    (httpx.DecodingError, "decode"),
    (json.JSONDecodeError, "decode"),
    (UnicodeError, "decode"),
)

# Origins that hit an expected failure inside the current enrichment pass.
# Task-scoped, not process-global: a reload cancels the previous enrichment
# task while the next one starts, and the cancelled task's teardown must never
# clear the live pass. Only the HuggingFace miss cache reads it: a network
# failure says nothing about whether a model exists, so it must not become a
# negative cache entry.
_metadata_failed_origins: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar(
    "model_info_metadata_failed_origins", default=None)


@contextlib.contextmanager
def _metadata_pass():
    """Scope expected-failure bookkeeping to one enrichment pass.

    A nested entry point joins the pass that is already running, so calling
    ``fetch_provider_models`` directly still gets a pass of its own without
    splitting an outer pass in two.
    """
    current = _metadata_failed_origins.get()
    if current is not None:
        yield current
        return
    origins: set[str] = set()
    token = _metadata_failed_origins.set(origins)
    try:
        yield origins
    finally:
        _metadata_failed_origins.reset(token)


def _metadata_pass_scope(func):
    """Run one metadata entry point inside the per-pass bookkeeping."""

    @functools.wraps(func)
    async def scoped(*args, **kwargs):
        with _metadata_pass():
            return await func(*args, **kwargs)

    return scoped


def _metadata_origin(url: str) -> str:
    """The log-safe identity of a metadata endpoint: origin only, never a path."""
    return url_origin(url, "unknown origin")


def _metadata_failure_label(
    exc: BaseException,
    table: tuple[tuple[type[BaseException], str], ...],
) -> str | None:
    """``label`` for the first class in ``table`` that ``exc`` matches, else None."""
    for cls, label in table:
        if isinstance(exc, cls):
            return label
    return None


def _metadata_failure_detail(exc: BaseException) -> str:
    """The first bounded line of an exception message, with URLs reduced to origin."""
    text = str(exc)
    first = text.splitlines()[0] if text else ""
    return scrub_urls(first, _METADATA_FAILURE_DETAIL_LEN)


def _warn_metadata_failure(
    url: str, kind: str, label: str, exc: BaseException,
    detail: str | None = None,
) -> None:
    """Print the one WARNING line for an expected external failure.

    Origin only: a provider key can ride in ``?key=`` and a path can be a
    bearer token, so neither reaches the line. ``scrub_urls`` renders any URL
    echoed in the exception message the same way, and ``single_line`` keeps a
    hostile message from forging a second line. No ``exc_info``: this is an
    environment condition, not a defect in this process.
    """
    origin = _metadata_origin(url)
    state = _metadata_failed_origins.get()
    if state is not None:
        state.add(origin)
    detail = detail or _metadata_failure_detail(exc) or label
    log.warning(
        "Model info: %s %s request failed (%s): %s",
        origin,
        single_line(kind, 64),
        single_line(type(exc).__name__, 80),
        detail,
    )


def _log_metadata_error(context: str, exc: BaseException, url: str | None = None,
                        kind: str = "metadata") -> None:
    """Report one metadata failure at its own level.

    A transport/TLS/budget failure was already reported by the funnel, and a
    decode failure is reported here (it happens after the request returned),
    both as exactly one WARNING without a traceback. Anything else is a defect
    in this process and keeps its ERROR traceback.
    """
    if _metadata_failure_label(exc, _METADATA_TRANSPORT_FAILURES) is not None:
        return
    label = _metadata_failure_label(exc, _METADATA_DECODE_FAILURES)
    if label is not None:
        _warn_metadata_failure(url or "", kind, label, exc)
        return
    log_error(context, exc)


def _host_unstable(origin: str) -> bool:
    """Whether this pass saw an expected failure for ``origin``."""
    state = _metadata_failed_origins.get()
    return state is not None and origin in state


# Headers that described the wire encoding of the streamed body. The rebuilt
# response carries the already-decoded bytes, so forwarding them would make a
# consumer decode twice or trust a stale length.
_REBUILT_RESPONSE_HEADERS = frozenset({
    "content-encoding", "content-length", "transfer-encoding",
})


async def _metadata_request(client, method: str, url: str, timeout: float,
                            *, kind: str = "metadata", truncate: bool = False, **kwargs):
    """Issue one bounded metadata request and return a materialised response.

    The response is streamed so ``state.read_capped_body`` can refuse (parser
    mode: ``truncate=False``) or truncate (bounded-text mode) a body at
    ``MAX_METADATA_BODY_BYTES`` instead of buffering whatever a provider or
    HuggingFace sends. Redirects are followed here one hop at a time, so httpx
    never buffers a redirect body on our behalf.

    ``timeout`` is the budget for the *whole* call - every redirect hop and the
    body read - not just each individual socket read. httpx applies its timeout
    per operation, so a provider sending one byte every 9 s kept a fetch slot
    for 72 s with a 10 s budget (``_FETCH_CONCURRENCY`` slots, so six drips
    starved metadata entirely). The per-read timeout stays in place; the outer
    deadline bounds the loop that repeats it.

    One request, one line: an exception in ``_METADATA_TRANSPORT_FAILURES``
    (connect/read/write/pool timeouts, unreachable or reset hosts, TLS
    verification, the whole-call budget) prints exactly one WARNING naming the
    origin and ``kind``, then propagates unchanged, so every caller keeps
    seeing the original exception type (``TimeoutError``,
    ``httpx.ConnectError``, ...) and the next candidate/model is still tried.
    Nothing here retries. A defect in this process is not in the table and
    reaches the call site's ERROR traceback.
    """
    follow_redirects = kwargs.pop("follow_redirects", False)
    request = client.build_request(method, url, timeout=timeout, **kwargs)
    hops = 0
    resp = None
    try:
        async with asyncio.timeout(timeout):
            while True:
                resp = await client.send(request, stream=True, follow_redirects=False)
                if not (follow_redirects and resp.has_redirect_location
                        and resp.next_request is not None):
                    break
                # Read the next request before closing the response it belongs
                # to, then release this hop's body without buffering it.
                next_request = resp.next_request
                await resp.aclose()
                resp = None
                request = next_request
                hops += 1
                if hops > client.max_redirects:
                    raise httpx.TooManyRedirects(
                        "Exceeded maximum allowed redirects.", request=request)
            body = await st.read_capped_body(
                resp, st.MAX_METADATA_BODY_BYTES, truncate=truncate)
    except Exception as e:
        label = _metadata_failure_label(e, _METADATA_TRANSPORT_FAILURES)
        if label is not None:
            # The budget raises a message-less ``TimeoutError``: say which
            # budget expired instead of printing the label twice.
            detail = None
            if isinstance(e, TimeoutError) and not isinstance(e, httpx.HTTPError):
                detail = f"request budget {timeout:g}s expired"
            _warn_metadata_failure(url, kind, label, e, detail=detail)
        raise
    finally:
        # Closing happens outside the timeout scope: an await inside an
        # expired `asyncio.timeout` block would be racing the cancellation.
        # This also closes the response on the budget-timeout path.
        if resp is not None:
            await resp.aclose()
    # The streamed bytes are already decoded: forwarding the wire encoding
    # headers would make a consumer decode twice or trust a stale length.
    headers = {
        key: value for key, value in resp.headers.items()
        if key.lower() not in _REBUILT_RESPONSE_HEADERS
    }
    return httpx.Response(
        resp.status_code, headers=headers, content=body, request=request)


async def _metadata_get(client, url: str, timeout: float, *, kind: str = "metadata",
                        **kwargs):
    """The only place a metadata GET sets its timeout and request kind."""
    return await _metadata_request(client, "GET", url, timeout, kind=kind, **kwargs)


async def _metadata_post(client, url: str, timeout: float, *, kind: str = "metadata",
                         **kwargs):
    """The only place a metadata POST sets its timeout and request kind."""
    return await _metadata_request(client, "POST", url, timeout, kind=kind, **kwargs)


_ALT_LIST_ENDPOINTS = {
    "ollama": ["/api/tags"],
}

_DETAILED_QUERY_PARAMS = {
    "nanogpt": "?detailed=true",
}


def _detect_provider_tag(api_url: str) -> str:
    url = api_url.lower()
    for tag in ("ollama", "nano-gpt", "nanogpt"):
        if tag in url:
            return "nanogpt" if tag.startswith("nano") else tag
    return ""


def _provider_root_url(api_url: str) -> str:
    """The provider root for alternate endpoints, keeping the base query.

    The base path loses its ``/v1`` suffix. Parsing the URL first is what keeps
    a query string out of that suffix test: slicing the raw string dropped a
    query entirely (``https://host/v1?key=x`` became ``https://host``) and left
    the alternate endpoint without its required parameter.
    """
    parts = urlsplit(api_url)
    path = parts.path.rstrip("/")
    if "/v1" in path:
        path = path.rsplit("/v1", 1)[0]
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


async def _fetch_list_endpoint(client, url: str, headers: dict, timeout: float) -> list[dict]:
    try:
        resp = await _metadata_get(client, url, timeout, headers=headers,
                                   kind="model list")
        if resp.status_code != 200:
            return []
        data = resp.json()
        if isinstance(data, list):
            return [m for m in data if isinstance(m, dict)]
        models_list = data.get("data") or data.get("models") or []
        if isinstance(models_list, dict):
            models_list = list(models_list.values())
        return [m for m in models_list if isinstance(m, dict)]
    except Exception as e:
        _log_metadata_error(
            f"Model info: list endpoint fetch failed for {safe_url(url)}", e,
            url=url, kind="model list")
        return []


def _model_id_from_obj(m: dict) -> str:
    """Extract a model id from one listing entry.

    Accepts any provider shape: a non-string ``id``/``name`` (integer, list,
    object) is not an id at all. Coercing it with ``str()`` would mint a fake
    ``"12345"`` and hide the malformed entry; returning ``""`` lets the caller
    skip that one model while the rest of the provider's listing still lands.
    """
    model_id = m.get("id") or m.get("name") or ""
    if not isinstance(model_id, str):
        return ""
    if model_id.startswith("models/"):
        model_id = model_id[len("models/"):]
    # The id becomes a registry/result key and is served back, so it spends the
    # same bound as any other model key component.
    return model_id[:st.MAX_MODEL_KEY_LEN]


@_metadata_pass_scope
async def fetch_provider_models(provider_name: str, provider_cfg: dict) -> dict[str, dict]:
    """Fetch model metadata for a provider from its /models API and per-model detail endpoints.

    Tries the provider's /models endpoint (or a configured models_url), then
    per-model detail fetches, Ollama's /api/show, and finally each model's
    own api_url + /models as a fallback. Returns a dict of {model_id: parsed_info}
    for models registered under this provider.
    """
    api_url = provider_cfg.get("api_url", "")
    api_key = provider_cfg.get("api_key", "")
    if not api_url:
        return {}

    custom_models_url = provider_cfg.get("models_url")
    base_url = api_url
    root_url = _provider_root_url(base_url)
    headers = _build_headers(api_key, provider_cfg.get("headers"))
    client = st.get_http_client()
    timeout = _metadata_timeout()

    urls_to_try = []
    if custom_models_url:
        urls_to_try.append(custom_models_url)
    else:
        urls_to_try.append(st.join_endpoint(base_url, "/models"))

    ptag = _detect_provider_tag(api_url)

    detailed_param = _DETAILED_QUERY_PARAMS.get(ptag)
    if detailed_param and not custom_models_url:
        urls_to_try.insert(0, st.join_endpoint(
            base_url, "/models", query=detailed_param.lstrip("?")))

    alt_paths = _ALT_LIST_ENDPOINTS.get(ptag, [])
    for alt in alt_paths:
        urls_to_try.append(st.join_endpoint(root_url, alt))

    all_raw: dict[str, dict] = {}
    seen_ids: set[str] = set()
    # One malformed entry appears in both the detailed and the plain listing.
    # Deduplicate per fetch by the value's type so one entry yields one warning.
    warned_bad_id_types: set[str] = set()

    for url in urls_to_try:
        models_list = await _fetch_list_endpoint(client, url, headers, timeout)
        for m in models_list:
            model_id = _model_id_from_obj(m)
            if not model_id:
                # One malformed entry (integer/object id, or no id at all) must
                # not fail the provider: report it and keep the sibling models.
                raw_id = m.get("id") or m.get("name")
                if raw_id:
                    bad_type = type(raw_id).__name__
                    if bad_type not in warned_bad_id_types:
                        warned_bad_id_types.add(bad_type)
                        log.warning("Model info: %s listing entry has a non-string id (%s) - skipped",
                                    provider_name, bad_type)
                continue
            if model_id in seen_ids:
                continue
            seen_ids.add(model_id)
            all_raw[model_id] = m

    registered_ids = {entry["model_id"] for entry in st.model_registry if entry["provider"] == provider_name}

    result = {}
    for model_id, raw in all_raw.items():
        if model_id not in registered_ids:
            continue
        try:
            parsed = parse_model_object(raw)
        except Exception as e:
            log_error(f"Model info: failed to parse listing for {provider_name}/{single_line(model_id)}", e)
            continue
        if parsed:
            result[model_id] = parsed

    detail_url_template = provider_cfg.get("model_info_url")
    if detail_url_template:
        for entry in st.model_registry:
            if entry["provider"] != provider_name:
                continue
            model_id = entry["model_id"]
            if model_id not in result and model_id not in seen_ids:
                continue
            detail = await _fetch_model_detail(provider_cfg, model_id, timeout)
            if detail:
                existing = result.get(model_id, {})
                for k, v in detail.items():
                    if k not in existing:
                        existing[k] = v
                result[model_id] = existing

    if ptag == "ollama" and not detail_url_template:
        ollama_show_url = st.join_endpoint(root_url, "/api/show")
        for entry in st.model_registry:
            if entry["provider"] != provider_name:
                continue
            model_id = entry["model_id"]
            if model_id not in seen_ids:
                continue
            try:
                resp = await _metadata_post(client, ollama_show_url, timeout,
                                            headers=headers,
                                            json={"model": model_id, "verbose": True},
                                            kind="Ollama")
                if resp.status_code == 200:
                    show_data = resp.json()
                    if isinstance(show_data, dict):
                        detail = parse_model_object(show_data)
                        if detail:
                            existing = result.get(model_id, {})
                            for k, v in detail.items():
                                if k not in existing:
                                    existing[k] = v
                            result[model_id] = existing
            except Exception as e:
                _log_metadata_error(
                    f"Model info: Ollama show endpoint failed for "
                    f"{provider_name}/{single_line(model_id)}", e,
                    url=ollama_show_url, kind="Ollama")

    await _fetch_per_model_details(client, base_url, headers, timeout,
                                    provider_name, result)

    # Fallback: try each model's own api_url + /models. Some providers expose
    # only per-model sub-path endpoints, so the base /v1/models is inaccessible.
    for entry in st.model_registry:
        if entry['provider'] != provider_name:
            continue
        model_id = entry['model_id']
        if model_id in result:
            continue  # already got info from provider listing
        model_api_url = entry.get('api_url')
        if not model_api_url:
            continue  # no per-model URL to try
        models_url = st.join_endpoint(model_api_url, "/models")
        fetched = await _fetch_list_endpoint(client, models_url, headers, timeout)
        if not fetched:
            continue
        # Match by ID, or accept a single-model listing (sub-path endpoints
        # often serve one model under a different local ID)
        match = None
        for m in fetched:
            mid = _model_id_from_obj(m)
            if mid == model_id:
                match = m
                break
        if match is None and len(fetched) == 1:
            match = fetched[0]
            log.debug('Per-model fallback %s/%s: accepting single-model listing (id=%s)',
                      provider_name, model_id, single_line(_model_id_from_obj(match)) or "none")
        if match:
            try:
                parsed = parse_model_object(match)
            except Exception as e:
                log_error(f"Model info: failed to parse fallback listing for {provider_name}/{single_line(model_id)}", e)
                continue
            if parsed:
                result[model_id] = parsed

    log.info("Model info fetch %s: %d/%d models", provider_name, len(result), len(registered_ids))
    return result


async def _fetch_per_model_details(client, base_url: str, headers: dict,
                                    timeout: float, provider_name: str,
                                    result: dict[str, dict]) -> None:
    registered_ids = set()
    for entry in st.model_registry:
        if entry["provider"] == provider_name:
            registered_ids.add(entry["model_id"])

    if not registered_ids:
        return

    sem = asyncio.Semaphore(_FETCH_CONCURRENCY)

    async def _fetch_one(model_id):
        existing = result.get(model_id)
        if existing:
            missing_fields = _METADATA_FIELDS - set(existing.keys())
            if not missing_fields:
                return
        detail_url = st.join_endpoint(base_url, f"/models/{model_id}")
        try:
            async with sem:
                resp = await _metadata_get(client, detail_url,
                                           timeout, headers=headers,
                                           kind="model detail")
            if resp.status_code != 200:
                return
            data = resp.json()
            if not isinstance(data, dict):
                return
            detail = parse_model_object(data)
            if not detail:
                return
            if existing:
                for k, v in detail.items():
                    if k not in existing:
                        existing[k] = v
            else:
                result[model_id] = detail
        except Exception as e:
            _log_metadata_error(
                f"Model info: per-model detail fetch failed for "
                f"{provider_name}/{single_line(model_id)}", e,
                url=detail_url, kind="model detail")

    await asyncio.gather(*[_fetch_one(mid) for mid in registered_ids])


async def _fetch_model_detail(provider_cfg: dict, model_id: str, timeout: float) -> dict | None:
    detail_url_template = provider_cfg.get("model_info_url")
    if not detail_url_template:
        return None

    api_key = provider_cfg.get("api_key", "")
    url = detail_url_template.replace("{model_id}", model_id)
    headers = _build_headers(api_key, provider_cfg.get("headers"))

    try:
        client = st.get_http_client()
        resp = await _metadata_post(client, url, timeout,
                                    headers=headers, json={"model": model_id},
                                    kind="model detail")
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict):
            return None
        return parse_model_object(data)
    except Exception as e:
        _log_metadata_error(
            f"Model info: model detail fetch failed for {single_line(model_id)}",
            e, url=url, kind="model detail")
        return None


def _tokenize(s: str) -> list[str]:
    return s.lower().replace("/", " ").replace("-", " ").replace(".", " ").replace("_", " ").split()


_NOTICE_PATTERNS = (
    "have been updated", "has been updated", "please re-pull", "please re-download",
    "apologize for any inconvenience", "please update", "please re-clone",
    "tokenizer_config.json", "since the initial release",
    "before this commit", "after this commit", "may lead to degraded",
    "ensure correct model behavior", "outdated config",
)


def _is_notice_paragraph(text: str) -> bool:
    lower = text.lower()
    matches = sum(1 for p in _NOTICE_PATTERNS if p in lower)
    return matches >= 2


def _extract_readme_description(md: str) -> str | None:
    import re as _re
    lines = md.split("\n")
    past_frontmatter = False
    dash_count = 0
    paragraphs = []
    current = []

    for line in lines:
        stripped = line.strip()
        if not past_frontmatter:
            if stripped == "---":
                dash_count += 1
                if dash_count >= 2:
                    past_frontmatter = True
            continue
        if stripped.startswith("#"):
            if current:
                text = " ".join(current).strip()
                if len(text) > 50:
                    paragraphs.append(text)
                current = []
            continue
        if stripped.startswith((">", "<")):
            if current:
                text = " ".join(current).strip()
                if len(text) > 50:
                    paragraphs.append(text)
                current = []
            continue
        if stripped == "":
            if current:
                text = " ".join(current).strip()
                if len(text) > 50:
                    paragraphs.append(text)
                current = []
            continue
        clean = _re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', stripped)
        clean = _re.sub(r'<[^>]+>', '', clean)
        clean = _re.sub(r'&\w+;', ' ', clean)
        clean = _re.sub(r'\*\*([^*]*)\*\*', r'\1', clean)
        clean = _re.sub(r'\*([^*]*)\*', r'\1', clean)
        clean = _re.sub(r'`([^`]*)`', r'\1', clean)
        clean = clean.strip()
        if clean and not clean.startswith("![") and len(clean) > 10:
            current.append(clean)

    if current:
        text = " ".join(current).strip()
        if len(text) > 50:
            paragraphs.append(text)

    if not paragraphs:
        return None

    desc = None
    for p in paragraphs:
        if not _is_notice_paragraph(p):
            desc = p
            break
    if desc is None:
        desc = paragraphs[0]

    if len(desc) > 600:
        desc = desc[:597] + "..."
    return desc


def _extract_moe_fields(cfg: dict) -> dict:
    src = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else cfg
    result = {}
    for src_key, canon_key in (
        ("n_routed_experts", "num_experts"),
        ("num_local_experts", "num_experts"),
        ("num_experts", "num_experts"),
        ("num_experts_per_tok", "num_experts_per_tok"),
        ("n_shared_experts", "num_shared_experts"),
        ("moe_intermediate_size", "moe_intermediate_size"),
    ):
        val = src.get(src_key)
        if isinstance(val, int) and val > 0:
            result[canon_key] = val
    if "num_shared_experts" not in result:
        sei = src.get("shared_expert_intermediate_size")
        if isinstance(sei, int) and sei > 0:
            result["num_shared_experts"] = 1
    return result


def _strip_colon_suffixes(model_id: str) -> str:
    while ":" in model_id:
        model_id = model_id[: model_id.rindex(":")]
    return model_id


def _normalize_hf_key(model_id: str) -> str:
    clean = _strip_colon_suffixes(model_id)
    lower = clean.lower()
    base_name = lower.rsplit("/", 1)[-1] if "/" in lower else lower
    for prefix in _HF_ORG_PREFIXES:
        candidate = f"{prefix.lower()}/{base_name}"
        if lower == candidate or lower.startswith(candidate + "/"):
            return candidate
    return lower


def _hf_candidates(model_id: str) -> list[str]:
    clean = _strip_colon_suffixes(model_id)
    if "/" in clean:
        org, name = clean.rsplit("/", 1)
    else:
        org, name = None, clean
    segments = name.split("-")
    bare_candidates = ["-".join(segments[:i]) for i in range(len(segments), 0, -1)]
    candidates = []
    if org:
        for c in bare_candidates:
            candidates.append(f"{org}/{c}")
        for prefix in _HF_ORG_PREFIXES:
            if prefix == org:
                continue
            if prefix.startswith(org) or org.startswith(prefix):
                for c in bare_candidates:
                    candidates.append(f"{prefix}/{c}")
    else:
        candidates.extend(bare_candidates)
        seen = set(candidates)
        hinted = _hf_prefix_hint.get(segments[0].lower())
        prefix_order = list(_HF_ORG_PREFIXES)
        if hinted and hinted in prefix_order:
            prefix_order.remove(hinted)
            prefix_order.insert(0, hinted)
        for prefix in prefix_order:
            for c in bare_candidates:
                full = f"{prefix}/{c}"
                if full not in seen:
                    candidates.append(full)
                    seen.add(full)
    return candidates[:_HF_MAX_CANDIDATES]


def clear_hf_cache():
    """Clear the HuggingFace canonical-id cache, miss cache, and prefix hints."""
    _hf_canonical_cache.clear()
    _hf_prefix_hint.clear()
    _hf_miss_cache.clear()


async def _fetch_hf_model(model_id: str, timeout: float) -> dict | None:
    url = _hf_url(_HF_MODEL_PATH, model_id=model_id)
    try:
        client = st.get_http_client()
        resp = await _metadata_get(client, url, timeout,
                                   headers={"Accept": "application/json"},
                                   follow_redirects=True, kind="HF model")
        if resp.status_code != 200:
            return None
        data = resp.json()
        canonical_id = data.get("id")
        result = {}
        card_data = data.get("card_data") or data.get("card_info") or data.get("model_info") or {}
        if isinstance(card_data, dict):
            lic = card_data.get("license") or data.get("license")
            if lic and isinstance(lic, str):
                result["license"] = lic.strip()
        author = data.get("author")
        if author and isinstance(author, str):
            result["owner"] = author
        elif "/" in model_id:
            result["owner"] = model_id.split("/")[0]

        config = data.get("config")
        if isinstance(config, dict):
            mpe = config.get("max_position_embeddings")
            if mpe and isinstance(mpe, int) and "context_window" not in result:
                result["context_window"] = mpe
            qcfg = config.get("quantization_config")
            if isinstance(qcfg, dict) and "quantization" not in result:
                qm = qcfg.get("quant_method")
                if qm:
                    result["quantization"] = str(qm)
            model_type = config.get("model_type")
            if model_type and isinstance(model_type, str) and "architecture" not in result:
                result["architecture"] = model_type
            for k, v in _extract_moe_fields(config).items():
                if k not in result:
                    result[k] = v

        safetensors = data.get("safetensors")
        if isinstance(safetensors, dict):
            formatted = _param_count_from_number(safetensors.get("total"))
            if formatted and "param_count" not in result:
                result["param_count"] = formatted

        created_at = data.get("createdAt")
        if created_at and isinstance(created_at, str) and "created" not in result:
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                result["created"] = dt.timestamp()
            except (ValueError, TypeError):
                log.debug("Model info: %s createdAt %r is not ISO 8601 - created left unset",
                          model_id, scrub_urls(created_at[:64]))

        siblings = data.get("siblings") or []
        has_config = any(
            isinstance(s, dict) and s.get("rfilename") == "config.json"
            for s in siblings
        )

        async def _fetch_config():
            if not has_config:
                return None
            url = _hf_url(_HF_RAW_PATH, model_id=model_id, file="config.json")
            try:
                resp = await _metadata_get(client, url, timeout, follow_redirects=True, kind="HF config")
                if resp.status_code != 200:
                    return None
                cfg = resp.json()
                return cfg if isinstance(cfg, dict) else None
            except Exception as e:
                _log_metadata_error(
                    f"Model info: HF config.json fetch/parse failed for "
                    f"{single_line(model_id)}", e, url=url, kind="HF config")
                return None

        async def _fetch_tokenizer():
            if "tokenizer" in result:
                return None
            url = _hf_url(_HF_RAW_PATH, model_id=model_id, file="tokenizer_config.json")
            try:
                resp = await _metadata_get(client, url, timeout, follow_redirects=True, kind="HF tokenizer")
                if resp.status_code != 200:
                    return None
                tok_cfg = resp.json()
                return tok_cfg if isinstance(tok_cfg, dict) else None
            except Exception as e:
                _log_metadata_error(
                    f"Model info: HF tokenizer_config.json fetch/parse failed for "
                    f"{single_line(model_id)}", e, url=url, kind="HF tokenizer")
                return None

        async def _fetch_readme():
            url = _hf_url(_HF_RAW_PATH, model_id=model_id, file="README.md")
            try:
                resp = await _metadata_get(
                    client, url, timeout, follow_redirects=True, truncate=True, kind="HF README")
                if resp.status_code != 200:
                    return None
                return _extract_readme_description(resp.text)
            except Exception as e:
                _log_metadata_error(
                    f"Model info: HF README fetch/parse failed for "
                    f"{single_line(model_id)}", e, url=url, kind="HF README")
                return None

        cfg, tok_cfg, readme_desc = await asyncio.gather(
            _fetch_config(), _fetch_tokenizer(), _fetch_readme())

        if cfg:
            if "context_window" not in result:
                mpe = cfg.get("max_position_embeddings")
                if mpe and isinstance(mpe, int):
                    result["context_window"] = mpe
            if "architecture" not in result:
                mt = cfg.get("model_type")
                if mt and isinstance(mt, str):
                    result["architecture"] = mt
            if "quantization" not in result:
                qc = cfg.get("quantization_config")
                if isinstance(qc, dict):
                    qm = qc.get("quant_method")
                    if qm:
                        result["quantization"] = str(qm)
            for k, v in _extract_moe_fields(cfg).items():
                if k not in result:
                    result[k] = v

        if tok_cfg:
            tc = tok_cfg.get("tokenizer_class")
            if tc and isinstance(tc, str):
                result["tokenizer"] = tc

        if readme_desc:
            result["description"] = readme_desc

        if canonical_id:
            ck = _normalize_hf_key(canonical_id)
            if ck not in _hf_canonical_cache:
                _hf_canonical_cache[ck] = result
            if "/" in canonical_id:
                prefix = canonical_id.split("/")[0]
                base = canonical_id.rsplit("/", 1)[-1].split("-")[0].lower()
                if base:
                    _hf_prefix_hint[base] = prefix
        return result if result else None
    except Exception as e:
        _log_metadata_error(
            f"Model info: HF model fetch failed for {single_line(model_id)}", e,
            url=url, kind="HF model")
        return None


async def _search_hf_models(model_id: str, timeout: float) -> str | None:
    search_name = model_id.rsplit("/", 1)[-1] if "/" in model_id else model_id
    mid_tokens = {t for t in _tokenize(search_name) if len(t) >= 3}
    if not mid_tokens:
        return None

    search_url = _hf_url(_HF_SEARCH_PATH)
    try:
        client = st.get_http_client()
        params = {"search": search_name, "sort": "downloads", "direction": "-1", "limit": "10"}
        resp = await _metadata_get(client, search_url, timeout, params=params,
                                   headers={"Accept": "application/json"},
                                   kind="HF search")
        if resp.status_code != 200:
            return None
        data = resp.json()
        models = data if isinstance(data, list) else data.get("data") or []

        best_id = None
        best_score = 0.0
        for m in models:
            hf_id = m.get("id", "") if isinstance(m, dict) else ""
            if not hf_id:
                continue
            hf_name = hf_id.rsplit("/", 1)[-1] if "/" in hf_id else hf_id
            hf_tokens = {t for t in _tokenize(hf_name) if len(t) >= 3}
            if not hf_tokens:
                continue
            intersection = mid_tokens & hf_tokens
            union = mid_tokens | hf_tokens
            score = len(intersection) / len(union)
            if score > best_score and score >= 0.5:
                best_score = score
                best_id = hf_id

        return best_id
    except Exception as e:
        _log_metadata_error(
            f"Model info: HF model search failed for {single_line(model_id)}",
            e, url=search_url, kind="HF search")
        return None


async def _fetch_hf_for_model(model_id: str, timeout: float, existing: dict | None = None,
                              hf_id_override: str | None = None) -> dict | None:
    existing = existing or {}
    needs_any = any(k not in existing or existing.get(k) is None for k in _HF_FIELDS)
    if not needs_any:
        return None

    lookup = hf_id_override or model_id
    cache_key = _normalize_hf_key(lookup)
    cached = _hf_canonical_cache.get(cache_key)
    if cached:
        return dict(cached)
    missed_at = _hf_miss_cache.get(cache_key)
    if missed_at is not None and time.monotonic() - missed_at < _HF_MISS_TTL_S:
        return None

    for prefix in _HF_ORG_PREFIXES:
        base = _strip_colon_suffixes(lookup).rsplit("/", 1)[-1] if "/" in _strip_colon_suffixes(lookup) else _strip_colon_suffixes(lookup)
        alt_key = _normalize_hf_key(f"{prefix}/{base}")
        alt_cached = _hf_canonical_cache.get(alt_key)
        if alt_cached:
            _hf_canonical_cache[cache_key] = alt_cached
            return dict(alt_cached)

    result = None
    if hf_id_override:
        result = await _fetch_hf_model(hf_id_override, timeout)

    timed_out = False
    if not result:
        candidates = _hf_candidates(model_id)
        quant_result = None

        async def _probe_candidates():
            nonlocal result, quant_result
            for candidate in candidates:
                candidate_result = await _fetch_hf_model(candidate, timeout)
                if not candidate_result:
                    continue
                if candidate_result.get("quantization") and len(candidates) > 1:
                    if not quant_result:
                        quant_result = candidate_result
                    continue
                result = candidate_result
                return

        try:
            await asyncio.wait_for(_probe_candidates(), _HF_CANDIDATE_BUDGET_S)
        except TimeoutError:
            timed_out = True
            log.debug("Model info: HF candidate budget %.1fs exhausted for %s",
                      _HF_CANDIDATE_BUDGET_S, model_id)
        if not result and quant_result:
            result = quant_result
        if result and quant_result and result is not quant_result:
            for k, v in quant_result.items():
                if k not in result or result[k] is None:
                    result[k] = v

    if not result and not timed_out:
        hf_id = await _search_hf_models(_strip_colon_suffixes(model_id), timeout)
        if hf_id:
            result = await _fetch_hf_model(hf_id, timeout)

    if result:
        _hf_canonical_cache[cache_key] = result
    elif not timed_out and not _host_unstable(_metadata_origin(_hf_url(_HF_SEARCH_PATH))):
        # A budget timeout or a transport/TLS/decode failure is transient by
        # definition: it says nothing about whether the model exists, so it
        # must not become a negative cache entry. Only a completed lookup that
        # genuinely found nothing is remembered (for the TTL).
        _hf_miss_cache[cache_key] = time.monotonic()
    return result


def _info_changed(new_info: dict, cached: dict) -> bool:
    for k, v in new_info.items():
        old = cached.get(k)
        if old is None and v is not None:
            return True
        if old is not None and old != v:
            return True
    return False


async def write_model_info(model_id: str, data: dict, overwrite: bool,
                           force: frozenset[str] | tuple[str, ...] = ()):
    """Persist model metadata and mirror the row the database actually holds.

    ``db.update_model_info`` is the observation store's only writer and returns
    the attempted fields as they were stored (``RETURNING``), never the payload
    it was asked to write. Mirroring that return value is what keeps
    ``model_info_cache`` - and therefore ``/api/model-info`` - equal to the
    durable row instead of advertising a value a fill-only write ignored or a
    future restart would drop. A registry-owned ``models.yaml`` value is not
    returned at all; it is applied by ``stats.build_model_info_summary`` /
    ``build_model_info_detail``.

    This is the one "persist + mirror" helper: every fetch path and the
    scheduler's probe path call it, so the cache has a single writer. The write
    runs on the db-owned executor through ``run_write``; a write that does not
    commit is logged there and mirrors nothing, so the cache never advertises a
    row the store refused.
    """
    import backend.db as db
    applied, cancelled = await db.run_write(
        db.update_model_info, model_id, data, overwrite, force
    )
    if cancelled:
        raise asyncio.CancelledError
    if applied:
        st.model_info_cache.setdefault(model_id, {}).update(applied)


async def _write_model_info_guarded(model_id: str, data: dict, overwrite: bool,
                                    force: frozenset[str] | tuple[str, ...] = ()) -> bool:
    """Persist one model's metadata without letting it abort the whole pass.

    ``write_model_info`` is awaited in plain loops. One value that sqlite3 or
    orjson rejects (a lone surrogate in a description) raised out of
    ``fetch_model_info_for_keys``/``fetch_all_model_info`` and lost every later
    model's update until the next reload. The failure is per model: log it and
    keep going.
    """
    try:
        await write_model_info(model_id, data, overwrite, force)
        return True
    except (TypeError, ValueError, UnicodeError, OverflowError) as e:
        log_error(f"Model info: {single_line(model_id)} metadata is unstorable - skipped", e)
        return False



async def _enrich_hf(entries: list[dict], fields: frozenset) -> int:
    """Run HuggingFace enrichment for registry entries, filling only missing fields.

    Fetches HF model/config/tokenizer/README data concurrently and persists
    only fields that are absent from the existing cache entry. Returns the
    count of entries that received new data.
    """
    sem = asyncio.Semaphore(_FETCH_CONCURRENCY)
    timeout = _metadata_timeout()

    async def _fetch_one(entry):
        cached = st.model_info_cache.get(entry["id"], {})
        async with sem:
            hf_result = await _fetch_hf_for_model(
                entry["model_id"],
                timeout,
                existing=cached,
                hf_id_override=entry.get("hf_id"),
            )
        return entry, cached, hf_result

    results = await asyncio.gather(*[_fetch_one(e) for e in entries], return_exceptions=True)

    updated = 0
    for r in results:
        if isinstance(r, Exception):
            log_error("Model info: HF enrichment fetch failed", r)
            continue
        entry, cached, hf_result = r
        if not hf_result:
            continue
        hf_info = {k: v for k, v in hf_result.items() if k in fields and v is not None}
        if not hf_info:
            continue
        _bound_text_fields(hf_info)
        fill_only = {k: v for k, v in hf_info.items() if cached.get(k) is None}
        if not fill_only:
            continue
        if not await _write_model_info_guarded(entry["id"], fill_only, False):
            continue
        updated += 1
    return updated


_HF_SHARABLE_FIELDS = frozenset(("description", "architecture", "param_count",
                                  "tokenizer", "license", "owner", "created"))

_HF_PLACEHOLDER_RE = re.compile(r"^[📖📄📚📑🔗💡]\s*(Check out|Read|See|Refer to)", re.IGNORECASE)


def _sharable_fill(cached: dict, source: dict) -> tuple[dict, frozenset[str]]:
    """Fields the target may borrow, and the ones it deliberately replaces.

    A description is borrowed when the target has none, or when it is only the
    HuggingFace placeholder and the source is longer. In the placeholder case
    the caller owns a *replacement*, not a gap fill, so it is returned in the
    bounded ``force`` set: a fill-only write would otherwise keep the
    placeholder and the decision would be silently dropped.
    """
    fill = {}
    force: frozenset[str] = frozenset()
    for k in _HF_SHARABLE_FIELDS:
        if k == "description":
            existing = cached.get("description")
            source_desc = source.get("description")
            if source_desc and (
                not existing
                or (_HF_PLACEHOLDER_RE.match(existing) and len(source_desc) > len(existing))
            ):
                fill[k] = source_desc
                force = frozenset(("description",))
        elif cached.get(k) is None and source.get(k) is not None:
            fill[k] = source[k]
    return fill, force


async def _share_hf_descriptions(entries: list[dict]) -> int:
    """Share descriptions across providers for models resolving to the same base HF model.

    After provider API fetch and HF enrichment, some models may still lack a
    description (or have a useless blog-link one) because their provider didn't
    return one and their HF README is minimal. If another provider's model has
    the same base model ID (e.g. zai-org/glm-5.1 when this model is
    zai-org/glm-5.1-fp8), borrow its description and other sharable fields.

    A description is replaced only when the target has none or it is the
    HuggingFace placeholder ("📖 Check out the model card for details.") and
    the source is longer. There is no length-ratio rule: a short but real
    description is left alone, because overwriting authored text from a
    heuristic would be a silent data change (the earlier docstring claimed a
    "< 40% of source" rule the code never had).
    """
    base_to_entries: dict[str, list[dict]] = {}
    for entry in entries:
        mid = entry.get("model_id", "")
        base = _normalize_hf_key(_strip_colon_suffixes(mid))
        base_to_entries.setdefault(base, []).append(entry)
    updated = 0
    for group in base_to_entries.values():
        if len(group) < 2:
            continue
        best_desc = None
        best_source_key = None
        best_source_cache = None
        for entry in group:
            cached = st.model_info_cache.get(entry["id"], {})
            desc = cached.get("description")
            if desc and (best_desc is None or len(desc) > len(best_desc)):
                best_desc = desc
                best_source_key = entry["id"]
                best_source_cache = cached
        if not best_source_cache:
            continue
        for entry in group:
            if entry["id"] == best_source_key:
                continue
            cached = st.model_info_cache.get(entry["id"], {})
            fill, force = _sharable_fill(cached, best_source_cache)
            if not fill:
                continue
            if not await _write_model_info_guarded(entry["id"], fill, False, force):
                continue
            updated += 1
    for entry in entries:
        cached = st.model_info_cache.get(entry["id"], {})
        mid = entry.get("model_id", "")
        candidates = _hf_candidates(mid)
        for candidate in candidates[1:]:
            ck = _normalize_hf_key(_strip_colon_suffixes(candidate))
            group = base_to_entries.get(ck)
            if not group:
                continue
            source = None
            source_desc = None
            for g_entry in group:
                g_cached = st.model_info_cache.get(g_entry["id"], {})
                g_desc = g_cached.get("description")
                if g_desc and (source_desc is None or len(g_desc) > len(source_desc)):
                    source = g_cached
                    source_desc = g_desc
            if not source:
                continue
            fill, force = _sharable_fill(cached, source)
            if not fill:
                continue
            if not await _write_model_info_guarded(entry["id"], fill, False, force):
                continue
            updated += 1
            break
    return updated


@_metadata_pass_scope
async def fetch_model_info_for_keys(model_keys: list[str]) -> int:
    """Fetch model info for specific model keys (e.g. newly added models on config reload).

    Unlike fetch_all_model_info(), this only hits provider APIs for providers
    that have new models, and skips models that already have cached info.
    """
    if not model_keys:
        return 0

    # Build lookup: model_key -> registry entry (single pass)
    key_set = set(model_keys)
    key_to_entry: dict[str, dict] = {}
    for entry in st.model_registry:
        if entry["id"] in key_set:
            key_to_entry[entry["id"]] = entry

    if not key_to_entry:
        return 0

    # Group by provider
    provider_keys: dict[str, list[str]] = {}
    for key, entry in key_to_entry.items():
        provider_keys.setdefault(entry["provider"], []).append(key)

    # Build provider config lookup
    provider_cfg_map: dict[str, dict] = {
        p.get("name", ""): p for p in st.models_cfg.get("providers", [])
    }

    total_updated = 0

    # Pre-filter providers that need fetching
    providers_to_fetch = []
    for provider_name, keys in provider_keys.items():
        provider_cfg = provider_cfg_map.get(provider_name)
        if not provider_cfg:
            continue
        # Skip models that already have cached info with actual data
        keys_needing_fetch = []
        for key in keys:
            cached = st.model_info_cache.get(key)
            if not cached or not any(v is not None for k, v in cached.items()
                         if k not in st.MODEL_INFO_BOOL_FIELDS):
                keys_needing_fetch.append(key)
        if keys_needing_fetch:
            providers_to_fetch.append((provider_name, provider_cfg, keys_needing_fetch))

    if providers_to_fetch:
        sem = asyncio.Semaphore(_FETCH_CONCURRENCY)

        async def _limited_fetch(name, provider_cfg):
            async with sem:
                return await fetch_provider_models(name, provider_cfg)

        fetch_tasks = [_limited_fetch(name, cfg) for name, cfg, _ in providers_to_fetch]
        fetched_results = await asyncio.gather(*fetch_tasks, return_exceptions=True)

        for (provider_name, _, keys_needing_fetch), fetched in zip(providers_to_fetch, fetched_results, strict=False):
            if isinstance(fetched, Exception):
                log_error(f"Model info: provider fetch failed for {provider_name}", fetched)
                continue
            if not fetched:
                continue
            for key in keys_needing_fetch:
                entry = key_to_entry[key]
                info = fetched.get(entry["model_id"])
                if not info:
                    continue
                info_to_write = {k: v for k, v in info.items() if k in _METADATA_FIELDS and v is not None}
                if not info_to_write:
                    continue
                if not await _write_model_info_guarded(entry["id"], info_to_write, True):
                    continue
                total_updated += 1

    # HuggingFace enrichment for new models only
    hf_entries = [key_to_entry[k] for k in model_keys if key_to_entry.get(k)]
    hf_updated = await _enrich_hf(hf_entries, _HF_FIELDS)

    if hf_updated:
        total_updated += hf_updated
        log.info("HuggingFace: enriched %d new models", hf_updated)

    shared = await _share_hf_descriptions(hf_entries)
    if shared:
        total_updated += shared
        log.info("HuggingFace: shared descriptions for %d new models", shared)

    if total_updated:
        st.invalidate_metrics_cache()
        st.invalidate_providers_cache()
        st.invalidate_model_info_response_cache()
        log.info("Model info: fetched info for %d new models", total_updated)

    return total_updated


@_metadata_pass_scope
async def fetch_all_model_info() -> int:
    """Fetch and persist model metadata for all providers, then enrich via HuggingFace.

    Fetches provider /models APIs concurrently, then runs HF enrichment and
    cross-provider description sharing. Returns the total count of updated
    model entries. Invalidates caches if any updates occurred.
    """
    providers = st.models_cfg.get("providers", [])
    total_updated = 0

    sem = asyncio.Semaphore(_FETCH_CONCURRENCY)

    async def _limited_fetch(name, provider):
        async with sem:
            return await fetch_provider_models(name, provider)

    fetch_tasks = [_limited_fetch(p.get("name", ""), p) for p in providers]
    fetched_results = await asyncio.gather(*fetch_tasks, return_exceptions=True)

    for provider, fetched in zip(providers, fetched_results, strict=False):
        if isinstance(fetched, Exception):
            log_error(f"Model info: provider fetch failed for {provider.get('name', '?')}", fetched)
            continue
        if not fetched:
            continue
        name = provider.get("name", "")
        for entry in st.model_registry:
            if entry["provider"] != name:
                continue
            info = fetched.get(entry["model_id"])
            if not info:
                continue
            info_to_write = {k: v for k, v in info.items() if k in _METADATA_FIELDS and v is not None}
            if not info_to_write:
                continue
            cached = st.model_info_cache.get(entry["id"])
            if cached and not _info_changed(info_to_write, cached):
                continue
            if not await _write_model_info_guarded(entry["id"], info_to_write, True):
                continue
            total_updated += 1

    hf_updated = await _enrich_hf(st.model_registry, _HF_FIELDS)
    if hf_updated:
        total_updated += hf_updated
        log.info("HuggingFace: enriched %d models", hf_updated)

    shared = await _share_hf_descriptions(st.model_registry)
    if shared:
        total_updated += shared
        log.info("HuggingFace: shared descriptions for %d models", shared)

    if total_updated:
        st.invalidate_metrics_cache()
        st.invalidate_providers_cache()
        st.invalidate_model_info_response_cache()
        log.info("Model info: updated %d models total", total_updated)
    else:
        log.debug("Model info: no changes")

    return total_updated


_model_info_task: asyncio.Task | None = None


def start_model_info_fetch():
    """Start model info fetch as a fire-and-forget background task.

    Fetches provider metadata (context_window, pricing, architecture, etc.)
    from provider /v1/models APIs and Ollama /api/show. Probes only write
    capability booleans - this fetches the full structural metadata.
    """
    global _model_info_task
    if _model_info_task and not _model_info_task.done():
        _model_info_task.cancel()
    _model_info_task = st.create_task(fetch_all_model_info(), name="fetch_all_model_info")
