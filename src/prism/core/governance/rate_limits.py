"""Per-key request and token rate limits and their in-memory implementation."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from prism.core.errors import ErrorKind, PrismError
from prism.core.governance.keys import KeyRecord

if TYPE_CHECKING:
    from prism.core.context import RequestContext
    from prism.core.types import ChatRequest

_SECOND_NS = 1_000_000_000
_MINUTE_NS = 60 * _SECOND_NS
_DEFAULT_OUTPUT_CAP = 1024
_PROMPT_FIELDS = {"messages", "tools", "functions", "response_format"}


@dataclass(frozen=True)
class TokenReservation:
    key_id: str
    tpm: int
    tokens: int
    redis_id: str | None = None


class RateLimiter(Protocol):
    async def consume(self, key: KeyRecord) -> None: ...

    async def reserve(self, key: KeyRecord, ctx: RequestContext) -> None: ...

    async def settle(self, ctx: RequestContext) -> None: ...


@dataclass(frozen=True)
class _Bucket:
    rate: int
    capacity: int
    balance: int
    updated_at: int

    def refill(self, now: int) -> int:
        return min(self.capacity, self.balance + (now - self.updated_at) * self.rate)


class _Buckets:
    def __init__(self) -> None:
        self._buckets: dict[str, _Bucket] = {}
        self._next_cleanup = 0

    def consume(
        self, key_id: str, rate: int, capacity: int, amount: int, now: int, limit_name: str
    ) -> None:
        if now >= self._next_cleanup:
            self._buckets = {
                key_id: bucket
                for key_id, bucket in self._buckets.items()
                if bucket.refill(now) < bucket.capacity
            }
            self._next_cleanup = now + _MINUTE_NS

        # Store tokens in units of one minute in nanoseconds for exact refills.
        capacity *= _MINUTE_NS
        requested = amount * _MINUTE_NS
        bucket = self._buckets.get(key_id)
        balance = capacity
        if bucket is not None and (bucket.rate, bucket.capacity) == (rate, capacity):
            balance = bucket.refill(now)
        if balance < requested:
            units_per_second = rate * _SECOND_NS
            retry_after = (requested - balance + units_per_second - 1) // units_per_second
            raise PrismError(
                ErrorKind.RATE_LIMITED,
                f"This virtual key has reached its {limit_name} rate limit.",
                retry_after_s=retry_after,
            )

        self._buckets[key_id] = _Bucket(rate, capacity, balance - requested, now)

    def reconcile(self, reservation: TokenReservation, actual_tokens: int, now: int) -> None:
        if actual_tokens == reservation.tokens:
            return
        key_id, rate = reservation.key_id, reservation.tpm
        capacity = rate * _MINUTE_NS
        bucket = self._buckets.get(key_id)
        if bucket is not None and bucket.rate != rate:
            return
        balance = bucket.refill(now) if bucket is not None else capacity
        adjustment = (reservation.tokens - actual_tokens) * _MINUTE_NS
        self._buckets[key_id] = _Bucket(rate, capacity, min(capacity, balance + adjustment), now)


class InMemoryRateLimiter:
    def __init__(self, *, clock: Callable[[], int] = time.monotonic_ns) -> None:
        self._clock = clock
        self._requests = _Buckets()
        self._tokens = _Buckets()

    async def consume(self, key: KeyRecord) -> None:
        """Spend one request token, or raise with the time until the next token."""
        if key.rpm is not None and key.rpm > 0:
            self._requests.consume(key.id, key.rpm, key.burst_capacity, 1, self._clock(), "request")

    async def reserve(self, key: KeyRecord, ctx: RequestContext) -> None:
        prepared = prepare_reservation(key, ctx.request)
        if prepared is None:
            return
        reservation, request = prepared
        self._tokens.consume(
            key.id, reservation.tpm, reservation.tpm, reservation.tokens, self._clock(), "token"
        )
        ctx.token_reservation = reservation
        ctx.request = request

    async def settle(self, ctx: RequestContext) -> None:
        reservation = ctx.token_reservation
        if reservation is None:
            return
        ctx.token_reservation = None
        self._tokens.reconcile(reservation, settled_tokens(ctx, reservation), self._clock())


def prepare_reservation(
    key: KeyRecord, request: ChatRequest
) -> tuple[TokenReservation, ChatRequest] | None:
    """Estimate and cap a request before either limiter reserves its tokens."""
    tpm = key.tpm
    if tpm is None or tpm <= 0:
        return None
    prompt = request.model_dump_json(include=_PROMPT_FIELDS, exclude_none=True)
    input_tokens = (len(prompt.encode("utf-8")) + 3) // 4
    choices = request.n or 1
    requested_cap = request.max_completion_tokens or request.max_tokens
    cap = (
        requested_cap
        if requested_cap is not None
        else min(_DEFAULT_OUTPUT_CAP, (tpm - input_tokens) // choices)
    )
    tokens = input_tokens + cap * choices
    if cap < 1 or tokens > tpm:
        raise PrismError(
            ErrorKind.INVALID_REQUEST,
            "This request's token reservation exceeds the virtual key's TPM capacity. "
            "Reduce the input size, output cap, or number of choices.",
        )
    if requested_cap is None:
        request = request.model_copy(update={"max_completion_tokens": cap})
    return TokenReservation(key.id, tpm, tokens), request


def settled_tokens(ctx: RequestContext, reservation: TokenReservation) -> int:
    if ctx.usage is not None:
        return ctx.usage.total_tokens
    return reservation.tokens if ctx.provider_may_have_received_request else 0
