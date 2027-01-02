"""Async token buckets for local per-resource request budgets."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable


class TokenBucket:
    def __init__(
        self,
        capacity: float,
        refill_per_second: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if capacity <= 0 or refill_per_second <= 0:
            raise ValueError("Token bucket capacity and refill rate must be positive")
        self._capacity = capacity
        self._refill_per_second = refill_per_second
        self._tokens = capacity
        self._clock = clock
        self._sleeper = sleeper
        self._updated_at = clock()
        self._lock = asyncio.Lock()

    async def acquire(self, amount: float) -> None:
        if amount <= 0 or amount > self._capacity:
            raise ValueError("Requested tokens must be within the bucket capacity")
        while True:
            async with self._lock:
                now = self._clock()
                elapsed = max(0.0, now - self._updated_at)
                self._tokens = min(
                    self._capacity,
                    self._tokens + elapsed * self._refill_per_second,
                )
                self._updated_at = now
                if self._tokens >= amount:
                    self._tokens -= amount
                    return
                wait_seconds = (amount - self._tokens) / self._refill_per_second
            await self._sleeper(wait_seconds)
