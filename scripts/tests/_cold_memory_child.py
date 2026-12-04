"""Fresh-child probes for the cold fold and whole-window read peaks.

``test_coldstore_streaming.py`` runs this file as a subprocess so each measured
operation starts from a clean interpreter: a build mode seeds/folds a database
without ever being the measured child, and the fold/read modes print the
child's ``VmHWM`` after exactly one operation. Not a pytest module (the name
does not start with ``test_``).

Modes::

    build-fold DB ROWS NOMINAL
    fold DB
    build-read DB ROWS_PER_CHUNK
    read DB ROWS_PER_CHUNK
"""
from __future__ import annotations

import contextlib
import sys
from pathlib import Path

DAY = 86_400.0
MODEL = "Mem::model"
BASE = 1_699_920_000.0
DAY_START = float(int(BASE // DAY) * DAY)
TEXTVALS = {
    "model_key": MODEL,
    "provider": "P",
    "timestamp": "2023-11-14T22:13:20.250000+00:00",
    "test_type": "health",
    "request_id": "r" * 20,
    "finish_reason": "length",
    "error": "E" * 80,
    "error_trace": "T" * 230,
    "critical_metrics": '{"a":1}',
    "degraded_reason": "D" * 60,
}


def _hwm_kib() -> int:
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    raise RuntimeError("VmHWM is unavailable")


def _configure(rows: int) -> None:
    import backend.state as st

    st.c.cold_fold_max_rows = max(1, rows // 4)
    st.c.max_retries = 3
    st.c.cold_cache_mb = 64
    st.c.cold_codec = "zlib"
    st.c.cold_codec_level = 9
    st.c.raw_detail_window_seconds = 30 * DAY


def _columns(conn):
    return tuple(row[1] for row in conn.execute("PRAGMA table_info(test_results)"))


def _row(index: int, start: float, columns, rows: int) -> list:
    row = dict.fromkeys(columns)
    row["id"] = index + 1
    row["ts_epoch"] = start + index * (DAY / rows)
    row.update(TEXTVALS)
    row["available"] = 0
    row["success"] = 0
    row["degraded"] = 1
    row["retry_attempt"] = None if index % 4 == 0 else index % 4
    row["retry_total"] = 3
    row["retry_count"] = index % 4
    fixed = set(TEXTVALS) | {
        "id", "ts_epoch", "available", "success", "degraded",
        "retry_attempt", "retry_total", "retry_count",
    }
    for offset, column in enumerate(columns):
        if column not in fixed:
            row[column] = float(100 + (index + offset) % 900)
    return [row[column] for column in columns]


def _seed(db, columns, rows: int, start: float) -> None:
    sql = (
        f"INSERT INTO test_results ({','.join(columns)}) VALUES "
        f"({','.join('?' * len(columns))})"
    )
    for low in range(0, rows, 500):
        with db._write_lock:
            db._write_conn.executemany(
                sql,
                (_row(index, start, columns, rows)
                 for index in range(low, min(rows, low + 500))),
            )
            db._write_conn.commit()


def _fold(db, cold_db, start: float):
    group = {"model_key": MODEL, "test_type": "health",
             "period_start": start}
    with db._write_lock:
        outcome = cold_db._fold_group(
            db._write_conn, group, int(DAY), "zlib", 9, db._row_to_dict)
        db._write_conn.commit()
    return outcome


def _close(db) -> None:
    with contextlib.suppress(Exception):
        db.close()


def main(argv) -> int:
    mode = argv[1]
    path = Path(argv[2])
    if mode == "build-fold":
        rows, nominal = int(argv[3]), int(argv[4])
        import backend.state as st
        from backend import db

        st.c.cold_fold_max_rows = nominal
        st.c.max_retries = 3
        st.c.cold_cache_mb = 64
        st.c.cold_codec = "zlib"
        st.c.cold_codec_level = 9
        db.init(path)
        with db._ReadConn() as conn:
            columns = _columns(conn)
        _seed(db, columns, rows, DAY_START)
        _close(db)
        return 0
    if mode == "fold":
        import backend.main
        from backend import cold_db, db

        _configure(int(argv[3]))
        db.init(path)
        outcome = _fold(db, cold_db, DAY_START)
        print(f"fold {outcome} VICTIM_VMHWM {_hwm_kib()}", flush=True)
        _close(db)
        return 0
    if mode == "build-read":
        rows = int(argv[3])
        import backend.state as st
        from backend import cold_db, db

        st.c.cold_fold_max_rows = max(1, rows // 4)
        st.c.max_retries = 3
        st.c.cold_cache_mb = 64
        st.c.cold_codec = "zlib"
        st.c.cold_codec_level = 9
        db.init(path)
        with db._ReadConn() as conn:
            columns = _columns(conn)
        for day in range(2):
            start = DAY_START + day * DAY
            _seed(db, columns, rows, start)
            print(f"fold {day} {_fold(db, cold_db, start)}", flush=True)
        _close(db)
        return 0
    if mode == "read":
        rows = int(argv[3])
        import backend.main  # noqa: F401 - the deployed import graph
        from backend import db

        _configure(rows)
        db.init(path)
        since = DAY_START - 1
        until = DAY_START + 2 * DAY
        with db.chart_read(MODEL, since, until) as read:
            buckets = db.query_bucketed_history(
                MODEL, since, 3600, test_type="health", detail="card",
                view="health", until=until, read=read)
        print(
            f"buckets={len(buckets)} VICTIM_VMHWM {_hwm_kib()}", flush=True)
        _close(db)
        return 0
    raise SystemExit(f"unknown mode {mode!r}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
