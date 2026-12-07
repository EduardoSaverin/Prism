"""OpenTelemetry spans for incoming chat requests."""

from opentelemetry.trace import SpanKind, Tracer
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from prism.api.openai import request_id

_CHAT_ROUTE = "/v1/chat/completions"


class ChatTracingMiddleware:
    def __init__(self, app: ASGIApp, tracer: Tracer) -> None:
        self.app = app
        self.tracer = tracer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "POST":
            root_path = scope.get("root_path", "").rstrip("/")
            if scope["path"] in (_CHAT_ROUTE, root_path + _CHAT_ROUTE):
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
                ):
                    # The ASGI call includes sending the full response body, including SSE.
                    await self.app(scope, receive, send)
                return

        await self.app(scope, receive, send)
