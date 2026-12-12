"""OpenAI-compatible routes: /v1/chat/completions and /v1/models."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Annotated, Any

from anyio import CancelScope
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.types import Send

from prism.api.request_ids import request_id
from prism.api.tracing import trace_request
from prism.api.usage import record_usage
from prism.core.context import RequestContext
from prism.core.errors import ErrorKind, PrismError
from prism.core.gateway import Gateway, RouteRuntime, StreamResult
from prism.core.governance.budgets import BudgetTracker
from prism.core.governance.keys import Authenticator, KeyRecord
from prism.core.governance.rate_limits import RateLimiter
from prism.core.observability import AttemptObserver
from prism.core.response_cache import (
    ResponseCache,
    cache_skip_reason,
    cacheable_response,
    exact_cache_key,
)
from prism.core.types import ChatChunk, ChatRequest, ChatResponse, Target

log = logging.getLogger(__name__)

_bearer = HTTPBearer(auto_error=False, description="Prism virtual key (pk-prism-...)")


async def require_virtual_key(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> None:
    """Check the bearer token and keep the key record on the request.

    Fails closed: with no authenticator and auth not explicitly disabled,
    every request is refused.
    """
    request.state.key = None
    if request.app.state.auth_disabled:
        return
    authenticator: Authenticator | None = request.app.state.authenticator
    if authenticator is None:
        raise PrismError(ErrorKind.UNAUTHENTICATED, "Invalid or missing API key.")
    token = credentials.credentials if credentials else None
    request.state.key = await authenticator.authenticate(token)


def current_key(request: Request) -> KeyRecord | None:
    return getattr(request.state, "key", None)


def get_gateway(request: Request) -> Gateway:
    gateway: Gateway | None = request.state.gateway_snapshot.gateway
    if gateway is None:
        raise PrismError(
            ErrorKind.ROUTE_NOT_FOUND, "No routes are configured. Start Prism with --config."
        )
    return gateway


router = APIRouter(prefix="/v1", tags=["OpenAI"], dependencies=[Depends(require_virtual_key)])


def _headers(rid: str, target: Target | None, *, cache_reason: str) -> dict[str, str]:
    headers = {
        "x-prism-request-id": rid,
        "x-prism-cache": "miss" if target else "hit",
        "x-prism-cache-reason": cache_reason,
    }
    if target is not None:
        headers["x-prism-provider"] = target.provider_id
        headers["x-prism-model"] = target.model
    return headers


@router.post("/chat/completions", summary="Create chat completion")
async def chat_completions(
    body: ChatRequest,
    request: Request,
    gateway: Annotated[Gateway, Depends(get_gateway)],
) -> Any:
    rid = request_id(request)
    key = current_key(request)
    if key is not None:
        Authenticator.authorize(key, body.model)
    ctx = RequestContext(
        request=body,
        route_name=body.model,
        request_id=rid,
        key_id=key.id if key else None,
        team_id=key.team_id if key else None,
    )

    budgets: BudgetTracker | None = request.app.state.budgets
    rate_limiter: RateLimiter = request.app.state.rate_limiter
    cache: ResponseCache = request.app.state.response_cache
    observer: AttemptObserver = request.app.state.attempt_observer
    cache_entry: tuple[str, int] | None = None
    cache_reason = "plugin"
    bypass_cache = request.headers.get("x-prism-cache-bypass") == "1"

    async def before_provider(route: RouteRuntime) -> ChatResponse | None:
        nonlocal cache_entry, cache_reason
        skip = "bypass" if bypass_cache else cache_skip_reason(ctx, route.config)
        if skip is not None:
            cache_reason = skip
        elif key is not None:
            digest = exact_cache_key(ctx, route.cache_namespace, tpm=key.tpm)
            cached = await cache.get(digest)
            if cached is not None:
                cache_reason = "exact_match"
                return cached
            cache_reason = "no_match"
            cache_entry = (digest, route.config.cache.ttl_s)
        if key is not None:
            await rate_limiter.reserve(key, ctx)
        return None

    try:
        if key is not None:
            await rate_limiter.consume(key)
        if budgets is not None:
            await budgets.admit(ctx)
        if body.stream:
            if key is not None:
                await rate_limiter.reserve(key, ctx)
            stream = await gateway.stream(ctx.request, ctx, observer=observer)
            headers = {
                **_headers(
                    rid, stream.target, cache_reason="streaming" if stream.target else "plugin"
                ),
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            }
            return _ChatStreamingResponse(stream, request, ctx, headers)
        result = await gateway.chat(
            ctx.request, ctx, before_provider=before_provider, observer=observer
        )
    except BaseException as error:
        await _request_ended(request, ctx, error)
        raise

    await _request_ended(request, ctx, None)
    if cache_entry is not None and cacheable_response(result.response):
        digest, ttl_s = cache_entry
        await cache.put(digest, result.response, ttl_s)
    return JSONResponse(
        result.response.model_dump(mode="json", exclude_none=True),
        headers=_headers(rid, result.target, cache_reason=cache_reason),
    )


class _ChatStreamingResponse(StreamingResponse):
    def __init__(
        self, stream: StreamResult, request: Request, ctx: RequestContext, headers: dict[str, str]
    ) -> None:
        self.stream = stream
        self.request = request
        self.ctx = ctx
        self.events = _sse(stream.chunks, request, ctx)
        super().__init__(self.events, media_type="text/event-stream", headers=headers)

    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        finally:
            # ASGI can disconnect during send, while both iterators are suspended.
            with CancelScope(shield=True):
                try:
                    await self.stream.aclose()
                finally:
                    if inspect.getasyncgenstate(self.events) == inspect.AGEN_CREATED:
                        await self._ended_before_first_event()
                    await self.events.aclose()

    async def _ended_before_first_event(self) -> None:
        # The client left before _sse started, so _sse never recorded the request.
        try:
            await _request_ended(self.request, self.ctx, asyncio.CancelledError())
        except Exception:
            log.exception("Could not settle stream %s after the client left", self.ctx.request_id)


async def _sse(
    chunks: AsyncIterator[ChatChunk], request: Request, ctx: RequestContext
) -> AsyncGenerator[str]:
    # The usage record is written when the stream ends, however it ends.
    ended: BaseException | None = None
    try:
        async for chunk in chunks:
            yield f"data: {chunk.model_dump_json(exclude_none=True)}\n\n"
    except PrismError as error:
        ended = error
        yield f"data: {json.dumps(error.to_openai_error())}\n\n"
        return
    except Exception as error:
        ended = error
        log.exception("Stream %s failed", ctx.request_id)
        internal = PrismError(ErrorKind.INTERNAL_ERROR, "An internal error occurred.")
        yield f"data: {json.dumps(internal.to_openai_error())}\n\n"
        return
    except BaseException as error:  # the client went away
        ended = error
        raise
    finally:
        try:
            await _request_ended(request, ctx, ended)
        except PrismError as error:
            if ended is not None:
                raise
            ended = error
    if isinstance(ended, PrismError):
        yield f"data: {json.dumps(ended.to_openai_error())}\n\n"
        return
    yield "data: [DONE]\n\n"


async def _request_ended(
    request: Request, ctx: RequestContext, error: BaseException | None
) -> None:
    # The span first: settling budgets can raise, and the span should still say how it ended.
    trace_request(request, ctx, error)
    await record_usage(request, ctx, error)


@router.get("/models", summary="List models")
async def list_models(request: Request) -> dict[str, Any]:
    gateway: Gateway | None = request.state.gateway_snapshot.gateway
    key = current_key(request)
    names = [
        name
        for name in (gateway.route_names() if gateway else [])
        if key is None or key.allows(name)
    ]
    return {
        "object": "list",
        "data": [
            {"id": name, "object": "model", "created": 0, "owned_by": "prism"} for name in names
        ],
    }
