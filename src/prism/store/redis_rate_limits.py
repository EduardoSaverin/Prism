"""Shared rate-limit buckets and settlement receipts."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

from anyio import CancelScope
from redis.exceptions import AuthenticationError, ConnectionError, RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

from prism.core.errors import ErrorKind, PrismError
from prism.core.governance.rate_limits import (
    InMemoryRateLimiter,
    prepare_reservation,
    settled_tokens,
)

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from prism.core.context import RequestContext
    from prism.core.governance.keys import KeyRecord

log = logging.getLogger(__name__)

# The receipt key stores the reserved token count until settlement. A short
# receipt after settlement (or an RPM debit) makes a lost reply safe to retry.
_UPDATE_BUCKET = """
local bucket, receipt = KEYS[1], KEYS[2]
local operation, rate, capacity, amount = ARGV[1], tonumber(ARGV[2]),
    tonumber(ARGV[3]), tonumber(ARGV[4])
local previous = redis.call('GET', receipt)
if operation == 'settle' then
    if not previous or previous == 'done' then return 0 end
elseif previous then
    return 0
end

-- Keep integer balances in units of one minute in milliseconds.
local unit = 60000
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local state = redis.call('HMGET', bucket, 'rate', 'capacity', 'balance', 'time')
local maximum = capacity * unit
local balance = maximum
if tonumber(state[1]) == rate and tonumber(state[2]) == capacity then
    local updated = tonumber(state[4])
    now = math.max(now, updated)
    balance = math.min(maximum, tonumber(state[3]) + (now - updated) * rate)
elseif operation == 'settle' and state[1] then
    -- A new limit already replaced this bucket.
    redis.call('SET', receipt, 'done', 'EX', 60)
    return 0
end

if operation == 'settle' then
    balance = math.min(maximum, balance + (tonumber(previous) - amount) * unit)
else
    local debit = amount * unit
    if balance < debit then return math.ceil((debit - balance) / (rate * 1000)) end
    balance = balance - debit
end

-- Keep depleted buckets until their refill time, including any usage debt.
redis.call('HSET', bucket, 'rate', rate, 'capacity', capacity,
    'balance', string.format('%.0f', balance), 'time', string.format('%.0f', now))
redis.call('PEXPIRE', bucket, math.max(1, math.ceil((maximum - balance) / rate)))
if operation == 'reserve' then
    redis.call('SET', receipt, amount, 'EX', 86400)
else
    redis.call('SET', receipt, 'done', 'EX', 60)
end
return 0
"""


class RedisRateLimiter:
    def __init__(self, client: Redis) -> None:
        self._client = client
        self._fallback = InMemoryRateLimiter()

    async def consume(self, key: KeyRecord) -> None:
        if key.rpm is None or key.rpm <= 0:
            return
        wait = await self._update(
            key.id, "rpm", uuid4().hex, "consume", key.rpm, key.burst_capacity, 1
        )
        if wait is None:
            await self._fallback.consume(key)
        elif wait:
            self._reject("request", wait)

    async def reserve(self, key: KeyRecord, ctx: RequestContext) -> None:
        prepared = prepare_reservation(key, ctx.request)
        if prepared is None:
            return
        reservation, request = prepared
        operation_id = uuid4().hex
        wait = await self._update(
            key.id,
            "tpm",
            operation_id,
            "reserve",
            reservation.tpm,
            reservation.tpm,
            reservation.tokens,
        )
        if wait is None:
            await self._fallback.reserve(key, ctx)
            return
        if wait:
            self._reject("token", wait)
        ctx.token_reservation = replace(reservation, redis_id=operation_id)
        ctx.request = request

    async def settle(self, ctx: RequestContext) -> None:
        reservation = ctx.token_reservation
        if reservation is None:
            return
        if reservation.redis_id is None:
            await self._fallback.settle(ctx)
            return

        try:
            # Stream cleanup can run inside a cancelled ASGI task group.
            with CancelScope(shield=True):
                await self._update(
                    reservation.key_id,
                    "tpm",
                    reservation.redis_id,
                    "settle",
                    reservation.tpm,
                    reservation.tpm,
                    settled_tokens(ctx, reservation),
                )
        except PrismError:
            log.exception("Could not settle shared TPM for key %s", reservation.key_id)
            return
        ctx.token_reservation = None

    async def _update(
        self,
        key_id: str,
        metric: str,
        operation_id: str,
        operation: str,
        rate: int,
        capacity: int,
        amount: int,
    ) -> int | None:
        bucket = f"prism:limit:{{{key_id}}}:{metric}"
        receipt = f"{bucket}:{operation_id}"
        may_have_run = False
        for _ in range(2):
            try:
                # Acquire a connection before dispatch so only a known pre-send
                # outage can spend from the local fallback.
                async with asyncio.timeout(2), self._client.client() as connection:
                    may_have_run = True
                    result = await connection.execute_command(
                        "EVAL",
                        _UPDATE_BUCKET,
                        2,
                        bucket,
                        receipt,
                        operation,
                        rate,
                        capacity,
                        amount,
                    )
                    if isinstance(result, int):
                        return result
                    raise RedisError("Unexpected rate-limit script result.")
            except AuthenticationError as exc:
                raise self._unavailable() from exc
            except (ConnectionError, RedisTimeoutError, TimeoutError):
                if not may_have_run and operation != "settle":
                    log.warning("Redis unavailable; using local rate limits for key %s", key_id)
                    return None
                # The same receipt ID protects the retry after an ambiguous reply.
            except RedisError as exc:
                raise self._unavailable() from exc
        raise self._unavailable()

    @staticmethod
    def _unavailable() -> PrismError:
        return PrismError(
            ErrorKind.RATE_LIMIT_UNAVAILABLE, "Shared rate limit temporarily unavailable."
        )

    @staticmethod
    def _reject(limit_name: str, wait: int) -> None:
        raise PrismError(
            ErrorKind.RATE_LIMITED,
            f"This virtual key has reached its {limit_name} rate limit.",
            retry_after_s=wait,
        )
