"""Known-answer oracle for ``backend.stats.percentile`` (round-29 S8-3).

Contract (``backend/stats.py:61``): ``percentile(sorted_vals, p)`` is the p-th
percentile of pre-sorted observations using linear interpolation, ``None`` for
an empty list, and the observation itself for a single value.

Definition used by this module, written from the contract rather than from the
implementation:

    For n sorted observations ``x_0 <= ... <= x_{n-1}`` and ``q = p / 100``,
    draw the polyline through the n points ``(i / (n-1), x_i)``. The p-th
    percentile is that polyline's value at ``q``: between the two order
    statistics whose plotting positions bracket ``q``, the result is their
    linear blend. At ``q = 0`` it is the minimum, at ``q = 1`` the maximum,
    and with n = 1 the only observation is its own percentile at every p.
    This is the type-7 ("linear") sample quantile: R's default, NumPy's
    default, and Excel's ``PERCENTILE.INC``.

``_oracle`` evaluates that definition with exact ``fractions.Fraction``
arithmetic, locating the bracketing segment by comparing rational plotting
positions. It neither imports nor calls ``percentile``, so a mutant of the
production estimator cannot move the expectation it is compared with.

Why this suite exists: ``test_measurement_units.py:1038``, ``:1101`` and
``:1153`` compute their expected P99 by calling ``percentile()`` itself. A
mutant that returned the maximum therefore passed every percentile-owning
suite; only the incidental line-count ratchet objected, and a same-length
rewrite survived the whole run. The literal anchor rows and the 81-gap stream
case below are the independent expectations.
"""
from fractions import Fraction

import pytest
from test_measurement_units import _itl_fixture

from backend.config import reload_config
from backend.state import c
from backend.stats import percentile, tier_idx

P_GRID = (0, 1, 50, 90, 95, 99, 100)

# One dataset per shape the estimator must handle: every small n, the two
# larger sizes used in production, a heavy duplicate tail (the 81-gap stream),
# negatives, and non-integer values.
DATASETS = {
    "n1": [42.0],
    "n2": [10.0, 20.0],
    "n3": [0.0, 50.0, 100.0],
    "n4": [1.0, 2.0, 3.0, 4.0],
    "n5": [1.0, 2.0, 3.0, 4.0, 5.0],
    "n10": [float(i) for i in range(10)],
    "n100": [float(i) for i in range(100)],
    "duplicates": [100.0] * 80 + [700.0],
    "flat_duplicates": [5.0] * 7,
    "negatives": [-500.0, -100.0, -10.0, -1.0],
    "floats": [0.1, 0.2, 0.4, 0.8, 1.6],
    "mixed_sign": [-2.5, -0.5, 0.0, 0.25, 3.5],
}

# Hand-computed anchors (the arithmetic is written beside each one). They are
# deliberately literal: if the oracle helper above were ever rewritten into a
# mirror of the production formula, these rows would still pin the contract.
ANCHORS = (
    # n=1: the observation at every p.
    ("single-p0", [42.0], 0, 42.0),
    ("single-p50", [42.0], 50, 42.0),
    ("single-p100", [42.0], 100, 42.0),
    # n=2, [10, 20]: position p/100 of the one interval.
    ("pair-p1", [10.0, 20.0], 1, 10.1),
    ("pair-p50", [10.0, 20.0], 50, 15.0),
    ("pair-p99", [10.0, 20.0], 99, 19.9),
    ("pair-p100", [10.0, 20.0], 100, 20.0),
    # n=3, [0, 50, 100]: k = p/100 * 2.
    ("three-p50", [0.0, 50.0, 100.0], 50, 50.0),
    ("three-p90", [0.0, 50.0, 100.0], 90, 90.0),
    ("three-p95", [0.0, 50.0, 100.0], 95, 95.0),
    ("three-p99", [0.0, 50.0, 100.0], 99, 99.0),
    # n=4, [1, 2, 3, 4]: k = p/100 * 3.
    ("four-p90", [1.0, 2.0, 3.0, 4.0], 90, 3.7),
    ("four-p95", [1.0, 2.0, 3.0, 4.0], 95, 3.85),
    ("four-p99", [1.0, 2.0, 3.0, 4.0], 99, 3.97),
    # n=5, [1, 2, 3, 4, 5]: k = p/100 * 4.
    ("five-p1", [1.0, 2.0, 3.0, 4.0, 5.0], 1, 1.04),
    ("five-p50", [1.0, 2.0, 3.0, 4.0, 5.0], 50, 3.0),
    ("five-p90", [1.0, 2.0, 3.0, 4.0, 5.0], 90, 4.6),
    ("five-p95", [1.0, 2.0, 3.0, 4.0, 5.0], 95, 4.8),
    ("five-p99", [1.0, 2.0, 3.0, 4.0, 5.0], 99, 4.96),
    # n=10, [0..9]: k = p/100 * 9.
    ("ten-p50", [float(i) for i in range(10)], 50, 4.5),
    ("ten-p90", [float(i) for i in range(10)], 90, 8.1),
    ("ten-p99", [float(i) for i in range(10)], 99, 8.91),
    # n=100, [0..99]: k = p/100 * 99.
    ("hundred-p50", [float(i) for i in range(100)], 50, 49.5),
    ("hundred-p95", [float(i) for i in range(100)], 95, 94.05),
    ("hundred-p99", [float(i) for i in range(100)], 99, 98.01),
    # The 81-gap stream: 80 x 100 ms then one 700 ms outlier. The 99th
    # position is 0.99 * 80 = 79.2, i.e. 20% of the way from the last 100 ms
    # observation to the 700 ms maximum: 100 + 0.2 * 600 = 220 ms. Returning
    # the maximum (or p100) publishes 700 ms instead.
    ("gaps-p99", [100.0] * 80 + [700.0], 99, 220.0),
    ("gaps-p100", [100.0] * 80 + [700.0], 100, 700.0),
    # Negatives: k = p/100 * 3, interpolating from -500 to -1.
    ("negative-p0", [-500.0, -100.0, -10.0, -1.0], 0, -500.0),
    ("negative-p50", [-500.0, -100.0, -10.0, -1.0], 50, -55.0),
    ("negative-p90", [-500.0, -100.0, -10.0, -1.0], 90, -3.7),
    ("negative-p99", [-500.0, -100.0, -10.0, -1.0], 99, -1.27),
    # Non-integers: k = p/100 * 4.
    ("float-p50", [0.1, 0.2, 0.4, 0.8, 1.6], 50, 0.4),
    ("float-p95", [0.1, 0.2, 0.4, 0.8, 1.6], 95, 1.44),
    ("float-p99", [0.1, 0.2, 0.4, 0.8, 1.6], 99, 1.568),
)


def _oracle(values, p):
    """Type-7 quantile from the definition, in exact rational arithmetic.

    This is intentionally not a transcription of the production body: it walks
    the rational plotting positions ``i / (n-1)`` to find the segment that
    contains ``p / 100``, then blends the two order statistics exactly. The
    result is converted to ``float`` only at the boundary, so the expectation
    carries no accumulated binary error of its own.
    """
    ordered = sorted(values)
    n = len(ordered)
    if n == 1:
        return float(ordered[0])
    q = Fraction(p, 100)
    for i in range(n - 1):
        left = Fraction(i, n - 1)
        right = Fraction(i + 1, n - 1)
        if left <= q <= right:
            t = (q - left) / (right - left)
            lo = Fraction(ordered[i])
            hi = Fraction(ordered[i + 1])
            return float(lo + t * (hi - lo))
    raise AssertionError(f"p={p} is outside [0, 100]")


@pytest.mark.parametrize(
    "values,p,expected",
    [pytest.param(values, p, expected, id=label)
     for label, values, p, expected in ANCHORS],
)
def test_percentile_known_answers_are_independent(values, p, expected):
    """Literal expected values, not an expectation produced by the estimator.

    A maximum/p100 mutant publishes 700 for ``gaps-p99`` (expected 220) and
    fails the single-value rows through the empty-list contract as well.
    """
    assert percentile(values, p) == pytest.approx(expected, rel=1e-12, abs=1e-12)


@pytest.mark.parametrize("name", sorted(DATASETS))
@pytest.mark.parametrize("p", P_GRID)
def test_percentile_matches_exact_rational_oracle(name, p):
    """The full (dataset, p) matrix against the independent definition."""
    values = DATASETS[name]
    expected = _oracle(values, p)
    assert percentile(sorted(values), p) == pytest.approx(expected, rel=1e-12, abs=1e-12), (
        f"{name} p={p}: production {percentile(sorted(values), p)!r} != oracle {expected!r}"
    )


@pytest.mark.parametrize("name", ["n5", "n10", "n100", "negatives", "floats"])
def test_percentile_every_whole_percent_matches_the_oracle(name):
    """Every p in 0..100, so a boundary-only implementation cannot hide."""
    values = DATASETS[name]
    for p in range(101):
        expected = _oracle(values, p)
        assert percentile(sorted(values), p) == pytest.approx(expected, rel=1e-12, abs=1e-12), (
            f"{name} p={p}: production {percentile(sorted(values), p)!r} != oracle {expected!r}"
        )


@pytest.mark.parametrize("name", sorted(DATASETS))
def test_percentile_is_monotone_and_bounded(name):
    """Adjacency: quantiles cannot decrease with p and stay inside the data.

    p50 lies between min and max, p99 <= max, and p99 >= p95 for every
    dataset. These inequalities are necessary but not sufficient (a flat
    maximum is monotone and bounded); the anchor and oracle rows above are
    what distinguish the expected 220 ms P99 from the 700 ms maximum.
    """
    values = sorted(DATASETS[name])
    got = [percentile(values, p) for p in P_GRID]
    assert got[0] == values[0]
    assert got[-1] == values[-1]
    assert got == sorted(got), f"{name}: percentiles are not monotone in p: {got}"
    p50, p95, p99 = percentile(values, 50), percentile(values, 95), percentile(values, 99)
    assert values[0] <= p50 <= values[-1], f"{name}: median outside [min, max]"
    assert p99 <= values[-1], f"{name}: p99 above the maximum"
    assert p99 >= p95, f"{name}: p99 below p95"


def test_percentile_empty_and_single_observation():
    """The two edge contracts: empty is None, one observation is every p."""
    assert percentile([], 50) is None
    for p in P_GRID:
        assert percentile([42.0], p) == 42.0


def test_eighty_one_gap_stream_publishes_220_ms_p99_not_700_ms():
    """The published stream value, not a tier computed from the same function.

    The fixture is the S8-3 case: 80 gaps of 100 ms and one 700 ms outlier.
    The definition gives p99 = 100 + 0.2 * (700 - 100) = 220.0 ms, tier 3
    (OK, below the 500 ms Bad threshold); the maximum is 700 ms, which under
    the same P99 thresholds would be tier 4 (Critical). The old suite only
    compared a tier to a tier and could not tell those apart.
    """
    reload_config()
    gaps = [100.0] * 80 + [700.0]
    stats, observed = _itl_fixture(gaps, jitter=0.0)
    assert len(observed) == 81
    assert stats.raw_max_itl_ms == pytest.approx(700.0, abs=0.1)
    assert stats.raw_p99_itl_ms == 220.0
    cfg = c.color_thresholds["raw_p99_itl_ms"]
    thresholds = cfg["thresholds"]
    assert tier_idx(stats.raw_p99_itl_ms, thresholds, cfg["higher_is_better"],
                    metric="raw_p99_itl_ms") == 3
    assert tier_idx(700.0, thresholds, cfg["higher_is_better"],
                    metric="raw_p99_itl_ms") == 4
