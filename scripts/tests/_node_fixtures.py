"""Module type of the Node fixture trees the frontend suites execute.

Both frontend contract suites write real ES modules into a per-test temporary
directory and run them under Node. For an ambiguous ``.js`` file Node takes the
module type from the nearest ancestor ``package.json``, so the fixture tree used
to inherit whatever sat above ``TMPDIR``: under an unrelated project declaring
``"type": "commonjs"`` every ``.js`` fixture was loaded as CommonJS and its
``export`` threw (``SyntaxError: Unexpected token 'export'``, or a missing named
export when a ``.mjs`` fixture imported it). The suites must not depend on the
caller's ``TMPDIR``.

The fixture root therefore declares its own module type. One declaration at the
root covers every ``.js`` fixture beneath it -- including the ``stubs/``,
``api/``, and ``app/`` sub-trees -- so Node never consults an ancestor. ``.mjs``
fixtures are unambiguous either way; this exists for the ``.js`` ones.

Suites import the autouse fixture, so every fixture tree is covered without a
per-test call that a new test could forget.
"""
from pathlib import Path

import pytest

# The one declaration of the fixture tree's module type.
MODULE_PACKAGE = '{"type": "module"}\n'


def declare_module_type(directory: Path) -> Path:
    """Make ``directory`` a self-contained ES-module package root."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "package.json").write_text(MODULE_PACKAGE, encoding="utf-8")
    return directory


@pytest.fixture(autouse=True)
def node_fixture_module_type(tmp_path: Path) -> Path:
    """Declare every test's fixture tree an ES-module package root."""
    return declare_module_type(tmp_path)
