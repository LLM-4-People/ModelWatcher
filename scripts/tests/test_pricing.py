"""Unit tests for extract_model_info() pricing rules in backend/model_info.py.

Covers pricing normalization across provider formats (per-token, per-million,
cents-per-million) and priority resolution when multiple pricing sources present.
"""
import pytest

from backend.model_info import (
    _PER_TOKEN_PRICING_PATHS,
    _RULES,
    _SUFFIX_RULES,
    _per_token_to_per_m,
    extract_model_info,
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
        # NanoGPT: per-token FLOATS + pricing.unit = per_million_tokens -> undo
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
    """Without `pricing.unit` the documented per-token -> per-million rule applies."""
    assert extract_model_info({"pricing.prompt": 0.5})["input_price"] == 500_000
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
