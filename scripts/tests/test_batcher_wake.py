"""A reloaded flush interval must wake the running batcher loop.

R15 finding: ``set_flush_interval`` only stored the new value while
``_flush_loop`` sat inside ``asyncio.sleep(old_interval)``, so shortening a
long interval (3600 s -> 0.01 s) did not flush until the old sleep expired.
The loop now waits on one wake handle bounded by the current interval: a
retune ends the wait, flushes once, and the next wait uses the new interval.
A retune that arrives during a flush is coalesced into the following wait, so
it cannot turn one reload into a burst of immediate flushes.

The bounded ``asyncio.wait_for`` deadlines here are behavioural cancellation
bounds, not throughput assertions: they fail a loop that never wakes instead
of measuring how fast the machine is.
"""
import asyncio

import pytest

from backend import batch


class _RecordingBatcher(batch.PeriodicBatcher):
    """A real PeriodicBatcher whose flush calls are observable from the test."""

    def __init__(self, flush_interval: float = 2.0):
        super().__init__(flush_interval)
        self.flushes = 0
        self.first_flush = asyncio.Event()
        self.second_flush = asyncio.Event()
        self.flush_hook = None
        self.pending: list[int] = []
        self.delivered: list[int] = []

    async def flush(self):
        self.flushes += 1
        if self.flushes == 1:
            self.first_flush.set()
        elif self.flushes == 2:
            self.second_flush.set()
        hook, self.flush_hook = self.flush_hook, None
        if hook is not None:
            hook()
        batch_rows, self.pending = self.pending, []
        self.delivered.extend(batch_rows)
        return True


async def _let_the_loop_enter_its_wait():
    """Let ``start()``'s scheduled task reach its first bounded wait.

    ``start()`` only schedules the task; a retune sent in the same tick would
    be observed by the loop's *first* interval read and would pass on the old
    sleep-only implementation too. Yielding here (five free iterations) puts
    the loop inside the 3600 s wait before the test retunes it, which is the
    regression this file pins.
    """
    for _ in range(5):
        await asyncio.sleep(0)


def test_shortened_interval_wakes_the_sleeping_loop():
    """The first flush comes from the retune, not the original 3600 s sleep."""

    async def scenario():
        batcher = _RecordingBatcher(flush_interval=3600)
        try:
            batcher.start()
            await _let_the_loop_enter_its_wait()
            batcher.set_flush_interval(0.01)
            await asyncio.wait_for(batcher.first_flush.wait(), timeout=5)
        finally:
            await asyncio.wait_for(batcher.stop(), timeout=5)

    asyncio.run(scenario())


def test_a_retune_during_a_flush_is_coalesced_into_the_next_wait():
    """One wake must not become back-to-back flushes.

    ``set_flush_interval`` called from inside ``flush()`` sets the wake handle
    after the loop has already decided to flush. Without clearing it around the
    flush, the loop would wake again immediately and spin. With coalescing, the
    second flush waits the new (long) interval, so no third flush is possible
    inside a bounded negative probe.
    """

    async def scenario():
        batcher = _RecordingBatcher(flush_interval=3600)

        def retune_during_flush():
            batcher.set_flush_interval(3600)

        batcher.flush_hook = retune_during_flush
        try:
            batcher.start()
            await _let_the_loop_enter_its_wait()
            batcher.set_flush_interval(0.01)
            await asyncio.wait_for(batcher.first_flush.wait(), timeout=5)

            # The retune during flush #1 must not arm another immediate flush.
            # The loop is now waiting 3600 s, so this bounded wait must time
            # out with the call count still at one.
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(batcher.second_flush.wait(), timeout=0.3)
            assert batcher.flushes == 1, (
                "a retune during a flush caused another immediate flush"
            )
        finally:
            await asyncio.wait_for(batcher.stop(), timeout=5)

    asyncio.run(scenario())


def test_stop_cancels_the_wait_and_drains_buffered_work():
    """Cancelling the bounded wait must not leave a waiter or lose buffered work."""

    async def scenario():
        batcher = _RecordingBatcher(flush_interval=3600)
        batcher.pending = [1, 2, 3]
        batcher.start()
        await _let_the_loop_enter_its_wait()
        batcher.set_flush_interval(0.01)  # arm a wake, then stop mid-wait
        await asyncio.wait_for(batcher.stop(), timeout=5)
        assert batcher.delivered == [1, 2, 3]
        assert batcher._task is not None and batcher._task.done()

    asyncio.run(scenario())
