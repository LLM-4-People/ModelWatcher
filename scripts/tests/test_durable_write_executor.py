"""Every durable write runs on the db-owned single-thread executor.

``backend.db.run_write`` is the one owner of "a durable write runs here": it
submits to ``_write_executor`` (created by ``db.init()``, retired by
``db.close()``), shields the future, drains after cancellation, and returns
``(result, cancelled)``. Result writes always used it; the remaining writers
(audit/probe rows, retention purges, push subscriptions, registry/archive
config sync, model and provider metadata, trends, storage maintenance) used
``asyncio.to_thread`` on the loop's default executor, the same pool as
chart/history builders - a read burst there queued a commit behind 15-20 s of
unrelated work.

The suite pins the split three ways:

* an AST rule derives the durable writers from the persistence modules and
  fails when any of them is called from a coroutine outside ``run_write``, or
  passed to ``asyncio.to_thread``;
* every remaining ``asyncio.to_thread`` target must be on an explicit,
  justified read/CPU/network allowlist, so a new default-executor call cannot
  slip in unclassified;
* two runtime proofs drive the production call sites (the scheduler's audit
  handler and the push subscribe route) and assert the write went through
  ``run_write``.

Pre-fix (``818ce2a``) both proofs fail: neither call site ever reaches
``run_write``, and its audit insert / push upsert is submitted to the loop's
default executor instead.
"""
from __future__ import annotations

import ast
import asyncio
import base64
from pathlib import Path
from typing import ClassVar

import pytest

from backend import db, db_probe

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"

# A function whose own body starts a write transaction, or composes one, is a
# durable writer. These are the transaction primitives every writer in
# ``db*.py`` funnels through.
_TRANSACTION_MARKERS = {"_write_transaction", "_execute_write"}
# Writes that mutate the store without starting a transaction of their own.
# Public, sync, and never on the loop's default executor. (``db.commit`` is
# deliberately absent: it has no backend caller, and the unclassified-target
# rule below already refuses it on ``asyncio.to_thread``.)
_EXTRA_DURABLE_WRITERS = {
    "maintain_storage": "delegates to storage.maintain_storage (ANALYZE/VACUUM/WAL)",
}
# ``init`` opens the store and creates the executor; ``close`` retires it.
# They own the executor's lifetime, so they run on the default executor and
# are the only durable-looking calls allowed to do so.
_EXECUTOR_LIFECYCLE = {"init", "close"}


def _functions(path: Path):
    return [
        node for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _to_thread_targets(path: Path) -> list[tuple[int, str]]:
    """Every ``asyncio.to_thread(...)`` first argument in ``path``."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr == "to_thread"
                and isinstance(func.value, ast.Name) and func.value.id == "asyncio"):
            found.append((node.lineno, ast.unparse(node.args[0])))
    return found


def _durable_writers() -> set[str]:
    """Public sync writers derived from the persistence modules themselves.

    Deriving the set (instead of listing today's call sites) is what keeps the
    rule honest: a new writer added to ``db*.py`` is durable the moment its
    body starts a transaction, so a ``to_thread`` call to it fails this suite
    without anyone re-recording an allowlist.
    """
    modules = sorted(BACKEND.glob("db*.py"))
    writes = {name: False for path in modules for name in (f.name for f in _functions(path))}
    for path in modules:
        for fn in _functions(path):
            if any(_call_name(inner.func) in _TRANSACTION_MARKERS
                   for inner in ast.walk(fn) if isinstance(inner, ast.Call)):
                writes[fn.name] = True
    # Compose transitively: a function that calls a writer writes.
    changed = True
    while changed:
        changed = False
        for path in modules:
            for fn in _functions(path):
                if writes.get(fn.name):
                    continue
                if any(isinstance(inner, ast.Call) and writes.get(_call_name(inner.func))
                       for inner in ast.walk(fn)):
                    writes[fn.name] = True
                    changed = True
    sync_writers = {
        fn.name
        for path in modules
        for fn in _functions(path)
        if isinstance(fn, ast.FunctionDef)
        and not fn.name.startswith("_")
        and writes.get(fn.name)
    }
    return (sync_writers | set(_EXTRA_DURABLE_WRITERS)) - _EXECUTOR_LIFECYCLE


# Every ``asyncio.to_thread`` target that is not a durable write, with the one
# reason it is allowed to stay on the loop's default executor. A new call fails
# until it is classified here or moved to ``db.run_write``.
_DEFAULT_EXECUTOR_ALLOWLIST = {
    "db.init": "opens the store and creates the write executor it would need",
    "db.close": "closes the store and retires the write executor",
    "_outbound_addresses": "blocking DNS resolution for favicon fetches",
    "_process_raster": "Pillow decode/downscale of a provider icon (CPU)",
    "prune_orphan_favicons": "filesystem unlink of orphaned icon files",
    "gzip.compress": "CPU: pre-compresses a cached response body",
    "webpush": "blocking HTTPS delivery of one push message (network)",
    "_read_adoption_snapshot": "one indexed state read + its recent-history window, adopted before a write",
    "get_providers_grouped": "reads + serialisation of the provider registry",
    "builder": (
        "the chart/history builder get_metrics selected for this request "
        "(reads + aggregation; the page-less whole-window form is admitted by "
        "routes._run_window_read, the page-budgeted form runs directly)"
    ),
    "_build_under_heavy_operation": (
        "the admitted whole-window builder wrapped by the shared "
        "heavy-chunk-operation owner (one chart/page/fold transient at a time)"
    ),
    "select_cold_fold_groups": (
        "read: the fold's due-group scan, deliberately outside the single-thread "
        "write executor so result writes stay admitted while it runs"
    ),
    "_build_metrics_body": "reads + serialisation of the metrics body",
    "db.get_all_model_states": "read: model_state rows at startup",
    "db.get_providers_batch": "read: provider rows",
    "db.get_resume_attempt": "read: interrupted retry state",
    "db.load_all_archived": "read: archived-by map",
    "db.load_all_last_benchmark_results": "read: latest benchmark per model",
    "db.load_all_last_health_results": "read: latest health per model",
    "db.load_all_last_results": "read: latest result per model",
    "db.load_all_last_successful_benchmarks": "read: latest successful benchmark per model",
    "db.load_all_last_successful_health_results": "read: latest successful health per model",
    "db.load_all_model_info": "read: model metadata rows",
    "db.load_all_recent_history": "read: recent history windows",
    "db.load_recent_history_for_model": "read: one model's recent-history window (hot refill)",
    "db.providers_needing_fetch": "read: providers past the metadata TTL",
    "db.refresh_audit_projection": "read + in-memory projection of the newest audit",
    "db.refresh_probe_projection": "read + in-memory projection of the newest probe",
    "db_probe.get_audit_history": "read: audit history summaries",
    "db_probe.get_latest_audit_results": "read: newest audit per model",
    "db_probe.get_latest_probe_results": "read: newest probe per model",
    "db_probe.get_probe_history": "read: probe history",
    "db_push.get_push_authority": "read: the auth-proven subscription for a client",
    "db_push.get_push_sub_on_write": "read on the write connection (visibility, not effect)",
    "_db.max_cold_chunk_row_count": "read: largest stored cold chunk row count for the reload guard",
    "backend.db_push.all_push_subs": "read: every subscription for startup maintenance",
}


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _is_run_write_argument(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    current = node
    while current in parents:
        current = parents[current]
        if isinstance(current, ast.Call) and _call_name(current.func) == "run_write":
            return True
    return False


def test_default_executor_calls_are_classified():
    """A new ``asyncio.to_thread`` call fails until it is justified here."""
    unknown = [
        f"{path.relative_to(ROOT)}:{lineno} {target}"
        for path in sorted(BACKEND.glob("*.py"))
        for lineno, target in _to_thread_targets(path)
        if target not in _DEFAULT_EXECUTOR_ALLOWLIST
    ]
    assert not unknown, (
        "unclassified asyncio.to_thread call(s) - a durable write belongs on "
        "db.run_write(), a read/CPU/network call needs a line in "
        "_DEFAULT_EXECUTOR_ALLOWLIST:\n" + "\n".join(unknown)
    )


def test_every_allowlist_entry_is_still_used():
    """A stale reason sends the next reader to a call that no longer exists."""
    used = {
        target
        for path in sorted(BACKEND.glob("*.py"))
        for _lineno, target in _to_thread_targets(path)
    }
    stale = sorted(set(_DEFAULT_EXECUTOR_ALLOWLIST) - used)
    assert not stale, f"stale default-executor allowlist entries: {stale}"


def test_no_durable_writer_runs_on_the_default_executor():
    """A durable writer must never be the target of ``asyncio.to_thread``."""
    writers = _durable_writers()
    offenders = [
        f"{path.relative_to(ROOT)}:{lineno} {target}"
        for path in sorted(BACKEND.glob("*.py"))
        for lineno, target in _to_thread_targets(path)
        if target in writers or target.rsplit(".", 1)[-1] in writers
    ]
    assert not offenders, "\n".join(offenders)


def _body_nodes(fn: ast.AST):
    """Nodes in a function's own body, never inside a nested def/lambda.

    A nested helper is a separate function node; its writer calls are checked
    only when the graph reaches it (or it is handed to ``run_write``), exactly
    like any other helper. Walking through it here made ``_write`` inside
    ``_persist_record`` look reachable even though it is only passed to
    ``run_write``.
    """
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(node))


def _calls_in(fn: ast.AST) -> set[str]:
    return {
        _call_name(node.func)
        for node in _body_nodes(fn)
        if isinstance(node, ast.Call)
    }


def _reachable_from_async(tree: ast.AST) -> set[ast.AST]:
    """Every function reachable from an async entry point through calls.

    A coroutine may hand work to a synchronous helper (the config watcher's
    ``reload_config`` -> ``_refresh_cached_analysis`` chain). The helper is not
    async, so the direct-call rule never saw the durable write inside it, and a
    blocking ``persist_trends`` there ran on the event loop. This closure walks
    module-local calls by name from every ``async def`` through synchronous
    helpers, so the same rule applies at the point the write actually happens.
    """
    functions: dict[str, list[ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.setdefault(node.name, []).append(node)
    roots = [node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)]
    reachable: set[ast.AST] = set(roots)
    pending = list(roots)
    while pending:
        current = pending.pop()
        for name in _calls_in(current):
            for target in functions.get(name, ()):
                if target not in reachable:
                    reachable.add(target)
                    pending.append(target)
    return reachable


def test_async_callers_reach_a_durable_writer_only_through_run_write():
    """No coroutine - or synchronous helper it calls - blocks on a writer."""
    writers = _durable_writers()
    offenders: list[str] = []
    for path in sorted(BACKEND.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = _parents(tree)
        for owner in _reachable_from_async(tree):
            for node in _body_nodes(owner):
                if not isinstance(node, ast.Call) or _call_name(node.func) not in writers:
                    continue
                if _is_run_write_argument(node, parents):
                    continue
                offenders.append(
                    f"{path.relative_to(ROOT)}:{node.lineno} {_call_name(node.func)}() "
                    f"reachable from async {owner.name}"
                )
    assert not offenders, "\n".join(offenders)


# The writers ``818ce2a`` still sent through ``asyncio.to_thread``. Routing each
# through ``run_write`` is the migration this suite locks in.
_MIGRATED_WRITERS = {
    "batch_sync_registry",
    "delete_old_audit_results",
    "delete_old_probe_results",
    "delete_old_results",
    "delete_push_sub",
    "delete_push_subs_by_client",
    "delete_removed_entries",
    "delete_stale_push_subs",
    "insert_audit_result",
    "insert_probe_result",
    "maintain_storage",
    "persist_trends",
    "reconcile_model_state",
    "set_archived",
    "update_all_push_sub_prefs_by_client",
    "update_model_info",
    "update_push_sub_prefs",
    "upsert_provider",
    "upsert_push_sub_bounded",
}


def test_every_migrated_writer_is_routed_through_run_write():
    routed: set[str] = set()
    for path in sorted(BACKEND.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or _call_name(node.func) != "run_write":
                continue
            if node.args:
                routed.add(_call_name(node.args[0]))
    assert routed >= _MIGRATED_WRITERS, sorted(_MIGRATED_WRITERS - routed)


def test_the_proof_targets_are_durable_writers():
    assert {"insert_audit_result", "upsert_push_sub_bounded"} <= _durable_writers()


# ── Runtime proofs ──────────────────────────────────────────────────────────


class _RecordingExecutor:
    """Stand-in for ``db._write_executor`` that records what it is given.

    Patching the executor (not ``run_write``) is what makes the proofs fail for
    the right reason on ``818ce2a``: the call sites still exist and still write,
    they are simply submitted to the loop's default executor instead.
    """

    def __init__(self):
        import concurrent.futures
        self.seen: list[str] = []
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    def submit(self, fn, /, *args, **kwargs):
        target = getattr(fn, "func", fn)
        self.seen.append(getattr(target, "__name__", repr(target)))
        return self._pool.submit(fn, *args, **kwargs)

    def shutdown(self, *args, **kwargs):
        self._pool.shutdown(*args, **kwargs)


@pytest.fixture
def write_executor():
    """Replace the db-owned executor with a recorder for the duration of a test."""
    real, recorder = db._write_executor, _RecordingExecutor()
    db._write_executor = recorder
    try:
        yield recorder
    finally:
        # Restore before ``fresh_db`` closes: close() retires whatever is
        # installed, and leaving the recorder there would retire the wrong one.
        db._write_executor = real
        recorder.shutdown(wait=True)


def test_the_scheduler_audit_insert_runs_on_the_db_executor(fresh_db, write_executor,
                                                            monkeypatch):
    """The production audit handler persists its row on the db-owned executor."""
    from backend import audit, scheduler
    from backend import state as st

    async def fake_audit(model_key):
        return {"ts_epoch": 0.0, "passed": 1, "total": 1, "pass_rate": 100.0,
                "success": True, "duration_ms": 4, "suites": []}

    monkeypatch.setattr(audit, "run_audit_test", fake_audit)
    model_key = "TestProvider::executor-audit"
    st.model_cache[model_key] = {"last_audit_epoch": None, "last_audit_result": None}
    try:
        asyncio.run(scheduler._run_audit_managed(model_key))
    finally:
        st.model_cache.pop(model_key, None)

    assert "insert_audit_result" in write_executor.seen, write_executor.seen
    # The write really happened, so the assertion above is about the executor
    # and not about a swallowed failure.
    assert len(db_probe.get_audit_history(model_key, 10)) == 1


def _valid_push_keys() -> tuple[str, str]:
    """A real P-256 point and a 16-byte auth secret, canonical base64url."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    public = ec.derive_private_key(1, ec.SECP256R1()).public_key()
    p256dh = public.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    encode = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")  # noqa: E731
    return encode(p256dh), encode(bytes(range(16)))


class _FakeRequest:
    """Only ``client.host`` and ``headers`` are read by the push routes."""

    class client:  # mimics the Starlette attribute shape
        host = "127.0.0.1"

    headers: ClassVar[dict] = {"host": "testserver"}


def test_the_push_subscribe_route_writes_on_the_db_executor(fresh_db, write_executor):
    """The production subscribe handler persists on the db-owned executor."""
    from backend import db_push, push_routes
    from backend.config import reload_config
    from backend.schemas import PushSubscribeBody

    reload_config()
    p256dh, auth = _valid_push_keys()
    body = PushSubscribeBody(
        endpoint="https://fcm.googleapis.com/wp/executor-proof",
        keys={"p256dh": p256dh, "auth": auth},
        client_id="c_0badf00d",
        prefs={"enabled": True},
    )

    response = asyncio.run(push_routes.handle_push_subscribe(_FakeRequest(), body))

    assert response.status_code == 200
    assert "upsert_push_sub_bounded" in write_executor.seen, write_executor.seen
    assert db_push.get_push_sub_on_write("https://fcm.googleapis.com/wp/executor-proof")
