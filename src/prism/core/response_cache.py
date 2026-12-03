"""Exact response cache eligibility, keys, and in-process storage."""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Protocol

from prism.config import PrismConfig, RouteConfig
from prism.core.context import RequestContext
from prism.core.types import ChatResponse

_MAX_TEMPERATURE = 0.2


class ResponseCache(Protocol):
    async def get(self, key: str) -> ChatResponse | None: ...

    async def put(self, key: str, response: ChatResponse, ttl_s: int) -> None: ...


def _digest(value: object) -> str:
    normalized = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(normalized.encode()).hexdigest()


def route_cache_namespace(config: PrismConfig, route: RouteConfig) -> str:
    providers = dict.fromkeys(target.provider for target in route.targets)
    return _digest(
        (
            route.model_dump(mode="json"),
            {name: config.provider(name).model_dump(mode="json") for name in providers},
            config.circuit_breaker.model_dump(mode="json"),
        )
    )


def cache_skip_reason(ctx: RequestContext, route: RouteConfig) -> str | None:
    request = ctx.request
    if ctx.team_id is None:
        return "unauthenticated"
    if not route.cache.exact:
        return "disabled"
    if request.stream:
        return "streaming"
    if request.temperature is not None and request.temperature > _MAX_TEMPERATURE:
        return "temperature"
    if (
        request.tools
        or request.tool_choice is not None
        or {"functions", "function_call"}.intersection(request.extra_params())
        or any(
            message.role == "tool"
            or message.tool_calls
            or message.tool_call_id is not None
            or "function_call" in (message.model_extra or {})
            for message in request.messages
        )
    ):
        return "tools"
    return None


def exact_cache_key(ctx: RequestContext, namespace: str, *, tpm: int | None) -> str:
    request = ctx.request
    # TPM can supply a different default output cap for keys on the same team.
    default_cap_limit = (
        tpm if request.max_completion_tokens is None and request.max_tokens is None else None
    )
    return _digest(
        (
            ctx.team_id,
            namespace,
            default_cap_limit,
            request.model_dump(mode="json", exclude_none=True),
        )
    )


def cacheable_response(response: ChatResponse) -> bool:
    return bool(response.choices) and all(
        choice.finish_reason in {"stop", "length"}
        and not choice.message.tool_calls
        and "function_call" not in (choice.message.model_extra or {})
        for choice in response.choices
    )


class InMemoryResponseCache:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: OrderedDict[str, tuple[float, ChatResponse]] = OrderedDict()

    async def get(self, key: str) -> ChatResponse | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires_at, response = entry
        if self._clock() >= expires_at:
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return response.model_copy(deep=True)

    async def put(self, key: str, response: ChatResponse, ttl_s: int) -> None:
        self._entries[key] = (self._clock() + ttl_s, response.model_copy(deep=True))
        self._entries.move_to_end(key)
        if len(self._entries) > 1_000:
            self._entries.popitem(last=False)
