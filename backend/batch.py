"""Shared base class for periodic batch flushers.

Provides the start/stop lifecycle and flush loop shared by WriteBatcher
(db.py, batched SQLite writes) and BroadcastBatcher (scheduler.py,
batched WebSocket broadcasts). Subclasses implement flush().
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any

_log = logging.getLogger("modelwatcher")


class FlushSnapshot:
    """One flush's claim on the work it took out of a batcher's buffer.

    A flush takes its work before its first await. Until ``commit()`` the claim
    is reversible: ``restore()`` - also run automatically when the enclosing
    ``with`` block exits with an exception, which is how a flush cancelled by
    shutdown hands its work back - returns the items to the buffer so the next
    flush (including the final one in ``stop()``) still processes them.

    ``commit()`` marks the work delivered and is permanent. Restoring after the
    side effect would replay it, so a flush commits at exactly the point where
    replay stops being safe: BroadcastBatcher right after its broadcast,
    WriteBatcher right after its transaction commits.

    "Delivered" is not the same as "arrived exactly once". BroadcastBatcher's
    broadcast fans out concurrently, so a cancellation mid-fan-out can deliver
    to a subset and still restore the snapshot; the re-flush then delivers the
    same records again. Result batches are therefore **at-least-once**, which
    is safe because the payload is an idempotent latest-state batch. Work that
    must not repeat (notification dispatch) is placed after ``commit()`` and is
    consequently **at-most-once**.
    """

    def __init__(self, take: Callable[[], Any], restore: Callable[[Any], None]):
        self._restore = restore
        self.items = take()

    def commit(self) -> None:
        """Mark the taken work delivered; a later restore becomes a no-op."""
        self._restore = None

    def restore(self) -> None:
        restore, self._restore = self._restore, None
        if restore is not None:
            restore(self.items)

    def __enter__(self) -> "FlushSnapshot":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            self.restore()
        return False


class PeriodicBatcher:
    """Base class for async batched processors that flush on interval.

    Subclasses must implement flush(). The start/stop lifecycle and
    _flush_loop are shared across WriteBatcher (db.py) and
    BroadcastBatcher (scheduler.py).
    """

    def __init__(self, flush_interval: float = 2.0):
        self._flush_interval = flush_interval
        self._task: asyncio.Task | None = None

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._flush_loop())

    async def stop(self):
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        flushed = await self.flush()
        if flushed is False:
            _log.error(
                "%s: final flush failed; %d item(s) retained for retry",
                type(self).__name__, self.buffered_count(),
            )

    async def flush(self):
        raise NotImplementedError

    async def _flush_loop(self):
        while True:
            try:
                await asyncio.sleep(self._flush_interval)
                await self.flush()
            except asyncio.CancelledError:
                break
            except Exception:
                # The exception itself is rendered (and URL-scrubbed) by the
                # logging layer through exc_info; embedding str(e) again here
                # would bypass that rule and duplicate the message.
                _log.error("%s loop error", type(self).__name__, exc_info=True)
                await asyncio.sleep(self._flush_interval)

    def buffered_count(self) -> int:
        """Items still buffered (subclasses that can report it override this)."""
        return 0

    def flush_snapshot(self, take: Callable[[], Any], restore: Callable[[Any], None]) -> FlushSnapshot:
        """Claim the buffer for one flush, restoring it if that flush raises.

        The single shared snapshot/re-queue mechanism for both batchers, so
        neither can drop work that was taken but never delivered.
        """
        return FlushSnapshot(take, restore)
