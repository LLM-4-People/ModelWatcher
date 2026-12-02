"""Round-11 transport prevention tests (auditor 2/8).

Each test names the defect it prevents:

* R2-1: ``get_metrics`` labelled a filtered body with a version read *after*
  the rebuild ``await``. A real ``db.record_result_async`` write that landed
  while the build was in flight bumped the version, so the body built from the
  previous generation was filed under the newer version and served (with a
  matching ETag, hence 304) until an unrelated invalidation. The generation
  must come from the publication that produced the data.
* R2-2: the filtered branch synthesized ``card_buckets`` from ``model_cache``
  for exactly the archived entries the canonical builder withholds, so a
  filtered body was not a projection of the canonical body. The route now
  copies the canonical entry unchanged.
* R2-3: ``docs/API.md`` claimed an over-long ``model`` key was the handler's
  400; the declared 256-character ``Query`` bound answers 422. The handler's
  own 400 is the explicitly empty key only.

The R2-1 case drives the real write path (``db.record_result_async``) and does
not replace any production function. The writer waits for the rebuild to
publish, so the body being filtered is provably the pre-write generation.
"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture
from fastapi.testclient import TestClient

import backend.db as db
import backend.routes as routes
import backend.state as st
from backend.main import app
from backend.metrics import make_cache_entry

PROV = "Round11P"
OTHER = "Round11Q"
TARGET = f"{PROV}::target"
ARCHIVED = f"{PROV}::archived"
LIVE = f"{PROV}::live"
SIBLING = f"{OTHER}::sibling"
API_DOC = Path(__file__).resolve().parents[2] / "docs" / "API.md"
IDENTITY = {"Accept-Encoding": "identity"}


def _record(ts: float, tps: float) -> dict:
    return {
        "ts_epoch": ts, "timestamp": datetime.fromtimestamp(ts, tz=UTC).isoformat(),
        "test_type": "benchmark", "available": True, "success": True,
        "tps": tps, "ttft_ms": 900.0, "raw_p99_itl_ms": 50.0,
        "chunk_token_ratio": 1.2, "stall_count": 0,
        "effective_itl_tail_ratio": 2.0, "consistency_score": 80.0,
        "speed_score": 70.0, "degraded": False,
    }


def _install(key: str, base: float, *, status: str = "online",
             records: int = 12) -> None:
    """Seed one cache entry with real recent history and a write sequence."""
    now = time.time()
    history = [_record(now - 9000 + i * 600, base + i) for i in range(records)]
    st.model_cache[key] = make_cache_entry(
        status=status, recent_history=history, last_test=history[-1],
        last_benchmark_epoch=history[-1]["ts_epoch"],
        first_ts_epoch=history[0]["ts_epoch"], _scores_version=1,
        uptime_pct=100.0, total_tests=records, total_success=records,
        # Present so a record write skips the durable-adoption await and
        # invalidates the metrics cache before yielding.
        _write_seq=0,
    )


class _SeededMetrics:
    """Replace the live caches with a deterministic fixture, then restore."""

    def __init__(self, archived: dict[str, str] | None = None) -> None:
        self.archived = archived or {}

    def __enter__(self):
        self.cache = dict(st.model_cache)
        self.archived_keys = dict(st._archived_model_keys)
        self.version = routes._filtered_metrics_version
        self.metrics_cache = dict(st.metrics_cache)
        st.model_cache.clear()
        st._archived_model_keys.clear()
        st._archived_model_keys.update(self.archived)
        routes._filtered_metrics_cache.clear()
        routes._filtered_metrics_version = -1
        st.metrics_cache.update({"data": None, "dirty": True,
                                 "version": self.metrics_cache.get("version", 0)})
        return self

    def __exit__(self, *exc_info):
        st.model_cache.clear()
        st.model_cache.update(self.cache)
        st._archived_model_keys.clear()
        st._archived_model_keys.update(self.archived_keys)
        routes._filtered_metrics_cache.clear()
        routes._filtered_metrics_version = self.version
        st.metrics_cache.clear()
        st.metrics_cache.update(self.metrics_cache)


# ── R2-2: a filtered body is a projection of the canonical body ─────────────


def _assert_filtered_is_projection(client: TestClient, parameter: str) -> None:
    canonical = client.get("/api/metrics?card_buckets=1", headers=IDENTITY).json()
    filtered = client.get(
        f"/api/metrics?{parameter}={PROV}&card_buckets=1", headers=IDENTITY
    ).json()
    for key, entry in filtered.items():
        if key == "providers":
            continue
        assert key in canonical, (parameter, key)
        assert entry == canonical[key], (
            f"{parameter}: {key} is not the canonical projection; "
            f"diff={sorted(set(entry) ^ set(canonical[key]))}"
        )
    assert set(filtered.get("providers", {})) <= set(canonical.get("providers", {}))


@pytest.mark.parametrize("parameter", ["providers", "detail_providers"])
def test_filtered_body_never_invents_card_buckets_for_an_archived_model(parameter):
    with _SeededMetrics({ARCHIVED: "auto"}):
        _install(ARCHIVED, 10.0, status="unknown")
        _install(LIVE, 20.0)
        _install(SIBLING, 30.0)

        client = TestClient(app)
        canonical = client.get("/api/metrics?card_buckets=1", headers=IDENTITY).json()
        assert "card_buckets" not in canonical[ARCHIVED], (
            "the canonical builder must withhold buckets for an archived model"
        )
        assert "card_buckets" in canonical[LIVE], (
            "the canonical owner still ships buckets for a live model"
        )

        filtered = client.get(
            f"/api/metrics?{parameter}={PROV}&card_buckets=1", headers=IDENTITY
        ).json()
        assert "card_buckets" not in filtered[ARCHIVED], (
            f"{parameter} handed the archived card sparkline data"
        )
        _assert_filtered_is_projection(client, parameter)


# ── R2-1: the filtered body carries the generation it was built from ────────


def test_filtered_body_cannot_be_pinned_under_a_newer_version(fresh_db):
    """A write during the rebuild must not leave a stale body labelled current.

    The writer waits until the rebuild has published (``dirty`` false), so the
    filtered data is provably the pre-write generation. It then runs the real
    ``db.record_result_async`` path, whose invalidation lands before the route
    resumes from ``asyncio.to_thread``. Pre-fix the route read the newer version
    and filed that old body under it; every later filtered poll hit it (304)
    while the canonical body already showed the write.
    """
    with _SeededMetrics():
        _install(TARGET, 19.0)
        _install(SIBLING, 30.0)

        async def scenario() -> tuple[httpx.Response, httpx.Response]:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                await client.get(f"/api/metrics?providers={PROV}&card_buckets=1",
                                 headers=IDENTITY)
                st.invalidate_metrics_cache()

                async def writer() -> None:
                    while not routes._metrics_rebuild_lock.locked():
                        await asyncio.sleep(0)
                    while st.metrics_cache.get("dirty", True):
                        await asyncio.sleep(0)
                    await db.record_result_async(
                        TARGET, _record(time.time(), 99.0), True, st.model_cache
                    )

                task = asyncio.create_task(writer())
                try:
                    await client.get(
                        f"/api/metrics?providers={PROV}&card_buckets=1",
                        headers=IDENTITY,
                    )
                    await task
                finally:
                    if not task.done():
                        task.cancel()
                # One more poll after the write: it must show the write. Pre-fix
                # the poisoned (V-labelled V+1) entry is served here.
                filtered = await client.get(
                    f"/api/metrics?providers={PROV}&card_buckets=1", headers=IDENTITY
                )
                canonical = await client.get(
                    "/api/metrics?card_buckets=1", headers=IDENTITY
                )
                return filtered, canonical

        filtered, canonical = asyncio.run(scenario())
        assert filtered.status_code == canonical.status_code == 200
        assert filtered.json()[TARGET]["last_test"]["tps"] == 99.0, (
            "the filtered poll served a body built for a previous generation"
        )
        assert filtered.json()[TARGET] == canonical.json()[TARGET]
        _assert_filtered_is_projection(TestClient(app), "providers")


# ── R2-3: the documented status for an over-long model key ──────────────────


@pytest.mark.parametrize("path", ["/api/metrics", "/api/audit", "/api/model-info"])
def test_over_long_model_key_is_documented_as_422(path):
    params = {"model": "x" * (st.MAX_MODEL_KEY_LEN + 1)}
    if path == "/api/metrics":
        params["type"] = "card"
    answer = TestClient(app).get(path, params=params)
    assert answer.status_code == 422, (path, answer.status_code, answer.text)
    assert answer.json()["error"].startswith("Invalid model:")

    text = API_DOC.read_text(encoding="utf-8")
    heading = f"### GET {path}"
    start = text.index(heading) + len(heading)
    match = re.search(r"\n#{1,3} ", text[start:])
    section = text[start:start + match.start()] if match else text[start:]
    # The 400 claim block includes its nested cause bullets; a documented
    # length cause there must be produced by a handler check, not the bound.
    block: list[str] = []
    inside = False
    for line in section.splitlines():
        if line.startswith("- `400`"):
            inside = True
        elif line.startswith(("- `", "**")):
            inside = False
        if inside:
            block.append(line)
    claim = " ".join(block)
    assert "400" in claim, f"{path} has no 400 claim block"
    assert not re.search(r"`Invalid model`[^.]*longer than", claim), (
        f"{path} documents an over-long model key as the handler's 400; "
        f"the declared Query bound answers 422"
    )
    assert "422" in section
