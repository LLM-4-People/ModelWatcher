"""Regression tests for the round-8 A1 trust boundaries.

Each test names the failure it prevents. The vectors come from the round-8 A1
recheck: lone surrogates in stored provider text, malformed provider chunks
classified as internal code bugs, and an unbounded probe body. Resource/log-sink
cases live in ``test_resource_boundaries.py``.
"""

import asyncio
import json
import time
import unicodedata

import httpx
import orjson
import pytest
from _config_helpers import configured as _loaded_config  # noqa: F401 - pytest fixture

import backend.state as st
from backend import (
    config_validation,
    db_probe,
    favicons,
    model_info,
    probe,
    scheduler,
    security,
    streaming,
)
from scripts.tests._provider_fakes import Ctx, Resp, StreamClient, sse

_MODEL_KEY = "TestProv::model-x"
_PROVIDER = {
    "name": "TestProv",
    "api_url": "https://api.example.com/v1",
    "api_key": "k",
    "model_id": "model-x",
}
_ANTHROPIC = {**_PROVIDER, "api_url": "https://api.anthropic.com/v1", "model_id": "claude-x"}


class _SilentWS:
    async def broadcast(self, *args, **kwargs):
        return None


def _unsafe_chars(text: str) -> list[str]:
    return [ch for ch in text
            if unicodedata.category(ch) in security.UNSAFE_TEXT_CATEGORIES]


# ═══════════════════════════════════════════════════════════════════════════
# A1-2 — lone surrogates (Cs) in the one unsafe-text rule
# ═══════════════════════════════════════════════════════════════════════════


def test_lone_surrogate_is_unsafe_text_and_single_line_removes_it():
    """json.loads accepts "\\ud800"; sqlite3 and orjson reject it."""
    assert unicodedata.category("\ud800") == "Cs"

    assert security.has_unsafe_text("\ud800") is True
    assert security.single_line("a\ud800b") == "ab"
    assert security.single_line("\ud800") == ""
    # A real astral character is one code point, not a surrogate pair in str.
    assert security.single_line("emoji \U0001f600 ok") == "emoji \U0001f600 ok"


def test_bound_provider_text_bounds_and_sanitizes_in_one_rule():
    cleaned = security.bound_provider_text("a\x1b[31m\n\u2028b" + "x" * 400, 8)

    # ``limit`` bounds the scan, so the trailing "b" (9th char) is not seen.
    assert cleaned == "a[31m "
    assert security.bound_provider_text(123, 8) == 123


def test_the_config_name_boundary_rejects_the_same_unsafe_characters():
    """Two owners, one policy: a name with Cs/Cc/Cf must fail at the boundary."""
    assert "Cs" in security.UNSAFE_TEXT_CATEGORIES

    for hostile in ("P\ud800", "P\nq", "P\x1b[31m"):
        with pytest.raises(ValueError):
            config_validation._validate_provider_name(0, hostile)


def test_probe_metadata_is_sanitized_at_extraction():
    hostile = "served\n2099-01-01 ERROR forged\x1b"
    meta = probe._extract_response_meta({
        "model": hostile,
        "system_fingerprint": hostile,
        "choices": [{"finish_reason": hostile, "message": {"content": "x"}}],
    })

    for key in ("response_model", "system_fingerprint", "finish_reason"):
        value = meta[key]
        assert "\n" not in value and "\x1b" not in value
        assert not _unsafe_chars(value)


def test_direct_probe_insert_cannot_store_a_surrogate(fresh_db):
    """insert_probe_result is also a direct caller boundary (replay, tests)."""
    probe_key = "P::m"
    ok = db_probe.insert_probe_result(probe_key, {
        "ts_epoch": time.time(), "provider": "P", "success": True,
        "system_fingerprint": "fp\ud800", "served_model": "m\ud800",
        "response_meta": {"response_model": "m\ud800", "note": "a\nb"},
    })

    assert ok is True
    latest = db_probe.get_latest_probe_results()[probe_key]
    assert "\ud800" not in latest["system_fingerprint"]
    assert "\ud800" not in latest["served_model"]
    assert "\ud800" not in latest["response_meta"]["response_model"]
    orjson.dumps(latest)


def test_unstorable_nested_probe_value_drops_the_field_not_the_row(fresh_db):
    """A nested 10**400 must not make orjson reject the whole probe row."""
    probe_key = "P::big"
    ok = db_probe.insert_probe_result(probe_key, {
        "ts_epoch": time.time(), "provider": "P", "success": True,
        "response_meta": {"nested": {"big": 10**400, "kept": "x"},
                          "rows": [{"n": 10**400, "ok": 1}]},
    })

    assert ok is True
    meta = db_probe.get_latest_probe_results()[probe_key]["response_meta"]
    assert meta["nested"]["big"] is None and meta["nested"]["kept"] == "x"
    assert meta["rows"][0]["n"] is None and meta["rows"][0]["ok"] == 1


def test_audit_suites_are_sanitized_before_store_and_publish(fresh_db):
    """The scheduler publishes this same dict after the insert."""
    result = {
        "ts_epoch": time.time(), "passed": 0, "total": 1, "pass_rate": 0.0,
        "success": False, "duration_ms": 1.0, "error": "boom\x1b[31m",
        "suites": [{
            "suite": "synbad", "passed": 0, "total": 1,
            "evals": [{"name": "e1", "passed": False,
                       "error": "bad\n2099 ERROR forged",
                       "response": {"content": "x\ud800y"}}],
        }],
    }

    assert db_probe.insert_audit_result("P::m", result) is True

    # The caller's object is normalized too: publishing it cannot raise.
    orjson.dumps(result)
    assert "\ud800" not in json.dumps(result["suites"], ensure_ascii=False)
    assert all("\n" not in str(v) for v in [result["error"]])

    stored = db_probe.get_latest_audit_results()["P::m"]
    payload = orjson.dumps(stored["suites"]).decode()
    assert "\\ud800" not in payload
    assert "2099 ERROR forged" in payload  # kept, but as one line


def test_model_info_text_is_single_lined_even_when_short():
    """Bounding only long values left a short surrogate untouched."""
    info = model_info._bound_text_fields({
        "description": "a\x1b[31m\n\u2028b",
        "owner": "own\ud800er",
    })

    assert info["description"] == "a[31m b"
    assert info["owner"] == "owner"


def test_favicon_title_is_single_lined():
    title = favicons._extract_title("<title>Page\x1b[31m\n\u2028Title</title>")

    assert title == "Page[31m Title"
    assert not _unsafe_chars(title)


def test_one_unstorable_model_does_not_abort_the_metadata_pass(monkeypatch):
    """A surrogate in one description used to lose every later model's update."""
    monkeypatch.setattr(st, "models_cfg", {"providers": [
        {"name": "P", "api_url": "https://api.example.com/v1", "api_key": "k"},
    ]})
    monkeypatch.setattr(st, "model_registry", [
        {"id": "P::m1", "provider": "P", "model_id": "m1", "name": "m1"},
        {"id": "P::m2", "provider": "P", "model_id": "m2", "name": "m2"},
    ])
    monkeypatch.setattr(st, "model_info_cache", {})

    async def fake_fetch(name, provider):
        return {"m1": {"context_window": 8192}, "m2": {"context_window": 16384}}

    async def no_enrich(entries, fields):
        return 0

    async def no_share(entries):
        return 0

    calls = []

    async def flaky_write(model_id, data, overwrite, force=()):
        calls.append(model_id)
        if model_id == "P::m1":
            raise TypeError("str is not valid UTF-8: surrogates not allowed")

    monkeypatch.setattr(model_info, "fetch_provider_models", fake_fetch)
    monkeypatch.setattr(model_info, "_enrich_hf", no_enrich)
    monkeypatch.setattr(model_info, "_share_hf_descriptions", no_share)
    monkeypatch.setattr(model_info, "write_model_info", flaky_write)

    updated = asyncio.run(model_info.fetch_all_model_info())

    assert calls == ["P::m1", "P::m2"], "the pass stopped after the poisoned model"
    assert updated == 1


def test_a_data_shaped_insert_failure_is_dropped_and_scheduled(fresh_db, monkeypatch):
    """A row that cannot be serialised must not re-dispatch every cycle."""
    import backend.metrics as metrics

    st.model_cache.clear()
    metrics.ensure_model(_MODEL_KEY)
    st.model_cache[_MODEL_KEY]["last_probe_epoch"] = None

    class _Boom:
        @staticmethod
        def dumps(value):
            raise TypeError("Integer exceeds 64-bit range")

    monkeypatch.setattr(db_probe, "orjson", _Boom)

    async def fake_probe(mk):
        return {"success": True, "ts_epoch": time.time(), "provider": "P",
                "response_meta": {"response_model": "m1"}}

    monkeypatch.setattr(probe, "run_probe_test", fake_probe)
    monkeypatch.setattr(scheduler, "ws_mgr", _SilentWS())

    asyncio.run(scheduler._run_probe_managed(_MODEL_KEY))

    assert db_probe.get_probe_history(_MODEL_KEY, 5) == []
    assert st.model_cache[_MODEL_KEY]["last_probe_epoch"] is not None
    assert scheduler._due_tests(st.TEST_PROBE, [_MODEL_KEY]) == []


# ═══════════════════════════════════════════════════════════════════════════
# A1-3 — provider parse/decode failures are failures, not internal bugs
# ═══════════════════════════════════════════════════════════════════════════


def _stream(monkeypatch, provider, resp):
    monkeypatch.setattr(st, "get_http_client", lambda: StreamClient(resp))
    return asyncio.run(streaming.stream_test(provider, "hi"))


def test_invalid_utf8_error_body_is_a_durable_provider_failure(monkeypatch):
    result = _stream(monkeypatch, _PROVIDER, Resp([b"\xff" * 16], status_code=500))

    assert result["success"] is False and result["available"] is False
    assert result["error"] == "HTTP 500: Internal server error"


def test_multibyte_character_split_at_the_cap_still_yields_the_template(monkeypatch):
    split = b"a" * 8191 + "é".encode() + b"x" * 32

    result = _stream(monkeypatch, _PROVIDER, Resp([split], status_code=500))

    assert result["error"] == "HTTP 500: Internal server error"


def test_undecodable_content_encoding_is_a_provider_failure(monkeypatch):
    """A coding outside the deployment's decoder set is a provider failure.

    ``httpx.Response(content=...)`` decodes eagerly in its constructor and
    httpx only registers a ``br`` decoder when the optional brotli package is
    installed, so that shape tested nothing when brotli was absent. A streamed
    body goes through the production read path (``read_capped_body`` ->
    ``iter_decoded_pieces`` -> ``state._content_coding``), which refuses an
    unsupported coding instead of yielding its bytes as identity text.
    """
    assert "br" not in st._DECODABLE_CODINGS

    def handler(request):
        return httpx.Response(500, headers={"content-encoding": "br"},
                              stream=httpx.ByteStream(b"not-brotli-at-all"))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    try:
        result = asyncio.run(streaming.stream_test(_PROVIDER, "hi"))
    finally:
        asyncio.run(client.aclose())

    assert result["success"] is False and result["available"] is False
    assert result["error"] == "Malformed response"


_OPENAI_BAD_SHAPES = {
    "oa_choices_none_item": {"choices": [None]},
    "oa_choices_string_item": {"choices": ["x"]},
    "oa_delta_string": {"choices": [{"delta": "x"}]},
    "oa_content_number": {"choices": [{"delta": {"content": 123}}]},
    "oa_content_object": {"choices": [{"delta": {"content": {"a": 1}}}]},
    "oa_usage_list_of_number": {"choices": [{"delta": {"content": "x"}}], "usage": [1]},
    "oa_usage_string": {"choices": [{"delta": {"content": "x"}}], "usage": "x"},
    "oa_usage_number": {"choices": [{"delta": {"content": "x"}}], "usage": 123},
    "oa_choices_object": {"choices": {"0": {"delta": {"content": "x"}}}},
}

_ANTHROPIC_BAD_SHAPES = {
    "an_message_string": {"type": "message_start", "message": "x"},
    "an_content_block_string": {"type": "content_block_start", "content_block": "x"},
    "an_delta_string": {"type": "content_block_delta", "delta": "x"},
    "an_text_number": {"type": "content_block_delta",
                       "delta": {"type": "text_delta", "text": 123}},
    "an_thinking_object": {"type": "content_block_delta",
                           "delta": {"type": "thinking_delta", "thinking": {"a": 1}}},
    "an_message_delta_delta_string": {"type": "message_delta", "delta": "x"},
    "an_message_delta_usage_list": {"type": "message_delta",
                                    "delta": {"stop_reason": "end_turn"},
                                    "usage": [1]},
}

# A null container is "absent" in a real stream (a usage-only chunk has
# ``choices: []``); it must not fail a benchmark that otherwise delivered text.
_TOLERATED_SHAPES = {
    "oa_delta_null": {"choices": [{"delta": None}]},
    "oa_choices_empty": {"choices": []},
    "oa_usage_empty_list": {"usage": []},
    "an_message_null": {"type": "message_start", "message": None},
    "an_content_block_null": {"type": "content_block_start", "content_block": None},
    "an_delta_null": {"type": "content_block_delta", "delta": None},
    "an_message_delta_delta_null": {"type": "message_delta", "delta": None},
}


@pytest.mark.parametrize(("label", "chunk"),
                         list(_OPENAI_BAD_SHAPES.items()) + list(_ANTHROPIC_BAD_SHAPES.items()),
                         ids=list(_OPENAI_BAD_SHAPES) + list(_ANTHROPIC_BAD_SHAPES))
def test_malformed_provider_shapes_are_recorded_failures(monkeypatch, label, chunk):
    provider = _ANTHROPIC if label.startswith("an_") else _PROVIDER

    result = _stream(monkeypatch, provider, Resp([sse(chunk)]))

    assert result["success"] is False and result["available"] is False
    assert result["error"] == "Malformed provider response"
    orjson.dumps(result)


@pytest.mark.parametrize(("label", "chunk"), list(_TOLERATED_SHAPES.items()),
                         ids=list(_TOLERATED_SHAPES))
def test_absent_containers_do_not_fail_a_response_that_delivered_text(
        monkeypatch, label, chunk):
    """``null`` is "no value" in a stream; only a wrong type is a protocol error."""
    provider = _ANTHROPIC if label.startswith("an_") else _PROVIDER
    content = ({"type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "hello"}}
               if label.startswith("an_")
               else {"choices": [{"delta": {"content": "hello"}}]})

    result = _stream(monkeypatch, provider, Resp([sse(content), sse(chunk)]))

    assert result["success"] is True, result
    assert result["error"] is None


def test_malformed_chunk_after_tokens_is_degraded_not_unavailable(monkeypatch):
    resp = Resp([
        sse({"choices": [{"delta": {"content": "hello"}}]}),
        sse({"choices": [None]}),
    ])

    result = _stream(monkeypatch, _PROVIDER, resp)

    assert result["available"] is True
    assert result["success"] is True
    assert result["degraded"] is True
    assert result["degraded_reason"] == "stream_error"
    assert result["error"] == "Malformed provider response"


def test_tolerated_provider_noise_keeps_the_measurement(monkeypatch):
    """Null delta/usage are "absent"; a string token count falls back locally."""
    for chunk in (
        {"choices": [{"delta": {"content": "hello"}}], "usage": []},
        {"choices": [{"delta": {"content": "hello"}}], "usage": {"completion_tokens": "10"}},
        {"choices": [{"delta": {"content": "hello", "reasoning": 123}}]},
    ):
        result = _stream(monkeypatch, _PROVIDER, Resp([sse(chunk), b"data: [DONE]\n\n"]))
        assert result["success"] is True, chunk
        assert result["error"] is None
        if isinstance(chunk.get("usage"), dict):
            assert result["completion_tokens"] is None


def test_genuine_code_bug_still_reports_internal_and_writes_nothing(monkeypatch):
    """The parser converts provider data only; a NameError is still our bug."""
    def boom(chunk):
        raise NameError("refactor casualty")

    monkeypatch.setattr(streaming, "parse_openai_chunk", boom)
    monkeypatch.setattr(st, "get_http_client",
                        lambda: StreamClient(Resp([sse({"choices": []})])))

    with pytest.raises(NameError):
        asyncio.run(streaming.stream_test(_PROVIDER, "hi"))

    assert security.is_internal_error(NameError("x")) is True


# ═══════════════════════════════════════════════════════════════════════════
# A1-4 — the probe body is read under the shared cap
# ═══════════════════════════════════════════════════════════════════════════


class _BigResp:
    def __init__(self, chunk: bytes, count: int, status_code=200):
        self.status_code = status_code
        self.headers = {}
        self._chunk = chunk
        self._count = count
        self.consumed = 0
        self.closed = False

    async def aiter_bytes(self):
        for _ in range(self._count):
            self.consumed += len(self._chunk)
            yield self._chunk

    async def aclose(self):
        self.closed = True


class _BigClient:
    def __init__(self, resp):
        self._resp = resp

    def stream(self, *args, **kwargs):
        return Ctx(self._resp)


def test_probe_body_is_capped_and_the_response_closed():
    chunk = b"x" * (64 * 1024)
    resp = _BigResp(chunk, 1024)  # 64 MB, as in the recheck
    client = _BigClient(resp)

    body, status = asyncio.run(probe._probe_request(
        client, "https://api.example.com/v1/chat/completions", {}, {}, 5))

    assert body is None and status == 200
    assert resp.consumed <= st.MAX_METADATA_BODY_BYTES + len(chunk)
    assert resp.closed is True


def test_a_capped_probe_still_schedules_the_next_attempt(fresh_db, monkeypatch):
    import backend.metrics as metrics

    st.model_cache.clear()
    metrics.ensure_model(_MODEL_KEY)
    st.model_cache[_MODEL_KEY]["last_probe_epoch"] = None

    chunk = b"x" * (64 * 1024)
    big = _BigResp(chunk, 64)
    monkeypatch.setattr(st, "get_http_client", lambda: _BigClient(big))
    monkeypatch.setattr(probe, "_provider_for", lambda mk: dict(_PROVIDER))
    monkeypatch.setattr(scheduler, "ws_mgr", _SilentWS())

    asyncio.run(scheduler._run_probe_managed(_MODEL_KEY))

    entry = st.model_cache[_MODEL_KEY]
    result = entry["last_probe_result"]
    assert result["success"] is False
    assert "HTTP 200" in result["error"]
    ts = result["ts_epoch"]
    assert (entry["last_probe_epoch"] + st.c.probe_interval) - ts == pytest.approx(
        st.c.probe_retry_backoff)
    assert scheduler._due_tests(st.TEST_PROBE, [_MODEL_KEY]) == []


