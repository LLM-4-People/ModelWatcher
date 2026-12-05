"""S1-6 same-database fold child: accepted-max history + 64 MiB cache + fold.

Seeded out of process by ``test_round32_s1_prevention.py``: 93 models x 704
worst-text history records plus one legal 20,000-row raw fold source in the
same file. Prints the VmHWM peak the child reaches while one fold
encode/verify runs, so the contract is the live state, not a split-database
under-count.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

FOLD_KEY = "P::foldlive"


def _vm(field: str) -> float:
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith(field + ":"):
                return int(line.split()[1]) / 1024
    raise RuntimeError(field)


def main() -> int:
    from backend import cold_db, coldstore, config, db
    from backend import state as st
    from backend.metrics import make_cache_entry

    path = Path(sys.argv[1])
    config.reload_config()
    db.init(path)
    try:
        history = {
            key: values
            for key, values in db.load_all_recent_history().items()
            if key.startswith("P::hist-")
        }
        st.model_cache.clear()
        for key, values in history.items():
            st.model_cache[key] = make_cache_entry(
                status="online", first_ts_epoch=values[0]["ts_epoch"],
                recent_history=values,
            )
        store = coldstore.cache()
        store.clear()
        pad = "x" * 2048
        for index in range(64):
            filler = [{"ts_epoch": float(j), "pad": pad + str(j)}
                      for j in range(500)]
            store.put(
                (coldstore.KIND_TEST_RESULT, f"J::f{index}", "benchmark",
                 0.0, 2, b"d" * 8, 1, 500, 20000, 0.0, 0.0, 0, 0, None),
                filler, 1024 * 1024)
        with db._ReadConn() as conn:
            columns = cold_db.cold_columns(conn)
            source = coldstore.ChunkRowSource(
                conn,
                "SELECT * FROM test_results WHERE model_key = ? "
                "ORDER BY ts_epoch ASC, id ASC",
                (FOLD_KEY,),
            )
            before = _vm("VmHWM")
            before_anon = _vm("RssAnon")
            peak = [before_anon]
            stop = threading.Event()

            def sample():
                while not stop.is_set():
                    peak[0] = max(peak[0], _vm("RssAnon"))
                    time.sleep(0.002)

            sampler = threading.Thread(target=sample, daemon=True)
            sampler.start()
            started = time.monotonic()
            try:
                chunk = coldstore.encode_verified(
                    source, FOLD_KEY, "benchmark", columns=columns,
                    codec="zlib", level=9, project=db._row_to_dict,
                )
            finally:
                stop.set()
                sampler.join(5)
            elapsed = time.monotonic() - started
        print("SAMEDB ", json.dumps({
            "history_records": sum(len(v) for v in history.values()),
            "history_models": len(history),
            "cache_mib": round(store.usage()[1] / 2**20, 1),
            "fold_rows": chunk["row_count"],
            "before_mib": round(before, 2),
            "peak_mib": round(_vm("VmHWM"), 2),
            "delta_mib": round(_vm("VmHWM") - before, 2),
            "anon_peak_mib": round(peak[0], 2),
            "elapsed_s": round(elapsed, 2),
        }))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
