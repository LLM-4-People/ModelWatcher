"""Contract tests for duplicate entries in the universal runtime lock.

`requirements.lock` is regenerated with `--universal`, so the same distribution
can legitimately appear more than once with disjoint markers. The checker must
preserve every entry (an inapplicable duplicate must never hide an applicable
pin), evaluate every applicable entry, and treat two applicable entries for one
name as an invalid lock. The pristine lock must parse to exactly one entry per
`name==version` line.
"""
from __future__ import annotations

import pytest
from test_release_tooling import ROOT, _checker

DUP_MARKERS = ['python_version >= "3.13"', 'python_version < "3.13"']
DUP_CASES = [
    (
        "applicable first",
        {"demo": [("2.0.0", DUP_MARKERS[0]), ("1.0.0", DUP_MARKERS[1])]},
        ["demo: installed 9.9.9 != locked 2.0.0"],
        0,
    ),
    (
        "applicable last",
        {"demo": [("1.0.0", DUP_MARKERS[1]), ("2.0.0", DUP_MARKERS[0])]},
        ["demo: installed 9.9.9 != locked 2.0.0"],
        0,
    ),
    (
        "no entry applicable",
        {"demo": [("1.0.0", DUP_MARKERS[1]), ("2.0.0", DUP_MARKERS[1])]},
        [],
        2,
    ),
    (
        "two entries applicable",
        {"demo": [("1.0.0", None), ("2.0.0", DUP_MARKERS[0])]},
        ["demo: lock has 2 applicable entries (ambiguous)"],
        0,
    ),
]


@pytest.mark.parametrize(("case", "locked", "expected", "skipped"), DUP_CASES)
def test_parity_evaluates_every_entry_for_a_duplicated_distribution(
    case, locked, expected, skipped
):
    checker = _checker()
    failures, actual_skipped = checker.compare(
        locked, {"demo": "9.9.9"}, env={"python_version": "3.13"}
    )
    assert failures == expected, case
    assert actual_skipped == skipped, case


def test_parse_lock_keeps_every_entry_and_parses_the_pristine_lock():
    checker = _checker()
    text = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    locked = checker.parse_lock(text)
    pin_lines = [
        line for line in text.splitlines()
        if "==" in line and not line.lstrip().startswith("#")
    ]
    assert sum(len(entries) for entries in locked.values()) == len(pin_lines) == 44
    assert len(locked) == 44
    # The pristine lock has no duplicate name. A fabricated identical install
    # (never this machine's environment) proves compare accepts every entry.
    installed = {name: entries[0][0] for name, entries in locked.items()}
    failures, skipped = checker.compare(
        locked,
        installed,
        env={
            "implementation_name": "cpython",
            "platform_python_implementation": "CPython",
            "sys_platform": "linux",
        },
    )
    assert failures == []
    assert skipped == 0
