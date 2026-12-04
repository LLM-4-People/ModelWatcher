"""Fresh-child RSS measurements for ``test_history_budget_rss``.

A separate module on purpose: importing pytest or the test module before the
loader runs fragments the heap and inflated the measured per-record delta by
~7 MiB (2,940 vs 2,833 B/record at the 93 x 720 worst shape). This child is the
production import graph plus the loader, matching the real startup.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path


def _vm(field: str) -> float:
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith(field + ":"):
                return int(line.split()[1]) / 1024
    raise RuntimeError(f"{field} is unavailable")


def _deep_bytes(history: dict) -> int:
    """CPython object sizes of the retained map (deterministic, no RSS noise)."""
    total = sys.getsizeof(history)
    for rows in history.values():
        total += sys.getsizeof(rows)
        for record in rows:
            total += sys.getsizeof(record)
            total += sum(sys.getsizeof(value)
                         for value in record.values() if value is not None)
    return total


def _load_with_anon_peak(model_keys=None) -> tuple[dict, float]:
    """Load the history while sampling anonymous RSS (excludes file pages)."""
    from backend import db

    before = _vm("RssAnon")
    peak = [before]
    stop = threading.Event()

    def sample() -> None:
        while not stop.is_set():
            peak[0] = max(peak[0], _vm("RssAnon"))
            time.sleep(0.002)

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    try:
        history = db.load_all_recent_history(model_keys=model_keys)
    finally:
        stop.set()
        sampler.join(5)
    return history, peak[0] - before


def child_main(argv: list[str]) -> int:
    from backend import config, db
    from backend import state as st

    mode, path = argv[1], Path(argv[2])
    config.reload_config()
    db.init(path)
    try:
        before = _vm("VmRSS")
        loaded = 0
        extra = {}
        if mode == "load":
            history, anon_delta = _load_with_anon_peak()
            loaded = sum(len(value) for value in history.values())
            extra = {
                "keys": len(history),
                "deep_bytes_per_record": _deep_bytes(history) / max(loaded, 1),
                "anon_peak_delta_mib": anon_delta,
                "anon_peak_bytes_per_record": anon_delta * 2**20 / max(loaded, 1),
            }
        elif mode == "scope":
            keys = set(json.loads(Path(argv[3]).read_text()))
            history, anon_delta = _load_with_anon_peak(model_keys=keys)
            loaded = sum(len(value) for value in history.values())
            extra = {
                "keys": len(history),
                "served_keys": len(keys),
                "deep_bytes_per_record": _deep_bytes(history) / max(loaded, 1),
                "anon_peak_delta_mib": anon_delta,
                "anon_peak_bytes_per_record": anon_delta * 2**20 / max(loaded, 1),
            }
        elif mode == "chart":
            import backend.main  # noqa: F401 - the deployed import graph
            from backend import stats
            from backend.metrics import make_cache_entry

            model = argv[3]
            st.c.cold_cache_mb = 64
            state = db.get_all_model_states().get(model) or {}
            st.model_cache[model] = make_cache_entry(
                status="online", first_ts_epoch=state.get("first_ts_epoch"),
                recent_history=[])
            before_peak = _vm("VmHWM")
            result = stats.build_chart_response(
                model, state["first_ts_epoch"], 400, "modal", "health")
            if isinstance(result, tuple):
                result, status = result
            else:
                status = 200
            extra = {
                "chart_delta_mib": _vm("VmHWM") - before_peak,
                "chart_buckets": len(result.get("buckets", [])),
                "chart_status": status,
            }
        elif mode != "baseline":
            raise SystemExit(f"unknown mode {mode!r}")
        measurement = {
            "before_mib": before,
            "after_mib": _vm("VmRSS"),
            "peak_mib": _vm("VmHWM"),
            "loaded": loaded,
            **extra,
        }
        print(f"HISTORY_RSS {json.dumps(measurement)}", flush=True)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(child_main(sys.argv))
