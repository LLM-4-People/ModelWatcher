"""Streaming decode/verification and the cold-tier memory bounds.

Round 29's F1/F2 held two full representations live: ``_fold_group`` fetched
every raw row and ``encode_verified`` kept the whole decoded list beside them,
while a whole-window read kept the previous chunk's decoded list bound across
the next chunk's decode. These tests pin the fixes structurally and with a
smaller fresh-child peak:

* ``_fill_cold_rows`` consumes one streaming decoder at a time, inserts row by
  row, and never pulls a cached full list on a whole-window read;
* ``encode_verified`` releases the raw batch after encoding and verifies
  against a re-opened server-side cursor, with no list-form decode;
* retention/prune select a TEXT/BLOB geometry and quarantine it instead of
  letting SQLite's type ordering hide it (F3);
* ``--audit`` single-lines every stored identity field (F5);
* a validator-legal fold and a two-chunk whole-window read stay under fixed
  fresh-child ceilings, with an availability skip so the test cannot OOM CI.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

import _cold_helpers as h
import pytest

from backend import cold_db, coldstore, db
from backend import state as st
from backend.config import reload_config

DAY = 86_400.0
KEY = "Stream::model"
REPO_ROOT = Path(__file__).resolve().parents[2]
CHILD = Path(__file__).with_name("_cold_memory_child.py")


def _mem_available_kib() -> int:
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1])
    except OSError:
        return 0
    return 0


_MEM_AVAILABLE_KIB = _mem_available_kib()
memory_test = pytest.mark.skipif(
    os.environ.get("MW_SKIP_COLD_MEMORY") or _MEM_AVAILABLE_KIB < 1_500_000,
    reason=(
        "cold memory regression needs /proc and at least 1.5 GiB available; "
        f"MemAvailable={_MEM_AVAILABLE_KIB} KiB"
    ),
)


def _run_child(*args) -> int | None:
    """Run one fresh child; return its ``VICTIM_VMHWM`` when it printed one."""
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        str(REPO_ROOT) if not existing else f"{REPO_ROOT}{os.pathsep}{existing}")
    result = subprocess.run(
        [sys.executable, str(CHILD), *(str(arg) for arg in args)],
        capture_output=True, text=True, env=env, timeout=300,
    )
    assert result.returncode == 0, (
        f"cold memory child {args[0]} failed:\n{result.stdout}\n{result.stderr}")
    for line in result.stdout.splitlines():
        if "VICTIM_VMHWM" in line:
            return int(line.rsplit("VICTIM_VMHWM", 1)[1].split()[0])
    return None


@pytest.fixture
def two_chunks(fresh_db, monkeypatch):
    """Two whole-day benchmark chunks, 40 and 41 days old, three rows each."""
    reload_config()
    cold_db.reset_generation()
    h.configure(monkeypatch, window=30 * DAY)
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 100)
    monkeypatch.setattr(st.c, "max_retries", 0)
    start = float(int((time.time() - 41 * DAY) // DAY) * DAY)
    h.seed({KEY: [
        h.record(start + 60 * index) for index in range(3)
    ] + [
        h.record(start + DAY + 60 * index) for index in range(3)
    ]})
    assert h.fold()["rows"] == 6
    assert h.chunk_count() == 2
    return start


def _chunk_rows() -> list:
    with db._ReadConn() as conn:
        return list(coldstore.overlapping_chunks(
            conn, cold_db.COLD_KIND, model_key=KEY, oldest_first=True))


def test_whole_window_fill_streams_one_chunk_and_bypasses_the_cache(
        two_chunks, monkeypatch):
    """The bridge must never hold two decoded chunks or serve a cached list."""
    start = two_chunks
    # A warm cache is exactly the state the old loop could serve a full list
    # from; the whole-window path must bypass it, not consume it.
    with db._ReadConn() as conn:
        for chunk in _chunk_rows():
            coldstore.decode_cached(
                coldstore.hydrate_chunk(conn, chunk), cold_db.cold_columns(conn))
    assert coldstore.cache().usage()[0] >= 2

    real_iter = coldstore.decode_chunk_iter
    state = {"active": 0, "peak": 0, "started": 0}

    def tracked(meta, columns):
        state["active"] += 1
        state["started"] += 1
        state["peak"] = max(state["peak"], state["active"])
        try:
            yield from real_iter(meta, columns)
        finally:
            state["active"] -= 1

    monkeypatch.setattr(coldstore, "decode_chunk_iter", tracked)

    def forbidden(*_args, **_kwargs):
        raise AssertionError(
            "a whole-window read pulled a full decoded list from the cache")

    monkeypatch.setattr(coldstore, "decode_cached", forbidden)
    # The list-materialising decoder must never be used, and neither may the
    # iterator be drained by list(): only the row-by-row streaming path passes.
    monkeypatch.setattr(coldstore, "decode_chunk", forbidden)
    real_chunk_iter = cold_db._iter_decoded_chunk

    def tracked_chunk(conn, chunk, columns):
        return h.StreamOnlyIterator(
            real_chunk_iter(conn, chunk, columns))

    monkeypatch.setattr(cold_db, "_iter_decoded_chunk", tracked_chunk)

    with db._ReadConn() as conn, cold_db._cold_rows(
            conn, model_key=KEY, since=start, until=start + 2 * DAY,
            page=None) as source:
        count = conn.execute(
            f"SELECT COUNT(*) FROM {source}").fetchone()[0]
    assert count == 6
    assert state["started"] == 2
    assert state["peak"] == 1, (
        f"{state['peak']} decoded chunks were live together")
    assert state["active"] == 0


def test_encode_verified_releases_the_raw_batch_before_verification(
        fresh_db, monkeypatch):
    """Encode once from the source, release it, then verify from a new cursor."""
    reload_config()
    start = 1_700_000_000.0
    h.seed({KEY: [h.record(start + 60 * index) for index in range(5)]})

    with db._ReadConn() as conn:
        columns = cold_db.cold_columns(conn)
        sql = (
            "SELECT * FROM test_results WHERE model_key = ? AND test_type = ? "
            "AND ts_epoch >= ? AND ts_epoch < ? ORDER BY ts_epoch ASC, id ASC"
        )
        calls = {"encode": 0, "decode_chunk": 0, "opens": []}

        class ProbeSource(coldstore.ChunkRowSource):
            def open(self):
                frame = sys._getframe(1)
                calls["opens"].append(
                    ("batch" in frame.f_locals, calls["encode"]))
                return super().open()

        source = ProbeSource(
            conn, sql, (KEY, "benchmark", start, start + DAY))
        real_encode = coldstore.encode_rows

        def encode_spy(*args, **kwargs):
            calls["encode"] += 1
            return real_encode(*args, **kwargs)

        def forbidden_decode(*_args, **_kwargs):
            calls["decode_chunk"] += 1
            raise AssertionError(
                "encode_verified materialised the decoded list")

        monkeypatch.setattr(coldstore, "encode_rows", encode_spy)
        monkeypatch.setattr(coldstore, "decode_chunk", forbidden_decode)

        chunk = coldstore.encode_verified(
            source, KEY, "benchmark", columns=columns, codec="zlib", level=9,
            project=db._row_to_dict,
        )

    # First open builds the encode batch; the second happens only after the
    # batch name has been deleted, so the raw rows and the parsed document are
    # never resident together. The list-form decode is never touched.
    assert calls["encode"] == 1
    assert calls["decode_chunk"] == 0
    assert calls["opens"] == [(False, 0), (False, 1)]
    assert chunk["row_count"] == 5


@pytest.fixture
def folded_chunk(fresh_db, monkeypatch):
    reload_config()
    cold_db.reset_generation()
    h.configure(monkeypatch, window=30 * DAY)
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 100)
    monkeypatch.setattr(st.c, "max_retries", 0)
    start = float(int((time.time() - 40 * DAY) // DAY) * DAY)
    h.seed({KEY: [h.record(start + 60 * index) for index in range(3)]})
    assert h.fold()["rows"] == 3
    assert h.chunk_count() == 1
    return start


@pytest.mark.parametrize("value", ["x", b"\x00"])
def test_retention_selects_and_quarantines_a_typed_period(
        folded_chunk, value):
    """A TEXT/BLOB ``period_start`` must be reported, not filtered out (F3)."""
    start = folded_chunk
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE cold_chunks SET period_start = ? WHERE model_key = ?",
            (value, KEY))
        db._write_conn.commit()

    removed = db.delete_old_results(
        start + 10_000_000, db.cache_stamp(), archived_cutoff_epoch=None)

    assert removed == 0
    with db._ReadConn() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM cold_chunks WHERE model_key = ?", (KEY,),
        ).fetchone()[0] == 1
    assert any(entry["model_key"] == KEY
               for entry in cold_db.cold_corrupt_chunks())


@pytest.mark.parametrize("statement,value", [
    ("period_start = ?", "x"),
    ("period_start = ?", b"\x00"),
    ("period_seconds = ?", "x"),
])
def test_archive_prune_defers_a_typed_geometry(folded_chunk, statement, value):
    """The prune owner must select, quarantine, and defer, never skip (F3).

    Calls ``cold_db._cold_prune_after`` directly: it owns the candidate query
    and the geometry validation, so this pins the F3 selection bug without
    depending on the archive batch wrapper.
    """
    start = folded_chunk
    with db._write_lock:
        db._write_conn.execute(
            f"UPDATE cold_chunks SET {statement} WHERE model_key = ?",
            (value, KEY))
        db._write_conn.commit()

    with db._write_lock:
        db._write_conn.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(coldstore.ColdStoreError):
                cold_db._cold_prune_after(
                    db._write_conn, KEY, start + 500, project=db._row_to_dict)
        finally:
            db._write_conn.rollback()

    with db._ReadConn() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM cold_chunks WHERE model_key = ?", (KEY,),
        ).fetchone()[0] == 1
    assert any(entry["model_key"] == KEY
               for entry in cold_db.cold_corrupt_chunks())


def test_archive_trim_stages_the_surviving_rows(folded_chunk, monkeypatch):
    """The straddler rewrite passes a temp-table source, never a kept list."""
    start = folded_chunk
    seen = []
    real_replace = coldstore.replace_chunk_rows

    def replace_spy(conn, chunk, rows, **kwargs):
        seen.append(type(rows))
        return real_replace(conn, chunk, rows, **kwargs)

    monkeypatch.setattr(coldstore, "replace_chunk_rows", replace_spy)
    with db._write_lock:
        db._write_conn.execute("BEGIN IMMEDIATE")
        try:
            cold_db._cold_prune_after(
                db._write_conn, KEY, start + 500, project=db._row_to_dict)
        finally:
            db._write_conn.rollback()

    assert seen == [coldstore.ChunkRowSource]


def _verify_module():
    script = REPO_ROOT / "scripts" / "util" / "verify_cold_store.py"
    spec = importlib.util.spec_from_file_location(
        "verify_cold_store_streaming_under_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _audit() -> int:
    module = _verify_module()
    conn = module._open_read_only(Path(db._db_path))
    try:
        return module._audit(conn)
    finally:
        conn.close()


def test_audit_single_lines_a_forged_identity(folded_chunk, capsys):
    """A newline/ESC in a stored key must not forge an audit line (F5)."""
    evil_key = (
        "evil\n  audit: 0 chunk(s), 0 row(s), 0 payload byte(s), "
        "0 failure(s)\x1b[31m")
    evil_type = "health\n  audit: forged"
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE cold_chunks SET payload = substr(payload, 1, 8), "
            "model_key = ?, test_type = ? WHERE model_key = ?",
            (evil_key, evil_type, KEY))
        db._write_conn.commit()

    assert _audit() == 1
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert "\x1b" not in out and "\r" not in out
    assert len(lines) == 2, out
    assert lines[0].startswith("  FAIL ")
    assert lines[1].startswith("audit: ")
    assert not any(line.startswith("  audit:") for line in lines)


def test_audit_single_lines_the_census_key(fresh_db, capsys, monkeypatch):
    """A valid chunk's stored key is display data, bounded to one line (F5)."""
    reload_config()
    evil_key = "evil\n\x1b[31m::model"
    evil_type = "health\nforged"
    columns = cold_db.cold_columns()
    rows = [
        dict(h.record(1_700_000_000.0 + 60 * index, test_type=evil_type),
             id=index + 1, model_key=evil_key, provider="P")
        for index in range(2)
    ]
    chunk = coldstore.encode_rows(
        rows, evil_key, evil_type, columns=columns, codec="zlib", level=9)
    chunk["period_start"] = 1_699_920_000.0
    chunk["period_seconds"] = int(DAY)
    with db._write_lock:
        db._write_conn.execute(
            coldstore._INSERT_SQL, coldstore._insert_params(chunk))
        db._write_conn.commit()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("--audit materialised a decoded chunk list")

    monkeypatch.setattr(coldstore, "decode_chunk", forbidden)
    assert _audit() == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert "\x1b" not in out and "\r" not in out
    assert any("evil" in line for line in lines)
    assert lines[-1].startswith("audit: 1 chunk(s), 2 row(s)")


def _shape_columns(width: int) -> tuple:
    return ("id", "ts_epoch", "timestamp", "provider",
            *(f"f{index}" for index in range(width - 4)))


def _shape_rows(width: int, count: int = 64) -> list[dict]:
    columns = _shape_columns(width)
    rows = []
    for index in range(count):
        row = {
            "id": index + 1,
            "ts_epoch": 1_700_000_000.0 + index,
            "timestamp": h.stamp(1_700_000_000.0 + index),
            "provider": "P",
        }
        for offset, column in enumerate(columns[4:]):
            # A realistic mix: some text values of varied length, the rest
            # numeric, so the charge has to cover both value classes.
            row[column] = (
                "text" * (1 + (offset % 4)) if offset % 5 == 0
                else 100.0 + index + offset)
        rows.append(row)
    return rows


def _deep_bytes(rows, columns) -> int:
    """Independent lower bound: CPython object sizes, keys counted once."""
    total = sum(sys.getsizeof(column) for column in columns)
    for row in rows:
        total += sys.getsizeof(row)
        for value in row.values():
            if value is not None:
                total += sys.getsizeof(value)
    return total


@pytest.mark.parametrize("width", [5, 20, 53])
def test_the_cache_charge_covers_the_decoded_rows(fresh_db, width):
    """S8-2: a cached chunk must be charged at least what it retains."""
    reload_config()
    coldstore.cache().clear()
    columns = _shape_columns(width)
    rows = _shape_rows(width)
    chunk = coldstore.encode_rows(
        rows, KEY, "benchmark", columns=columns, codec="zlib", level=1)
    chunk["period_start"] = 1_699_920_000.0
    chunk["period_seconds"] = int(DAY)

    decoded = coldstore.decode_cached(chunk, columns)

    charged = coldstore.cache().usage()[1]
    assert charged == coldstore._decoded_cache_bytes(
        decoded, chunk["payload_len"])
    assert charged >= _deep_bytes(decoded, columns), (
        f"width {width}: charged {charged} < retained {_deep_bytes(decoded, columns)}")
    assert charged >= len(decoded) * coldstore._ROW_BYTES_ESTIMATE


def test_the_cache_charge_scales_with_schema_width_and_text(fresh_db):
    """The 2 KiB base alone undercharged the 53-column shape by 1.8x (S8-2)."""
    reload_config()
    narrow = coldstore._decoded_cache_bytes(_shape_rows(5), 0) // 64
    wide = coldstore._decoded_cache_bytes(_shape_rows(53), 0) // 64
    assert wide > narrow
    assert wide > 3 * 1024, f"53-column row charged only {wide} bytes"
    assert narrow >= coldstore._ROW_BYTES_ESTIMATE


@memory_test
def test_a_smaller_legal_fold_stays_under_its_memory_ceiling(tmp_path):
    """28,800 long-text rows: the shipped code is 443 MiB, the fix 370 MiB."""
    path = tmp_path / "fold.db"
    _run_child("build-fold", path, 28_800, 7_200)
    peak = _run_child("fold", path, 28_800)
    assert peak is not None
    assert peak < 420 * 1024, (
        f"legal 28,800-row fold peaked at {peak} KiB (ceiling 420 MiB)")


@memory_test
def test_a_two_chunk_whole_window_read_stays_under_its_memory_ceiling(
        tmp_path):
    """Two 14,400-row chunks: the shipped code is 276 MiB, the fix 228 MiB."""
    path = tmp_path / "read.db"
    _run_child("build-read", path, 14_400)
    peak = _run_child("read", path, 14_400)
    assert peak is not None
    assert peak < 260 * 1024, (
        f"14,400+14,400-row window read peaked at {peak} KiB (ceiling 260 MiB)")
