"""Client-side pacing: staying under a published limit beats being refused."""
from __future__ import annotations

import asyncio
import time


class RateLimiter:
    """At most `rate` calls per second on average, after an initial `burst`."""

    def __init__(self, rate: float, *, burst: int = 1) -> None:
        self._interval = 1.0 / rate
        self._credit = (burst - 1) * self._interval
        self._next = 0.0

    async def wait(self) -> None:
        now = time.monotonic()
        slot = max(self._next, now)
        self._next = slot + self._interval
        delay = slot - self._credit - now
        if delay > 0:
            await asyncio.sleep(delay)

    def pause(self, seconds: float) -> None:
        """The server asked everyone to back off, not only the refused call."""
        self._next = max(self._next, time.monotonic() + seconds + self._credit)
