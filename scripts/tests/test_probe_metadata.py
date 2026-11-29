"""Regression tests for probe, audit, favicon, and model-metadata defects.

Every test is named after the failure it prevents. Network is never used:
probe and provider fetches get an injected fake HTTP client, and the audit
tests drive the parser or a fake subprocess directly.
"""

import asyncio
import time

import pytest

import backend.state as st
from backend import audit, config, db_probe, favicons, model_info, probe, routes, scheduler, stats

_PROVIDER = {
    "name": "TestProv",
    "api_url": "https://api.example.com/v1",
    "api_key": "test-key",
    "model_id": "test-model",
}
_MODEL_KEY = "TestProv::test-model"


class _Resp:
    def __init__(self, status_code: int, payload=None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.content = text.encode()

    def json(self):
        if self._payload is None:
            raise ValueError("no json payload")
        return self._payload


class _FakeClient:
    def __init__(self, handler):
        self._handler = handler

    async def post(self, url, **kwargs):
        return self._handler(url, kwargs)

    async def get(self, url, **kwargs):
        return self._handler(url, kwargs)


class _SilentWS:
    """Stand-in WS manager for the scheduler's probe/audit broadcast."""

    async def broadcast(self, *args, **kwargs):
        return None


def _install_probe(monkeypatch, handler, errors=None):
    """Point the probe at a deterministic fake transport."""
    client = _FakeClient(handler)
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    monkeypatch.setattr(probe, "_provider_for", lambda model_key: _PROVIDER)
    monkeypatch.setattr(st.c, "test_timeout", 5, raising=False)
    monkeypatch.setattr(st.c, "probe_max_tokens", 32, raising=False)
    if errors is not None:
        monkeypatch.setattr(probe, "log_error", lambda msg, exc=None: errors.append((msg, exc)))


# ── FIX 1: a totally failed probe is not a success ───────────────────────────


def test_failed_probe_http_503_is_not_recorded_as_success(monkeypatch):
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(503, {"error": {"message": "account secret"}}))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["success"] is False
    assert "503" in result["error"]
    assert "account secret" not in result["error"]
    assert result["thinking"] is None
    assert result["supports_tools"] is None


def test_failed_probe_exception_is_not_recorded_as_success(monkeypatch):
    errors = []

    def boom(url, kwargs):
        raise RuntimeError("connection details with key test-key")

    _install_probe(monkeypatch, boom, errors)

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["success"] is False
    assert result["error"]
    assert errors, "the transport exception must still be logged"


# ── FIX 2: no evidence -> no thinking opinion, runtime and DB ─────────────────


def test_uninformative_probe_keeps_declared_thinking_runtime_and_db(monkeypatch, fresh_db):
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(503, {}))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))
    assert result["thinking"] is None

    model_info_cache = {_MODEL_KEY: {"thinking": "enabled"}}
    model_cache = {_MODEL_KEY: {"last_probe_result": st.strip_internal(result)}}
    monkeypatch.setattr(st, "model_info_cache", model_info_cache)
    monkeypatch.setattr(st, "model_cache", model_cache)

    assert stats.build_model_info_summary()[_MODEL_KEY]["thinking"] == "enabled"
    assert stats.build_model_info_detail(_MODEL_KEY)["thinking"] == "enabled"

    result["ts_epoch"] = time.time()
    db_probe.insert_probe_result(_MODEL_KEY, result)
    loaded = db_probe.get_latest_probe_results()[_MODEL_KEY]
    assert loaded["success"] is False
    assert "thinking" not in loaded

    model_cache[_MODEL_KEY]["last_probe_result"] = loaded
    assert stats.build_model_info_summary()[_MODEL_KEY]["thinking"] == "enabled"
    assert stats.build_model_info_detail(_MODEL_KEY)["thinking"] == "enabled"


# ── FIX 3: a prose answer must not clear declared tool support ────────────────


def test_probe_prose_answer_keeps_declared_tools(monkeypatch, fresh_db):
    prose = {"choices": [{"message": {"content": "It is noon."}}]}
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, prose))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["success"] is True
    assert result["supports_tools"] is None
    assert "supports_tools" not in scheduler._probe_info_updates(result)
    assert scheduler._probe_info_updates({"supports_tools": True})["supports_tools"] is True
    assert "supports_tools" not in scheduler._probe_info_updates({"supports_tools": False})

    monkeypatch.setattr(st, "model_info_cache", {_MODEL_KEY: {"supports_tools": 1}})
    monkeypatch.setattr(
        st, "model_cache", {_MODEL_KEY: {"last_probe_result": st.strip_internal(result)}}
    )
    assert stats.build_model_info_summary()[_MODEL_KEY]["supports_tools"] is True
    assert stats.build_model_info_detail(_MODEL_KEY)["supports_tools"] is True

    result["ts_epoch"] = time.time()
    db_probe.insert_probe_result(_MODEL_KEY, result)

    from backend import db

    db.update_model_info(_MODEL_KEY, {"supports_tools": 1}, overwrite=True)
    db.update_model_info(_MODEL_KEY, scheduler._probe_info_updates(result), overwrite=True)
    assert bool(db.load_all_model_info()[_MODEL_KEY]["supports_tools"]) is True


# ── FIX 4: non-finite / negative metadata cannot abort a provider fetch ───────


def _install_provider_fetch(monkeypatch, payload):
    def handler(url, kwargs):
        if url.endswith("/models"):
            return _Resp(200, payload)
        return _Resp(404, {})

    monkeypatch.setattr(st, "get_http_client", lambda: _FakeClient(handler))
    monkeypatch.setattr(st.c, "http_connect_timeout", 5, raising=False)
    monkeypatch.setattr(st, "model_registry", [
        {"id": "P::bad", "provider": "P", "model_id": "bad", "name": "bad"},
        {"id": "P::good", "provider": "P", "model_id": "good", "name": "good"},
    ])


def test_nan_inf_negative_metadata_are_dropped_and_sibling_survives(monkeypatch):
    payload = {
        "data": [
            {
                "id": "bad",
                "context_length": -4096,
                "max_output_tokens": "inf",
                "pricing": {"prompt": "NaN", "completion": float("inf")},
            },
            {
                "id": "good",
                "context_length": 8192,
                "pricing": {"prompt": 0.0000005, "completion": 0.0000015},
            },
        ]
    }
    _install_provider_fetch(monkeypatch, payload)

    result = asyncio.run(
        model_info.fetch_provider_models("P", {"api_url": "https://api.example.com/v1", "api_key": "k"})
    )

    assert "context_window" not in result.get("bad", {})
    assert "output_context" not in result.get("bad", {})
    assert "input_price" not in result.get("bad", {})
    assert "output_price" not in result.get("bad", {})
    assert result["good"]["context_window"] == 8192
    assert result["good"]["input_price"] == 0.5
    assert result["good"]["output_price"] == 1.5


def test_per_model_parse_failure_is_logged_and_sibling_survives(monkeypatch):
    payload = {
        "data": [
            {"id": "bad", "context_length": 4096},
            {"id": "good", "context_length": 8192},
        ]
    }
    _install_provider_fetch(monkeypatch, payload)

    real_parse = model_info.parse_model_object
    errors = []

    def flaky_parse(obj):
        if obj.get("id") == "bad":
            raise ValueError("bad price")
        return real_parse(obj)

    monkeypatch.setattr(model_info, "parse_model_object", flaky_parse)
    monkeypatch.setattr(model_info, "log_error", lambda msg, exc=None: errors.append((msg, exc)))

    result = asyncio.run(
        model_info.fetch_provider_models("P", {"api_url": "https://api.example.com/v1", "api_key": "k"})
    )

    assert result["good"]["context_window"] == 8192
    assert any("bad" in msg for msg, _ in errors)


# ── FIX 5: boolean parsing matrix has an unknown state ───────────────────────


@pytest.mark.parametrize("value", ["true", "1", "yes", "on", "enabled", " TRUE "])
def test_as_bool_true_set(value):
    assert model_info._as_bool(value) is True


@pytest.mark.parametrize("value", ["false", "0", "no", "off", "disabled", " False "])
def test_as_bool_false_set(value):
    assert model_info._as_bool(value) is False


@pytest.mark.parametrize("value", ["unknown", "", "maybe", None])
def test_as_bool_unknown_is_none(value):
    assert model_info._as_bool(value) is None


# ── FIX 6: provider-name wire contract and favicon filename safety ───────────


@pytest.mark.parametrize(
    ("name", "rule"),
    [
        ("A,B", "no comma"),
        ("A*", "no glob metacharacters"),
        ("..", "no parent traversal"),
        ("A\x00B", "no control characters"),
        ("A/B", "no path separators"),
        ("", "empty"),
    ],
)
def test_provider_name_contract_rejects_unsafe_names(name, rule):
    cfg = {"providers": [{"name": name, "api_url": "https://x.example", "models": [{"id": "m"}]}]}
    with pytest.raises(ValueError, match=rule):
        config._validate_models_cfg(cfg)


def test_provider_name_contract_accepts_real_names_with_spaces():
    names = ["Kimi Coding Plan", "OpenCode Go", "Nano GPT v1.2"]
    cfg = {
        "providers": [
            {"name": name, "api_url": "https://x.example", "models": [{"id": f"m{i}"}]}
            for i, name in enumerate(names)
        ]
    }
    config._validate_models_cfg(cfg)


def test_favicon_slug_collision_escape_and_glob(monkeypatch, tmp_path):
    favicon_dir = tmp_path / "favicons"
    favicon_dir.mkdir()
    monkeypatch.setattr(favicons, "FAVICON_DIR", favicon_dir)

    assert favicons._provider_slug("A B") != favicons._provider_slug("A_B")
    assert not set(favicons._provider_slug("Z*")) & {"*", "?"}

    with pytest.raises(ValueError):
        favicons._favicon_path("../escaped", ".svg")

    other = favicon_dir / "other.svg"
    other.write_bytes(b"<svg/>")
    target = favicons._favicon_path(favicons._provider_slug("A B"), ".svg")
    target.write_bytes(b"<svg/>")
    favicons._remove_cached_icons(favicons._provider_slug("A B"))
    assert other.is_file(), "deleting one provider's icon must not touch another's"
    assert not target.exists()


# ── FIX 7: every failed audit persists a real error and is logged ────────────


def test_empty_synbad_output_has_a_real_error():
    result = audit._parse_synbad_output("", "")
    assert result["success"] is False
    assert result["error"] == "no parseable output"


def test_crashed_synbad_output_reports_stderr_tail():
    result = audit._parse_synbad_output("", "Traceback (most recent call last):\nRuntimeError: boom\n")
    assert result["success"] is False
    assert "RuntimeError: boom" in result["error"]


def test_synbad_failures_block_names_failed_evals():
    stdout = "Running evals/a... ✅ passed\n2/3 evals passed. Failures:\n- evals/b\n"
    result = audit._parse_synbad_output(stdout, "")
    assert result["success"] is False
    assert result["error"] == "evals/b"
    assert {"name": "evals/b", "passed": False} in result["evals"]


def test_failed_audit_is_logged(monkeypatch, tmp_path):
    bin_path = tmp_path / "synbad"
    bin_path.write_text("")
    monkeypatch.setattr(audit, "_SYNBAD_BIN", str(bin_path))
    monkeypatch.setattr(audit, "_get_synbad_version", lambda: "test")
    monkeypatch.setattr(
        st.c, "audit_suites",
        {"synbad": {"stream": True, "count": 1, "skip_reasoning": True, "url": ""}},
        raising=False,
    )
    monkeypatch.setattr(st.c, "test_timeout", 5, raising=False)

    class _Proc:
        returncode = None

        async def communicate(self):
            return b"", b"boom"

        def kill(self):
            return None

        async def wait(self):
            return 0

    async def fake_exec(*args, **kwargs):
        return _Proc()

    monkeypatch.setattr(audit.asyncio, "create_subprocess_exec", fake_exec)

    warnings = []

    class _Log:
        def warning(self, msg, *args):
            warnings.append(msg % args if args else msg)

        def debug(self, *args, **kwargs):
            return None

    monkeypatch.setattr(st, "log", _Log())

    result = asyncio.run(
        audit._run_synbad_suite({"api_key": "k", "api_url": "https://x.example"}, "m", "P::m")
    )

    assert result["error"] and "boom" in result["error"]
    assert warnings and "audit failed" in warnings[0]


# ── FIX 8: SVG validation, probe tie-break, declared served_by ───────────────


def test_is_svg_requires_an_svg_root():
    assert favicons._is_svg(b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>')
    assert not favicons._is_svg(b'<?xml version="1.0"?><Error><message>not found</message></Error>')
    assert not favicons._is_svg(b"not xml")


def test_latest_probe_results_break_timestamp_ties_by_newest_id(fresh_db):
    ts = time.time()
    db_probe.insert_probe_result(
        "P::m", {"ts_epoch": ts, "provider": "P", "success": True, "supports_tools": False}
    )
    db_probe.insert_probe_result(
        "P::m", {"ts_epoch": ts, "provider": "P", "success": True, "supports_tools": True}
    )

    latest = db_probe.get_latest_probe_results()["P::m"]

    assert latest["supports_tools"] is True


def test_provider_declared_served_by_reaches_summary_and_detail(monkeypatch):
    monkeypatch.setattr(st, "model_info_cache", {_MODEL_KEY: {"served_by": "vllm", "thinking": "enabled"}})
    monkeypatch.setattr(st, "model_cache", {})

    assert stats.build_model_info_summary()[_MODEL_KEY]["served_by"] == "vllm"
    assert stats.build_model_info_detail(_MODEL_KEY)["served_by"] == "vllm"


def test_empty_string_metadata_never_sets_a_field():
    info = model_info.extract_model_info(
        {"name": "", "details.family": "", "description": "", "context_length": 4096}
    )
    assert info == {"context_window": 4096}


# ── FIX 9: malformed listing id cannot abort the provider fetch ──────────────


def test_non_string_listing_id_is_skipped_and_sibling_metadata_lands(monkeypatch):
    payload = {
        "data": [
            {"id": 12345},
            {"id": "good", "context_length": 8192},
        ]
    }
    _install_provider_fetch(monkeypatch, payload)
    warnings = []
    monkeypatch.setattr(model_info.log, "warning", lambda *a, **k: warnings.append(a))

    result = asyncio.run(
        model_info.fetch_provider_models("P", {"api_url": "https://api.example.com/v1", "api_key": "k"})
    )

    assert result["good"]["context_window"] == 8192
    assert len(warnings) == 1 and "non-string id" in warnings[0][0]


def test_model_id_from_obj_never_coerces_non_strings():
    assert model_info._model_id_from_obj({"id": 12345}) == ""
    assert model_info._model_id_from_obj({"id": {"nested": 1}}) == ""
    assert model_info._model_id_from_obj({"name": ["a"]}) == ""
    assert model_info._model_id_from_obj({"id": None, "name": "ok"}) == "ok"
    assert model_info._model_id_from_obj({"id": "models/m"}) == "m"


# ── FIX 10: probe history tie-break is newest-id at the limit ────────────────


def test_probe_history_limit_breaks_timestamp_ties_by_newest_id(fresh_db):
    ts = time.time()
    db_probe.insert_probe_result("P::m", {"ts_epoch": ts, "provider": "P", "success": True, "served_by": "old"})
    db_probe.insert_probe_result("P::m", {"ts_epoch": ts, "provider": "P", "success": True, "served_by": "new"})

    history = db_probe.get_probe_history("P::m", 1)

    assert history[-1]["served_by"] == "new"
    assert db_probe.get_latest_probe_results()["P::m"]["served_by"] == "new"


# ── FIX 11: a null reasoning key is not an observed reasoning verdict ────────


def test_null_reasoning_key_does_not_assert_thinking(monkeypatch):
    null_reasoning = {"choices": [{"message": {"content": "hi", "reasoning": None}}]}
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, null_reasoning))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["thinking"] is False
    assert result["reasoning_field"] is None
    assert "thinking" not in scheduler._probe_info_updates(result)


def test_present_reasoning_text_asserts_thinking(monkeypatch):
    observed = {"choices": [{"message": {"content": "hi", "reasoning": "thinking..."}}]}
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, observed))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["thinking"] is True
    assert result["reasoning_field"] == "reasoning"


# ── FIX 12: probe history keeps the tri-state boolean verdict ────────────────


def test_model_info_history_keeps_thinking_false(fresh_db, monkeypatch):
    import orjson

    monkeypatch.setattr(st, "model_info_cache", {_MODEL_KEY: {"context_window": 8192}})
    monkeypatch.setattr(st, "model_cache", {_MODEL_KEY: {"status": "unknown"}})
    db_probe.insert_probe_result(_MODEL_KEY, {"ts_epoch": time.time(), "provider": "P",
                                              "success": True, "thinking": False})

    response = asyncio.run(routes.get_model_info(None, model=_MODEL_KEY, history=1))
    rows = orjson.loads(response.body)["history"]

    assert rows and rows[-1]["thinking"] is False


# ── FIX 13: only a successful probe advances the probe schedule ──────────────


def test_failed_probe_leaves_probe_schedule_untouched(fresh_db, monkeypatch):
    seeded = time.time() - 600
    st.model_cache.clear()
    st.model_cache[_MODEL_KEY] = {"status": "unknown", "last_probe_epoch": seeded}
    st.model_info_cache.clear()

    async def _failed(mk):
        return {"success": False, "error": "no probe responses (HTTP 503)", "provider": "TestProv"}

    monkeypatch.setattr(probe, "run_probe_test", _failed)
    monkeypatch.setattr(scheduler, "ws_mgr", _SilentWS())

    asyncio.run(scheduler._run_probe_managed(_MODEL_KEY))

    entry = st.model_cache[_MODEL_KEY]
    assert entry["last_probe_epoch"] == seeded
    assert entry["last_probe_result"]["success"] is False
    assert "503" in entry["last_probe_result"]["error"]


def test_successful_probe_advances_probe_schedule(fresh_db, monkeypatch):
    seeded = time.time() - 600
    st.model_cache.clear()
    st.model_cache[_MODEL_KEY] = {"status": "unknown", "last_probe_epoch": seeded}
    st.model_info_cache.clear()

    async def _ok(mk):
        return {"success": True, "thinking": True, "provider": "TestProv", "duration_ms": 1.0}

    monkeypatch.setattr(probe, "run_probe_test", _ok)
    monkeypatch.setattr(scheduler, "ws_mgr", _SilentWS())

    asyncio.run(scheduler._run_probe_managed(_MODEL_KEY))

    entry = st.model_cache[_MODEL_KEY]
    assert entry["last_probe_epoch"] > seeded
    assert entry["last_probe_result"]["success"] is True


def test_restart_never_seeds_probe_epoch_from_a_failed_row():
    import backend.main as main

    failed = {"success": False, "ts_epoch": 1234.5, "error": "no probe responses"}
    ok = {"success": True, "ts_epoch": 1234.5}

    assert main._probe_epoch_from_row(failed) is None
    assert main._probe_epoch_from_row(ok) == 1234.5
    assert main._probe_epoch_from_row({"ts_epoch": 9.0}) == 9.0  # legacy row keeps its meaning
    assert main._probe_epoch_from_row(None) is None
