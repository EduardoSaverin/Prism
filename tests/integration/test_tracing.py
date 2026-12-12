"""OpenTelemetry spans for chat requests and provider attempts (issue #18)."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode, get_current_span
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send

from prism.core.types import ChatChunk, ChatRequest, ResolvedKey, Target
from prism.main import create_app
from prism.telemetry.setup import Tracing
from tests.scripted import RetryAfterError, ScriptedAdapter, build, config_for, route

BODY = {"model": "chat", "messages": [{"role": "user", "content": "hi"}]}
# ScriptedAdapter reports 10 input and 5 output tokens; at $1 per million each:
COST = 15 / 1_000_000


@dataclass
class Traced:
    spans: InMemorySpanExporter
    tracing: Tracing

    def finished(self) -> tuple[ReadableSpan, ...]:
        return self.spans.get_finished_spans()

    def server(self) -> ReadableSpan:
        (span,) = (s for s in self.finished() if s.kind is SpanKind.SERVER)
        return span

    def attempts(self) -> list[ReadableSpan]:
        return [s for s in self.finished() if s.kind is SpanKind.CLIENT]

    def app(self, *adapters: ScriptedAdapter) -> Any:
        names = [a.name for a in adapters]
        config = config_for(names, [route("chat", *names)])
        for provider in config["providers"]:
            provider["prices"] = {f"{provider['id']}-model": {"input": 1, "output": 1}}
        gateway = build(config, {a.name: a for a in adapters}).gateway
        return create_app(gateway=gateway, auth_disabled=True, tracing=self.tracing)


@pytest.fixture
def traced() -> Iterator[Traced]:
    spans = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(spans))
    yield Traced(spans, Tracing(provider.get_tracer("test")))
    provider.shutdown()


def client_for(app: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://test",
    )


def attrs(span: ReadableSpan) -> dict[str, Any]:
    return dict(span.attributes or {})


@pytest.mark.parametrize("stream", [False, True])
async def test_chat_request_span_covers_the_entire_response(traced: Traced, stream: bool) -> None:
    app = traced.app(ScriptedAdapter("a"))
    body_chunks = 0

    async def observe_body(scope: Scope, receive: Receive, send: Send) -> None:
        async def checked_send(message: Message) -> None:
            nonlocal body_chunks
            if message["type"] == "http.response.body":
                body_chunks += 1
                assert get_current_span().is_recording()
                assert all(span.kind is not SpanKind.SERVER for span in traced.finished())
                if stream and b'"choices":' in message.get("body", b""):
                    assert traced.finished() == ()
            await send(message)

        await app(scope, receive, checked_send)

    async with client_for(observe_body) as client:
        response = await client.post("/v1/chat/completions", json={**BODY, "stream": stream})
        assert response.status_code == 200
        assert body_chunks > 1 if stream else body_chunks == 1
    async with client_for(app) as client:
        assert (await client.get("/healthz")).status_code == 200

    span = traced.server()
    assert span.name == "POST /v1/chat/completions"
    assert span.status.status_code is StatusCode.UNSET
    assert attrs(span) == {
        "http.request.method": "POST",
        "http.route": "/v1/chat/completions",
        "http.response.status_code": 200,
        "prism.request_id": response.headers["x-prism-request-id"],
        "prism.route": "chat",
        "prism.status": "success",
        "prism.cache_hit": False,
        "prism.attempts": 1,
        "prism.provider": "a",
        "prism.model": "a-model",
        "gen_ai.usage.input_tokens": 10,
        "gen_ai.usage.output_tokens": 5,
        "prism.cost_usd": pytest.approx(COST),
    }


@pytest.mark.parametrize("stream", [False, True])
async def test_a_successful_attempt_records_its_usage_and_cost(
    traced: Traced, stream: bool
) -> None:
    async with client_for(traced.app(ScriptedAdapter("a"))) as client:
        response = await client.post("/v1/chat/completions", json={**BODY, "stream": stream})
    assert response.status_code == 200
    (attempt,) = traced.attempts()
    assert attrs(attempt)["prism.attempt.outcome"] == "success"
    assert attrs(attempt)["gen_ai.usage.input_tokens"] == 10
    assert attrs(attempt)["gen_ai.usage.output_tokens"] == 5
    assert attrs(attempt)["prism.cost_usd"] == pytest.approx(COST)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("retry_after", "final_provider"), [(1, "a"), (42, "b")])
async def test_provider_retry_and_fallback_spans_share_the_request_parent(
    traced: Traced, retry_after: int, final_provider: str, stream: bool
) -> None:
    primary = ScriptedAdapter("a", errors=[RetryAfterError(429, retry_after)])
    async with client_for(traced.app(primary, ScriptedAdapter("b"))) as client:
        response = await client.post("/v1/chat/completions", json={**BODY, "stream": stream})
    assert response.status_code == 200
    assert response.headers["x-prism-provider"] == final_provider

    failed, succeeded, request = traced.finished()
    assert request.kind is SpanKind.SERVER
    assert request.context is not None
    assert attrs(request)["prism.attempts"] == 2
    for number, attempt in enumerate((failed, succeeded), start=1):
        assert attempt.name == "prism.provider.attempt"
        assert attempt.kind is SpanKind.CLIENT
        assert attempt.context is not None
        assert attempt.context.trace_id == request.context.trace_id
        assert attempt.parent == request.context
        assert attrs(attempt)["prism.attempt"] == number
        assert attrs(attempt)["prism.route"] == "chat"
        assert not attempt.events

    assert attrs(failed)["prism.provider"] == "a"
    assert attrs(failed)["prism.model"] == "a-model"
    assert attrs(failed)["error.type"] == "rate_limited"
    assert "prism.cost_usd" not in attrs(failed)  # a failed attempt reports no usage
    assert failed.status.status_code is StatusCode.ERROR
    assert attrs(succeeded)["prism.provider"] == final_provider
    assert attrs(succeeded)["prism.model"] == f"{final_provider}-model"
    assert attrs(succeeded)["prism.attempt.outcome"] == "success"


async def test_provider_attempt_span_records_a_midstream_failure(traced: Traced) -> None:
    adapter = ScriptedAdapter("a", pieces=["first", "second"], break_stream_after=1)
    async with client_for(traced.app(adapter)) as client:
        response = await client.post("/v1/chat/completions", json={**BODY, "stream": True})
    assert '"content":"first"' in response.text
    assert "upstream_unavailable" in response.text
    attempt, request = traced.finished()
    assert attempt.parent == request.context
    assert attempt.status.status_code is StatusCode.ERROR
    assert attrs(attempt)["prism.attempt.outcome"] == "error"
    assert attrs(attempt)["error.type"] == "upstream_unavailable"
    # The stream had started, so the HTTP status is 200 but the request still failed.
    assert attrs(request)["http.response.status_code"] == 200
    assert attrs(request)["prism.status"] == "upstream_unavailable"


async def test_a_request_every_provider_failed_is_a_server_error(traced: Traced) -> None:
    adapter = ScriptedAdapter("a", errors=[RetryAfterError(503, 0)] * 3)
    async with client_for(traced.app(adapter)) as client:
        response = await client.post("/v1/chat/completions", json=BODY)
    assert response.status_code == 502
    request = traced.server()
    assert request.status.status_code is StatusCode.ERROR
    assert attrs(request)["error.type"] == "502"
    assert attrs(request)["prism.status"] == "upstream_unavailable"
    assert "prism.cost_usd" not in attrs(request)


async def test_a_client_error_is_not_a_span_error(traced: Traced) -> None:
    async with client_for(traced.app(ScriptedAdapter("a"))) as client:
        response = await client.post("/v1/chat/completions", json={**BODY, "model": "nope"})
    assert response.status_code == 404
    request = traced.server()
    assert request.status.status_code is StatusCode.UNSET
    assert attrs(request)["http.response.status_code"] == 404
    assert attrs(request)["prism.status"] == "route_not_found"
    assert attrs(request)["prism.attempts"] == 0
    assert "prism.provider" not in attrs(request)
    assert traced.attempts() == []


async def test_other_endpoints_are_not_traced(traced: Traced) -> None:
    async with client_for(traced.app(ScriptedAdapter("a"))) as client:
        assert (await client.get("/v1/models")).status_code == 200
    assert traced.finished() == ()


@pytest.mark.parametrize(
    "disconnect_on", ["http.response.start", "http.response.body", "upstream_read"]
)
async def test_provider_attempt_closes_when_client_disconnects(
    traced: Traced, disconnect_on: str
) -> None:
    upstream_closed = asyncio.Event()
    upstream_waiting = asyncio.Event()
    resume_upstream = asyncio.Event()

    class ClosingAdapter(ScriptedAdapter):
        async def chat_stream(
            self, req: ChatRequest, target: Target, key: ResolvedKey | None
        ) -> AsyncIterator[ChatChunk]:
            try:
                async for chunk in super().chat_stream(req, target, key):
                    yield chunk
                    if disconnect_on == "upstream_read":
                        upstream_waiting.set()
                        await resume_upstream.wait()
            finally:
                upstream_closed.set()

    app = traced.app(ClosingAdapter("a"))

    async def disconnect(scope: Scope, receive: Receive, send: Send) -> None:
        scope["asgi"] = {"version": "3.0", "spec_version": "2.4"}

        async def disconnected_send(message: Message) -> None:
            if message["type"] == disconnect_on:
                assert traced.finished() == ()
                assert not upstream_closed.is_set()
                raise OSError("client disconnected")
            await send(message)

        await app(scope, receive, disconnected_send)

    async with client_for(disconnect) as client:
        request = client.post("/v1/chat/completions", json={**BODY, "stream": True})
        if disconnect_on == "upstream_read":
            task = asyncio.create_task(request)
            try:
                await asyncio.wait_for(upstream_waiting.wait(), timeout=3)
                assert traced.finished() == ()
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        else:
            with pytest.raises(ClientDisconnect):
                await request
    assert upstream_closed.is_set()
    attempt, request_span = traced.finished()
    assert attempt.parent == request_span.context
    assert attrs(attempt)["prism.attempt.outcome"] == "cancelled"
    assert attrs(request_span)["prism.status"] == "cancelled"
