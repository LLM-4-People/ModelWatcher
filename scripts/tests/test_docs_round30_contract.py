"""Round-30 documentation contracts that pin platform-specific behaviour.

S3-5 and S3-6 were published claims that named the wrong refusal path: a WS
over-cap refusal never reaches an accepted socket (so it cannot carry 4403),
and the app's JSON framing 400 is not what the shipped httptools parser
answers. The AGENTS backend module table is the local module index; it must
list every functional module exactly once. AGENTS.md is untracked, so that
contract skips when the local briefing is absent.
"""
from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AGENTS = ROOT / "AGENTS.md"
ARCHITECTURE = ROOT / "docs" / "ARCHITECTURE.md"
API = ROOT / "docs" / "API.md"
BACKEND = ROOT / "backend"


def _flat(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def _strip_parens(text: str) -> str:
    out: list[str] = []
    depth = 0
    for char in text:
        if char == "(":
            depth += 1
            continue
        if char == ")" and depth:
            depth -= 1
            continue
        if not depth:
            out.append(char)
    return "".join(out)


# ── S3-5: accepted refusal vs pre-accept 403 ───────────────────────────────


def test_ws_refusal_documents_the_pre_accept_403_and_the_accepted_4403():
    """An over-cap refusal is closed before accept; only an accepted one is 4403."""
    from backend import websocket

    text = _flat(ARCHITECTURE)
    assert "HTTP 403" in text
    assert "4403" in text
    assert "before `accept()`" in text
    assert "an over-cap refusal never sends 4403" in text
    # The owner's docstring carries the same platform fact.
    assert "HTTP 403" in (websocket.__doc__ or "")
    assert "HTTP 403" in (websocket.WSManager.refuse.__doc__ or "")
    assert "before ``accept()``" in (websocket.WSManager.refuse.__doc__ or "")


# ── S3-6: parser-specific framing refusals ─────────────────────────────────


def test_conflicting_cl_is_documented_as_parser_level_on_the_shipped_parser():
    """httptools/nginx own conflicting CL; only h11 forwards CL+TE to the app."""
    from backend import middleware

    api = _flat(API)
    assert middleware.AMBIGUOUS_FRAMING_400_MESSAGE in api
    assert middleware.UNSUPPORTED_TRANSFER_ENCODING_400_MESSAGE in api
    assert "plain-text `400 Invalid HTTP request received.`" in api
    assert "shipped path never reaches the app's JSON 400 for that cause" in api
    assert "h11 forwards that one cause to the app" in api
    assert "gzip, chunked" in api
    # The parser names are the shipped tier, not a generic "a parser".
    assert "httptools" in api and "h11" in api and "nginx" in api


# ── S7-3: the AGENTS backend module table is the tree ──────────────────────


def _backend_module_table() -> list[tuple[str, str]]:
    text = AGENTS.read_text(encoding="utf-8")
    start = text.index("### Module responsibilities",
                       text.index("## Backend Package Architecture"))
    end = text.index("### Shared mutable state pattern", start)
    rows: list[tuple[str, str]] = []
    for line in text[start:end].splitlines():
        if not line.startswith("| `"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 4:
            continue
        module = re.fullmatch(r"`([\w.-]+)`", cells[0])
        if module:
            rows.append((module.group(1), cells[1]))
    return rows


def test_agents_backend_module_table_matches_the_tree():
    """Every `backend/*.py` functional module appears once, with real exports."""
    if not AGENTS.exists():
        pytest.skip("AGENTS.md is not present in this checkout")
    tree = {path.name for path in BACKEND.glob("*.py") if path.name != "__init__.py"}
    rows = _backend_module_table()
    modules = [module for module, _exports in rows]
    duplicates = sorted({name for name in modules if modules.count(name) > 1})
    assert not duplicates, f"AGENTS backend table repeats modules: {duplicates}"
    assert set(modules) == tree, (
        f"AGENTS backend table missing {sorted(tree - set(modules))} "
        f"and listing {sorted(set(modules) - tree)}"
    )

    failures = []
    for module, exports_cell in rows:
        imported = importlib.import_module(f"backend.{module[:-3]}")
        for name in re.findall(r"`([A-Za-z_]\w*)`", _strip_parens(exports_cell)):
            if not hasattr(imported, name):
                failures.append(f"{module}: {name}")
    assert not failures, (
        "AGENTS.md lists identifiers the backend module does not export: "
        + ", ".join(failures)
    )
