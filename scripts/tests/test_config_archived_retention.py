"""``metrics.archived_retention_days`` - the only bound on archived rows.

Archived models are exempt from ``metrics.retention_days``: their history is the
record of why they were archived. ``archived_retention_days`` is the separate
bound for those rows. ``null`` is the sole opt-out (keep them forever); any
other value is a positive number of days. Zero, negatives, booleans, strings,
NaN/inf and non-numeric types are rejected at config load, because a zero or
negative cutoff would delete the row the archive just preserved.

The key has no code default: it is required in ``app.yaml`` and lands on
``st.c.archived_retention_days`` verbatim (``None`` included), so the pruning
reader never has to invent a value.
"""
from __future__ import annotations

import copy
import os
import pathlib

import pytest

from backend import config, config_validation
from backend import state as st

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
EXAMPLE = REPO_ROOT / "config" / "app.yaml.example"
DEPLOYMENT = REPO_ROOT / "config" / "app.yaml"
FIELD = "metrics.archived_retention_days"
OPT_OUT_LINE = "archived_retention_days: null"


def _app_cfg() -> dict:
    """The document the suite runs against (conftest points at the template)."""
    return copy.deepcopy(config._load_yaml("app.yaml"))


def _with_cutoff(value) -> dict:
    cfg = _app_cfg()
    cfg["metrics"]["archived_retention_days"] = value
    return cfg


# ``null`` plus every positive spelling the DB reader may receive: an integer
# number of days, a fractional one (0.5 d = 12 h), and an integral float.
ACCEPTED = [None, 1, 90, 3650, 0.5, 1.5, 30.0]

# A zero/negative cutoff would prune the row the archive just kept, so it is a
# config error, not a clamp. Everything else is not a day count at all.
REJECTED = [
    (0, "must be > 0"),
    (0.0, "must be > 0"),
    (-1, "must be > 0"),
    (-0.5, "must be > 0"),
    (True, "must be a finite number"),
    (False, "must be a finite number"),
    ("30", "must be a finite number"),
    ("", "must be a finite number"),
    ([], "must be a finite number"),
    (["30"], "must be a finite number"),
    ({}, "must be a finite number"),
    (float("nan"), "must be a finite number"),
    (float("inf"), "must be a finite number"),
    (float("-inf"), "must be a finite number"),
]


@pytest.mark.parametrize("value", ACCEPTED)
def test_null_and_positive_day_counts_are_accepted(value):
    config_validation.validate_app_config(_with_cutoff(value))


@pytest.mark.parametrize(("value", "reason"), REJECTED)
def test_invalid_cutoff_is_rejected_with_the_field_path(value, reason):
    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_app_config(_with_cutoff(value))
    message = str(excinfo.value)
    assert FIELD in message, message
    assert reason in message, message


def test_the_cutoff_is_required_not_defaulted():
    """An omitted key is a config error; silence would pick a cutoff for you."""
    cfg = _app_cfg()
    cfg["metrics"].pop("archived_retention_days")
    with pytest.raises(ValueError, match=r"metrics\.archived_retention_days is required"):
        config_validation.validate_app_config(cfg)


def test_the_tracked_example_opts_out_with_null():
    """The shipped template keeps archived rows forever, explicitly."""
    from backend.config import _load_yaml

    doc = _load_yaml("app.yaml")
    assert doc["metrics"]["archived_retention_days"] is None
    config_validation.validate_app_config(doc)


def _deployment_document() -> pathlib.Path | None:
    """The deployment app.yaml, or ``None`` when it is absent or just the template.

    CI bootstraps ``config/app.yaml`` by copying the tracked example, so the
    file exists but is byte-identical to the template
    ``test_the_tracked_example_opts_out_with_null`` already validates. Treating
    that copy as "the deployment" made this gate a tautology (R12-F7): it could
    never fail for the reason its name claims. Only a distinct document is
    validated here; the loader-wiring test below runs everywhere.
    """
    if not DEPLOYMENT.exists():
        return None
    if DEPLOYMENT.read_bytes() == EXAMPLE.read_bytes():
        return None
    return DEPLOYMENT


@pytest.mark.skipif(
    _deployment_document() is None,
    reason=(
        "no deployment app.yaml distinct from the tracked example: absent, or "
        "the CI bootstrap copy, so there is no live document to validate"
    ),
)
def test_the_deployment_config_parses_with_the_cutoff_present(monkeypatch):
    """A genuine deployment document must satisfy the same validator (env resolved as at boot)."""
    deployment = _deployment_document()
    monkeypatch.setenv("MW_APP_YAML", str(deployment))
    doc = config._load_yaml("app.yaml")
    config_validation.validate_app_config(doc)
    assert "archived_retention_days" in doc["metrics"], (
        "the deployment app.yaml predates the required key - a restart would FATAL"
    )


@pytest.mark.parametrize(("token", "expected"), [("null", None), ("90", 90), ("0.5", 0.5)])
def test_the_loaded_cutoff_lands_on_the_runtime_namespace(app_yaml, token, expected):
    """A validated key that never reaches ``st.c`` is still broken at runtime.

    This is the property the deployment test cannot assert in CI: the loader
    must map the document value verbatim (including ``null``) onto the runtime
    namespace every reader consults.
    """
    app_yaml(token)
    config.reload_config()
    assert st.c.archived_retention_days == expected


@pytest.fixture
def app_yaml(tmp_path, monkeypatch):
    """Point ``MW_APP_YAML`` at a temp app.yaml derived from the tracked template.

    The rewrite touches exactly the one opt-out line, so the rest of the
    document stays the known-good template. The original env var and the live
    runtime config are restored afterwards, whichever way the test exits.
    """
    original = os.environ.get("MW_APP_YAML")
    template = EXAMPLE.read_text(encoding="utf-8")
    assert template.count(OPT_OUT_LINE) == 1, "the template must carry exactly one opt-out line"
    path = tmp_path / "app.yaml"

    def write(value_token: str) -> pathlib.Path:
        path.write_text(
            template.replace(OPT_OUT_LINE, f"archived_retention_days: {value_token}"),
            encoding="utf-8",
        )
        return path

    write("null")
    monkeypatch.setenv("MW_APP_YAML", str(path))
    try:
        yield write
    finally:
        if original is None:
            os.environ.pop("MW_APP_YAML", None)
        else:
            os.environ["MW_APP_YAML"] = original
        config.reload_config()


def test_reload_maps_the_configured_days_onto_c(app_yaml):
    app_yaml("30")
    config.reload_config()
    assert st.c.archived_retention_days == 30


def test_null_lands_as_none_not_a_code_default(app_yaml):
    app_yaml("null")
    config.reload_config()
    assert "archived_retention_days" in vars(st.c)
    assert st.c.archived_retention_days is None


def test_changing_the_cutoff_hot_reloads_without_a_restart(app_yaml):
    """The watcher's path is ``reload_config()``; ``c`` is mutated, not replaced."""
    app_yaml("30")
    config.reload_config()
    assert st.c.archived_retention_days == 30
    shared_c = id(st.c)

    app_yaml("0.5")
    config.reload_config()

    assert st.c.archived_retention_days == 0.5
    assert id(st.c) == shared_c, "a reload replaced the shared c namespace instead of mutating it"


def test_a_rejected_cutoff_leaves_the_live_value_untouched(app_yaml):
    """Validation runs before any mutation, so a bad edit cannot half-apply."""
    app_yaml("30")
    config.reload_config()
    baseline = st.c.archived_retention_days
    assert baseline == 30

    app_yaml("0")
    with pytest.raises(ValueError, match=r"metrics\.archived_retention_days"):
        config.reload_config()

    assert st.c.archived_retention_days == baseline
