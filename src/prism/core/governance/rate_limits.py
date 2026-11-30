"""Per-key request token buckets for one gateway process."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from prism.core.errors import ErrorKind, PrismError
from prism.core.governance.keys import KeyRecord

_SECOND_NS = 1_000_000_000
_MINUTE_NS = 60 * _SECOND_NS


@dataclass(frozen=True)
class _Bucket:
    rpm: int
    capacity: int
    balance: int
    updated_at: int

    def refill(self, now: int) -> int:
        return min(self.capacity, self.balance + (now - self.updated_at) * self.rpm)


class InMemoryRateLimiter:
    def __init__(self, *, clock: Callable[[], int] = time.monotonic_ns) -> None:
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._next_cleanup = 0

    def consume(self, key: KeyRecord) -> None:
        """Spend one token, or raise with the time until the next token."""
        rpm = key.rpm
        if rpm is None or rpm <= 0:
            return
        now = self._clock()
        if now >= self._next_cleanup:
            self._buckets = {
                key_id: bucket
                for key_id, bucket in self._buckets.items()
                if bucket.refill(now) < bucket.capacity
            }
            self._next_cleanup = now + _MINUTE_NS

        # Store tokens in units of one minute in nanoseconds for exact refills.
        capacity = key.burst_capacity * _MINUTE_NS
        bucket = self._buckets.get(key.id)
        balance = capacity
        if bucket is not None and (bucket.rpm, bucket.capacity) == (rpm, capacity):
            balance = bucket.refill(now)
        if balance < _MINUTE_NS:
            deficit = _MINUTE_NS - balance
            units_per_second = rpm * _SECOND_NS
            retry_after = (deficit + units_per_second - 1) // units_per_second
            raise PrismError(
                ErrorKind.RATE_LIMITED,
                "This virtual key has reached its request rate limit.",
                retry_after_s=retry_after,
            )

        self._buckets[key.id] = _Bucket(rpm, capacity, balance - _MINUTE_NS, now)
