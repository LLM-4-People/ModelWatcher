"""Round 29 S3-2: the push per-source subscription cap and its address bucket.

The global ``notifications.push.max_total`` cap used to be the only bound, so
one unauthenticated source could fill it and make every later new subscriber
receive 503 for the retention window. These tests pin the second bound:
``max_per_source`` admits at most that many NEW endpoints per source, the
source key is the same ``ip_bucket`` the rate limiter uses (IPv4 per address,
IPv6 per /64), re-subscribes stay admitted, and the global cap keeps its
existing behaviour once many distinct sources fill it.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
from pathlib import Path

import pytest
import yaml
from starlette.requests import Request

import backend.http_utils as http_utils
import backend.push_routes as push_routes
from backend import config_validation
from backend.config import reload_config
from backend.db_push import all_push_subs
from backend.ipbucket import ip_bucket
from backend.schemas import PushKeys, PushSubscribeBody, PushUnsubscribeBody

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "config" / "app.yaml.example"

AUTH = base64.urlsafe_b64encode(b"0123456789abcdef").decode().rstrip("=")
# The route validates p256dh as an uncompressed P-256 point (65 bytes). This is
# the standard P-256 generator point, so every test can share one valid key.
P256DH = base64.urlsafe_b64encode(bytes.fromhex(
    "04"
    "6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296"
    "4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5"
)).decode().rstrip("=")

SOURCE_A = "203.0.113.7"
SOURCE_B = "198.51.100.9"
SOURCE_IPV6_A = "2001:db8:29:2::1"
SOURCE_IPV6_A_PEER = "2001:db8:29:2::beef"
SOURCE_IPV6_B = "2001:db8:29:3::1"


def _request(ip: str, path: str = "/api/push/subscribe") -> Request:
    return Request({
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": [],
        "query_string": b"",
        "client": (ip, 1234),
    })


def _body(endpoint: str, client_id: str) -> PushSubscribeBody:
    return PushSubscribeBody(
        endpoint=endpoint,
        keys=PushKeys(p256dh=P256DH, auth=AUTH),
        client_id=client_id,
        prefs=None,
    )


def _subscribe(ip: str, endpoint: str, client_id: str):
    return asyncio.run(push_routes.handle_push_subscribe(
        _request(ip), _body(endpoint, client_id)))


def _unsubscribe(ip: str, endpoint: str):
    return asyncio.run(push_routes.handle_push_unsubscribe(
        _request(ip, "/api/push/subscribe"), PushUnsubscribeBody(endpoint=endpoint)))


def _endpoint(tag: str, index: int) -> str:
    return f"https://fcm.googleapis.com/fcm/send/{tag}-{index}"


@pytest.fixture
def source_caps(fresh_db, monkeypatch):
    """Two-row source cap, roomy global cap, isolated limiter state."""
    reload_config()
    monkeypatch.setattr(push_routes, "push_available", True)
    monkeypatch.setattr(push_routes, "_subscribe_times", {})
    monkeypatch.setattr(push_routes, "_unsubscribe_times", {})
    monkeypatch.setattr(push_routes, "_prefs_update_times", {})
    monkeypatch.setattr(push_routes.c, "notif_push_max_per_source", 2, raising=False)
    monkeypatch.setattr(push_routes.c, "notif_push_max_total", 100)
    monkeypatch.setattr(push_routes.c, "notif_push_max_per_client", 5)
    monkeypatch.setattr(push_routes.c, "notif_push_retention_days", 30)
    monkeypatch.setattr(push_routes.c, "notif_rate_limit_subscribe", 1000)
    monkeypatch.setattr(push_routes.c, "notif_rate_limit_prefs", 1000)
    return fresh_db


def _stored_endpoints() -> set[str]:
    return {row["endpoint"] for row in all_push_subs()}


# ── One canonical address bucket ───────────────────────────────────────────


@pytest.mark.parametrize(("host", "expected"), [
    ("203.0.113.9", "v4:203.0.113.9"),
    ("203.0.113.10", "v4:203.0.113.10"),
    ("2001:db8:1:2::1", "v6:2001:db8:1:2::/64"),
    ("2001:db8:1:2:ffff:ffff:ffff:ffff", "v6:2001:db8:1:2::/64"),
    ("2001:db8:1:3::1", "v6:2001:db8:1:3::/64"),
    ("::ffff:203.0.113.9", "v4:203.0.113.9"),
    ("not-an-address", "raw:not-an-address"),
    ("", "raw:"),
])
def test_ip_bucket_is_per_address_for_v4_and_per_64_for_v6(host, expected):
    assert ip_bucket(host) == expected


def test_rate_limiter_shares_one_bucket_across_an_ipv6_64():
    """Rotating the interface identifier must not recharge a per-IP limit."""
    buckets: dict[str, list[float]] = {}
    assert http_utils.check_rate_limit(buckets, SOURCE_IPV6_A, 60, 1) is None
    limited = http_utils.check_rate_limit(buckets, SOURCE_IPV6_A_PEER, 60, 1)
    assert limited is not None and limited.status_code == 429
    assert list(buckets) == ["v6:2001:db8:29:2::/64"]


def test_rate_limiter_keeps_ipv4_addresses_separate():
    buckets: dict[str, list[float]] = {}
    assert http_utils.check_rate_limit(buckets, "203.0.113.1", 60, 1) is None
    assert http_utils.check_rate_limit(buckets, "203.0.113.2", 60, 1) is None
    assert len(buckets) == 2


# ── The per-source cap ─────────────────────────────────────────────────────


def test_source_at_its_cap_is_refused_without_a_row_and_another_source_works(source_caps):
    first, second, third = (_endpoint("cap-a", i) for i in range(3))

    for index, endpoint in enumerate((first, second)):
        response = _subscribe(SOURCE_A, endpoint, f"c_a{index}")
        assert response.status_code == 200, response.body

    refused = _subscribe(SOURCE_A, third, "c_a2")
    assert refused.status_code == 429, refused.body
    assert json.loads(refused.body) == {"error": "Push subscription limit reached for this network"}
    assert _stored_endpoints() == {first, second}, "the refused source stored a row"
    assert third not in _stored_endpoints()

    other = _endpoint("cap-b", 0)
    accepted = _subscribe(SOURCE_B, other, "c_b0")
    assert accepted.status_code == 200, accepted.body
    assert _stored_endpoints() == {first, second, other}
    # The source at its cap never evicted the other source's row.
    assert first in _stored_endpoints() and second in _stored_endpoints()


def test_ipv6_addresses_in_one_64_share_the_source_cap(source_caps):
    endpoints = [_endpoint("v6", i) for i in range(3)]
    assert _subscribe(SOURCE_IPV6_A, endpoints[0], "c_v60").status_code == 200
    assert _subscribe(SOURCE_IPV6_A_PEER, endpoints[1], "c_v61").status_code == 200

    refused = _subscribe(SOURCE_IPV6_A_PEER, endpoints[2], "c_v62")
    assert refused.status_code == 429, refused.body
    assert endpoints[2] not in _stored_endpoints()

    outside = _endpoint("v6-other", 0)
    assert _subscribe(SOURCE_IPV6_B, outside, "c_v6b").status_code == 200


def test_resubscribe_at_the_source_cap_is_accepted_in_place(source_caps):
    first, second = _endpoint("resub", 0), _endpoint("resub", 1)
    assert _subscribe(SOURCE_A, first, "c_a0").status_code == 200
    assert _subscribe(SOURCE_A, second, "c_a1").status_code == 200
    before = len(_stored_endpoints())

    response = _subscribe(SOURCE_A, first, "c_a0")
    assert response.status_code == 200, response.body
    assert len(_stored_endpoints()) == before, "a re-subscribe duplicated a row"


def test_unsubscribing_frees_the_source_slot(source_caps):
    first, second, third = (_endpoint("free", i) for i in range(3))
    assert _subscribe(SOURCE_A, first, "c_f0").status_code == 200
    assert _subscribe(SOURCE_A, second, "c_f1").status_code == 200
    assert _subscribe(SOURCE_A, third, "c_f2").status_code == 429

    assert _unsubscribe(SOURCE_B, first).status_code == 200
    assert _subscribe(SOURCE_A, third, "c_f2").status_code == 200
    assert _stored_endpoints() == {second, third}


# ── The global cap keeps its published behaviour ───────────────────────────


def test_refused_source_does_not_consume_a_global_slot(source_caps, monkeypatch):
    """The 429 must be decided before the INSERT, leaving room for others."""
    monkeypatch.setattr(push_routes.c, "notif_push_max_per_source", 1)
    monkeypatch.setattr(push_routes.c, "notif_push_max_total", 2)
    first, second, other = (_endpoint("slot", i) for i in range(3))

    assert _subscribe(SOURCE_A, first, "c_s0").status_code == 200
    assert _subscribe(SOURCE_A, second, "c_s1").status_code == 429
    assert _stored_endpoints() == {first}
    assert _subscribe(SOURCE_B, other, "c_s2").status_code == 200
    assert _stored_endpoints() == {first, other}


def test_per_client_trim_releases_the_trimmed_rows_source_slot(source_caps, monkeypatch):
    """The per-client trim and the source counter must move together."""
    monkeypatch.setattr(push_routes.c, "notif_push_max_per_client", 1)
    endpoints = [_endpoint("trim", i) for i in range(3)]

    for index, endpoint in enumerate(endpoints):
        response = _subscribe(SOURCE_A, endpoint, "c_trim")
        assert response.status_code == 200, (index, response.body)

    assert _stored_endpoints() == {endpoints[2]}, "only the newest row should remain"


def test_global_max_total_still_refuses_after_many_distinct_sources(source_caps, monkeypatch):
    monkeypatch.setattr(push_routes.c, "notif_push_max_total", 3)
    endpoints = [_endpoint("global", i) for i in range(5)]

    assert _subscribe("203.0.113.20", endpoints[0], "c_g0").status_code == 200
    assert _subscribe("203.0.113.20", endpoints[1], "c_g1").status_code == 200
    assert _subscribe("203.0.113.21", endpoints[2], "c_g2").status_code == 200
    before = _stored_endpoints()
    assert len(before) == 3

    refused = _subscribe("203.0.113.22", endpoints[3], "c_g3")
    assert refused.status_code == 503, refused.body
    assert json.loads(refused.body) == {"error": "Push subscription limit reached"}
    assert _stored_endpoints() == before, "a full table admitted a new row"

    # An existing endpoint is still admitted and updated at the global cap.
    assert _subscribe("203.0.113.20", endpoints[0], "c_g0").status_code == 200
    assert _stored_endpoints() == before


# ── Config validation and the example document ─────────────────────────────


def _example_config() -> dict:
    return yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))


def test_example_config_declares_the_source_cap_and_validates():
    cfg = _example_config()
    assert cfg["notifications"]["push"]["max_per_source"] == 3
    config_validation.validate_app_config(cfg)


def test_reload_config_maps_the_source_cap_onto_c():
    """The setting is only configurable if the loader publishes it on ``c``."""
    reload_config()
    assert push_routes.c.notif_push_max_per_source == \
        _example_config()["notifications"]["push"]["max_per_source"]


@pytest.mark.parametrize("value", [1, 3, 50])
def test_max_per_source_accepts_positive_ints(value):
    cfg = _example_config()
    cfg["notifications"]["push"]["max_per_source"] = value
    config_validation.validate_app_config(cfg)


@pytest.mark.parametrize("value", [0, -1, True, False, "3", 1.5, None, 10**400])
def test_max_per_source_rejects_every_other_spelling(value):
    cfg = _example_config()
    cfg["notifications"]["push"]["max_per_source"] = value
    with pytest.raises(ValueError, match=r"notifications\.push\.max_per_source"):
        config_validation.validate_app_config(cfg)


def test_max_per_source_is_required():
    cfg = _example_config()
    cfg = copy.deepcopy(cfg)
    del cfg["notifications"]["push"]["max_per_source"]
    with pytest.raises(ValueError, match=r"notifications\.push\.max_per_source"):
        config_validation.validate_app_config(cfg)
