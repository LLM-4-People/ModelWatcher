"""Readiness counts live models, never archived ones.

``/health`` is provider-dependent readiness: 200 only while the scheduler is
alive, models exist, and at least one model is reachable. An archived model is
a retained historical record - ``stats._status_projection()`` serves it as
``status: "unknown"`` - yet the cache keeps its last known status so a restore
returns to it. The readiness counter therefore has to exclude archived
membership itself instead of trusting the cached status.

Pre-fix, an archived model with a cached ``online`` status satisfied readiness:
a successful benchmark, ``db.archive_models({key}, "manual")``, and ``/health``
still answered 200 while zero live models existed - at runtime, after the same
restart sequence ``main._startup`` performs, and through the YAML
``archived: true`` reload path (which publishes the same map).

Every archive-map writer refreshes the counter through
``state.publish_archived_models()``/``state.unpublish_archived_model()``, so a
membership change cannot leave readiness describing the previous map. The one
exception is the durable writer ``db.set_archived()``: it runs on the db-owned
write executor, where recomputing the counter would race the event loop's
``model_cache`` iteration, so the loop-side owner publishes after it commits -
the config reload re-reads the full map and the auto-archive revive removes the
single key (both exercised below).
"""
from __future__ import annotations

import ast
import asyncio
import re
import time
from pathlib import Path

from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture
from _record_fixture import benchmark_record as _record

import backend.config as config
import backend.db as db
import backend.routes as routes
import backend.scheduler as sch
import backend.state as st
from backend.metrics import make_cache_entry

BACKEND = Path(__file__).resolve().parents[2] / "backend"


def _registry(key: str) -> dict:
    provider, model_id = key.split("::", 1)
    return {"id": key, "provider": provider, "model_id": model_id, "name": model_id}


def _readiness() -> int:
    """The status code /health answers right now."""
    return routes.health_check().status_code


def _seed_online_model(monkeypatch, key: str = "P::m") -> str:
    """One reachable model: a successful benchmark persisted through the writer."""
    monkeypatch.setattr(st, "model_registry", [_registry(key)])
    monkeypatch.setattr(st, "scheduler_running", True)
    st.model_cache[key] = make_cache_entry()
    asyncio.run(db.record_result_async(key, _record(time.time()), True, st.model_cache))

    assert st.model_cache[key]["status"] == "online"
    assert st._healthy_model_count == 1
    assert _readiness() == 200
    return key


def test_archiving_the_only_online_model_makes_health_unready(fresh_db, monkeypatch):
    """The confirmed defect: readiness followed the cached status, not the map."""
    key = _seed_online_model(monkeypatch)

    assert asyncio.run(db.archive_models({key}, "manual")) == {key}

    assert st._archived_model_keys == {key: "manual"}
    # The cache keeps the last known state (a restore returns to it); readiness
    # excludes the key instead of overwriting that state.
    assert st.model_cache[key]["status"] == "online"
    assert st._healthy_model_count == 0
    assert _readiness() == 503


def test_unarchiving_restores_readiness_through_the_reload_publish(fresh_db, monkeypatch):
    """The reload path's replace-publish is what makes a restored key live again."""
    key = _seed_online_model(monkeypatch)
    assert asyncio.run(db.archive_models({key}, "manual")) == {key}
    assert _readiness() == 503

    # The durable write runs on the db-owned executor; apply_db_changes then
    # republishes the whole durable map on the event loop.
    assert db.set_archived({key}, False) is True
    st.publish_archived_models(db.load_all_archived(), replace=True)

    assert st._archived_model_keys == {}
    assert st.model_cache[key]["status"] == "online"
    assert st._healthy_model_count == 1
    assert _readiness() == 200


def test_yaml_archive_directive_makes_health_unready(fresh_db, monkeypatch):
    """The reload reconciliation's replace-publish is the YAML ``archived: true`` path."""
    key = _seed_online_model(monkeypatch)
    entries = [{**_registry(key), "archived": True}]
    monkeypatch.setattr(st, "model_registry", entries)
    monkeypatch.setattr(config, "model_registry", entries)
    monkeypatch.setattr(config, "models_cfg", {"providers": []})

    asyncio.run(config._apply_registry_sync(db))

    assert db.load_all_archived() == {key: "manual"}
    assert st._archived_model_keys == {key: "manual"}
    assert st.model_cache[key]["status"] == "online"
    assert st._healthy_model_count == 0
    assert _readiness() == 503


def test_archived_online_model_is_unready_after_a_startup_replay(
    fresh_db, monkeypatch, tmp_path,
):
    """A restart seeds status=online for the archived row; readiness stays 503."""
    key = _seed_online_model(monkeypatch)
    assert asyncio.run(db.archive_models({key}, "manual")) == {key}
    assert _readiness() == 503

    # Reopen the store and rebuild the cache in the order main._startup uses:
    # apply_db_changes publishes the archive map, the bulk loaders seed the
    # entries, and the counter is refreshed after startup auto-archive.
    st.model_cache.clear()
    db.close()
    db.init(tmp_path / "test.db")
    last_benchmark = db.load_all_last_benchmark_results()
    states = db.get_all_model_states()
    st.publish_archived_models(db.load_all_archived(), replace=True)

    row = last_benchmark.get(key)
    state = states.get(key, {})
    st.model_cache[key] = make_cache_entry(
        status=state.get("status", "unknown") if row else "unknown",
        last_test=row,
        last_benchmark_epoch=row.get("ts_epoch") if row else None,
        degraded_since=state.get("degraded_since"),
        first_ts_epoch=state.get("first_ts_epoch"),
        total_tests=state.get("total_tests", 0),
        total_success=state.get("total_success", 0),
        _write_seq=int(state.get("write_seq") or 0),
    )
    st.update_healthy_model_count()

    assert st.model_cache[key]["status"] == "online", "the replay seeded a live status"
    # That status alone is what the counter used to count: the archived
    # membership is the only reason this replay is not readiness-green.
    live_by_status = sum(
        1 for entry in st.model_cache.values()
        if entry.get("status") in ("online", "degraded")
    )
    assert live_by_status == 1
    assert st._healthy_model_count == 0
    assert _readiness() == 503


def test_auto_archive_batch_then_dormant_recheck_restores_readiness(
    fresh_db, monkeypatch,
):
    """The auto publish site and the revive pop both keep readiness truthful."""
    key = _seed_online_model(monkeypatch)
    monkeypatch.setattr(st.c, "auto_archive_recheck_interval", 600, raising=False)

    assert asyncio.run(db.archive_models({key}, "auto")) == {key}
    assert st._archived_model_keys == {key: "auto"}
    assert st.model_cache[key]["status"] == "online"
    assert st._healthy_model_count == 0
    assert _readiness() == 503

    # The dormant-recheck revive is the only restore that pops one key; it must
    # publish that removal or readiness would keep counting the restored model.
    assert asyncio.run(sch._revive_archived_model(key)) is True

    assert key not in st._archived_model_keys
    assert db.load_all_archived() == {}
    assert st.model_cache[key]["status"] == "online"
    assert st._healthy_model_count == 1
    assert _readiness() == 200


def test_apply_auto_archive_publishes_membership_and_the_counter(fresh_db, monkeypatch):
    """The scheduler's batch publish keeps the counter equal to the live map.

    ``apply_auto_archive`` only archives ``error``-status models, so this path
    cannot by itself turn readiness green; what it must not do is leave the
    counter describing a map that no longer matches (the readiness symptom of a
    missing refresh appears on the next restart, covered above).
    """
    offline, online = "P::offline", "P::online"
    monkeypatch.setattr(st, "model_registry", [_registry(offline), _registry(online)])
    monkeypatch.setattr(st, "scheduler_running", True)
    monkeypatch.setattr(st.c, "auto_archive_enabled", True, raising=False)
    monkeypatch.setattr(st.c, "auto_archive_offline_duration", 1, raising=False)
    now = time.time()
    st.model_cache[offline] = make_cache_entry(
        status="error", degraded_since=now - 10_000,
    )
    st.model_cache[online] = make_cache_entry(status="online")
    st.update_healthy_model_count()
    assert _readiness() == 200

    asyncio.run(sch.apply_auto_archive())

    assert st._archived_model_keys == {offline: "auto"}
    assert db.load_all_archived() == {offline: "auto"}
    expected = sum(
        1 for key, entry in st.model_cache.items()
        if key not in st._archived_model_keys
        and entry.get("status") in ("online", "degraded")
    )
    assert expected == 1
    assert st._healthy_model_count == expected
    assert _readiness() == 200


_ARCHIVE_MUTATION = re.compile(
    r"_archived_model_keys\s*\.\s*(?:clear|update|pop|setdefault)\s*\("
    r"|_archived_model_keys\s*\[[^\[\]\n]*\]\s*="
    r"|del\s+(?:st\.)?_archived_model_keys"
)


def test_no_backend_module_mutates_the_archive_map_directly():
    """One publish path: a raw mutation would skip the readiness refresh.

    ``state.py`` owns the two helpers; every other backend module must go
    through them. This is the prevention coverage for the confirmed defect
    (five raw writers, none refreshing the counter) and fails on a sixth.
    """
    offenders = []
    for path in sorted(BACKEND.glob("*.py")):
        if path.name == "state.py":
            continue
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), 1,
        ):
            if _ARCHIVE_MUTATION.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert offenders == [], (
        "archive membership must be published through "
        "state.publish_archived_models/unpublish_archived_model:\n"
        + "\n".join(offenders)
    )


def _set_archived_references(path: Path) -> list[int]:
    """Lines where one module loads or calls ``set_archived``.

    AST-based so the function definition in ``db.py`` and prose in comments or
    docstrings do not count, while both a direct call and the
    ``db.run_write(db.set_archived, ...)`` callable reference do. The name is
    matched exactly, so ``prune_trailing_failures_and_set_archived`` and
    ``_set_archived_locked`` are different symbols.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    lines = []
    for node in ast.walk(tree):
        is_attr = isinstance(node, ast.Attribute) and node.attr == "set_archived"
        is_name = (
            isinstance(node, ast.Name)
            and node.id == "set_archived"
            and isinstance(node.ctx, ast.Load)
        )
        if is_attr or is_name:
            lines.append(node.lineno)
    return sorted(set(lines))


def test_set_archived_callers_are_the_reviewed_loop_side_publishers():
    """The durable writer does not publish; its loop-side callers must.

    ``db.set_archived()`` runs on the db-owned write executor, where recomputing
    ``_healthy_model_count`` would race the event loop's ``model_cache``
    iteration, so publishing is the loop-side caller's job. A new caller that
    archives a fresh key without calling ``state.publish_archived_models()``/
    ``unpublish_archived_model()`` would silently leave ``/health`` green.
    This list is therefore the review gate: add a module here only together
    with its publish call (and the readiness test that proves it).
    """
    callers = {
        path.name: lines
        for path in sorted(BACKEND.glob("*.py"))
        if (lines := _set_archived_references(path))
    }
    assert set(callers) == {"config.py", "scheduler.py"}, (
        "db.set_archived has an unreviewed caller; every loop-side caller must "
        "publish archive membership after it commits "
        f"(state.publish_archived_models/unpublish_archived_model): {callers}"
    )
