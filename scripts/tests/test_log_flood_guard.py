"""One shared, template-keyed log flood guard protects the log path.

S3-1/S3-3: an unauthenticated WS peer emitted one WARNING per frame, and every
unhealthy ``/health`` request emitted one WARNING. Both sites use a constant
``record.msg`` template and vary only the formatting args (host, length,
counters), so a guard keyed on the rendered text cannot work; the guard is
keyed on the template plus level, keeps the first occurrence in each window,
allows a small burst, counts the rest, and reports one summary when the window
rolls. ERROR/CRITICAL always pass.

The WebSocket tests prove the other half: per-connection inbound budgets and
once-per-connection logging bound what one socket emits, and the shared guard
still bounds a reconnect storm where every new connection starts with a fresh
per-connection flag.
"""
from __future__ import annotations

import asyncio
import io
import logging
from types import SimpleNamespace

import pytest

import backend.state as st
import backend.websocket as ws_mod


class _Clock:
    """A monotonic clock tests advance without sleeping."""

    def __init__(self, start: float = 1_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _record(msg, args=(), level: int = logging.WARNING,
            name: str = "modelwatcher") -> logging.LogRecord:
    return logging.LogRecord(name, level, __file__, 1, msg, args, None)


@pytest.fixture(autouse=True)
def reset_shared_gate(monkeypatch):
    """The installed guard is process-global; every test starts clean.

    The shipped app.yaml sets an origin allowlist, and these tests drive the
    endpoint directly, so they admit every origin like the other WS fixtures.
    """
    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda _origin: True)
    st._flood_guard.reset()
    yield
    st._flood_guard.reset()


# ── Guard semantics ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("level", [logging.DEBUG, logging.INFO, logging.WARNING])
def test_first_occurrence_is_always_kept(level):
    guard = st._FloodGuard(_Clock())
    assert guard.filter(_record("same template %s", ("x",), level=level)) is True


def test_burst_is_kept_then_repeats_are_suppressed_and_summarized():
    clock = _Clock()
    guard = st._FloodGuard(clock)
    key = ("modelwatcher", logging.WARNING, "Health check failing: %s")

    emitted = [guard.filter(_record("Health check failing: %s", (f"n{i}",)))
               for i in range(st.LOG_FLOOD_BURST)]
    assert emitted == [True] * st.LOG_FLOOD_BURST

    repeats = 250
    assert not any(guard.filter(_record("Health check failing: %s", (f"n{i}",)))
                   for i in range(repeats))
    assert guard._entries[key][2] == repeats

    clock.advance(st.LOG_FLOOD_WINDOW_SECONDS)
    followup = _record("Health check failing: %s", ("after",))
    assert guard.filter(followup) is True
    # The suffix is attached to the template and the caller's args are intact,
    # so the handler still renders the original value followed by the summary.
    assert followup.args == ("after",)
    assert followup.getMessage() == (
        "Health check failing: after (suppressed 250 similar in the previous "
        f"{st.LOG_FLOOD_WINDOW_SECONDS:g}s)")


@pytest.mark.parametrize(("elapsed", "kept"), [
    (st.LOG_FLOOD_WINDOW_SECONDS - 0.001, False),
    (st.LOG_FLOOD_WINDOW_SECONDS, True),
    (st.LOG_FLOOD_WINDOW_SECONDS * 3, True),
])
def test_window_roll_keeps_the_first_occurrence(elapsed, kept):
    clock = _Clock()
    guard = st._FloodGuard(clock)
    for _ in range(st.LOG_FLOOD_BURST + 10):
        guard.filter(_record("rolling %s", ("x",)))
    clock.advance(elapsed)
    record = _record("rolling %s", ("y",))
    assert guard.filter(record) is kept
    if kept:
        assert "(suppressed 10 similar" in record.getMessage()
    else:
        assert "suppressed" not in record.getMessage()


def test_two_templates_have_independent_budgets_and_keys():
    guard = st._FloodGuard(_Clock())
    for _ in range(st.LOG_FLOOD_BURST + 5):
        guard.filter(_record("template A %s", ("x",)))
    # B's first occurrence is still kept: A's budget did not consume it.
    assert guard.filter(_record("template B %s", ("x",))) is True
    assert guard.filter(_record("template B %s", ("x",))) is True
    assert len(guard._entries) == 2


def test_errors_and_criticals_are_never_suppressed():
    guard = st._FloodGuard(_Clock())
    errors = [_record("upstream failed: %s", ("same",), level=logging.ERROR)
              for _ in range(5_000)]
    assert all(guard.filter(record) for record in errors)
    assert guard.filter(_record("upstream failed: %s", ("same",),
                                level=logging.CRITICAL)) is True
    assert guard._entries == {}, "ERROR/CRITICAL must not even consume a key"


def test_key_table_is_bounded_and_evicts_the_oldest():
    guard = st._FloodGuard(_Clock())
    for i in range(st.LOG_FLOOD_MAX_KEYS * 2):
        assert guard.filter(_record(f"unique template {i}")) is True
    assert len(guard._entries) == st.LOG_FLOOD_MAX_KEYS
    assert ("modelwatcher", logging.WARNING, "unique template 0") not in guard._entries
    assert ("modelwatcher", logging.WARNING,
            f"unique template {st.LOG_FLOOD_MAX_KEYS * 2 - 1}") in guard._entries


@pytest.mark.parametrize("msg", [None, 42, {"event": "dict"}, ["list", "msg"]])
def test_non_string_message_is_kept_and_can_be_summarized(msg):
    clock = _Clock()
    guard = st._FloodGuard(clock)
    assert all(guard.filter(_record(msg)) for _ in range(st.LOG_FLOOD_BURST))
    assert not any(guard.filter(_record(msg)) for _ in range(4))
    clock.advance(st.LOG_FLOOD_WINDOW_SECONDS)
    record = _record(msg)
    assert guard.filter(record) is True
    assert "suppressed 4 similar" in record.getMessage()


class _Unprintable:
    def __str__(self):
        raise RuntimeError("cannot render")


def test_unprintable_message_never_raises():
    guard = st._FloodGuard(_Clock())
    assert guard.filter(_record(_Unprintable())) is True


def test_health_probe_flood_emits_a_bounded_number_of_records():
    """200 unhealthy probes (the S3-3 repro) must not produce 200 warnings."""
    guard = st._FloodGuard(_Clock())
    emitted = sum(
        guard.filter(_record(
            "Health check failing: scheduler_running=%s, models_ok=%d, models_total=%d",
            (False, 0, 5)))
        for _ in range(200)
    )
    assert emitted == st.LOG_FLOOD_BURST


def test_the_real_health_route_stays_bounded_and_keeps_its_answer(
        caplog, monkeypatch):
    """Drive the actual /health call site: 200 degraded probes -> few lines."""
    import backend.routes as routes

    monkeypatch.setattr(st, "scheduler_running", False)
    monkeypatch.setattr(st, "model_registry", [])
    monkeypatch.setattr(st, "_healthy_model_count", 0)
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        responses = [routes.health_check() for _ in range(200)]

    assert {response.status_code for response in responses} == {503}
    assert all(response.body == b'{"status":"degraded"}' for response in responses)
    warnings = _warnings(caplog)
    assert 0 < len(warnings) <= st.LOG_FLOOD_BURST + 1, warnings


class _RecordCapture(logging.Handler):
    """A real logging handler that keeps every record for assertions."""

    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_exception_traceback_and_log_error_message_are_pii_scrubbed():
    """The one logging scrub path covers keys/tokens, not only URLs."""
    google = "AIzaSyD-1234567890abcdefghijklmnopqrstu"
    jwt = "eyJzdWIiOiJ4In0.c2lnbmF0dXJl"
    capture = _RecordCapture()
    stream = io.StringIO()
    rendered = logging.StreamHandler(stream)
    rendered.setFormatter(logging.Formatter("%(message)s\n%(exc_text)s"))
    old_level = st.log.level
    old_propagate = st.log.propagate
    st.log.setLevel(logging.ERROR)
    st.log.propagate = False
    st.log.addHandler(capture)
    st.log.addHandler(rendered)
    try:
        try:
            raise RuntimeError(
                f"upstream 401: key={google} token=Bearer {jwt}")
        except RuntimeError as exc:
            st.log_error(f"Test failed: key={google} token=Bearer {jwt}", exc)
        st.log_error("ordinary prose: request failed for Demo")
    finally:
        st.log.removeHandler(rendered)
        st.log.removeHandler(capture)
        st.log.propagate = old_propagate
        st.log.setLevel(old_level)

    failure, prose = capture.records
    assert google not in failure.getMessage()
    assert jwt not in failure.getMessage()
    assert "AIza****" in failure.getMessage()
    assert "Bearer ****" in failure.getMessage()
    assert google not in failure.exc_text
    assert jwt not in failure.exc_text
    assert "AIza****" in failure.exc_text
    assert "Bearer ****" in failure.exc_text
    assert prose.getMessage() == "ordinary prose: request failed for Demo"

    output = stream.getvalue()
    assert google not in output
    assert jwt not in output
    assert "AIza****" in output
    assert "ordinary prose: request failed for Demo" in output


def test_a_failed_log_scrubber_never_emits_the_raw_message(monkeypatch, caplog):
    """Fail closed: a broken scrubber must omit, never publish, the text."""
    import backend.security as security

    secret = "AIzaSyD-1234567890abcdefghijklmnopqrstu"
    monkeypatch.setattr(
        security, "scrub_pii",
        lambda _text: (_ for _ in ()).throw(RuntimeError("scrubber down")))
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        try:
            raise RuntimeError(f"upstream key={secret}")
        except RuntimeError as exc:
            st.log_error(f"Test failed: key={secret}", exc)

    record = caplog.records[-1]
    assert record.getMessage() == "<log message omitted: log scrubbing failed>"
    assert record.exc_text == "Traceback omitted: log scrubbing failed"
    assert secret not in record.getMessage()
    assert secret not in record.exc_text


def test_the_one_log_filter_scrubs_msg_and_nested_args():
    """Every string the record can render goes through ``scrub_pii``.

    ``record.msg`` is scrubbed even when args exist (an f-string can embed the
    token), and list/tuple/dict arguments are walked recursively while
    non-strings keep their identity. The shipped sinks pass upstream bodies and
    origins as formatting args, which is why the rule lives here and not at
    each call site.
    """
    from backend.state import _ScrubExceptionUrls

    bearer = "Bearer eyJhbGciOiJFUzI1NiJ9.eyJhdWQiOiJ4In0.c2ln"
    anthropic = "sk-ant-SECRETVALUE1234567890"
    filter_ = _ScrubExceptionUrls()

    record = _record("msg token=%s nested=%s", (bearer, {
        "list": [bearer, anthropic, 7, None, b"raw"],
        "tuple": (anthropic, False),
        anthropic: "key is scrubbed too",
    }))
    assert filter_.filter(record) is True
    assert record.msg == "msg token=%s nested=%s", "the template shape stays"
    assert record.args[0] == "Bearer ****"
    nested = record.args[1]
    assert nested["list"] == ["Bearer ****", "sk-ant-****", 7, None, b"raw"]
    assert nested["tuple"] == ("sk-ant-****", False)
    assert nested["sk-ant-****"] == "key is scrubbed too"
    assert "eyJhbGci" not in record.getMessage()
    assert anthropic not in record.getMessage()

    # A no-arg message and an embedded f-string template are scrubbed too.
    plain = _record(f"failed for {bearer}")
    assert filter_.filter(plain) is True
    assert plain.getMessage() == "failed for Bearer ****"
    fstring = _record(f"failed for {bearer}: %s", ("safe",))
    assert filter_.filter(fstring) is True
    assert fstring.getMessage() == "failed for Bearer ****: safe"

    # Idempotent: an already-redacted record is unchanged.
    already = _record("failed for Bearer ****")
    assert filter_.filter(already) is True
    assert already.getMessage() == "failed for Bearer ****"


def test_client_error_flood_is_bounded_by_the_warning_template_guard(
        caplog, monkeypatch):
    """Ten reports from one source stay within the guard and the 429 budget.

    The route used ERROR, which the guard deliberately never suppresses; a
    client-controlled template at WARNING is the fix. The per-source limiter
    still owns the hard ceiling: the 11th report is 429.
    """
    import backend.routes as routes
    from backend.routes import handle_client_error
    from backend.schemas import ClientErrorBody

    monkeypatch.setattr(routes, "_client_error_times", {})
    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.9"))
    body = ClientErrorBody(message="client flood " + "M" * 1000)

    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        responses = [
            asyncio.run(handle_client_error(request, body)) for _ in range(10)
        ]
    assert [response.status_code for response in responses] == [200] * 10
    records = [record for record in caplog.records
               if "[CLIENT]" in record.getMessage()]
    assert 0 < len(records) <= st.LOG_FLOOD_BURST + 1, (
        f"{len(records)} client-error records escaped the template guard")

    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        limited = asyncio.run(handle_client_error(request, body))
    assert limited.status_code == 429, "the per-source limit is still enforced"


class _ScriptedWS:
    """A registered connection that replays a fixed frame script."""

    def __init__(self, frames, host: str = "203.0.113.7"):
        self.client = SimpleNamespace(host=host)
        self.headers = {}
        self.accepted = False
        self.closed: list[tuple[int, str]] = []
        self.received = 0
        self._frames = list(frames)

    async def accept(self):
        self.accepted = True

    async def receive(self):
        self.received += 1
        if self._frames:
            return self._frames.pop(0)
        return {"type": "websocket.disconnect", "code": 1000}

    async def send_text(self, _text: str):
        pass

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append((code, reason))


def test_token_bucket_burst_refills_and_never_mints_on_a_backwards_clock():
    clock = _Clock()
    bucket = ws_mod._TokenBucket(rate=2.0, burst=3, clock=clock)
    assert [bucket.take() for _ in range(3)] == [True, True, True]
    assert bucket.take() is False
    clock.advance(0.25)
    assert bucket.take() is False, "a partial token must not admit a frame"
    clock.advance(0.25)
    assert bucket.take() is True
    clock.advance(-5.0)
    assert bucket.take() is False, "a backwards clock must not mint tokens"
    clock.advance(5.5)
    assert [bucket.take() for _ in range(4)] == [True, True, True, False]


def test_token_bucket_rejects_an_unbounded_configuration():
    with pytest.raises(ValueError):
        ws_mod._TokenBucket(rate=0, burst=1)
    with pytest.raises(ValueError):
        ws_mod._TokenBucket(rate=1.0, burst=0)


def test_inbound_guard_closes_after_its_bursts():
    invalid = ws_mod._InboundGuard("203.0.113.7", _Clock())
    assert all(invalid.invalid_close_code(1) is None
               for _ in range(ws_mod._INVALID_JSON_BURST))
    assert invalid.invalid_close_code(1) == 1008

    frames = ws_mod._InboundGuard("203.0.113.7", _Clock())
    assert all(frames.frame_close_code() is None
               for _ in range(ws_mod._WS_FRAME_BURST))
    assert frames.frame_close_code() == 1013


def _invalid_frames(count: int) -> list[dict]:
    return [{"type": "websocket.receive", "text": "{not valid json"}
            for _ in range(count)]


def _sync_prefs_frames(count: int) -> list[dict]:
    frame = {"type": "websocket.receive",
             "text": '{"type": "sync_prefs", "prefs": {"enabled": true}}'}
    return [dict(frame) for _ in range(count)]


def _warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.levelno >= logging.WARNING
            and record.name == "modelwatcher"]


@pytest.mark.parametrize(("order", "expected_close"), [
    # The invalid budget (1008) is smaller than the frame budget (1013), so
    # whichever queue is first decides which bound the peer hits.
    ("invalid_first", 1008),
    ("prefs_first", 1013),
])
def test_mixed_flood_on_one_socket_has_bounded_warning_lines(
        order, expected_close, caplog, monkeypatch):
    """10k invalid frames plus 1k sync_prefs on one socket, bounded warnings."""
    frames = (_invalid_frames(10_000) + _sync_prefs_frames(1_000)
              if order == "invalid_first"
              else _sync_prefs_frames(1_000) + _invalid_frames(10_000))
    ws = _ScriptedWS(frames)
    clock = _Clock()
    monkeypatch.setattr(st._flood_guard, "_clock", clock)

    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        asyncio.run(ws_mod.websocket_endpoint(ws))

    assert [code for code, _reason in ws.closed] == [expected_close], ws.closed
    warnings = _warnings(caplog)
    assert len(warnings) <= 5, warnings
    # The connection closes long before reading the whole script; the point is
    # that the abuse is bounded by frames, not that every queued frame parses.
    assert ws.received <= ws_mod._WS_FRAME_BURST + 1, ws.received


def test_legitimate_sync_prefs_still_updates_prefs_and_does_not_warn(caplog, monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr(ws_mod.ws_mgr, "set_prefs",
                        lambda _ws, prefs: seen.append(prefs))
    ws = _ScriptedWS([
        {"type": "websocket.receive",
         "text": '{"type": "sync_prefs", "prefs": {"enabled": true}}'},
    ])
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        asyncio.run(ws_mod.websocket_endpoint(ws))
    assert seen == [{"enabled": True}], seen
    assert ws.closed == []
    assert _warnings(caplog) == []


def test_reconnect_storm_is_bounded_by_the_template_keyed_guard(caplog, monkeypatch):
    """100 fresh connections x 20 invalid frames: per-connection flags are not
    enough, the shared template-keyed guard must bound the warnings."""
    clock = _Clock()
    monkeypatch.setattr(st._flood_guard, "_clock", clock)

    async def scenario():
        sockets = []
        for i in range(100):
            ws = _ScriptedWS(_invalid_frames(20), host=f"198.51.100.{i % 250}")
            await ws_mod.websocket_endpoint(ws)
            sockets.append(ws)
        return sockets

    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        sockets = asyncio.run(scenario())

    assert all(ws.closed == [] for ws in sockets), "20 frames must stay in budget"
    warnings = _warnings(caplog)
    assert len(warnings) == st.LOG_FLOOD_BURST, warnings
    assert all("Invalid WS message" in message for message in warnings)
