"""One owner for the YAML-backed runtime config precondition.

`backend.main` loads config at import time; a module that drives domain
functions directly must load it itself and the suite's temporary copies must
be the ones loaded. Importing these fixtures under the module's existing local
names keeps one definition and one docstring instead of one copy per file.

The fixtures are autouse only for the modules that import them.
"""
import pytest


def _load() -> None:
    from backend.config import reload_config

    reload_config()


@pytest.fixture(scope="session", autouse=True)
def loaded_config():
    """Load the suite's temporary config once for the module."""
    _load()


@pytest.fixture(autouse=True)
def configured():
    """Load the suite's temporary config before every test."""
    _load()


@pytest.fixture(scope="module", autouse=True)
def configured_module():
    """Load the suite's temporary config once per module."""
    _load()
