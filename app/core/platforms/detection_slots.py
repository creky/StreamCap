import asyncio
import time


class DetectionSlots:
    def __init__(self, limit: int):
        self._limit = limit
        self._active = 0
        self._condition = asyncio.Condition()
        self._admission = asyncio.Lock()
        self._limited_until = 0.0
        self._next_start = 0.0

    def back_off(self):
        now = time.monotonic()
        self._limited_until = now + 60
        self._next_start = max(self._next_start, now + 3)

    def _available(self):
        limit = min(self._limit, 2) if time.monotonic() < self._limited_until else self._limit
        return self._active < limit

    async def resize(self, limit: int):
        async with self._condition:
            self._limit = limit
            if limit > self._active:
                self._condition.notify(limit - self._active)

    async def __aenter__(self):
        # Only the first queued request waits on the timer. In-flight requests can still exit.
        async with self._admission:
            while True:
                async with self._condition:
                    await self._condition.wait_for(self._available)
                    now = time.monotonic()
                    delay = self._next_start - now
                    if delay <= 0:
                        self._active += 1
                        if now < self._limited_until:
                            self._next_start = now + 1
                        return
                await asyncio.sleep(delay)

    async def __aexit__(self, exc_type, exc_value, traceback):
        async with self._condition:
            self._active -= 1
            if self._active < self._limit:
                self._condition.notify()
