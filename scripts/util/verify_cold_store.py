#!/usr/bin/env python3
"""Inspect the lossless cold tier without writing anything.

``test_results`` keeps the recent raw window; older rows are folded into one
compressed chunk per ``(model_key, test_type, period)``. This tool is the
operator's read-only view of that tier:

* ``--dry-run`` asks the database which periods are due for folding and, for
  each one, selects its raw rows, encodes them exactly as the fold would
  (config codec and level), decodes the payload, and compares every field of
  every row. A period the store refuses is printed as one ``FAIL`` line naming
  the group and cause while the other periods are still checked; any failure
  exits 1. Nothing is written and no temp table is created.
* ``--audit`` walks the stored chunks: verifies each payload digest, decodes
  it, and re-derives ``row_count``/``min_ts``/``max_ts``/``min_id``/``max_id``/
  ``max_success_ts`` from the decoded rows and the stored columns, printing a
  per-model census and a summary. Any mismatch exits non-zero. A database with
  no ``cold_chunks`` table (a backup from before the cold tier) exits **3**
  with a clear message: there is nothing to verify, which is not a failure and
  must stay distinguishable from exit 1 (a damaged chunk).

Both modes open the database read-only (``mode=ro``), so pointing this at a
running instance's file cannot modify it. The writer's ``-wal`` is read
normally; the file is never checkpointed.

Usage:
    python3 scripts/util/verify_cold_store.py --dry-run [--db PATH]
    python3 scripts/util/verify_cold_store.py --audit [--db PATH]

``--db`` defaults to the configured data directory and database name
(``MW_DATA_DIR`` / ``MW_DB_NAME``), resolved through ``backend.state``.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import backend.cold_db as cold_db
import backend.coldstore as coldstore
import backend.db as db
import backend.state as st
from backend.config import reload_config
from backend.security import single_line


def _fail(message: str) -> int:
    print(f"verify_cold_store: {message}", file=sys.stderr)
    return 1


# Distinct from 1 (a verification failure) so a scheduled check can tell "this
# database has no cold tier" from "the cold tier is damaged".
_NO_COLD_TIER = 3


def _open_read_only(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _columns(conn) -> tuple:
    """Every stored ``test_results`` column, read from this copy itself."""
    return tuple(row[1] for row in conn.execute("PRAGMA table_info(test_results)"))


def _due_groups(conn, window: int, period: int) -> list:
    """The periods ``fold_cold_once`` would take, without its batch bound."""
    window_start = time.time() - window
    return conn.execute(
        f"""
        SELECT model_key, test_type, {cold_db._SQL_PERIOD} AS period_start,
               COUNT(*) AS raw_rows
        FROM test_results
        WHERE ts_epoch < ?
        GROUP BY model_key, test_type, period_start
        HAVING period_start + ? <= ?
        ORDER BY period_start ASC, model_key ASC, test_type ASC
        """,
        (period, period, window_start, period, window_start),
    ).fetchall()


def _dry_run(conn, window: int, period: int, codec: str, level: int) -> int:
    """Encode every due period and verify it, reporting refusals per group.

    A group the store refuses (a value orjson cannot represent, a non-finite
    metric, an unusable literal timestamp, a round-trip mismatch) is the exact
    case this preflight exists to surface, so it must be a named failure and
    the remaining groups must still be checked. Each refusal is one bounded
    line; the exit status is 1 when any group failed.
    """
    groups = _due_groups(conn, window, period)
    total_rows = total_bytes = failures = 0
    for group in groups:
        start = float(group["period_start"])
        sql = (
            "SELECT * FROM test_results WHERE model_key = ? AND test_type = ? "
            "AND ts_epoch >= ? AND ts_epoch < ? ORDER BY ts_epoch ASC, id ASC"
        )
        params = (group["model_key"], group["test_type"], start, start + period)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM test_results WHERE model_key = ? "
                "AND test_type = ? AND ts_epoch >= ? AND ts_epoch < ?", params,
            ).fetchone()[0]
            if not count:
                continue
            # Same admission rule as the fold, before encoding: a group the
            # live row cap refuses forever is a FAIL here, not verified=ok.
            cold_db.assert_count_fits(
                count, group["model_key"], group["test_type"], start)
            # A re-openable cursor, never a fetchall(): encode_verified reads it
            # once to build the payload and verifies against a second cursor.
            source = coldstore.ChunkRowSource(conn, sql, params)
            chunk = coldstore.encode_verified(
                source, group["model_key"], group["test_type"],
                columns=_columns(conn), codec=codec, level=level,
                project=db._row_to_dict,
            )
        except coldstore.ColdStoreError as exc:
            failures += 1
            print(single_line(
                f"  FAIL {group['model_key']} {group['test_type']} "
                f"period={start:.0f}: {exc}"))
            continue
        total_rows += count
        total_bytes += chunk["payload_len"]
        print(single_line(
            f"  {group['model_key']} {group['test_type']} "
            f"period={start:.0f} rows={count} "
            f"bytes={chunk['payload_len']} "
            f"b/row={chunk['payload_len'] / count:.1f} "
            f"sha256={chunk['payload_sha256'].hex()[:16]} "
            f"verified=ok"
        ))
    print(
        f"dry-run: {len(groups)} period(s), {total_rows} row(s), "
        f"{total_bytes} payload byte(s), "
        f"{total_bytes / total_rows if total_rows else 0:.1f} B/row, "
        f"{failures} failure(s); nothing written"
    )
    return 1 if failures else 0


def _audit(conn) -> int:
    try:
        # Iterate the cursor: each payload row is released after its decode,
        # so the audit's RSS stays bounded by one chunk instead of the whole
        # store. ``decode_chunk_iter`` runs no statement on this connection,
        # so the cursor stays valid across the loop.
        chunks = conn.execute(
            "SELECT * FROM cold_chunks ORDER BY model_key, test_type, period_start"
        )
    except sqlite3.OperationalError as e:
        if "no such table: cold_chunks" not in str(e):
            raise
        # A backup taken before the cold tier was introduced (schema < v40).
        # That is not a failure: there is nothing to verify. Say so with a
        # status a scheduled check can distinguish from a damaged chunk.
        print("audit: database has no cold tier (cold_chunks is absent); "
              "nothing to verify")
        return _NO_COLD_TIER
    census = defaultdict(lambda: {"chunks": 0, "rows": 0, "bytes": 0})
    columns = _columns(conn)
    failures = 0
    for chunk in chunks:
        period = coldstore.period_label(chunk["period_start"])
        # Stored identity fields are external data. Every line that prints one
        # goes through the shared single-line rule, so a newline or ESC in a
        # restored/imported key cannot forge an audit summary or drive the
        # operator's terminal.
        label = single_line(
            f"{chunk['model_key']} {chunk['test_type']}",
            st.MAX_MODEL_KEY_LEN * 2 + 1)
        row_count = 0
        try:
            # Stream the decode: the iterator re-derives every metadata claim
            # and refuses a mismatch with the field and both values, so the
            # audit never materialises a whole chunk to compare it again.
            for _row in coldstore.decode_chunk_iter(chunk, columns):
                row_count += 1
        except coldstore.ColdStoreError as e:
            print(single_line(f"  FAIL {label} period={period}: {e}"))
            failures += 1
            continue
        if chunk["payload_len"] != len(chunk["payload"]):
            print(single_line(
                f"  FAIL {label} period={period}: "
                "payload_len disagrees with payload"))
            failures += 1
        # The census key is the sanitized spelling: a BLOB/None key would
        # otherwise raise on sorted() against a text key, and a newline would
        # split the census line.
        census_key = single_line(
            str(chunk["model_key"]), st.MAX_MODEL_KEY_LEN)
        entry = census[census_key]
        entry["chunks"] += 1
        entry["rows"] += row_count
        entry["bytes"] += chunk["payload_len"]
    total = {"chunks": 0, "rows": 0, "bytes": 0}
    for model_key in sorted(census):
        entry = census[model_key]
        for key in total:
            total[key] += entry[key]
        print(single_line(
            f"  {model_key}: {entry['chunks']} chunk(s), {entry['rows']} row(s), "
            f"{entry['bytes']} byte(s), "
            f"{entry['bytes'] / entry['rows'] if entry['rows'] else 0:.1f} B/row"))
    print(
        f"audit: {total['chunks']} chunk(s), {total['rows']} row(s), "
        f"{total['bytes']} payload byte(s), "
        f"{total['bytes'] / total['rows'] if total['rows'] else 0:.1f} B/row, "
        f"{failures} failure(s)"
    )
    return 1 if failures else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify the lossless cold tier (read-only).")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true",
                      help="encode and verify due raw periods without writing")
    mode.add_argument("--audit", action="store_true",
                      help="decode and verify every stored chunk")
    parser.add_argument("--db", type=Path, default=None,
                        help="database path (default: the configured data dir)")
    args = parser.parse_args(argv)

    path = args.db or db.SQLITE_PATH
    if not path.is_file():
        return _fail(f"database not found: {path}")

    reload_config()
    window = st.c.raw_detail_window_seconds
    if window is None:
        print("cold storage is disabled (metrics.raw_detail_window_seconds: null)")
        return 0
    conn = _open_read_only(path)
    try:
        if args.dry_run:
            return _dry_run(conn, int(window), int(st.c.cold_chunk_period_seconds),
                            st.c.cold_codec, int(st.c.cold_codec_level))
        return _audit(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
