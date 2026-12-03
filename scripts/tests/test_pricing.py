"""Unit tests for extract_model_info() pricing rules in backend/model_info.py.

Covers pricing normalization across provider formats (per-token, per-million,
cents-per-million, microcents-per-million, and per-entry modality pricing) and
priority resolution when multiple pricing sources present.

The `pricing.internal_reasoning` (per-token) and `pricing.image` (identity)
fixtures exercise rules no live provider grounds yet; the provider fixtures
below are live responses reduced to the fields under test.
"""
import logging

import pytest

from backend import db
from backend.config import reload_config
from backend.model_info import (
    _PER_TOKEN_PRICING_PATHS,
    _RULES,
    _SUFFIX_RULES,
    _as_float,
    _per_token_to_per_m,
    extract_model_info,
    parse_model_object,
)


@pytest.mark.parametrize(
    "flat_input, expected",
    [
        # Lilac-style: per-token STRINGS, NO pricing.unit
        (
            {
                "pricing.prompt": "0.0000007",
                "pricing.completion": "0.0000035",
                "pricing.input_cache_read": "0.0000002",
            },
            {"input_price": 0.7, "output_price": 3.5, "cache_price": 0.2, "supports_cache": 1},
        ),
        # NanoGPT: per-token-NAMED fields already quoted per million
        # (`pricing.unit`), so the 1e6 multiplier is undone
        (
            {
                "pricing.prompt": 0.5,
                "pricing.completion": 2.6,
                "pricing.cacheReadInputPer1kTokens": 0.000125,
                "pricing.unit": "per_million_tokens",
            },
            {"input_price": 0.5, "output_price": 2.6, "cache_price": 0.125, "supports_cache": 1},
        ),
        # NeuralWatt: per-million FLOATS, no pricing.unit needed
        (
            {
                "metadata.pricing.input_per_million": 0.29,
                "metadata.pricing.output_per_million": 1.15,
                "metadata.pricing.cached_input_per_million": 0.05,
            },
            {"input_price": 0.29, "output_price": 1.15, "cache_price": 0.05, "supports_cache": 1},
        ),
        # Wafer: cents-per-million
        (
            {
                "wafer.pricing.input_cents_per_million": 150,
                "wafer.pricing.output_cents_per_million": 450,
                "wafer.pricing.cache_read_cents_per_million": 15,
            },
            {"input_price": 1.5, "output_price": 4.5, "cache_price": 0.15, "supports_cache": 1},
        ),
        # Price int rounding: 1.0 -> 1 (int)
        ({"metadata.pricing.input_per_million": 1.0}, {"input_price": 1}),
        # Price decimal rounding: 0.29 stays float
        ({"metadata.pricing.input_per_million": 0.29}, {"input_price": 0.29}),
        # Priority: metadata.pricing.input_per_million (p1) > pricing.prompt (p0) when both present
        (
            {"pricing.prompt": "0.0000005", "metadata.pricing.input_per_million": 0.29},
            {"input_price": 0.29},
        ),
        # Combined: metadata pricing wins over wafer pricing when both present
        (
            {
                "metadata.pricing.input_per_million": 0.29,
                "wafer.pricing.input_cents_per_million": 150,
            },
            {"input_price": 0.29},
        ),
        # CoralBricks: explicit per-million `*_per_m` spellings. No rule read
        # them, so the live payload extracted to an empty dict.
        (
            {
                "pricing.input_per_m": 0.24,
                "pricing.output_per_m": 0.96,
                "pricing.cached_input_per_m": 0.0048,
            },
            {
                "input_price": 0.24,
                "output_price": 0.96,
                "cache_price": 0.0048,
                "supports_cache": 1,
            },
        ),
        # RunInfra: input/output already matched; the cache price is published
        # as `cached_input_price_usd_per_mtok` (plus the bare sibling), which no
        # rule read. Both are USD per million, as the explicit spelling says.
        (
            {
                "pricing.input": 0.15,
                "pricing.output": 0.5,
                "pricing.cached_input_price_usd_per_mtok": 0.03,
                "pricing.cached_input_price": 0.03,
            },
            {
                "input_price": 0.15,
                "output_price": 0.5,
                "cache_price": 0.03,
                "supports_cache": 1,
            },
        ),
        # Wafer DeepSeek: cents and microcents disagree. The precise
        # microcents spelling wins at higher priority, so the published cache
        # price is 0.008, not the 25%-high 0.01 the cents field implies.
        (
            {
                "wafer.pricing.cache_read_cents_per_million": 1,
                "wafer.pricing.cache_read_microcents_per_million": 800_000,
            },
            {"cache_price": 0.008, "supports_cache": 1},
        ),
        # Wafer GLM-5.2: 18,000,000 microcents and 18 cents agree at $0.18/M.
        (
            {
                "wafer.pricing.cache_read_cents_per_million": 18,
                "wafer.pricing.cache_read_microcents_per_million": 18_000_000,
            },
            {"cache_price": 0.18, "supports_cache": 1},
        ),
        # `pricing.input_per_m` names its unit, so its priority outranks the
        # bare `pricing.input` whatever order the keys arrive in.
        (
            {"pricing.input": 3, "pricing.input_per_m": 0.24},
            {"input_price": 0.24},
        ),
        # No live provider grounds these two rules yet; the fixtures only
        # exercise them (per-token reasoning, identity image price).
        ({"pricing.internal_reasoning": 0.0000004}, {"reasoning_price": 0.4}),
        ({"pricing.image": 0.04}, {"image_price": 0.04}),
    ],
    ids=[
        "lilac-per-token-strings-no-unit",
        "nanogpt-per-token-floats-with-unit-undo",
        "neuralwatt-per-million-direct",
        "wafer-cents-per-million",
        "price-int-rounding",
        "price-decimal-rounding",
        "pricing-priority-metadata-over-pricing",
        "pricing-priority-metadata-over-wafer",
        "coralbricks-input-per-m",
        "runinfra-cached-input-price-per-mtok",
        "wafer-microcents-beats-cents",
        "wafer-microcents-agrees-with-cents",
        "input-per-m-outranks-bare-input",
        "per-token-reasoning-rule",
        "image-price-rule",
    ],
)
def test_pricing_extraction(flat_input, expected):
    result = extract_model_info(flat_input)
    for k, v in expected.items():
        assert k in result, f"expected key {k!r} missing; got {result!r}"
        assert result[k] == v, f"key {k!r}: expected {v!r}, got {result[k]!r}"


@pytest.mark.parametrize(
    "flat_input, expected",
    [
        ({"pricing.internal_reasoning": 1.0, "pricing.unit": "per_million_tokens"}, 1),
        ({"pricing.internal_reasoning": 3.0, "pricing.unit": "per_million_tokens"}, 3),
        ({"pricing.internal_reasoning": 0.000001}, 1),
    ],
    ids=[
        "reasoning-per-million-undo",
        "reasoning-per-million-three-dollars",
        "reasoning-per-token-no-unit",
    ],
)
def test_reasoning_price_is_rescaled_like_every_other_per_token_price(flat_input, expected):
    """pricing.internal_reasoning is a per-token price, so it needs the undo.

    The undo set listed the other per-token paths by hand and omitted this one,
    so a $1/M reason price published as 1,000,000 and $3/M+ disappeared through
    the canonical bounds check.
    """
    assert extract_model_info(flat_input)["reasoning_price"] == expected


def test_every_per_token_pricing_rule_is_in_the_undo_set():
    """The conversion and its undo are derived from one table, not two lists."""
    per_token = {
        rule.pattern
        for rule in (*_RULES, *_SUFFIX_RULES)
        if rule.transform is _per_token_to_per_m
    }
    assert per_token <= _PER_TOKEN_PRICING_PATHS


# ── A mixed-unit payload is rescaled once, by the winning rule's own unit ────
#
# `per_token_pricing_used` recorded that *some* rule for a canonical was a
# per-token rule, and the undo divided every canonical still in that set. When
# a higher-priority per-million rule then won the field, the survivor was
# divided a second time: 0.5 became 0 (and 3.0 became 3e-06). The set's
# membership also depended on JSON key order, because it only ever grew.


@pytest.mark.parametrize(
    "per_token_path, per_million_path, canonical",
    [
        ("pricing.prompt", "metadata.pricing.input_per_million", "input_price"),
        ("pricing.completion", "metadata.pricing.output_per_million", "output_price"),
        ("pricing.input_cache_read", "metadata.pricing.cached_input_per_million", "cache_price"),
    ],
    ids=["input", "output", "cache"],
)
@pytest.mark.parametrize(
    "per_million_first", [False, True], ids=["per-token-first", "per-million-first"]
)
def test_mixed_per_token_and_per_million_payload_is_rescaled_once(
    per_token_path, per_million_path, canonical, per_million_first
):
    """The per-million winner is published untouched in every field order."""
    pairs = [(per_token_path, 0.5), (per_million_path, 0.5)]
    if per_million_first:
        pairs.reverse()
    flat = dict(pairs)
    flat["pricing.unit"] = "per_million_tokens"

    assert extract_model_info(flat)[canonical] == 0.5


def test_per_million_price_is_never_undone_by_a_per_million_unit():
    """A per-million rule was never multiplied, so it is already per million."""
    result = extract_model_info({
        "metadata.pricing.input_per_million": 3.0,
        "metadata.pricing.output_per_million": 1.5,
        "pricing.unit": "per_million_tokens",
    })

    assert result["input_price"] == 3
    assert result["output_price"] == 1.5


def test_per_token_price_keeps_the_undo_when_no_unit_is_declared():
    """Without `pricing.unit` the documented per-token -> per-million rule applies.

    The fixture uses realistic quotes: without a unit a per-token 5e-7 becomes
    0.5, while a declared `per_million_tokens` unit says the 0.5 is already per
    million and must not be multiplied (a value whose per-million result is
    implausible, such as 0.5/token = $500,000/M, is dropped by the ceiling).
    """
    assert extract_model_info({"pricing.prompt": 0.0000005})["input_price"] == 0.5
    assert extract_model_info(
        {"pricing.prompt": 0.5, "pricing.unit": "per_million_tokens"}
    )["input_price"] == 0.5


def test_repeated_extraction_of_the_same_payload_carries_no_state_between_calls():
    """The winning unit is per-call state; a second pass sees the same result."""
    flat = {
        "pricing.prompt": 0.5,
        "metadata.pricing.input_per_million": 0.5,
        "pricing.unit": "per_million_tokens",
    }

    first = extract_model_info(flat)
    second = extract_model_info(flat)

    assert first == second == {"input_price": 0.5}


# ── The payload-level unit declaration carries provenance too ───────────────
#
# `pricing.unit` and `metadata.pricing.unit` are two spellings of one fact.
# The old holder kept whichever alias `_flatten()` yielded last, so the
# provider's JSON key order decided the scale of the same payload: 2 (no undo,
# per_token) or 2e-06 (undo, per_million_tokens). The unit is now an
# observation in the same rule competition as every price: both aliases are
# declared once at the same priority, and `_precedence()`'s pattern tie-break
# (never insertion order) chooses the winner.

_UNIT_ALIAS_PAYLOAD = [
    ("pricing.prompt", 0.000002),
    ("pricing.unit", "per_million_tokens"),
    ("metadata.pricing.unit", "per_token"),
]


@pytest.mark.parametrize(
    "metadata_first",
    [False, True],
    ids=["pricing-object-first", "metadata-object-first"],
)
def test_unit_aliases_resolve_identically_in_every_json_key_order(metadata_first):
    """The reproduced payload publishes one price in both key orders."""
    pairs = list(_UNIT_ALIAS_PAYLOAD)
    if metadata_first:
        pairs.reverse()

    result = extract_model_info(dict(pairs))

    # Same-priority aliases: `metadata.pricing.unit` sorts before
    # `pricing.unit`, so its per_token declaration wins and the per-token
    # `pricing.prompt` value is rescaled exactly once (0.000002 -> 2).
    assert result["input_price"] == 2


def test_conflicting_unit_aliases_resolve_by_pattern_precedence():
    """A same-priority conflict is a deterministic tie, not a key-order race."""
    forward = dict(_UNIT_ALIAS_PAYLOAD)
    backward = dict(reversed(_UNIT_ALIAS_PAYLOAD))

    assert extract_model_info(forward)["input_price"] == 2
    assert extract_model_info(backward)["input_price"] == 2


@pytest.mark.parametrize("alias", ["pricing.unit", "metadata.pricing.unit"])
def test_each_unit_alias_still_applies_the_per_million_undo(alias):
    """The winning unit still rescales the winning per-token rule exactly once."""
    result = extract_model_info({"pricing.prompt": 0.5, alias: "per_million_tokens"})
    assert result["input_price"] == 0.5


@pytest.mark.parametrize("alias", ["pricing.unit", "metadata.pricing.unit"])
def test_each_unit_alias_keeps_a_per_million_winner_verbatim(alias):
    """A unit declaration never rescales a rule that was already per million."""
    result = extract_model_info({"pricing.input": 3.0, alias: "per_million_tokens"})
    assert result["input_price"] == 3


# ── Two disjoint pricing families, and the unit is in the field name ─────────
#
# `pricing.input`/`output`/`cached_input` are quoted per million tokens, while
# `pricing.prompt`/`completion`/`input_cache_read` are quoted per token. One
# rule table treated both as per token, so every provider using the bare names
# published a price 1,000,000x too large: Aster::glm-5.2 showed $1,000,000/M on
# the live dashboard (and its $4/M output vanished through the price bound),
# Umans::umans-flash stored 150,000/600,000 for a 0.15/0.6 payload. The
# payloads below are the live provider responses, reduced to their pricing keys.


@pytest.mark.parametrize(
    "flat_input, expected",
    [
        # Aster glm-5.2: both spellings, and the explicit one is the only
        # source of the cached price.
        (
            {
                "pricing.input": 1,
                "pricing.output": 4,
                "pricing.input_per_million_tokens_usd": 1,
                "pricing.cached_input_per_million_tokens_usd": 0.2,
                "pricing.output_per_million_tokens_usd": 4,
            },
            {"input_price": 1, "output_price": 4, "cache_price": 0.2, "supports_cache": 1},
        ),
        # Umans umans-flash: bare per-million fields, no unit declared.
        (
            {"pricing.input": 0.15, "pricing.output": 0.6},
            {"input_price": 0.15, "output_price": 0.6},
        ),
        # Inco glm-5.3-flash: bare per-million fields plus cached input.
        (
            {"pricing.input": 0.15, "pricing.cached_input": 0.03, "pricing.output": 0.5},
            {"input_price": 0.15, "output_price": 0.5, "cache_price": 0.03, "supports_cache": 1},
        ),
        # Engy deepseek-v4.1-flash: genuinely per-token strings.
        (
            {
                "pricing.prompt": "0.00000006",
                "pricing.completion": "0.00000024",
                "pricing.input_cache_read": "0.000000006",
            },
            {"input_price": 0.06, "output_price": 0.24, "cache_price": 0.006, "supports_cache": 1},
        ),
    ],
    ids=["aster-both-spellings", "umans-bare-per-million", "inco-bare-per-million", "engy-per-token"],
)
def test_real_provider_payloads_price_in_usd_per_million(flat_input, expected):
    result = extract_model_info(flat_input)
    for key, value in expected.items():
        assert key in result, f"expected {key!r} missing; got {result!r}"
        assert result[key] == value, f"{key!r}: expected {value!r}, got {result[key]!r}"


@pytest.mark.parametrize("per_million_first", [False, True], ids=["bare-first", "explicit-first"])
def test_the_explicit_per_million_spelling_outranks_the_bare_one(per_million_first):
    """A payload that names its unit wins, whatever order the keys arrive in."""
    pairs = [
        ("pricing.input", 9),
        ("pricing.output", 9),
        ("pricing.cached_input", 9),
        ("pricing.input_per_million_tokens_usd", 1),
        ("pricing.output_per_million_tokens_usd", 2),
        ("pricing.cached_input_per_million_tokens_usd", 0.1),
    ]
    if per_million_first:
        pairs.reverse()
    result = extract_model_info(dict(pairs))

    assert result["input_price"] == 1
    assert result["output_price"] == 2
    assert result["cache_price"] == 0.1


@pytest.mark.parametrize(
    "declared",
    [
        10_000,
        10_000.0,
    ],
    ids=["ceiling-inclusive-int", "ceiling-inclusive-float"],
)
def test_a_price_at_the_ceiling_is_kept(declared):
    """`above 10,000` is the rule, so exactly 10,000 is still a price."""
    assert extract_model_info({"pricing.input": declared})["input_price"] == declared


def test_a_declared_per_million_unit_leaves_a_bare_price_untouched():
    """`pricing.unit` undoes a per-token winner only; a bare field is per million."""
    result = extract_model_info({
        "pricing.input": 1,
        "pricing.output": 4,
        "pricing.unit": "per_million_tokens",
    })

    assert result["input_price"] == 1
    assert result["output_price"] == 4


@pytest.mark.parametrize(
    "flat_input, dropped",
    [
        ({"pricing.input_per_million_tokens_usd": 10_001}, "input_price"),
        ({"pricing.input": 10_001}, "input_price"),
        ({"pricing.output": 20_000}, "output_price"),
        ({"pricing.cached_input": 10_001}, "cache_price"),
        ({"pricing.prompt": "0.5"}, "input_price"),
        ({"pricing.internal_reasoning": 1.0}, "reasoning_price"),
    ],
    ids=[
        "explicit-per-million",
        "bare-input",
        "bare-output",
        "bare-cached-input",
        "per-token-overflow",
        "reasoning-per-token-overflow",
    ],
)
def test_an_implausible_price_is_dropped_at_ingestion(flat_input, dropped):
    """Nothing above $10,000/M is stored, so nothing can be published.

    `pricing.prompt: "0.5"` is $500,000/M and `pricing.internal_reasoning: 1.0`
    (no unit) is $1,000,000/M; both are the same defect class as a bare field
    multiplied by 1e6, which is why the ceiling sits beside the int64 bound.
    """
    result = extract_model_info(flat_input)
    assert dropped not in result, result
    assert not [
        k for k in result if k.endswith("_price") and result[k] > 10_000
    ], result


def test_autoloops_modality_array_pricing_and_nested_context():
    """Live Autoloops prices sit inside modality arrays, beside their role.

    `input_modalities[0].pricing[0]` is
    `{"type": "prompt", "unit": "token", "cost_usd": 1.41e-7}`; a dotted-path
    rule sees only `...cost_usd` and cannot read the sibling `type`/`unit`, so
    the payload extracted no prices at all. The same payload nests its limits as
    `max_context_length.value` / `max_length.value`. This is the raw response
    shape reduced to the fields under test, so it also proves `_flatten()` hands
    the dedicated extractor the paths it expects.
    """
    raw = {
        "max_context_length": {"value": 32768},
        "max_length": {"value": 4096},
        "input_modalities": [
            {
                "type": "text",
                "pricing": [
                    {"type": "prompt", "unit": "token", "cost_usd": 1.41e-7},
                    {"type": "cached_prompt", "unit": "token", "cost_usd": 2.82e-9},
                ],
            },
        ],
        "output_modalities": [
            {
                "type": "text",
                "pricing": [
                    {"type": "completion", "unit": "token", "cost_usd": 5.64e-7},
                ],
            },
        ],
    }

    assert parse_model_object(raw) == {
        "context_window": 32768,
        "output_context": 4096,
        "input_price": 0.141,
        "output_price": 0.564,
        "cache_price": 0.00282,
        "supports_cache": 1,
    }


@pytest.mark.parametrize(
    "flat_input, expected",
    [
        # Both rules sit at priority 0 and the values disagree. The tie is
        # broken by pattern text (`pricing.input` sorts before
        # `pricing.prompt`), never by dict insertion order, so both key orders
        # publish the same number.
        ({"pricing.prompt": 5e-7, "pricing.input": 3}, 3),
        ({"pricing.input": 3, "pricing.prompt": 5e-7}, 3),
        # `pricing.input_per_m` names its unit at priority 2, so it wins over
        # the bare `pricing.input` in either order.
        ({"pricing.input": 3, "pricing.input_per_m": 0.24}, 0.24),
        ({"pricing.input_per_m": 0.24, "pricing.input": 3}, 0.24),
    ],
    ids=[
        "per-token-first",
        "per-million-first",
        "unit-bearing-first",
        "unit-bearing-last",
    ],
)
def test_same_priority_pricing_resolution_ignores_key_order(flat_input, expected):
    """Key order can never decide a price; the winning rule's own rank does."""
    assert extract_model_info(flat_input)["input_price"] == expected


# ── The lower bound is zero, not "anything above minus one" ─────────────────

def test_a_negative_price_is_dropped_at_ingestion():
    """A negative quote is not a price, so the canonical bound starts at 0.

    A lower bound of -1 would publish -$0.50/M and every slightly-negative
    value a provider emits, which is strictly worse than publishing nothing.
    """
    result = extract_model_info({"pricing.input": -0.5})
    assert "input_price" not in result
    assert not [key for key in result if key.endswith("_price")]


def test_a_stored_negative_price_is_dropped_with_one_warning(fresh_db, caplog):
    """The read path applies the same bound, because a hot deploy reruns no ingest."""
    reload_config()
    key = "Pricing::negative"
    db.update_model_info(
        key, {"model_id": "negative", "input_price": -0.5, "output_price": 1.0},
        overwrite=True,
    )
    db.commit()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        loaded = db.load_all_model_info()

    assert "input_price" not in loaded[key]
    assert loaded[key]["output_price"] == 1.0
    assert any(
        "input_price" in record.getMessage() and "-0.5" in record.getMessage()
        for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


# ── A provider boolean is never a numeric measurement ───────────────────────
#
# `_as_float` called `float(value)`, and `bool` is an `int` subclass, so
# `pricing.input: true` published `input_price: 1`, `pricing.image: true`
# published `image_price: 1`, and `wafer.pricing.input_cents_per_million: true`
# published `input_price: 0.01`. `_valid_numeric`'s bool rejection never saw
# them: the coercion had already turned the flag into a number. Every numeric
# rule and unit transform goes through `_as_float`, so the rejection lives
# there. The fabricated key must be absent, not zero.


def test_as_float_rejects_a_bool_and_still_reads_numbers():
    assert _as_float(True) is None
    assert _as_float(False) is None
    assert _as_float("1.5") == 1.5
    assert _as_float(2) == 2.0


@pytest.mark.parametrize(
    "flat_input, absent",
    [
        ({"pricing.input": True}, "input_price"),
        ({"pricing.output": True}, "output_price"),
        ({"pricing.cached_input": True}, "cache_price"),
        ({"pricing.image": True}, "image_price"),
        ({"pricing.input_per_m": True}, "input_price"),
        ({"pricing.input_per_million_tokens_usd": True}, "input_price"),
        ({"metadata.pricing.input_per_million": True}, "input_price"),
        ({"pricing.prompt": True}, "input_price"),
        ({"pricing.completion": True}, "output_price"),
        ({"pricing.input_cache_read": True}, "cache_price"),
        ({"pricing.internal_reasoning": True}, "reasoning_price"),
        ({"pricing.cacheReadInputPer1kTokens": True}, "cache_price"),
        ({"wafer.pricing.input_cents_per_million": True}, "input_price"),
        ({"wafer.pricing.output_cents_per_million": True}, "output_price"),
        ({"wafer.pricing.cache_read_cents_per_million": True}, "cache_price"),
        ({"wafer.pricing.cache_read_microcents_per_million": True}, "cache_price"),
        ({"created": True}, "created"),
        (
            {
                "input_modalities[0].pricing[0].cost_usd": True,
                "input_modalities[0].pricing[0].type": "prompt",
                "input_modalities[0].pricing[0].unit": "token",
            },
            "input_price",
        ),
    ],
    ids=[
        "bare-input",
        "bare-output",
        "bare-cached-input",
        "image",
        "input-per-m",
        "explicit-per-million",
        "metadata-per-million",
        "per-token-prompt",
        "per-token-completion",
        "per-token-cache",
        "per-token-reasoning",
        "per-1k-cache",
        "wafer-cents-input",
        "wafer-cents-output",
        "wafer-cents-cache",
        "wafer-microcents-cache",
        "created",
        "modality-cost",
    ],
)
def test_a_boolean_is_never_coerced_into_a_price_or_date(flat_input, absent):
    result = extract_model_info(flat_input)
    assert absent not in result, f"{absent!r} was fabricated from a boolean: {result!r}"


@pytest.mark.parametrize(
    "payload, absent",
    [
        ({"pricing": {"input": True}}, "input_price"),
        ({"pricing": {"image": True}}, "image_price"),
        ({"wafer": {"pricing": {"input_cents_per_million": True}}}, "input_price"),
    ],
    ids=["bare-input", "image", "wafer-cents"],
)
def test_parse_model_object_drops_a_boolean_price(payload, absent):
    assert absent not in parse_model_object(payload)


def test_a_boolean_cache_price_does_not_claim_cache_support():
    result = extract_model_info({"pricing.cached_input": True})
    assert "cache_price" not in result
    assert "supports_cache" not in result
