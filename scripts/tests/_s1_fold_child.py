"""S1 fold probe child: one legal 20k-row encode_verified transient."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def _vm(field: str) -> float:
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith(field + ":"):
                return int(line.split()[1]) / 1024
    raise RuntimeError(field)


def main() -> int:
    from test_history_budget_rss import _worst_record

    from backend import cold_db, coldstore, config, db

    path = Path(sys.argv[1])
    rows = int(sys.argv[2]) if len(sys.argv) > 2 else 20000
    config.reload_config()
    db.init(path)
    key = "P::fold-child"
    now = time.time()
    start = float(int((now - 40 * 86400) // 86400) * 86400)
    try:
        with db._write_lock, db._write_transaction():
            for index in range(rows):
                record = _worst_record(index, 0, rows, now)
                record["model_key"] = key
                record["ts_epoch"] = start + index * 4
                db.insert_result(key, db._normalized_record(record))
        db.commit()
        with db._ReadConn() as conn:
            columns = cold_db.cold_columns(conn)
            source = coldstore.ChunkRowSource(
                conn, "SELECT * FROM test_results WHERE model_key = ? "
                      "ORDER BY ts_epoch ASC, id ASC", (key,))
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
            try:
                coldstore.encode_verified(
                    source, key, "benchmark", columns=columns, codec="zlib",
                    level=9, project=db._row_to_dict)
            finally:
                stop.set()
                sampler.join(5)
        print("FOLD ", json.dumps({
            "rows": rows,
            "delta_mib": round(_vm("VmHWM") - before, 2),
            "anon_delta_mib": round(peak[0] - before_anon, 2),
        }))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
