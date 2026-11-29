"""Test: Pydantic body models match handler field expectations.

Catches bug family #5: openapi_extra duplicated handler field knowledge -
two places defining the same fields, guaranteed to drift.

Catches bug family #11: duplicate imports (e.g., _hexToRgba imported twice).
"""
import ast
import importlib
import inspect
import pathlib
import re
import textwrap

from backend.schemas import (
    ClientErrorBody,
    PushKeys,
    PushSubscribeBody,
    PushTestBody,
    PushUnsubscribeBody,
    PushUpdatePrefsBody,
)

BACKEND = pathlib.Path(__file__).resolve().parents[2] / "backend"


def test_push_subscribe_body_fields():
    """PushSubscribeBody has the fields the handler reads."""
    model = PushSubscribeBody.model_fields
    assert "endpoint" in model
    assert "keys" in model
    assert "client_id" in model
    assert "prefs" in model
    assert model["endpoint"].is_required()
    assert model["keys"].is_required()
    assert model["client_id"].is_required()
    assert not model["prefs"].is_required()


def test_push_keys_fields():
    """PushKeys has p256dh and auth, both required."""
    model = PushKeys.model_fields
    assert "p256dh" in model
    assert "auth" in model
    assert model["p256dh"].is_required()
    assert model["auth"].is_required()


def test_push_unsubscribe_body_fields():
    """PushUnsubscribeBody has optional endpoint and client_id."""
    model = PushUnsubscribeBody.model_fields
    assert "endpoint" in model
    assert "client_id" in model
    assert not model["endpoint"].is_required()
    assert not model["client_id"].is_required()


def test_push_update_prefs_body_fields():
    """PushUpdatePrefsBody has required prefs, optional client_id and endpoint."""
    model = PushUpdatePrefsBody.model_fields
    assert "prefs" in model
    assert "client_id" in model
    assert "endpoint" in model
    assert model["prefs"].is_required()
    assert not model["client_id"].is_required()


def test_push_test_body_fields():
    """PushTestBody has required endpoint."""
    model = PushTestBody.model_fields
    assert "endpoint" in model
    assert model["endpoint"].is_required()


def test_push_prefs_payloads_are_bounded_at_the_schema_boundary():
    """One row carried ~27 KB of prefs; the body cap rejects it with 422."""
    import orjson
    import pytest
    from pydantic import ValidationError

    from backend.schemas import MAX_PREFS_JSON_BYTES

    oversized = {"providers": ["p" * 1000] * 40}
    assert len(orjson.dumps(oversized)) > MAX_PREFS_JSON_BYTES

    with pytest.raises(ValidationError):
        PushSubscribeBody(
            endpoint="https://fcm.googleapis.com/fcm/send/x",
            keys=PushKeys(p256dh="p", auth="a"),
            client_id="c_x",
            prefs=oversized,
        )
    with pytest.raises(ValidationError):
        PushUpdatePrefsBody(prefs=oversized)

    # A realistic preference set still fits.
    ok = {"enabled": True, "providers": ["OpenAI"] * 20, "enabled_at": "2026-01-01T00:00:00Z"}
    assert PushUpdatePrefsBody(prefs=ok).prefs == ok


def test_client_error_body_fields():
    """ClientErrorBody has required message, optional everything else."""
    model = ClientErrorBody.model_fields
    assert "message" in model
    assert "source" in model
    assert "line" in model
    assert "col" in model
    assert "stack" in model
    assert "type" in model
    assert "url" in model
    assert "ua" in model
    assert model["message"].is_required()
    assert not model["source"].is_required()


def test_no_openapi_extra_in_main():
    """main.py should not contain openapi_extra (replaced by Pydantic models)."""
    src = (BACKEND / "main.py").read_text()
    assert "openapi_extra" not in src, "main.py should not use openapi_extra (Pydantic models auto-generate schema)"


def test_push_routes_uses_models_not_parse_json_body():
    """push_routes.py should not call parse_json_body (Pydantic handles parsing)."""
    src = (BACKEND / "push_routes.py").read_text()
    assert "parse_json_body" not in src, "push_routes.py should not use parse_json_body (Pydantic handles body parsing)"


def test_no_duplicate_imports_in_chart_helpers():
    """chart-helpers.js should not import the same symbol twice."""
    import pathlib
    frontend = pathlib.Path(__file__).resolve().parents[2] / "frontend" / "js"
    src = (frontend / "chart-helpers.js").read_text()
    import_lines = [line.strip() for line in src.splitlines() if line.strip().startswith("import")]
    imported_names = []
    for line in import_lines:
        if "{" in line and "}" in line:
            block = line[line.index("{")+1:line.index("}")]
            for name in block.split(","):
                name = name.strip().split(" as ")[0].strip()
                if name:
                    imported_names.append(name)
    dups = [n for n in imported_names if imported_names.count(n) > 1]
    assert not dups, f"Duplicate imports in chart-helpers.js: {set(dups)}"


# ── OpenAPI response metadata must match what the handlers can return ────────
#
# A documented status code is a contract in /api/docs: clients branch on it.
# A 404 that can never happen invites clients to treat "unknown subscription"
# as a distinct outcome (and made the prefs route an existence oracle); a
# missing 429 hides the rate limiter. Collect the codes each handler chain can
# actually produce from its source and compare.

_RESPONSE_CALL_DEFAULTS = {
    # callee: (positional index of the status argument, default status)
    "error_response": (1, 400),
    "orjson_response": (1, 200),
    "JSONResponse": (1, 200),
    "HTTPException": (0, 500),
}
_RATE_LIMIT_CALL = "check_rate_limit"
_RATE_LIMIT_STATUS = 429
_DELEGATION_RE = re.compile(r"return\s+(?:await\s+)?([A-Za-z_][\w]*\.)?([A-Za-z_][\w]*)\(")


def _callee_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _status_codes(call, name):
    """Literal status codes carried by one response-constructor call."""
    index, default = _RESPONSE_CALL_DEFAULTS[name]
    nodes = []
    if len(call.args) > index:
        nodes.append(call.args[index])
    nodes.extend(kw.value for kw in call.keywords if kw.arg == "status_code")
    codes = {
        node.value
        for value in nodes
        for node in ast.walk(value)
        if isinstance(node, ast.Constant) and isinstance(node.value, int) and 100 <= node.value <= 599
    }
    return codes or {default}


def _resolve_callee(node, func, local_imports):
    """Resolve a call target to a Python function visible to the caller.

    Checks module globals and the function's own lazy imports, because this
    package imports cross-module helpers inside function bodies to break
    cycles (e.g. ``routes.get_notifications``).
    """
    globals_ = getattr(func, "__globals__", {})
    if isinstance(node, ast.Name):
        target = globals_.get(node.id) or local_imports.get(node.id)
    elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        owner = globals_.get(node.value.id) or local_imports.get(node.value.id)
        target = getattr(owner, node.attr, None) if owner is not None else None
    else:
        return None
    return target if inspect.isfunction(target) else None


def _local_imports(tree):
    """Map names bound by imports inside a function body to the imported objects."""
    mapping = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            module = importlib.import_module(node.module)
            for alias in node.names:
                mapping[alias.asname or alias.name] = getattr(module, alias.name, None)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                module = importlib.import_module(alias.name)
                mapping[alias.asname or alias.name.split(".")[0]] = module
    return mapping


def _reachable_codes(func, seen=None, depth=0):
    """Status codes a function (and the backend helpers it calls) can return."""
    seen = set() if seen is None else seen
    if id(func) in seen or depth > 6:
        return set()
    seen.add(id(func))
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    except (OSError, TypeError, SyntaxError):  # pragma: no cover - builtins/C
        return set()
    local_imports = _local_imports(tree)
    codes = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _callee_name(node.func)
        if name in _RESPONSE_CALL_DEFAULTS:
            codes |= _status_codes(node, name)
            continue
        if name == _RATE_LIMIT_CALL:
            codes.add(_RATE_LIMIT_STATUS)
            continue
        helper = _resolve_callee(node.func, func, local_imports)
        if helper is not None and helper.__module__.startswith("backend.") and helper is not func:
            codes |= _reachable_codes(helper, seen, depth + 1)
    return codes


def _resolved_endpoint(endpoint):
    """Follow a thin `return module.handler(...)` wrapper to the real handler."""
    try:
        src = textwrap.dedent(inspect.getsource(endpoint))
    except (OSError, TypeError):  # pragma: no cover - builtins/C
        return endpoint
    match = _DELEGATION_RE.search(src)
    if not match:
        return endpoint
    module = match.group(1)
    target = None
    if module:
        owner = endpoint.__globals__.get(module[:-1])
        target = getattr(owner, match.group(2), None) if owner is not None else None
    else:
        target = endpoint.__globals__.get(match.group(2))
    return target if inspect.isfunction(target) else endpoint


def _declared_codes(route):
    """Status codes a route's `responses`/`openapi_extra` declarations advertise."""
    codes = {int(code) for code in route.responses if str(code).isdigit()}
    extra = route.openapi_extra or {}
    codes |= {int(code) for code in (extra.get("responses") or {}) if str(code).isdigit()}
    return codes


def _api_routes():
    from fastapi.routing import APIRoute

    from backend.main import app

    return [route for route in app.routes if isinstance(route, APIRoute)]


def test_documented_response_codes_are_reachable():
    """Every advertised status code is one the handler chain can actually return."""
    problems = []
    for route in _api_routes():
        declared = _declared_codes(route)
        if not declared:
            continue
        reachable = _reachable_codes(_resolved_endpoint(route.endpoint))
        unreachable = sorted(code for code in declared if code not in reachable and code != 200)
        if unreachable:
            problems.append(
                f"{sorted(route.methods)} {route.path}: documented {unreachable} "
                f"not reachable from {_resolved_endpoint(route.endpoint).__name__} "
                f"(reachable: {sorted(reachable)})"
            )
    assert not problems, "\n".join(problems)


def test_rate_limited_routes_document_429():
    """Any route whose handler consults the rate limiter must document 429."""
    problems = []
    for route in _api_routes():
        handler = _resolved_endpoint(route.endpoint)
        if _RATE_LIMIT_STATUS not in _reachable_codes(handler):
            continue
        if _RATE_LIMIT_STATUS not in _declared_codes(route):
            problems.append(f"{sorted(route.methods)} {route.path} is rate-limited but does not document 429")
    assert not problems, "\n".join(problems)


def test_non_oracle_push_routes_do_not_document_404():
    """Mutations return a constant response, so a 404 would be a false contract."""
    problems = []
    for route in _api_routes():
        if route.path not in ("/api/push/preferences", "/api/push/subscribe"):
            continue
        if route.path == "/api/push/subscribe" and "GET" in route.methods:
            continue
        if 404 in _declared_codes(route):
            problems.append(f"{sorted(route.methods)} {route.path} documents 404 but never returns one")
    assert not problems, "\n".join(problems)


def test_openapi_publish_matches_route_contract():
    """The served schema carries the same contract the route metadata promises."""
    from fastapi.testclient import TestClient

    from backend.main import app

    schema = TestClient(app).get(app.openapi_url).json()
    prefs = schema["paths"]["/api/push/preferences"]["put"]["responses"]
    assert "404" not in prefs, "PUT /api/push/preferences must not advertise 404"
    unsubscribe = schema["paths"]["/api/push/subscribe"]["delete"]["responses"]
    assert "429" in unsubscribe, "DELETE /api/push/subscribe must document 429"
