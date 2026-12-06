"""Shared test isolation.

Every test runs against a temporary data directory and temporary config
copies, never the deployment's config/ or data/ directories. This keeps the
suite deterministic and prevents a test from opening (or writing to) the live
SQLite database.

Environment variables are set before any backend module is imported, because
backend.state computes DATA_DIR at import time.
"""
import os
import shutil
import sys
import tempfile
from collections import deque
from pathlib import Path

import pytest

# The shared rendered-frontend fixtures live in one module. Importing them here
# registers the fixture objects for every rendered suite; the test modules use
# the fixture names as parameters instead of importing them (which ruff would
# read as an unused/redefined name).
from _frontend_fixture import base_url, browser  # noqa: F401

REPO_ROOT = Path(__file__).resolve().parents[2]
_CONFIG_FILES = ("app", "models")


def _bootstrap_environment() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="mw-tests-"))
    os.environ["MW_DATA_DIR"] = str(tmp / "data")
    os.environ["MW_DISABLE_TESTS"] = "1"
    cfg_dir = tmp / "config"
    cfg_dir.mkdir()
    # Audits are optional and CI has no audits.yaml at all. A file containing
    # only `{}` keeps the loader inside the temp tree and audits disabled,
    # exactly like CI. Copying the tracked example would enable the synbad
    # suite, and leaving MW_AUDITS_YAML unset would read the deployment's live
    # config/audits.yaml. Tests that need audit config set it on `st.c`.
    audits_path = cfg_dir / "audits.yaml"
    audits_path.write_text("{}\n", encoding="utf-8")
    os.environ["MW_AUDITS_YAML"] = str(audits_path)
    for stem in _CONFIG_FILES:
        # Always the tracked template. A developer's or deployment's live
        # config/<stem>.yaml carries real endpoints, keys, and site settings;
        # copying it would make the suite depend on the machine it runs on.
        example = REPO_ROOT / "config" / f"{stem}.yaml.example"
        if not example.exists():  # pragma: no cover - repository invariant
            raise RuntimeError(f"missing config template for {stem}")
        target = cfg_dir / f"{stem}.yaml"
        shutil.copy(example, target)
        os.environ[f"MW_{stem.upper()}_YAML"] = str(target)
    return tmp


_TMP_ROOT = _bootstrap_environment()


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


# Rendered suites whose measured contracts are release-blocking. They skip only
# when Playwright/Chromium is genuinely absent in a developer run; in release
# mode a skip would let CI go green with the browser half unrun, so it becomes a
# failure instead. Modules that skip at collection time (`pytest.importorskip`)
# are caught by the collectreport hook; test-level skips by the makereport
# wrapper.
RELEASE_REQUIRED_RENDERED_MODULES = frozenset({
    "test_frontend_round29_s5_rendered",
    "test_frontend_round30_s4_rendered",
    "test_frontend_round31_s4_rendered",
    "test_frontend_round31_s5_rendered",
    "test_frontend_round32_s4",
    "test_frontend_round33_s4",
    "test_frontend_round34_s4",
    "test_frontend_round35_s4",
    "test_round32_s5_prevention",
    "test_round33_s5_prevention",
    "test_round34_s5_prevention",
    "test_round35_s5_prevention",
})

# Rendered modules that are deliberately developer-only and exempt from the
# release requirement above, each with the reviewed reason. A bare stem is not
# enough: the registry test refuses an exemption without a reason, and compares
# both registries with the modules on disk, so a stale entry or an unregistered
# new suite fails the suite rather than skipping green.
RELEASE_EXEMPT_RENDERED_MODULES: dict[str, str] = {}
_RENDERED_SKIP_HINT = (
    "rendered contract was skipped in release mode; install the dev "
    "requirements and run `python -m playwright install --with-deps chromium`"
)


def _release_rendered_skip(nodeid: str) -> bool:
    if os.environ.get("MW_RELEASE") != "1":
        return False
    return Path(nodeid.split("::", 1)[0]).stem in RELEASE_REQUIRED_RENDERED_MODULES


def pytest_collectreport(report):
    if report.skipped and _release_rendered_skip(report.nodeid):
        pytest.exit(f"{report.nodeid}: {_RENDERED_SKIP_HINT}", returncode=1)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    module = getattr(item, "module", None)
    if (os.environ.get("MW_RELEASE") == "1" and report.skipped
            and module is not None
            and module.__name__.rsplit(".", 1)[-1]
            in RELEASE_REQUIRED_RENDERED_MODULES):
        reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else report.longrepr
        report.outcome = "failed"
        report.longrepr = (
            f"{item.nodeid}: release mode requires this rendered module to run: "
            f"{reason}; {_RENDERED_SKIP_HINT}"
        )
    return report


# Process globals a startup/shutdown test mutates. `main._shutdown()` sets
# `_shutting_down` and the scheduler creates its task/event handles, so a test
# that ran either path left the next test reading a shutting-down process: the
# liveness route answered 503 and `run_test` broke before its first stream.
# The values are snapshotted before the test and restored after it, never reset
# before it, so a test that deliberately asserts shutdown behaviour still sees
# the state its own code produced.
_PROCESS_GLOBALS = (
    "_shutting_down",
    "_scheduler_task",
    "_config_watcher_task",
    "config_changed",
    "_wake_event",
)

_RUNNING_SETS = ("running_tests", "running_health", "running_audit", "running_probe")


def _restore_dict(saved: dict, target: dict) -> None:
    """Restore membership and per-entry content in place.

    The dict object and the surviving entries keep their identity, so modules
    that imported the object keep observing the same map; entries a test added
    are removed and every saved entry's content is put back.
    """
    target.clear()
    for key, entry in saved.items():
        restored = target.setdefault(key, {})
        restored.clear()
        restored.update(entry)


def _push_pools_unusable(holder) -> bool:
    """Whether a push pool holder cannot accept work from the next test.

    ``_PushPools.shutdown()`` is terminal, so a closed holder (or an absent
    one) must be replaced rather than reused. The holder is looked up lazily
    and the flag is read, not reset: there is no production reset API.
    """
    return holder is None or bool(getattr(holder, "_closed", True))


def _usable_push_pools(push_service, holder):
    """Return a usable holder, installing a fresh one when it is terminal."""
    if _push_pools_unusable(holder):
        holder = push_service._PushPools()
        push_service._push_pools = holder
    return holder


@pytest.fixture(autouse=True)
def loaded_config():
    """Every test starts from the runtime config a served process has.

    The app calls ``reload_config()`` before anything serves, but a test module
    run alone used to start with an empty ``c``: the first file to drive a
    route or the WebSocket endpoint failed on a missing attribute only because
    no sibling module had loaded config first. Loading it once here (and not
    resetting it between tests) makes a solo file run match the deployment
    without discarding a test's own config mutations.
    """
    from backend import state as st

    if not hasattr(st.c, "app_name"):
        from backend.config import reload_config

        reload_config()


@pytest.fixture(autouse=True)
def restore_shared_state():
    """Undo mutations of the process-global caches and scheduler handles.

    Snapshotted before the test and restored after it, never reset before it:
    a module/session fixture that deliberately seeds state is preserved, and a
    test that depends on a value its own setup produced still sees it. The
    fixture only removes state, so it cannot mask an order dependency between
    two tests inside one file - it makes the second test fail instead.

    Derived response caches (``metrics_cache``/``providers_cache``/
    ``model_info_response_cache``) are deliberately not reset here: they are
    memoised bodies whose warm copy some tests consume. ``model_cache`` entry
    content (scores/card buckets) is covered by the entry restore below.
    """
    from backend import models as models_mod
    from backend import state as st

    # The template-keyed log flood guard is another process-global cache. Its
    # window is seconds long, so a burst in one test would otherwise suppress
    # the first occurrence another test asserts on.
    st._flood_guard.reset()

    db = sys.modules.get("backend.db")
    routes = sys.modules.get("backend.routes")
    scheduler = sys.modules.get("backend.scheduler")
    push_service = sys.modules.get("backend.push_service")

    cache_obj = st.model_cache
    saved_cache = {key: dict(entry) for key, entry in cache_obj.items()}
    registry_obj = st.model_registry
    saved_registry = [dict(entry) for entry in registry_obj]
    index_obj = models_mod._registry_by_id
    saved_index = {key: dict(entry) for key, entry in index_obj.items()}
    archived_obj = st._archived_model_keys
    saved_archived = dict(archived_obj)
    running = {name: (getattr(st, name), set(getattr(st, name))) for name in _RUNNING_SETS}
    if db is not None:
        with db._archiving_lock:
            archiving_obj = db._archiving_keys
            saved_archiving = set(archiving_obj)
        deferred_obj = db._deferred_archives
        saved_deferred = dict(deferred_obj)
    else:
        archiving_obj = saved_archiving = None
        deferred_obj = saved_deferred = None
    if scheduler is not None:
        backoff_obj = scheduler._DISPATCH_BACKOFF
        saved_backoff = dict(backoff_obj)
    else:
        backoff_obj = saved_backoff = None
    saved_healthy = st._healthy_model_count
    saved_runs = (st.last_run_time, st.next_run_time)
    info_obj = st.model_info_cache
    saved_info = {key: dict(entry) for key, entry in info_obj.items()}
    rtt_obj = st.provider_rtt_history
    saved_rtt = {name: (samples, deque(samples)) for name, samples in rtt_obj.items()}
    filtered_obj = routes._filtered_metrics_cache if routes is not None else None
    saved_push_pools = None
    if push_service is not None:
        # Heal a holder a previous test's shutdown closed before this test
        # runs: only a test about shutdown should ever observe a terminal one.
        saved_push_pools = _usable_push_pools(
            push_service, getattr(push_service, "_push_pools", None))

    yield

    _restore_dict(saved_cache, cache_obj)
    st.model_cache = cache_obj

    # The registry is the one membership owner: a test that appends a probe
    # model (``test_db_integrity`` does) used to leak it into every later
    # module, so a test asserting registry counts without reloading became
    # order-dependent. Restore membership and each entry's content in place.
    registry_obj.clear()
    registry_obj.extend(dict(entry) for entry in saved_registry)
    st.model_registry = registry_obj

    # ``models._registry_by_id`` is the index derived from the registry, and
    # the provider lookup plus the declared-metadata authority read it, so
    # restoring the list alone left a test's fake key resolvable for every
    # later test. Restore the same dict object in place. It is snapshotted and
    # replayed faithfully rather than rebuilt from the list: the index is its
    # own state, and a rebuild would paper over a divergence instead of
    # restoring what the test found.
    index_obj.clear()
    index_obj.update({key: dict(entry) for key, entry in saved_index.items()})
    models_mod._registry_by_id = index_obj

    archived_obj.clear()
    archived_obj.update(saved_archived)
    st._archived_model_keys = archived_obj

    for name, (saved_obj, saved_values) in running.items():
        current = getattr(st, name)
        current.clear()
        current.update(saved_values)
        if current is not saved_obj:
            saved_obj.clear()
            saved_obj.update(saved_values)
        setattr(st, name, saved_obj)

    # A module imported during the test starts with empty globals: clearing to
    # the pre-test snapshot is the only state it can have inherited.
    db = sys.modules.get("backend.db") or db
    if db is not None:
        with db._archiving_lock:
            db._archiving_keys.clear()
            db._archiving_keys.update(saved_archiving or ())
            if archiving_obj is not None:
                db._archiving_keys = archiving_obj
        db._deferred_archives.clear()
        db._deferred_archives.update(saved_deferred or {})
        if deferred_obj is not None:
            db._deferred_archives = deferred_obj

    scheduler = sys.modules.get("backend.scheduler") or scheduler
    if scheduler is not None:
        scheduler._DISPATCH_BACKOFF.clear()
        scheduler._DISPATCH_BACKOFF.update(saved_backoff or {})
        if backoff_obj is not None:
            scheduler._DISPATCH_BACKOFF = backoff_obj

    st._healthy_model_count = saved_healthy
    st.last_run_time, st.next_run_time = saved_runs

    _restore_dict(saved_info, info_obj)
    st.model_info_cache = info_obj

    rtt_obj.clear()
    for name, (saved_samples, contents) in saved_rtt.items():
        saved_samples.clear()
        saved_samples.extend(contents)
        rtt_obj[name] = saved_samples
    st.provider_rtt_history = rtt_obj

    # A pure memo keyed by filter shape: a stale entry can outlive a direct
    # ``model_cache`` mutation that did not bump the cache version. Clearing
    # only forces a rebuild; it never touches the database.
    routes = sys.modules.get("backend.routes") or routes
    if routes is not None:
        routes._filtered_metrics_cache.clear()
        if filtered_obj is not None:
            routes._filtered_metrics_cache = filtered_obj

    # Push pools became terminal with the push hardening: main._shutdown()
    # closes the module-global holder, and the old accidental revival is gone.
    # Restore the pre-test holder, or replace it with a fresh one when the test
    # (or the holder it saved) left it closed/absent.
    push_service = sys.modules.get("backend.push_service") or push_service
    if push_service is not None:
        holder = saved_push_pools
        if _push_pools_unusable(holder):
            holder = push_service._PushPools()
        push_service._push_pools = holder


@pytest.fixture(autouse=True)
def isolate_process_globals():
    """Restore the process-wide startup/shutdown globals around every test."""
    from backend import state as st

    saved = {name: getattr(st, name) for name in _PROCESS_GLOBALS}
    yield
    for name, value in saved.items():
        setattr(st, name, value)


@pytest.fixture(autouse=True)
def reset_ws_manager():
    """Drop admission state and drain timers a test left on the process manager.

    A server-closed socket is released by a loop timer, so a test that drives
    the global manager through ``asyncio.run`` closes its loop while handles are
    still pending. Those handles and the charges they own would otherwise
    survive into the next test, whose loop never runs them, and hold a socket
    capability the next test never opened.
    """
    yield
    from backend import websocket as ws_mod

    mgr = ws_mod.ws_mgr
    for handle in mgr._drains.values():
        handle.cancel()
    mgr._drains.clear()
    mgr._closing.clear()
    mgr.connections.clear()
    mgr._prefs.clear()
    mgr._ips.clear()
    mgr._live_by_ip.clear()
    mgr._reserved_by_ip.clear()
    mgr._reservations = 0


@pytest.fixture
def fresh_db(tmp_path):
    """Initialize the global DB singleton on a throwaway file, then close it."""
    from backend import db

    db.close()
    db.init(tmp_path / "test.db")
    try:
        yield db
    finally:
        db.close()
