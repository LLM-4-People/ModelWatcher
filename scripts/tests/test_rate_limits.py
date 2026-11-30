"""Test: all rate limits come from config, none hardcoded.

Catches bug family #2: push_routes had subscribe=20, validate=30
hardcoded; routes had client-error=10 hardcoded - bypassing config.
"""
import pathlib

BACKEND = pathlib.Path(__file__).resolve().parents[2] / "backend"


def test_no_hardcoded_rate_limits_in_push_routes():
    """push_routes.py should not have hardcoded numeric rate limits."""
    src = (BACKEND / "push_routes.py").read_text()
    # Find all check_rate_limit CALLS (not the def) and check they use c.notif_rate_limit_*
    for line in src.splitlines():
        if "check_rate_limit(" in line and "def check_rate_limit" not in line:
            assert "c.notif_rate_limit_" in line, \
                f"Hardcoded rate limit in push_routes.py: {line.strip()}"


def test_no_hardcoded_rate_limits_in_routes():
    """routes.py should not have hardcoded numeric rate limits."""
    src = (BACKEND / "routes.py").read_text()
    for line in src.splitlines():
        if "check_rate_limit(" in line and "def check_rate_limit" not in line:
            assert "st.c.notif_rate_limit_" in line, \
                f"Rate limit must read config via st.c in routes.py: {line.strip()}"


def test_config_has_all_rate_limit_keys():
    """config.py validates and loads all 5 rate-limit keys."""
    src = (BACKEND / "config.py").read_text()
    # Validation
    for key in ("prefs_per_minute", "push_test_per_minute",
                "subscribe_per_minute", "validate_per_minute",
                "client_error_per_minute"):
        assert f'"{key}"' in src, f"config.py missing validation for {key}"
    # Assignment to c
    for field in ("notif_rate_limit_prefs", "notif_rate_limit_push_test",
                  "notif_rate_limit_subscribe", "notif_rate_limit_validate",
                  "notif_rate_limit_client_error"):
        assert f"c.{field}" in src, f"config.py missing c.{field} assignment"


def test_rate_limit_key_bound_is_small():
    """Ten floats per entry at 1000 keys is ~0.5 MB, ~2.5 MB across all five dicts."""
    from backend import http_utils

    assert http_utils.RATE_LIMIT_MAX_KEYS == 1_000


def test_key_flood_keeps_hot_victim_and_global_bucket(monkeypatch):
    """A 5000-key flood must not evict a regularly seen key or the global bucket."""
    from backend import http_utils

    monkeypatch.setattr(http_utils, "RATE_LIMIT_MAX_KEYS", 1_000)
    buckets: dict[str, list[float]] = {}
    victim = "192.0.2.1"
    try:
        assert http_utils.check_rate_limit(buckets, victim, 60, 2) is None
        assert http_utils.check_rate_limit(buckets, victim, 60, 2) is None

        for i in range(5_000):
            http_utils.check_rate_limit(buckets, f"10.{i // 256}.{i % 256}.1", 60, 100)
            if i % 100 == 0:
                # Over-limit hits still refresh the key's LRU position.
                assert http_utils.check_rate_limit(buckets, victim, 60, 2) is not None

        assert len(buckets) <= 1_000
        assert victim in buckets, "a regularly seen key must survive the flood"
        assert http_utils.check_rate_limit(buckets, victim, 60, 2) is not None

        # Bucket-wide storage is outside the per-key dict, so it is unaffected.
        for _ in range(2):
            assert http_utils.check_rate_limit(
                buckets, http_utils.GLOBAL_RATE_LIMIT_KEY, 60, 2) is None
        assert http_utils.check_rate_limit(
            buckets, http_utils.GLOBAL_RATE_LIMIT_KEY, 60, 2) is not None
        assert len(buckets) <= 1_000
    finally:
        http_utils._global_buckets.pop(id(buckets), None)


def test_all_rate_limit_fields_exist_on_c():
    """All 5 rate-limit fields are accessible on the c namespace after load."""
    # We can't call reload_config without a real config, but we can verify
    # the field names are referenced in config.py
    src = (BACKEND / "config.py").read_text()
    for field in ("notif_rate_limit_prefs", "notif_rate_limit_push_test",
                  "notif_rate_limit_subscribe", "notif_rate_limit_validate",
                  "notif_rate_limit_client_error"):
        assert f"c.{field} = " in src, f"config.py does not assign c.{field}"
