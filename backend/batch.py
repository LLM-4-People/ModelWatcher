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
        # One wake handle for live retunes: a wait bounded by _flush_interval
        # instead of a bare sleep, so shortening the interval interrupts the
        # current wait instead of leaving the old cadence in force until it
        # expires.
        self._wake = asyncio.Event()

    def set_flush_interval(self, seconds: float) -> None:
        """Apply a reloaded flush interval to the running loop, now.

        The running loop waits on ``_wake`` with the current interval as its
        timeout, so setting the event ends that wait immediately: a shortened
        interval (e.g. 3600 s -> 5 s) takes effect on this iteration instead of
        after the old sleep expires. A retune that arrives while a flush is in
        flight is coalesced into the following wait (see ``_flush_loop``), so
        it cannot turn one reload into back-to-back flushes.
        """
        seconds = float(seconds)
        if not seconds > 0:
            raise ValueError(f"flush interval must be > 0 (got {seconds})")
        self._flush_interval = seconds
        self._wake.set()

    def set_buffer_limits(self, max_buffer: int, max_pending: int) -> None:
        """Apply reloaded buffer trigger / capacity to a batcher that buffers.

        ``PeriodicBatcher`` owns this contract for every subclass with a
        row/document buffer (today ``WriteBatcher``); a batcher without one
        (``BroadcastBatcher``) has no capacity bound and ignores it. The
        update happens under the subclass's ``_buf_lock`` when there is one, so
        ``add()`` never observes the trigger and the cap from two different
        reloads.

        A held slot is never revoked: lowering ``max_pending`` leaves buffered
        and in-flight work untouched and simply refuses the next ``add()``
        until a flush drains below the new cap. Raising it admits work
        immediately. ``max_pending >= max_buffer`` is the same cross-field
        invariant the document validator enforces; an impossible pair is
        rejected here instead of creating a batcher that rejects rows its own
        trigger was supposed to batch.
        """
        if not hasattr(self, "_max_buffer") or not hasattr(self, "_max_pending"):
            return
        max_buffer = int(max_buffer)
        max_pending = int(max_pending)
        if max_buffer < 1:
            raise ValueError(f"max_buffer must be >= 1 (got {max_buffer})")
        if max_pending < max_buffer:
            raise ValueError(
                f"max_pending must be >= max_buffer (got {max_pending} < {max_buffer})"
            )
        lock = getattr(self, "_buf_lock", None)
        if lock is None:
            self._max_buffer = max_buffer
            self._max_pending = max_pending
            return
        with lock:
            self._max_buffer = max_buffer
            self._max_pending = max_pending

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._flush_loop())

    async def stop(self) -> bool:
        """Stop the loop and flush outstanding work.

        Returns True when the final flush succeeded (or there was nothing to
        flush) and False when work is still buffered. Subclasses with a safe
        retry path override ``_final_flush``; the shared default flushes once so
        a broadcaster cannot duplicate notifications.
        """
        await self._cancel_loop()
        flushed = await self._final_flush()
        if flushed is False:
            _log.error(
                "%s: final flush failed; %d item(s) remain buffered",
                type(self).__name__, self.buffered_count(),
            )
        return flushed is not False

    async def _cancel_loop(self) -> None:
        """Cancel and await the periodic loop, suppressing its cancellation."""
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _final_flush(self):
        """One final flush attempt; subclasses may retry where it is safe."""
        return await self.flush()

    async def flush(self):
        raise NotImplementedError

    async def _wait_for_retune(self) -> None:
        """Wait one flush interval, returning early when the interval changes.

        A retune sets ``_wake`` so the running loop does not wait out the old
        interval; the timeout is the normal cadence, not a failure, so it
        returns deliberately instead of logging. The event is cleared only
        when it actually woke the loop, leaving a retune that arrives mid-
        flush to the coalescing clear after ``flush()``.
        """
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=self._flush_interval)
        except TimeoutError:
            return
        self._wake.clear()

    async def _flush_loop(self):
        while True:
            try:
                await self._wait_for_retune()
                await self.flush()
                # Coalesce a retune that arrived mid-flush into the next wait.
                # Leaving it set would make the loop flush again immediately,
                # and the new interval is already the one it should honour.
                self._wake.clear()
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
