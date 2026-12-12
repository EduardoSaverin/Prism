"""OpenTelemetry spans for incoming chat requests."""

from __future__ import annotations

from opentelemetry.trace import Span, SpanKind, StatusCode, Tracer
from opentelemetry.util.types import AttributeValue
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from prism.api.request_ids import request_id
from prism.api.usage import status_of
from prism.core.context import RequestContext
from prism.telemetry.attributes import usage_attributes

_CHAT_ROUTE = "/v1/chat/completions"
_SPAN_STATE = "request_span"


class ChatTracingMiddleware:
    """One server span per chat request, open until the last byte of the response is sent."""

    def __init__(self, app: ASGIApp, tracer: Tracer) -> None:
        self.app = app
        self.tracer = tracer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not _is_chat_request(scope):
            await self.app(scope, receive, send)
            return

        with self.tracer.start_as_current_span(
            f"POST {_CHAT_ROUTE}",
            kind=SpanKind.SERVER,
            attributes={
                "http.request.method": "POST",
                "http.route": _CHAT_ROUTE,
                "prism.request_id": request_id(Request(scope)),
            },
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            scope.setdefault("state", {})[_SPAN_STATE] = span

            async def traced_send(message: Message) -> None:
                if message["type"] == "http.response.start":
                    _record_status(span, message["status"])
                await send(message)

            # The ASGI call includes sending the full response body, including SSE.
            await self.app(scope, receive, traced_send)


def trace_request(request: Request, ctx: RequestContext, error: BaseException | None) -> None:
    """Describe how the request ended on its span: route, final target, attempts and cost."""
    span: Span | None = getattr(request.state, _SPAN_STATE, None)
    if span is None:
        return
    attributes: dict[str, AttributeValue] = {
        "prism.route": ctx.route_name,
        "prism.status": status_of(error),
        "prism.cache_hit": ctx.cache_hit,
        "prism.attempts": ctx.attempt,
        **usage_attributes(ctx.usage, ctx.cost_usd),
    }
    if ctx.target is not None:
        attributes["prism.provider"] = ctx.target.provider_id
        attributes["prism.model"] = ctx.target.model
    span.set_attributes(attributes)


def _is_chat_request(scope: Scope) -> bool:
    if scope["type"] != "http" or scope["method"] != "POST":
        return False
    root_path = scope.get("root_path", "").rstrip("/")
    return scope["path"] in (_CHAT_ROUTE, root_path + _CHAT_ROUTE)


def _record_status(span: Span, status: int) -> None:
    span.set_attribute("http.response.status_code", status)
    # For server spans only 5xx is an error: a 4xx is the caller's mistake.
    if status >= 500:
        span.set_status(StatusCode.ERROR)
        span.set_attribute("error.type", str(status))
