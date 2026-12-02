"""Round-11 R6-6: durable writes own a dedicated executor.

Durable INSERT/upsert work used to run through ``asyncio.to_thread`` on the
event loop's default executor, the same pool as chart/history builders,
metadata fetches, and startup loaders. A 100-request chart burst delayed a
100-row flush to 15-20 s; the commit was not waiting on the write lock, it was
waiting in line behind read work. ``run_write`` now submits to a db-owned
single-thread executor created in ``init()`` and retired in ``close()``; the
existing ``_write_lock`` already serializes writers, so one worker preserves
ordering.

Pre-fix, ``test_write_is_not_queued_behind_the_default_executor`` times out
while 128 read tasks hold every default worker, and a write after ``close()``
is submitted to a still-open default executor instead of being refused.

The wrapper is public (``db.run_write``) because every durable writer now calls
it, not only the result path.
"""
from __future__ import annotations

import asyncio
import threading

from backend import db


def test_write_is_not_queued_behind_the_default_executor(fresh_db):
    """A saturated default executor must not delay a durable write."""

    async def scenario():
        loop = asyncio.get_running_loop()
        gate = threading.Event()

        def slow_read():
            gate.wait(5.0)

        # More tasks than any default pool has workers: every submission after
        # these queues behind them. 32 was measured under the 200 ms bound on a
        # 16-worker pool, so 128 is the dishonest-executor-proof size.
        burst = [loop.run_in_executor(None, slow_read) for _ in range(128)]
        await asyncio.sleep(0)  # let the submissions enter the queue
        t0 = loop.time()
        try:
            # Pre-fix this is submitted behind all 128 and cannot finish while
            # the gate is closed; wait_for fails the test instead of hanging.
            ok, cancelled = await asyncio.wait_for(db.run_write(lambda: True), 1.0)
            return ok, cancelled, loop.time() - t0
        finally:
            gate.set()
            await asyncio.gather(*burst, return_exceptions=True)

    ok, cancelled, elapsed = asyncio.run(scenario())
    assert (ok, cancelled) == (True, False)
    assert elapsed < 0.2, f"a durable write waited {elapsed:.3f}s behind read work"


def test_write_after_close_is_refused_without_hanging(fresh_db):
    db.close()
    assert getattr(db, "_write_executor", None) is None

    async def scenario():
        t0 = asyncio.get_running_loop().time()
        result = await asyncio.wait_for(db.run_write(lambda: True), 1.0)
        return result, asyncio.get_running_loop().time() - t0

    (ok, cancelled), elapsed = asyncio.run(scenario())
    assert (ok, cancelled) == (False, False)
    assert elapsed < 0.2, "a write after close blocked instead of being refused"


def test_reentrant_init_retires_the_previous_write_executor(fresh_db, tmp_path):
    first = db._write_executor
    assert first is not None
    db.init(tmp_path / "second.db")
    assert db._write_executor is not first
    # Public Future API: a retired executor refuses new work instead of
    # silently accepting it onto a thread that belongs to the old file.
    try:
        first.submit(lambda: None)
    except RuntimeError:
        pass
    else:
        raise AssertionError("the previous write executor was not shut down")

    ok, cancelled = asyncio.run(db.run_write(lambda: True))
    assert (ok, cancelled) == (True, False)
