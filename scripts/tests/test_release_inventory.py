"""Synthetic cases for the transitive release-rendered inventory (S8-R34-F5/A2).

The shipped inventory used to build each test module's fixture graph from the
function definitions in that one file. A fixture in ``conftest.py``, a fixture
imported from a helper module, or a helper that calls
``pytest.importorskip("playwright.sync_api")`` at module level was invisible, so
such a suite skipped green in release mode while the inventory passed. These
cases pin the fixture/import graph in ``_release_inventory``; the shipped
registry contract itself remains in ``test_release_upgrade_notes.py``.
"""
from __future__ import annotations

from pathlib import Path

import conftest
from _release_inventory import _browser_using_modules

_CONFTEST_BROWSER_FIXTURE = """\
import pytest


@pytest.fixture
def remote_page(browser):
    return browser
"""

_CONFTEST_INDIRECT_SUITE = """\
def test_a_conftest_indirect_browser_case(remote_page):
    assert remote_page is not None
"""

_HELPER_FIXTURE_MODULE = """\
import pytest


@pytest.fixture
def helper_page(browser):
    return browser
"""

_HELPER_IMPORT_SUITE = """\
from _fixture_helpers import helper_page


def test_an_imported_helper_fixture_case(helper_page):
    assert helper_page is not None
"""

_HELPER_ALIAS_SUITE = """\
from _fixture_helpers import helper_page as hp


def test_an_aliased_helper_fixture_case(hp):
    assert hp is not None
"""

_BROWSER_SKIP_HELPER = """\
import pytest

pytest.importorskip("playwright.sync_api")
"""

_BROWSER_SKIP_BRIDGE = """\
from _browser_skip import *  # noqa: F403


def helper_value():
    return 1
"""

_HELPER_IMPORT_SKIP_SUITE = """\
from _fixture_helpers import helper_value


def test_a_test_importing_a_transitive_browser_skipping_helper():
    assert helper_value() == 1
"""

_SUBDIR_BROWSER_SKIP_HELPER = """\
import pytest

pytest.importorskip("playwright.sync_api")


def helper_value():
    return 1
"""

_SUBDIR_PACKAGE_INIT = """\
from ._browser_skip import helper_value
"""

_SUBDIR_HELPER_SUITE = """\
from helpers import helper_value


def test_a_test_importing_a_subdirectory_helper_package():
    assert helper_value() == 1
"""

_FRONTEND_FIXTURE_OWNER = """\
import pytest


@pytest.fixture
def browser():
    return None
"""

_CONFTEST_IMPORTS_BROWSER_OWNER = """\
import pytest

from _frontend_fixture import browser  # noqa: F401


@pytest.fixture
def clean():
    return 1
"""

_STATIC_CONFTEST_SUITE = """\
import conftest


def test_a_static_contract(clean):
    assert clean == 1
"""


def test_the_inventory_follows_a_conftest_fixture(tmp_path):
    (tmp_path / "conftest.py").write_text(
        _CONFTEST_BROWSER_FIXTURE, encoding="utf-8")
    (tmp_path / "test_hidden_conftest.py").write_text(
        _CONFTEST_INDIRECT_SUITE, encoding="utf-8")
    assert sorted(_browser_using_modules(tmp_path)) == ["test_hidden_conftest"]


def test_the_inventory_follows_an_imported_helper_fixture(tmp_path):
    (tmp_path / "_fixture_helpers.py").write_text(
        _HELPER_FIXTURE_MODULE, encoding="utf-8")
    (tmp_path / "test_hidden_helper.py").write_text(
        _HELPER_IMPORT_SUITE, encoding="utf-8")
    assert sorted(_browser_using_modules(tmp_path)) == ["test_hidden_helper"]


def test_the_inventory_follows_an_aliased_helper_fixture(tmp_path):
    (tmp_path / "_fixture_helpers.py").write_text(
        _HELPER_FIXTURE_MODULE, encoding="utf-8")
    (tmp_path / "test_hidden_alias.py").write_text(
        _HELPER_ALIAS_SUITE, encoding="utf-8")
    assert sorted(_browser_using_modules(tmp_path)) == ["test_hidden_alias"]


def test_the_inventory_follows_a_transitive_helper_import_skip(tmp_path):
    (tmp_path / "_browser_skip.py").write_text(
        _BROWSER_SKIP_HELPER, encoding="utf-8")
    (tmp_path / "_fixture_helpers.py").write_text(
        _BROWSER_SKIP_BRIDGE, encoding="utf-8")
    (tmp_path / "test_hidden_import_skip.py").write_text(
        _HELPER_IMPORT_SKIP_SUITE, encoding="utf-8")
    assert sorted(_browser_using_modules(tmp_path)) == [
        "test_hidden_import_skip"]


def test_the_inventory_follows_a_subdirectory_helper_package(tmp_path):
    """A package helper's relative import is followed from its consumer.

    ``helpers/_browser_skip.py`` raises the collection-time skip;
    ``helpers/__init__.py`` re-exports its value with a relative import and the
    test imports the package. Resolving only top-level helpers missed both the
    subdirectory module and the package import, so the suite skipped green.
    """
    package = tmp_path / "helpers"
    package.mkdir()
    (package / "_browser_skip.py").write_text(
        _SUBDIR_BROWSER_SKIP_HELPER, encoding="utf-8")
    (package / "__init__.py").write_text(
        _SUBDIR_PACKAGE_INIT, encoding="utf-8")
    (tmp_path / "test_hidden_subdir_helper.py").write_text(
        _SUBDIR_HELPER_SUITE, encoding="utf-8")
    assert sorted(_browser_using_modules(tmp_path)) == [
        "test_hidden_subdir_helper"]


def test_a_conftest_import_without_a_browser_request_is_static(tmp_path):
    """A conftest that imports the fixture owner is not itself a browser signal.

    Every shipped suite imports the shared conftest for test isolation, and the
    shipped conftest imports the one browser fixture owner. Treating that
    import as a browser dependency flagged the whole tree; only a test's
    fixture closure may mark it rendered.
    """
    (tmp_path / "_frontend_fixture.py").write_text(
        _FRONTEND_FIXTURE_OWNER, encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        _CONFTEST_IMPORTS_BROWSER_OWNER, encoding="utf-8")
    (tmp_path / "test_static.py").write_text(
        _STATIC_CONFTEST_SUITE, encoding="utf-8")
    assert _browser_using_modules(tmp_path) == {}


# --- S8-R35-1: pytest's registered fixture shapes ---------------------------
#
# Each shape is legal pytest: the suite runs, the browser fixture skips where
# Playwright is absent, and the release hook stays green unless the inventory
# resolves the name pytest actually registers.

_CONFTEST_ALIAS_RELAY = """\
from _fixture_helpers import helper_page as hp
"""

_CONFTEST_ALIAS_CONFTEST = """\
from _relay import hp  # noqa: F401
"""

_CONFTEST_ALIAS_SUITE = """\
def test_a_conftest_alias_chain_case(hp):
    assert hp is not None
"""

_CONFTEST_NAMED_FIXTURE = """\
import pytest


@pytest.fixture(name="remote_page")
def _make(browser):
    return browser
"""

_CONFTEST_NAMED_SUITE = """\
def test_a_conftest_registered_name_case(remote_page):
    assert remote_page is not None
"""

_CONFTEST_DYNAMIC_FIXTURE = """\
import pytest


@pytest.fixture
def remote(request):
    return request.getfixturevalue("browser")
"""

_CONFTEST_DYNAMIC_SUITE = """\
def test_a_conftest_getfixturevalue_case(remote):
    assert remote is not None
"""

_MODULE_NAMED_FIXTURE_SUITE = """\
import pytest


@pytest.fixture(name="proxy")
def _proxy(browser):
    return browser


def test_a_module_registered_name_case(proxy):
    assert proxy is not None
"""

_IMPORTED_DECORATOR_HELPER = """\
from pytest import fixture


@fixture
def deco_page(browser):
    return browser
"""

_IMPORTED_DECORATOR_SUITE = """\
from _fixture_helpers import deco_page


def test_an_imported_fixture_decorator_case(deco_page):
    assert deco_page is not None
"""

_SUBDIR_CONFTEST_SKIP = """\
import pytest

pytest.importorskip("playwright.sync_api")
"""

_SUBDIR_CONFTEST_STATIC_SUITE = """\
def test_a_static_contract_under_a_skipping_conftest():
    assert True
"""

_SIBLING_STATIC_SUITE = """\
def test_a_sibling_outside_the_skipping_subtree():
    assert True
"""

_SUFFIX_BROWSER_SUITE = """\
def test_a_suffix_named_browser_case(browser):
    assert browser is not None
"""


def _assert_registry_rejects(directory: Path, stem: str) -> None:
    """The rendered registry fails by name for an unregistered module."""
    found = _browser_using_modules(directory)
    assert sorted(found) == [stem]
    unregistered = sorted(
        set(found)
        - conftest.RELEASE_REQUIRED_RENDERED_MODULES
        - conftest.RELEASE_EXEMPT_RENDERED_MODULES.keys()
    )
    assert unregistered == [stem], (
        f"{stem} would pass the release registry instead of failing by name")


def test_the_inventory_follows_a_conftest_alias_chain(tmp_path):
    (tmp_path / "_fixture_helpers.py").write_text(
        _HELPER_FIXTURE_MODULE, encoding="utf-8")
    (tmp_path / "_relay.py").write_text(
        _CONFTEST_ALIAS_RELAY, encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        _CONFTEST_ALIAS_CONFTEST, encoding="utf-8")
    (tmp_path / "test_hidden_alias_chain.py").write_text(
        _CONFTEST_ALIAS_SUITE, encoding="utf-8")
    _assert_registry_rejects(tmp_path, "test_hidden_alias_chain")


def test_the_inventory_follows_a_conftest_registered_name(tmp_path):
    (tmp_path / "conftest.py").write_text(
        _CONFTEST_NAMED_FIXTURE, encoding="utf-8")
    (tmp_path / "test_hidden_name_kwarg.py").write_text(
        _CONFTEST_NAMED_SUITE, encoding="utf-8")
    _assert_registry_rejects(tmp_path, "test_hidden_name_kwarg")


def test_the_inventory_follows_a_conftest_getfixturevalue(tmp_path):
    (tmp_path / "conftest.py").write_text(
        _CONFTEST_DYNAMIC_FIXTURE, encoding="utf-8")
    (tmp_path / "test_hidden_getfixturevalue.py").write_text(
        _CONFTEST_DYNAMIC_SUITE, encoding="utf-8")
    _assert_registry_rejects(tmp_path, "test_hidden_getfixturevalue")


def test_the_inventory_follows_a_module_registered_name(tmp_path):
    (tmp_path / "test_hidden_local_name_kwarg.py").write_text(
        _MODULE_NAMED_FIXTURE_SUITE, encoding="utf-8")
    _assert_registry_rejects(tmp_path, "test_hidden_local_name_kwarg")


def test_the_inventory_follows_an_imported_fixture_decorator(tmp_path):
    (tmp_path / "_fixture_helpers.py").write_text(
        _IMPORTED_DECORATOR_HELPER, encoding="utf-8")
    (tmp_path / "test_hidden_imported_decorator.py").write_text(
        _IMPORTED_DECORATOR_SUITE, encoding="utf-8")
    _assert_registry_rejects(tmp_path, "test_hidden_imported_decorator")


def test_the_inventory_follows_a_subdirectory_conftest_skip(tmp_path):
    """A subdirectory conftest's ``importorskip`` skips its whole subtree."""
    nested = tmp_path / "sub"
    nested.mkdir()
    (nested / "conftest.py").write_text(
        _SUBDIR_CONFTEST_SKIP, encoding="utf-8")
    (nested / "test_static.py").write_text(
        _SUBDIR_CONFTEST_STATIC_SUITE, encoding="utf-8")
    (tmp_path / "test_sibling.py").write_text(
        _SIBLING_STATIC_SUITE, encoding="utf-8")
    _assert_registry_rejects(tmp_path, "test_static")


def test_the_inventory_sees_a_suffix_named_nested_browser_suite(tmp_path):
    """pytest collects ``*_test.py`` recursively; the inventory must too."""
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "round35_suffix_test.py").write_text(
        _SUFFIX_BROWSER_SUITE, encoding="utf-8")
    _assert_registry_rejects(tmp_path, "round35_suffix_test")


def test_an_unregistered_suffix_browser_suite_fails_the_registry(tmp_path):
    """The registry contract fails by name, exactly as it does for a prefix."""
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "round35_suffix_test.py").write_text(
        _SUFFIX_BROWSER_SUITE, encoding="utf-8")
    _assert_registry_rejects(tmp_path, "round35_suffix_test")
