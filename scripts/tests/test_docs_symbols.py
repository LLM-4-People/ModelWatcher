"""Every module-qualified symbol in ARCHITECTURE.md resolves.

R8-07: the durability merge renamed the pre-open WAL check (``check_wal_pair``)
and the boot classifier (``database_boot_error``), but the SQLite-schema prose
kept naming ``storage.refuse_stale_wal_pair()``, a symbol that never existed.
A reader debugging a refused boot followed a dead reference, and the document
also omitted that a same-page-size WAL pair **is** replayed with a warning.

R12-F2: the gate resolved only ``db.``/``storage.``, so the 17 cold-tier
attribute references added since (``cold_db._cold_rows``,
``coldstore.encode_verified``, ...) were unguarded: renaming
``cold_db._cold_rows`` left the documentation gate green while three documents
pointed at a symbol that no longer exists. The cold tier is the newest and
least-stable module family, which is exactly where a dead reference is most
likely, so it is resolved here with the same rule.

The gate is mechanical: extract every module-qualified token from the document
and resolve it on the imported module, so a rename must update the prose in the
same change. Extraction rules are deliberately explicit, because a silent
false negative would make the gate easy to "fix" by weakening it:

* the document is scanned as plain text, so fenced code blocks and tables are
  included;
* a token is one of ``db.``, ``storage.``, ``cold_db.`` or ``coldstore.``
  followed by a Python identifier (``[A-Za-z_][A-Za-z0-9_]*``), which also
  captures the name before a call's ``(...)`` and before a punctuation mark;
* a token whose member is exactly ``py`` (``db.py`` / ``storage.py`` /
  ``cold_db.py`` / ``coldstore.py``) is prose naming the file, not an
  attribute, and is skipped;
* every remaining name must be an attribute of the imported module.

The negative control mutates a real documented cold symbol and proves both
directions: the extended gate reports it, and the old two-module gate accepted
the same document. That is what makes this a regression test rather than a
second copy of the implementation.

R12-R2-F4: the gate still read ``ARCHITECTURE.md`` only, so a rename that
updated that file left ``CONFIGURATION.md``/``QUALITY.md`` naming dead helpers.
Every tracked document that names one of the four modules is now scanned by the
same rule, and a control in each of the two documents proves the extension.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
ARCHITECTURE = DOCS / "ARCHITECTURE.md"

MODULE_NAMES = ("db", "storage", "cold_db", "coldstore")
MODULE_TOKEN_RE = re.compile(r"\b(db|storage|cold_db|coldstore)\.([A-Za-z_][A-Za-z0-9_]*)")
# The pre-R12 extraction, kept only so the negative control can prove the gap.
LEGACY_TOKEN_RE = re.compile(r"\b(db|storage)\.([A-Za-z_][A-Za-z0-9_]*)")
PROSE_FILE_MEMBERS = frozenset({"py"})


def _modules() -> dict:
    from backend import cold_db, coldstore, db, storage

    return {"db": db, "storage": storage, "cold_db": cold_db, "coldstore": coldstore}


def _module_tokens(text: str, pattern: re.Pattern = MODULE_TOKEN_RE) -> set[tuple[str, str]]:
    return {
        (module, member)
        for module, member in pattern.findall(text)
        if member not in PROSE_FILE_MEMBERS
    }


def _unresolved(text: str, modules: dict, pattern: re.Pattern) -> list[str]:
    return sorted(
        f"{module}.{member}"
        for module, member in _module_tokens(text, pattern)
        if not hasattr(modules[module], member)
    )


def _token_documents() -> list[Path]:
    """Every tracked document that claims at least one module-qualified name."""
    return [
        path for path in sorted(DOCS.glob("*.md"))
        if _module_tokens(path.read_text(encoding="utf-8"))
    ]


class _ModuleWithout:
    """A module stand-in with one attribute removed (a code rename)."""

    def __init__(self, module, removed: str):
        self._module = module
        self._removed = removed

    def __getattr__(self, name: str):
        if name == self._removed:
            raise AttributeError(name)
        return getattr(self._module, name)


def test_every_module_qualified_symbol_in_architecture_resolves():
    """A dead ``db.*``/``storage.*``/``cold_db.*``/``coldstore.*`` reference fails."""
    modules = _modules()
    text = ARCHITECTURE.read_text(encoding="utf-8")
    tokens = _module_tokens(text)
    assert tokens, (
        "docs/ARCHITECTURE.md no longer names any module-qualified symbol; "
        "the gate is blind, not green"
    )
    assert {module for module, _ in tokens} >= {"db", "storage", "cold_db", "coldstore"}, (
        "the document must exercise every module the gate resolves, or a whole "
        f"module family silently drops out: {sorted({m for m, _ in tokens})}"
    )

    unresolved = _unresolved(text, modules, MODULE_TOKEN_RE)
    assert not unresolved, (
        "docs/ARCHITECTURE.md names symbols that do not exist on the module: "
        f"{unresolved}. Rename the prose in the same change as the code."
    )


def test_every_module_qualified_symbol_in_every_document_resolves():
    """A dead ``db.*``/``storage.*``/``cold_db.*``/``coldstore.*`` name fails.

    The scope is every tracked document that names one of the modules, so a
    rename forced by ``ARCHITECTURE.md`` cannot leave the others pointing at a
    symbol that no longer exists.
    """
    modules = _modules()
    documents = _token_documents()
    names = {path.name for path in documents}
    assert {"ARCHITECTURE.md", "CONFIGURATION.md", "QUALITY.md"} <= names, (
        "the extended scope no longer reads a document that names a "
        f"module-qualified symbol: {sorted(names)}")

    failures = {}
    for path in documents:
        unresolved = _unresolved(
            path.read_text(encoding="utf-8"), modules, MODULE_TOKEN_RE)
        if unresolved:
            failures[path.name] = unresolved
    assert not failures, (
        "these documents name symbols that do not exist on the module: "
        f"{failures}. Rename the prose in the same change as the code.")


def test_a_misspelled_cold_symbol_in_configuration_is_caught():
    """R12-R2-F4 control: the old scope read ARCHITECTURE.md only."""
    modules = _modules()
    text = (DOCS / "CONFIGURATION.md").read_text(encoding="utf-8")
    documented = "coldstore.encode_verified"
    assert ("coldstore", "encode_verified") in _module_tokens(text), (
        f"the control needs a real reference; {documented} is gone")
    mutated = text.replace(documented, f"{documented}_gone")

    assert _unresolved(text, modules, MODULE_TOKEN_RE) == []
    assert _unresolved(mutated, modules, MODULE_TOKEN_RE) == [
        "coldstore.encode_verified_gone"]

    # The old single-document scope passes with the misspelling in place.
    assert _unresolved(
        ARCHITECTURE.read_text(encoding="utf-8"), modules, MODULE_TOKEN_RE) == []


def test_a_code_rename_fails_on_every_document_that_names_the_symbol():
    """A rename is caught where the symbol is documented, not only in code."""
    modules = _modules()
    renamed = {
        **modules,
        "coldstore": _ModuleWithout(modules["coldstore"], "encode_verified"),
    }
    for document in (ARCHITECTURE, DOCS / "CONFIGURATION.md"):
        unresolved = _unresolved(
            document.read_text(encoding="utf-8"), renamed, MODULE_TOKEN_RE)
        assert "coldstore.encode_verified" in unresolved, (
            f"{document.name} was not checked after the code rename")


def test_a_renamed_documented_cold_symbol_is_caught():
    """R12-F2 negative control: the old gate accepted this, the extended one fails.

    The renamed token is a real one from the document (``cold_db._cold_rows``),
    so the control cannot pass just because the chosen name was never written.
    """
    modules = _modules()
    text = ARCHITECTURE.read_text(encoding="utf-8")
    documented = "cold_db._cold_rows"
    assert ("cold_db", "_cold_rows") in _module_tokens(text), (
        f"the control needs a real cold-tier reference; {documented} is gone")
    mutated = text.replace(documented, "cold_db._cold_rows_renamed")

    assert _unresolved(text, modules, MODULE_TOKEN_RE) == []
    assert _unresolved(mutated, modules, MODULE_TOKEN_RE) == ["cold_db._cold_rows_renamed"]

    # The pre-R12 gate could not see the token at all, in either document.
    assert "cold_db._cold_rows_renamed" not in _unresolved(
        mutated, {"db": modules["db"], "storage": modules["storage"]}, LEGACY_TOKEN_RE)
    assert not any(module == "cold_db" for module, _ in _module_tokens(mutated, LEGACY_TOKEN_RE))
