"""Asyncio concurrency gate whose limit can change while permits are held.

A config hot-reload must change how many tests may run at once *without*
rebuilding the thing that counts them. ``asyncio.Semaphore`` cannot do that:
its permit count is fixed at construction, so applying a new limit means
replacing the semaphore - which hands a fresh, full permit set to the next
acquire while tests still hold permits from the old one. With
``concurrent_models: 1`` and ``max_concurrent_tests: 1`` that let one
in-flight test and one post-reload test run concurrently.

This gate keeps the limit and the number of active holders as separate facts:

* ``acquire()`` waits for a free permit, then takes it (``active += 1``);
* ``release()`` gives it back (``active -= 1``) and wakes the oldest waiter;
* ``set_limit(n)`` records a new ceiling. It never blocks and never revokes a
  permit a running test already holds, so a lower limit drains as holders
  release; while ``active >= limit`` no permit is granted, so a grant can
  never push the count above the ceiling in force.

Fairness and cancellation: waiters queue FIFO and ``acquire()`` never barges
past that queue, so raising a limit wakes exactly the waiters it can admit, in
arrival order. The permit is counted against ``active`` by whoever grants it,
so a waiter cancelled after being granted a permit hands it to the next waiter
instead of leaking it, and a waiter cancelled while still queued just leaves
the queue.

Asyncio-only: no threads and no locks. ``set_limit`` and ``release`` are
synchronous so they are safe to call from ``reload_config`` and from ``finally``
blocks; the gate only touches an event loop by completing a waiter future that
loop created. All waiters must therefore belong to one loop.
"""

import asyncio
import contextlib
from collections import deque


class ConcurrencyGate:
    """Counting gate with a mutable limit and FIFO waiters."""

    def __init__(self, limit: int, *, name: str = ""):
        if limit < 0:
            raise ValueError(f"concurrency limit must be >= 0, got {limit}")
        self._limit = int(limit)
        self._active = 0
        self._waiters: deque[asyncio.Future] = deque()
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def limit(self) -> int:
        """Ceiling currently in force."""
        return self._limit

    @property
    def active(self) -> int:
        """Number of permits currently held."""
        return self._active

    @property
    def waiters(self) -> int:
        """Number of queued (not yet granted) acquirers."""
        return len(self._waiters)

    def __repr__(self) -> str:
        return f"ConcurrencyGate({self._name or 'gate'}, active={self._active}, limit={self._limit})"

    async def acquire(self) -> None:
        """Take a permit, waiting (FIFO) while ``active >= limit``."""
        if not self._waiters and self._active < self._limit:
            self._active += 1
            return
        fut = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        try:
            await fut
        except BaseException:
            if fut.done() and not fut.cancelled():
                # The permit was granted but this holder is going away before
                # it could use it: hand it to the next waiter, never leak it.
                self.release()
            else:
                # Never granted: drop the queue slot and let a limit raise
                # that skipped this entry admit whoever is still waiting.
                self._discard(fut)
                self._wake()
            raise

    def release(self) -> None:
        """Give back a held permit and wake the oldest waiter."""
        if self._active <= 0:
            raise RuntimeError(f"{self._name or 'gate'}: release() without a held permit")
        self._active -= 1
        self._wake()

    def set_limit(self, limit: int) -> None:
        """Apply a new ceiling immediately; in-flight holders are never revoked."""
        if limit < 0:
            raise ValueError(f"concurrency limit must be >= 0, got {limit}")
        limit = int(limit)
        if limit == self._limit:
            return
        self._limit = limit
        self._wake()

    async def __aenter__(self) -> "ConcurrencyGate":
        await self.acquire()
        return self

    async def __aexit__(self, *_exc) -> bool:
        self.release()
        return False

    def _discard(self, fut: asyncio.Future) -> None:
        with contextlib.suppress(ValueError):
            self._waiters.remove(fut)

    def _wake(self) -> None:
        """Grant free permits to waiters in arrival order."""
        while self._waiters and self._active < self._limit:
            fut = self._waiters.popleft()
            if fut.done():
                continue
            self._active += 1
            fut.set_result(True)
