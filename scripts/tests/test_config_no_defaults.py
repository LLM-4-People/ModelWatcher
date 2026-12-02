"""Test: config has no defaults in code - config is the sole source of truth.

Catches bug family #1: getattr(c, "field", default) in stats.py hid drifted
values (reliability weights 0.5/0.5 vs config 0.75/0.25).
"""
import ast
import copy
import pathlib
import re

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[2] / "backend"
DEFAULT_FLAGS = ("default_chart", "default_chart_mobile", "default_history", "default_history_mobile")


def _python_files():
    return list(BACKEND.glob("*.py"))


def _app_cfg() -> dict:
    """Load the tracked app.yaml template exactly as the app does."""
    from backend.config import _load_yaml

    return _load_yaml("app.yaml")


def test_no_getattr_with_non_none_default():
    """No getattr(c, ..., non-None) anywhere in backend except config.py."""
    violations = []
    for f in _python_files():
        if f.name == "config.py":
            continue
        src = f.read_text()
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 3
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == "c"
            ):
                third = node.args[2]
                if not (isinstance(third, ast.Constant) and third.value is None):
                    violations.append(f"{f.name}:{node.lineno}")
    assert not violations, f"getattr with non-None default found: {violations}"


def test_no_default_weight_dicts():
    """No _DEFAULT_*_WEIGHTS dicts in stats.py."""
    src = (BACKEND / "stats.py").read_text()
    assert "_DEFAULT_CONSISTENCY_WEIGHTS" not in src, "_DEFAULT_CONSISTENCY_WEIGHTS should be deleted"
    assert "_DEFAULT_SPEED_WEIGHTS" not in src, "_DEFAULT_SPEED_WEIGHTS should be deleted"


def test_stats_uses_direct_access():
    """stats.py accesses config via c.field, not getattr fallbacks."""
    src = (BACKEND / "stats.py").read_text()
    assert "getattr(c," not in src, "stats.py should not use getattr(c, ...)"
    assert "c.scores_consistency_weights" in src
    assert "c.scores_speed_weights" in src
    assert "c.scores_reliability_avail_weight" in src
    assert "c.scores_reliability_quality_weight" in src
    assert "c.min_data_points_score" in src
    assert "c.min_data_points_trend" in src


def test_config_validates_all_rate_limits():
    """config.py validates all 5 rate-limit keys."""
    src = (BACKEND / "config.py").read_text()
    for key in ("prefs_per_minute", "push_test_per_minute",
                "subscribe_per_minute", "validate_per_minute",
                "client_error_per_minute"):
        assert key in src, f"config.py missing rate limit key: {key}"


def test_config_loads_all_rate_limits():
    """config.py assigns all 5 rate-limit fields to c."""
    src = (BACKEND / "config.py").read_text()
    for field in ("notif_rate_limit_prefs", "notif_rate_limit_push_test",
                  "notif_rate_limit_subscribe", "notif_rate_limit_validate",
                  "notif_rate_limit_client_error"):
        assert f"c.{field}" in src, f"config.py missing c.{field} assignment"


# ── Time-range default flags ────────────────────────────────────────────────
# The frontend used to hardcode its initial chart/history ranges ('7d', '24h',
# '3d', '4h'), so a reconfigured time_ranges list could select a nonexistent
# key. Each slot is now owned by exactly one configured entry.


def test_time_ranges_ship_one_default_per_slot():
    """The tracked template is valid and names one owner for each slot."""
    from backend.config import _validate_config

    cfg = _app_cfg()
    _validate_config(cfg)
    for flag in DEFAULT_FLAGS:
        owners = [e["key"] for e in cfg["time_ranges"] if e.get(flag) is True]
        assert len(owners) == 1, f"{flag} owners: {owners}"


def test_time_range_default_flag_is_required():
    """Zero owners for a slot is a config error, not a JS fallback."""
    from backend.config import _validate_config

    cfg = _app_cfg()
    for entry in cfg["time_ranges"]:
        entry.pop("default_chart", None)
    with pytest.raises(ValueError, match=r"time_ranges.*default_chart"):
        _validate_config(cfg)


def test_time_range_default_flag_must_be_unique():
    """Two entries claiming the same slot is ambiguous and rejected."""
    from backend.config import _validate_config

    cfg = _app_cfg()
    entries = cfg["time_ranges"]
    for entry in entries:
        entry.pop("default_chart", None)
    entries[0]["default_chart"] = True
    entries[1]["default_chart"] = True
    with pytest.raises(ValueError, match=r"time_ranges.*default_chart"):
        _validate_config(cfg)


def test_time_range_default_flag_must_be_a_bool():
    """A stringy 'true' from YAML quoting is rejected instead of coerced."""
    from backend.config import _validate_config

    cfg = _app_cfg()
    owner = next(e for e in cfg["time_ranges"] if e.get("default_chart") is True)
    owner["default_chart"] = "true"
    with pytest.raises(ValueError, match=r"time_ranges\[\d+\]\.default_chart must be true or false"):
        _validate_config(cfg)


# ── Metric-notification cooldown config ─────────────────────────────────────
# The cooldown and its entry cap were code literals (300 s / 100 entries), so
# changing delivery behavior required editing Python. They are config now.


def test_metric_cooldown_keys_are_required_and_bounded():
    from backend.config import _validate_config

    cfg = _app_cfg()
    _validate_config(cfg)
    notif = cfg["notifications"]
    for key in ("metric_cooldown_seconds", "cooldown_max_entries", "status_cooldown_seconds"):
        assert key in notif, f"app.yaml template missing notifications.{key}"
        assert isinstance(notif[key], int)

    for key in ("metric_cooldown_seconds", "cooldown_max_entries", "status_cooldown_seconds"):
        broken = copy.deepcopy(cfg)
        broken["notifications"].pop(key)
        with pytest.raises(ValueError, match=key):
            _validate_config(broken)

    broken = copy.deepcopy(cfg)
    broken["notifications"]["metric_cooldown_seconds"] = -1
    with pytest.raises(ValueError, match="metric_cooldown_seconds"):
        _validate_config(broken)

    broken = copy.deepcopy(cfg)
    broken["notifications"]["cooldown_max_entries"] = 0
    with pytest.raises(ValueError, match="cooldown_max_entries"):
        _validate_config(broken)


def test_status_cooldown_key_is_required_and_bounded():
    from backend.config import _validate_config

    cfg = _app_cfg()
    _validate_config(cfg)
    assert isinstance(cfg["notifications"]["status_cooldown_seconds"], int)
    assert cfg["notifications"]["status_cooldown_seconds"] >= 0

    broken = copy.deepcopy(cfg)
    broken["notifications"].pop("status_cooldown_seconds")
    with pytest.raises(ValueError, match="status_cooldown_seconds"):
        _validate_config(broken)

    broken = copy.deepcopy(cfg)
    broken["notifications"]["status_cooldown_seconds"] = -1
    with pytest.raises(ValueError, match="status_cooldown_seconds"):
        _validate_config(broken)


def test_score_weights_must_name_the_result_keys_stats_reads():
    """A weight on a key stats does not read is silently dropped.

    ``ttft`` validated but ``compute_speed_score`` looks up ``ttft_ms``, so
    TTFT contributed nothing and the score collapsed to None. A missing weight
    was accepted just the same.
    """
    from backend.config import _validate_config

    cfg = copy.deepcopy(_app_cfg())
    cfg["scores"]["speed"]["weights"] = {"ttft": 0.5, "tps": 0.5}
    with pytest.raises(ValueError, match=r"scores\.speed\.weights\.ttft"):
        _validate_config(cfg)

    cfg = copy.deepcopy(_app_cfg())
    cfg["scores"]["speed"]["weights"] = {"ttft_ms": 0.5}
    with pytest.raises(ValueError, match=r"scores\.speed\.weights\.tps"):
        _validate_config(cfg)

    cfg = copy.deepcopy(_app_cfg())
    cfg["scores"]["consistency"]["weights"]["stalls"] = 0.5
    with pytest.raises(ValueError, match=r"scores\.consistency\.weights\.stalls"):
        _validate_config(cfg)


def test_metric_cooldown_values_land_on_c():
    """The config keys are the only source of the cooldowns and their bound."""
    from backend import state as st
    from backend.config import reload_config

    cfg = _app_cfg()
    reload_config()
    assert st.c.notif_metric_cooldown_seconds == cfg["notifications"]["metric_cooldown_seconds"]
    assert st.c.notif_cooldown_max_entries == cfg["notifications"]["cooldown_max_entries"]
    assert st.c.notif_status_cooldown_seconds == cfg["notifications"]["status_cooldown_seconds"]


def test_notifications_module_has_no_cooldown_literals():
    src = (BACKEND / "notifications.py").read_text()
    assert "_METRIC_NOTIF_COOLDOWN_SECS" not in src
    assert "_STATUS_NOTIF_COOLDOWN_SECS" not in src
    assert "c.notif_metric_cooldown_seconds" in src
    assert "c.notif_cooldown_max_entries" in src
    assert "c.notif_status_cooldown_seconds" in src


# ── Archived-row retention is configured, not defaulted ─────────────────────
# Archived models are exempt from retention_days, so their rows need their own
# bound. A code fallback would silently choose a cutoff for every deployment
# that never configured one; ``null`` (keep forever) is a decision that must be
# written down in app.yaml.


def test_archived_retention_days_is_configured_not_defaulted():
    """The template owns the value and ``reload_config`` maps it onto ``c``."""
    from backend import state as st
    from backend.config import reload_config

    cfg = _app_cfg()
    assert "archived_retention_days" in cfg["metrics"], "the template must carry the setting"
    assert cfg["metrics"]["archived_retention_days"] is None

    reload_config()

    assert "archived_retention_days" in vars(st.c), "reload_config() did not map the setting onto c"
    assert st.c.archived_retention_days is None


# ── Live-row retention accepts the same explicit "keep forever" opt-out ─────
# ``retention_days`` is normally a positive integer day count, but ``null`` is
# a first-class policy: no time-based purge runs for live models and the
# operator owns the resulting storage growth. Anything else (zero, negative,
# a string, a fraction, a bool, non-finite) is a config error, and the message
# names the field so a rejected hot reload explains itself.

_RETENTION_DAYS = "metrics.retention_days"


@pytest.mark.parametrize("value", [None, 1, 90, 3650])
def test_retention_days_accepts_null_or_a_positive_int(value):
    from backend import config_validation

    cfg = _app_cfg()
    cfg["metrics"]["retention_days"] = value
    if value is not None:
        # The cold tier may not keep raw rows longer than live retention would
        # (the documented cross-field rule), and it cannot be shorter than the
        # raw-only readers' windows. Retention this short only admits the
        # disabled form, so keep this test about the retention type itself.
        cfg["metrics"]["raw_detail_window_seconds"] = None
    config_validation.validate_app_config(cfg)


@pytest.mark.parametrize(
    "value",
    [0, -1, "90", 1.5, True, False, float("inf"), float("nan"), 10**400],
)
def test_retention_days_rejects_every_other_spelling(value):
    from backend import config_validation

    cfg = _app_cfg()
    cfg["metrics"]["retention_days"] = value
    with pytest.raises(ValueError, match=re.escape(_RETENTION_DAYS)) as excinfo:
        config_validation.validate_app_config(cfg)
    assert "must be" in str(excinfo.value)


def test_retention_days_template_opts_out_with_null():
    """The shipped template declares the opt-out; ``reload_config`` maps it."""
    from backend import state as st
    from backend.config import reload_config

    cfg = _app_cfg()
    assert cfg["metrics"]["retention_days"] is None

    reload_config()

    assert "retention_days" in vars(st.c), "reload_config() did not map the setting onto c"
    assert st.c.retention_days is None


# ── audits.yaml follows the same fail-fast policy as app.yaml/models.yaml ────
# Regression: a present-but-invalid audits file was caught by a broad
# `except Exception`, logged, and downgraded to "audits disabled". A typo in
# app.yaml/models.yaml aborts startup, so the operator's explicit intent to run
# audits was the one config that could be silently discarded. Only a missing
# file may select the documented "audits disabled" path.

_VALID_AUDITS = """\
audit:
  enabled: true
  interval: 3600
  suites:
    synbad:
      enabled: true
      stream: true
      count: 1
      url: "https://example.invalid/synbad"
"""

_INVALID_AUDITS = _VALID_AUDITS.replace("stream: true", 'stream: "yes-please"')


def _restore_audits_env(original: str | None):
    import os

    from backend.config import reload_config

    if original is None:
        os.environ.pop("MW_AUDITS_YAML", None)
    else:
        os.environ["MW_AUDITS_YAML"] = original
    reload_config()


def test_invalid_audits_file_fails_fast_and_leaves_runtime_unchanged(monkeypatch, tmp_path):
    import os

    from backend import state as st
    from backend.config import reload_config

    original = os.environ.get("MW_AUDITS_YAML")
    good = tmp_path / "audits-valid.yaml"
    good.write_text(_VALID_AUDITS, encoding="utf-8")
    bad = tmp_path / "audits-invalid.yaml"
    bad.write_text(_INVALID_AUDITS, encoding="utf-8")
    try:
        monkeypatch.setenv("MW_AUDITS_YAML", str(good))
        reload_config()
        baseline = (st.c.audit_enabled, st.c.audit_interval, copy.deepcopy(st.c.audit_suites))
        assert baseline[0] is True and baseline[1] == 3600

        monkeypatch.setenv("MW_AUDITS_YAML", str(bad))
        with pytest.raises(ValueError) as excinfo:
            reload_config()

        message = str(excinfo.value)
        assert str(bad) in message, f"the failing path is not named: {message}"
        assert "stream must be true or false" in message, message
        assert (st.c.audit_enabled, st.c.audit_interval, st.c.audit_suites) == baseline, (
            "a failed audits load mutated c.audit_*"
        )
    finally:
        _restore_audits_env(original)


def test_unparsable_audits_file_fails_fast(monkeypatch, tmp_path):
    import os

    from backend.config import reload_config

    original = os.environ.get("MW_AUDITS_YAML")
    broken = tmp_path / "audits-broken.yaml"
    broken.write_text("audit: [unclosed\n", encoding="utf-8")
    try:
        monkeypatch.setenv("MW_AUDITS_YAML", str(broken))
        with pytest.raises(ValueError) as excinfo:
            reload_config()
        message = str(excinfo.value)
        assert "audits.yaml" in message, message
        assert str(broken) in message, f"the failing path is not named: {message}"
    finally:
        _restore_audits_env(original)


def test_missing_audits_file_disables_audits_without_raising(monkeypatch, tmp_path):
    import os

    from backend import state as st
    from backend.config import reload_config

    original = os.environ.get("MW_AUDITS_YAML")
    missing = tmp_path / "audits-absent.yaml"
    assert not missing.exists()
    try:
        monkeypatch.setenv("MW_AUDITS_YAML", str(missing))
        reload_config()
        assert st.c.audit_enabled is False
        assert st.c.audit_interval is None
        assert st.c.audit_suites == {}
    finally:
        _restore_audits_env(original)


def test_valid_audits_file_loads(monkeypatch, tmp_path):
    import os

    from backend import state as st
    from backend.config import reload_config

    original = os.environ.get("MW_AUDITS_YAML")
    good = tmp_path / "audits-valid.yaml"
    good.write_text(_VALID_AUDITS, encoding="utf-8")
    try:
        monkeypatch.setenv("MW_AUDITS_YAML", str(good))
        reload_config()
        assert st.c.audit_enabled is True
        assert st.c.audit_interval == 3600
        assert st.c.audit_suites["synbad"]["stream"] is True
        assert st.c.audit_suites["synbad"]["url"] == "https://example.invalid/synbad"
    finally:
        _restore_audits_env(original)
