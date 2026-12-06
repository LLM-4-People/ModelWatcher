"""Fresh-child fold/chart/adopt guard for the round-35 S1 capacity owner.

The production import graph, the served layout, and one production fold pass
(optionally concurrent with the 250,000-row chart owner and a 20,000-row
hot-add adoption). VmHWM is read exactly as the container contract and the
chart owner do. The adopt mode measures the legal state-less hot-add: it
publishes the retained model through ``config._publish_added_models`` and
awaits the exact repair, so the peak includes the production adoption path.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path


def _vm(field: str) -> float:
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith(field + ":"):
                return int(line.split()[1]) / 1024
    raise RuntimeError(f"{field} is unavailable")


CHART = "P::bigchart"
FOLD = "P::slotcold"
ADOPT = "P::adoptcold"


def _served_keys(conn) -> set[str]:
    keys = {row[0] for row in conn.execute(
        "SELECT DISTINCT model_key FROM test_results")}
    keys.update(row[0] for row in conn.execute(
        "SELECT DISTINCT model_key FROM cold_chunks"))
    keys.discard(None)
    keys.discard(ADOPT)
    keys.update((CHART, FOLD))
    return keys


async def main() -> None:
    path = Path(sys.argv[1])
    mode = sys.argv[2]
    from backend import coldstore, config, db, routes, stats
    from backend import state as st
    from backend.metrics import make_cache_entry

    config.reload_config()
    db.init(path)
    with db._ReadConn() as conn:
        served = _served_keys(conn)
    history = db.load_all_recent_history(model_keys=served)
    served_before = len(history)
    st.model_cache.clear()
    for key, rows in history.items():
        st.model_cache[key] = make_cache_entry(
            status="online",
            first_ts_epoch=rows[0]["ts_epoch"] if rows else None,
            recent_history=rows,
        )
    with db._ReadConn() as conn:
        chart_start = conn.execute(
            "SELECT MIN(period_start) FROM cold_chunks WHERE model_key = ?",
            (CHART,)).fetchone()[0]
    st.model_cache.setdefault(CHART, make_cache_entry(
        status="online", first_ts_epoch=chart_start, recent_history=[]))
    st.model_cache.setdefault(FOLD, make_cache_entry(
        status="online", first_ts_epoch=chart_start, recent_history=[]))
    # The decoded-chunk cache is part of the priced container state; a real
    # deployment can hold all of it, so the same-database guard measures the
    # legal worst case rather than an empty cache. Fill it after the history
    # load, matching the project's other same-database measurement child.
    store = coldstore.cache()
    store.clear()
    pad = "x" * 2048
    for index in range(64):
        store.put(
            (coldstore.KIND_TEST_RESULT, f"J::f{index}", "benchmark", 0.0, 2,
             b"d" * 8, 1, 500, 20000, 0.0, 0.0, 0, 0, None),
            [{"ts_epoch": float(j), "pad": pad + str(j)} for j in range(500)],
            1024 * 1024)
    cache_before = list(store.usage())
    since = chart_start - 3 * 86_400.0
    outcome: dict = {}

    async def fold() -> None:
        selection = await asyncio.to_thread(db.select_cold_fold_groups)
        # The selection is a read transient; measure the encode/verify arena
        # from the state the writer transaction inherits.
        fold_before = _vm("VmHWM")
        result, cancelled = await db.run_write(
            db.fold_cold_groups, selection)
        outcome["fold"] = result
        outcome["fold_cancelled"] = cancelled
        outcome["fold_delta_hwm_mib"] = round(_vm("VmHWM") - fold_before, 2)

    async def chart() -> None:
        response = await routes._run_window_read(
            stats.build_chart_response, CHART, since, 400, "modal",
            "health", "speed")
        outcome["chart"] = response.status_code

    async def adopt() -> None:
        await config._publish_added_models([ADOPT])
        # The state-less path starts one exact repair after the synchronous
        # adoption. Await it so the guard's peak is the retained steady state,
        # not the pre-repair snapshot (the repair streams the 20k chunk again).
        task = db._adoption_repairs.get(ADOPT)
        if task is not None:
            await task
        entry = st.model_cache.get(ADOPT) or {}
        outcome["adopt"] = {
            "ok": ADOPT in st.model_cache,
            "total_tests": entry.get("total_tests"),
            "total_success": entry.get("total_success"),
            "write_seq": entry.get("_write_seq"),
            "pending_repair": entry.get("_adoption_repair_pending"),
            "repair_failed": entry.get("_adoption_repair_failed"),
        }

    before = _vm("VmHWM")
    before_anon = _vm("RssAnon")
    if mode == "fold":
        await fold()
    elif mode == "chart":
        await chart()
    elif mode == "both":
        await asyncio.gather(fold(), chart())
    elif mode == "fold-chart-adopt":
        await asyncio.gather(fold(), chart(), adopt())
    elif mode == "adopt":
        await adopt()
    else:
        raise SystemExit(f"unknown mode {mode!r}")
    print("FOLDGUARD " + json.dumps({
        "mode": mode,
        "served": len(served),
        "served_before": served_before,
        "served_after": len(st.model_cache),
        "history_records": sum(len(rows) for rows in history.values()),
        "before_hwm_mib": round(before, 2),
        "peak_hwm_mib": round(_vm("VmHWM"), 2),
        "delta_hwm_mib": round(_vm("VmHWM") - before, 2),
        "peak_anon_mib": round(_vm("RssAnon"), 2),
        "delta_anon_mib": round(_vm("RssAnon") - before_anon, 2),
        "cache_before": cache_before,
        "cache_after": list(store.usage()),
        **outcome,
    }))
    await routes.shutdown_model_reads()
    db.close()


asyncio.run(main())
