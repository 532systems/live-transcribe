"""The single GPU lane: every model call on this machine goes through it, one at a time.

The language model and the image model share one GPU; two calls at once would make both slow
and can exhaust the memory. Whoever needs a model waits here:

    async with lane.slot(LIVE, "minute 7: picture", order=-7):
        ...                     # the only model call running on this machine

The lowest (priority, order) waits shortest; equal ones are served in the order they came.
A job takes the lane once per model call, not for its whole life, so that something more urgent
can get in between the two phases of a minute.

    FIRST      what somebody is waiting for at the screen: the test sentence of a voice under review
    LIVE       the minutes of a running talk, the newest first (order = -n)
    READING    a summary or the slide read out in a voice: about a minute each, so a talk that
               starts meanwhile gets its pictures first and the reading fits into the gaps
    BACKFILL   minutes that were missed, the oldest first (order = n)
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from contextlib import asynccontextmanager

FIRST, LIVE, READING, BACKFILL = 0, 1, 2, 3


class Lane:
    def __init__(self):
        self._busy = False
        self._heap: list[tuple[float, float, int, asyncio.Future]] = []
        self._count = itertools.count()
        self.running: str | None = None          # label of the job that holds the lane
        self.since: float | None = None          # monotonic time at which it got the lane

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def waiting(self) -> int:
        return sum(1 for entry in self._heap if not entry[3].done())

    @asynccontextmanager
    async def slot(self, priority: int, label: str, order: float = 0):
        await self._acquire(priority, order)
        self.running, self.since = label, time.monotonic()
        try:
            yield self
        finally:
            self._release()

    async def _acquire(self, priority: int, order: float) -> None:
        if not self._busy:
            self._busy = True
            return
        turn = asyncio.get_running_loop().create_future()
        heapq.heappush(self._heap, (priority, order, next(self._count), turn))
        try:
            await turn
        except asyncio.CancelledError:
            if turn.done() and not turn.cancelled():
                self._release()                  # the lane was handed to us in the moment we were cancelled: pass it on
            raise                                # otherwise the cancelled future is skipped by _release

    def _release(self) -> None:
        self.running = self.since = None
        while self._heap:
            turn = heapq.heappop(self._heap)[3]
            if not turn.done():
                turn.set_result(None)            # the lane stays busy: it goes straight to the next one
                return
        self._busy = False
