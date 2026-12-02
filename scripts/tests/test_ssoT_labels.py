"""Test: single source of truth for labels - state.py owns, /api/config exposes.

Catches bug family #9: _METRIC_LABELS drifted between backend ("P99 ITL")
and frontend ("P99 ITL (raw)") because they were maintained independently.

Catches bug family #10: _EVENT_LABELS (backend) vs _TYPE_LABELS (frontend)
were maintained independently with no contract test.

Catches bug family #11: status words had four owners, and the backend's
notification bodies said "Unknown" where every other surface says
"Not tested yet". The server owns the words (STATUS_LABELS) and ships them
through /api/config beside the event and metric vocabularies.
"""

from backend.state import CHART_VIEWS, EVENT_LABELS, METRIC_LABELS, STATUS_LABELS


def test_event_labels_is_complete():
    """EVENT_LABELS covers all notification event types."""
    expected = {
        "offline", "recovered", "recovered_offline", "recovered_degraded",
        "partially_recovered", "degraded", "degraded_tps", "recovered_tps",
        "degraded_ttft", "recovered_ttft", "provider_changed", "model_changed",
    }
    assert set(EVENT_LABELS.keys()) == expected


def test_metric_labels_is_complete():
    """METRIC_LABELS covers all metric keys used in critical_metrics + tooltips."""
    expected = {
        "tps", "ttft", "stall_count", "raw_p99_itl_ms", "raw_median_itl_ms",
        "raw_avg_itl_ms", "raw_max_itl_ms", "effective_median_itl_ms",
        "effective_avg_itl_ms", "effective_p99_itl_ms", "effective_itl_tail_ratio",
        "chunk_token_ratio", "chunk_token_max", "network_jitter_ms",
        "burst_arrival_pct", "burst_arrivals", "chunk_token_cv",
        "consistency_score", "speed_score", "reliability", "tpot_ms",
        "uptime", "completion_tokens", "token_count", "reasoning_tokens",
        "finish_reason", "hiccup_count", "total_latency_ms",
        "thinking_duration_ms", "shrinkage_factor", "frame_batch_pct",
        "stall_first_pct", "stall_last_pct", "stall_clusters", "stall_ratio",
        "request_id",
    }
    assert set(METRIC_LABELS.keys()) == expected


def test_event_labels_values_are_strings():
    """All label values are non-empty strings."""
    for key, val in EVENT_LABELS.items():
        assert isinstance(val, str) and val, f"EVENT_LABELS[{key}] is not a non-empty string"


def test_metric_labels_values_are_strings():
    """All label values are non-empty strings."""
    for key, val in METRIC_LABELS.items():
        assert isinstance(val, str) and val, f"METRIC_LABELS[{key}] is not a non-empty string"


def test_chart_views():
    """CHART_VIEWS has exactly the 4 chart view keys."""
    assert CHART_VIEWS == ("speed", "consistency", "scores", "health")


def test_status_labels_is_complete():
    """STATUS_LABELS covers exactly the statuses _status_projection can emit."""
    assert set(STATUS_LABELS.keys()) == {"online", "degraded", "error", "unknown"}
    assert STATUS_LABELS["error"] == "Offline"
    assert STATUS_LABELS["unknown"] == "Not tested yet"


def test_status_labels_values_are_strings():
    """All status words are non-empty strings."""
    for key, val in STATUS_LABELS.items():
        assert isinstance(val, str) and val, f"STATUS_LABELS[{key}] is not a non-empty string"


def test_notifications_py_uses_canonical_labels():
    """notifications.py imports from state.py, not defining its own."""
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[2] / "backend" / "notifications.py"
    text = src.read_text()
    assert "from backend.state import" in text
    assert "EVENT_LABELS" in text or "_EVENT_LABELS = EVENT_LABELS" in text
    assert "_METRIC_LABELS = METRIC_LABELS" in text or "METRIC_LABELS" in text
    assert "_EVENT_LABELS = {" not in text, "notifications.py should not define its own _EVENT_LABELS dict"


def test_notifications_does_not_define_status_words():
    """notifications.py aliases the shared map; a local dict is a second owner."""
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[2] / "backend" / "notifications.py"
    text = src.read_text()
    assert "_STATUS_LABELS = {" not in text, \
        "notifications.py should not define its own _STATUS_LABELS dict"
    assert "_STATUS_LABELS = STATUS_LABELS" in text
    assert "from backend.state import" in text


def test_status_transition_body_uses_the_shared_words():
    """A first-ever failure reads "Before: Not tested yet → Current: Offline"."""
    from backend.notifications import _build_notif_body
    for key, word in STATUS_LABELS.items():
        body = _build_notif_body(
            "offline", {"prev_status": key, "new_status": "error"}, [])
        assert body.startswith(f"Before: {word} → Current: Offline"), (key, body)
    first_failure = _build_notif_body(
        "offline", {"prev_status": "unknown", "new_status": "error"}, [])
    assert "Not tested yet" in first_failure
    assert "Unknown" not in first_failure


def test_status_labels_ship_through_api_config():
    """The frontend resolves status words from /api/config, not its own map."""
    from fastapi.testclient import TestClient

    from backend.main import app
    payload = TestClient(app).get("/api/config").json()
    assert payload["status_labels"] == STATUS_LABELS


def test_frontend_does_not_define_type_labels():
    """frontend notifications.js should not define _TYPE_LABELS dict."""
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[2] / "frontend" / "js" / "notifications.js"
    text = src.read_text()
    assert "const _TYPE_LABELS = {" not in text, \
        "frontend should not define _TYPE_LABELS (should use state.eventLabels from /api/config)"


def test_frontend_does_not_define_metric_labels():
    """frontend format.js should not define METRIC_LABELS dict."""
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[2] / "frontend" / "js" / "format.js"
    text = src.read_text()
    assert "const METRIC_LABELS = {" not in text, \
        "frontend should not define METRIC_LABELS (should use state.metricLabels from /api/config)"
