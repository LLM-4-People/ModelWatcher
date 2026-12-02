"""One owner for the optional staging-instance tests.

The suite is in-process by default. ``MW_INTEGRATION_URL`` only *adds* the
explicitly marked integration cases; it must never make an in-process case
disappear. ``test_integration_owner.py`` enforces both halves of that rule.

A staging URL is never committed here: pointing the variable at a disposable
instance is an operator choice, and the integration cases stay skipped (with
this reason visible under ``pytest -ra``) when it is unset.
"""
import os

import pytest

ENV = "MW_INTEGRATION_URL"
MARKER = "integration"

INTEGRATION_URL = (os.environ.get(ENV) or "").rstrip("/")

INTEGRATION = pytest.mark.integration

REQUIRES_URL = pytest.mark.skipif(
    not INTEGRATION_URL,
    reason=f"{MARKER}: set {ENV} to a staging instance to run this contract",
)
