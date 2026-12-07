import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode, get_current_span
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send

from prism.config import ConfigError, PrismConfig, load_config, parse_config
from prism.core.gateway import Gateway
from prism.core.governance.keys import (
    Authenticator,
    InMemoryKeyCache,
    KeyRecord,
    generate_key,
    hash_key,
)
from prism.core.types import ChatChunk, ChatRequest, ResolvedKey, Target
from prism.core.usage.batching import BatchingUsageRecorder
from prism.core.usage.record import UsageRecord
from prism.main import Governance, create_app
from prism.providers.fake import FakeProviderError
from prism.providers.registry import build_gateway
from tests.scripted import RetryAfterError, ScriptedAdapter, build, config_for, route

BODY = {"model": "chat", "messages": [{"role": "user", "content": "hi"}]}


def client_for(app: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://test",
    )


PEPPER = "p" * 32


class DictLookup:
    def __init__(self) -> None:
        self.records: dict[str, KeyRecord] = {}

    def add(self, record: KeyRecord) -> str:
        secret = generate_key()
        self.records[hash_key(secret, PEPPER)] = record
        return secret

    async def find_by_hash(self, key_hash: str) -> KeyRecord | None:
        return self.records.get(key_hash)


def app_with(
    *adapters: ScriptedAdapter,
    lookup: DictLookup | None = None,
    routes: tuple[str, ...] = ("chat",),
    **route_extra: Any,
) -> Any:
    """An app over scripted adapters. Without a lookup, authentication is off."""
    names = [a.name for a in adapters]
    h = build(
        config_for(names, [route(r, *names, **route_extra) for r in routes]),
        {a.name: a for a in adapters},
    )
    if lookup is None:
        return create_app(h.gateway.config, gateway=h.gateway, auth_disabled=True)
    governance = Governance(Authenticator(lookup, InMemoryKeyCache(), PEPPER))
    return create_app(h.gateway.config, gateway=h.gateway, governance=governance)


def bearer(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def sse_events(text: str) -> list[str]:
    return [line.removeprefix("data: ") for line in text.split("\n\n") if line.startswith("data: ")]


async def test_chat_completion_returns_the_answer_and_prism_headers() -> None:
    async with client_for(app_with(ScriptedAdapter("a", reply="hello"))) as client:
        response = await client.post(
            "/v1/chat/completions", json=BODY, headers={"x-request-id": "req-123"}
        )
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["model"] == "chat"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "hello"}
    assert body["usage"]["total_tokens"] == 15
    assert response.headers["x-prism-request-id"] == "req-123"
    assert response.headers["x-prism-provider"] == "a"
    assert response.headers["x-prism-model"] == "a-model"
    assert response.headers["x-prism-cache"] == "miss"


@pytest.mark.parametrize("stream", [False, True])
async def test_chat_request_span_covers_the_entire_response(stream: bool) -> None:
    spans = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(spans))
    gateway = build(config_for(["a"], [route("chat", "a")]), {"a": ScriptedAdapter("a")}).gateway
    app = create_app(gateway=gateway, auth_disabled=True, tracer=provider.get_tracer("test"))
    body_chunks = 0

    async def observe_body(scope: Scope, receive: Receive, send: Send) -> None:
        async def checked_send(message: Message) -> None:
            nonlocal body_chunks
            if message["type"] == "http.response.body":
                body_chunks += 1
                assert get_current_span().is_recording()
                assert all(span.kind is not SpanKind.SERVER for span in spans.get_finished_spans())
                if stream and b'"choices":' in message.get("body", b""):
                    assert spans.get_finished_spans() == ()
            await send(message)

        await app(scope, receive, checked_send)

    try:
        async with client_for(observe_body) as client:
            response = await client.post("/v1/chat/completions", json={**BODY, "stream": stream})
            assert response.status_code == 200
            assert body_chunks > 1 if stream else body_chunks == 1
        async with client_for(app) as client:
            assert (await client.get("/healthz")).status_code == 200

        (span,) = (s for s in spans.get_finished_spans() if s.kind is SpanKind.SERVER)
        assert span.name == "POST /v1/chat/completions"
        assert span.attributes == {
            "http.request.method": "POST",
            "http.route": "/v1/chat/completions",
            "prism.request_id": response.headers["x-prism-request-id"],
        }
    finally:
        provider.shutdown()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("retry_after", "final_provider"), [(1, "a"), (42, "b")])
async def test_provider_retry_and_fallback_spans_share_the_request_parent(
    retry_after: int, final_provider: str, stream: bool
) -> None:
    spans = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(spans))
    primary = ScriptedAdapter("a", errors=[RetryAfterError(429, retry_after)])
    gateway = build(
        config_for(["a", "b"], [route("chat", "a", "b")]),
        {"a": primary, "b": ScriptedAdapter("b")},
    ).gateway
    app = create_app(gateway=gateway, auth_disabled=True, tracer=provider.get_tracer("test"))

    try:
        async with client_for(app) as client:
            response = await client.post("/v1/chat/completions", json={**BODY, "stream": stream})
        assert response.status_code == 200
        assert response.headers["x-prism-provider"] == final_provider

        failed, succeeded, request = spans.get_finished_spans()
        assert request.kind is SpanKind.SERVER
        assert request.context is not None
        for number, attempt in enumerate((failed, succeeded), start=1):
            assert attempt.name == "prism.provider.attempt"
            assert attempt.kind is SpanKind.CLIENT
            assert attempt.context is not None
            assert attempt.context.trace_id == request.context.trace_id
            assert attempt.parent == request.context
            assert attempt.attributes is not None
            assert attempt.attributes["prism.attempt"] == number
            assert attempt.attributes["prism.route"] == "chat"
            assert not attempt.events

        assert failed.attributes is not None
        assert failed.attributes["prism.provider"] == "a"
        assert failed.attributes["prism.model"] == "a-model"
        assert failed.attributes["error.type"] == "rate_limited"
        assert failed.status.status_code is StatusCode.ERROR
        assert succeeded.attributes is not None
        assert succeeded.attributes["prism.provider"] == final_provider
        assert succeeded.attributes["prism.model"] == f"{final_provider}-model"
        assert succeeded.attributes["prism.attempt.outcome"] == "success"
    finally:
        provider.shutdown()


async def test_provider_attempt_span_records_a_midstream_failure() -> None:
    spans = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(spans))
    adapter = ScriptedAdapter("a", pieces=["first", "second"], break_stream_after=1)
    gateway = build(config_for(["a"], [route("chat", "a")]), {"a": adapter}).gateway
    app = create_app(gateway=gateway, auth_disabled=True, tracer=provider.get_tracer("test"))

    try:
        async with client_for(app) as client:
            response = await client.post("/v1/chat/completions", json={**BODY, "stream": True})
        assert '"content":"first"' in response.text
        assert "upstream_unavailable" in response.text
        attempt, request = spans.get_finished_spans()
        assert attempt.parent == request.context
        assert attempt.status.status_code is StatusCode.ERROR
        assert attempt.attributes is not None
        assert attempt.attributes["prism.attempt.outcome"] == "error"
        assert attempt.attributes["error.type"] == "upstream_unavailable"
    finally:
        provider.shutdown()


@pytest.mark.parametrize(
    "disconnect_on", ["http.response.start", "http.response.body", "upstream_read"]
)
async def test_provider_attempt_closes_when_client_disconnects(disconnect_on: str) -> None:
    spans = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(spans))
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

    gateway = build(config_for(["a"], [route("chat", "a")]), {"a": ClosingAdapter("a")}).gateway
    app = create_app(gateway=gateway, auth_disabled=True, tracer=provider.get_tracer("test"))

    async def disconnect(scope: Scope, receive: Receive, send: Send) -> None:
        scope["asgi"] = {"version": "3.0", "spec_version": "2.4"}

        async def disconnected_send(message: Message) -> None:
            if message["type"] == disconnect_on:
                assert spans.get_finished_spans() == ()
                assert not upstream_closed.is_set()
                raise OSError("client disconnected")
            await send(message)

        await app(scope, receive, disconnected_send)

    try:
        async with client_for(disconnect) as client:
            request = client.post("/v1/chat/completions", json={**BODY, "stream": True})
            if disconnect_on == "upstream_read":
                task = asyncio.create_task(request)
                try:
                    await asyncio.wait_for(upstream_waiting.wait(), timeout=3)
                    assert spans.get_finished_spans() == ()
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
            else:
                with pytest.raises(ClientDisconnect):
                    await request
        assert upstream_closed.is_set()
        attempt, request = spans.get_finished_spans()
        assert attempt.parent == request.context
        assert attempt.attributes is not None
        assert attempt.attributes["prism.attempt.outcome"] == "cancelled"
    finally:
        provider.shutdown()


async def test_the_cost_is_not_sent_to_the_client() -> None:
    config = config_for(["a"], [route("chat", "a")])
    config["providers"][0]["prices"] = {"a-model": {"input": 1, "output": 1}}
    h = build(config, {"a": ScriptedAdapter("a")})
    app = create_app(h.gateway.config, gateway=h.gateway, auth_disabled=True)
    async with client_for(app) as client:
        response = await client.post("/v1/chat/completions", json=BODY)
    assert response.status_code == 200
    assert not any("cost" in name for name in response.headers)
    assert "cost" not in response.text


async def test_an_unsafe_request_id_is_replaced() -> None:
    async with client_for(app_with(ScriptedAdapter("a"))) as client:
        response = await client.post(
            "/v1/chat/completions", json=BODY, headers={"x-request-id": "bad id\nx"}
        )
    assert response.headers["x-prism-request-id"] != "bad id\nx"
    assert len(response.headers["x-prism-request-id"]) == 32


async def test_streaming_sends_sse_chunks_and_done() -> None:
    adapter = ScriptedAdapter("a", pieces=["Hel", "lo"])
    async with client_for(app_with(adapter)) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={**BODY, "stream": True, "stream_options": {"include_usage": True}},
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-prism-provider"] == "a"
    events = sse_events(response.text)
    assert events[-1] == "[DONE]"
    chunks = [json.loads(e) for e in events[:-1]]
    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
    assert text == "Hello"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"]["prompt_tokens"] == 10


async def test_a_stream_that_fails_midway_ends_with_an_error_event() -> None:
    adapter = ScriptedAdapter("a", pieces=["one", "two"], break_stream_after=1)
    async with client_for(app_with(adapter)) as client:
        response = await client.post("/v1/chat/completions", json={**BODY, "stream": True})
    events = sse_events(response.text)
    assert "[DONE]" not in events
    error = json.loads(events[-1])["error"]
    assert error["code"] == "upstream_unavailable"


async def test_a_stream_that_cannot_start_is_a_normal_error_response() -> None:
    adapter = ScriptedAdapter("a", errors=[FakeProviderError(400, "bad request")])
    async with client_for(app_with(adapter)) as client:
        response = await client.post("/v1/chat/completions", json={**BODY, "stream": True})
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


async def test_rate_limits_return_429_with_retry_after() -> None:
    adapter = ScriptedAdapter("a", errors=[RetryAfterError(429, 42)])
    async with client_for(app_with(adapter)) as client:
        response = await client.post("/v1/chat/completions", json=BODY)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "42"
    assert response.json() == {
        "error": {"message": "HTTP 429", "type": "rate_limit_error", "code": "rate_limited"}
    }
    assert "x-prism-request-id" in response.headers


async def test_an_unknown_model_is_a_404() -> None:
    async with client_for(app_with(ScriptedAdapter("a"))) as client:
        response = await client.post("/v1/chat/completions", json={**BODY, "model": "gpt-9"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


async def test_an_invalid_body_is_a_400_in_openai_format() -> None:
    async with client_for(app_with(ScriptedAdapter("a"))) as client:
        response = await client.post("/v1/chat/completions", json={"model": "chat"})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert "messages" in error["message"]


async def test_models_lists_the_routes() -> None:
    async with client_for(app_with(ScriptedAdapter("a"))) as client:
        body = (await client.get("/v1/models")).json()
    assert body["object"] == "list"
    assert [m["id"] for m in body["data"]] == ["chat"]


async def test_yaml_reload_changes_cache_keys_and_keeps_the_active_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream_started = asyncio.Event()
    release_stream = asyncio.Event()
    old_closed = asyncio.Event()
    reload_rejected = asyncio.Event()
    replacement_built = asyncio.Event()

    class PausedAdapter(ScriptedAdapter):
        async def chat_stream(
            self, req: ChatRequest, target: Target, key: ResolvedKey | None
        ) -> AsyncIterator[ChatChunk]:
            async for chunk in super().chat_stream(req, target, key):
                yield chunk
                stream_started.set()
                await release_stream.wait()
                assert not self.closed

        async def aclose(self) -> None:
            await super().aclose()
            old_closed.set()

    def save_config(*providers: str) -> None:
        routes = [route("chat", providers[0], cache={"exact": True})]
        if len(providers) > 1:
            routes.append(route("second", providers[1]))
        pending = path.with_suffix(".tmp")
        pending.write_text(json.dumps(config_for(list(providers), routes)), encoding="utf-8")
        pending.replace(path)

    path = tmp_path / "prism.yaml"
    save_config("old")
    old = PausedAdapter("old", reply="original")
    new = ScriptedAdapter("new", reply="updated")
    adapters = {"new": new, "extra": ScriptedAdapter("extra")}
    config = load_config(path)
    gateway = build_gateway(config, {}, adapter_factory=lambda _: old)

    def build_replacement(config: PrismConfig, env: Mapping[str, str]) -> Gateway:
        replacement = build_gateway(config, env, adapter_factory=lambda p: adapters[p.id])
        replacement_built.set()
        return replacement

    monkeypatch.setattr("prism.runtime.build_gateway", build_replacement)
    monkeypatch.setattr("prism.runtime.log.warning", lambda *_: reload_rejected.set())
    lookup = DictLookup()
    headers = bearer(lookup.add(KeyRecord(id="k1", team_id="t1")))
    app = create_app(
        config,
        gateway=gateway,
        config_path=path,
        governance=Governance(Authenticator(lookup, InMemoryKeyCache(), PEPPER)),
    )
    endpoint = "/v1/chat/completions"
    async with app.router.lifespan_context(app), client_for(app) as client:
        initial = await client.post(endpoint, json=BODY, headers=headers)
        assert initial.headers["x-prism-cache-reason"] == "no_match"

        path.write_text("invalid: [", encoding="utf-8")
        await asyncio.wait_for(reload_rejected.wait(), timeout=3)
        cached = await client.post(endpoint, json=BODY, headers=headers)
        assert cached.headers["x-prism-cache-reason"] == "exact_match"
        assert cached.json() == initial.json()

        async with asyncio.TaskGroup() as tasks:
            stream = tasks.create_task(
                client.post(endpoint, json={**BODY, "stream": True}, headers=headers)
            )
            try:
                await asyncio.wait_for(stream_started.wait(), timeout=3)
                save_config("new", "extra")
                await asyncio.wait_for(replacement_built.wait(), timeout=3)
                assert (await client.get("/readyz")).json()["routes"] == 2
                models = await client.get("/v1/models", headers=headers)
                assert [model["id"] for model in models.json()["data"]] == ["chat", "second"]
                refreshed = await client.post(endpoint, json=BODY, headers=headers)
                assert refreshed.headers["x-prism-cache-reason"] == "no_match"
                assert refreshed.json()["choices"][0]["message"]["content"] == "updated"
                assert not old.closed
            finally:
                release_stream.set()

        assert '"content":"original"' in stream.result().text
        assert "data: [DONE]" in stream.result().text
        await asyncio.wait_for(old_closed.wait(), timeout=3)
        assert not new.closed
    assert new.closed


async def test_without_a_config_there_are_no_models_and_chat_is_404() -> None:
    async with client_for(create_app(auth_disabled=True)) as client:
        assert (await client.get("/v1/models")).json()["data"] == []
        response = await client.post("/v1/chat/completions", json=BODY)
    assert response.status_code == 404


async def test_a_virtual_key_is_required() -> None:
    lookup = DictLookup()
    secret = lookup.add(KeyRecord(id="k1", team_id="t1"))
    async with client_for(app_with(ScriptedAdapter("a"), lookup=lookup)) as client:
        missing = await client.post("/v1/chat/completions", json=BODY)
        wrong = await client.get("/v1/models", headers=bearer("pk-prism-not-a-real-key"))
        not_ours = await client.get("/v1/models", headers=bearer("sk-something-else"))
        right = await client.post("/v1/chat/completions", json=BODY, headers=bearer(secret))
        health = await client.get("/healthz")
    assert missing.status_code == wrong.status_code == not_ours.status_code == 401
    assert missing.json()["error"]["code"] == "invalid_api_key"
    assert right.status_code == 200
    assert health.status_code == 200


async def test_without_governance_every_v1_request_is_refused() -> None:
    async with client_for(create_app()) as client:
        models = await client.get("/v1/models")
        health = await client.get("/healthz")
    assert models.status_code == 401
    assert health.status_code == 200


async def test_a_revoked_or_expired_key_is_refused() -> None:
    lookup = DictLookup()
    past = datetime.now(UTC) - timedelta(minutes=1)
    revoked = lookup.add(KeyRecord(id="k1", team_id="t1", revoked_at=past))
    expired = lookup.add(KeyRecord(id="k2", team_id="t1", expires_at=past))
    async with client_for(app_with(ScriptedAdapter("a"), lookup=lookup)) as client:
        r1 = await client.post("/v1/chat/completions", json=BODY, headers=bearer(revoked))
        r2 = await client.post("/v1/chat/completions", json=BODY, headers=bearer(expired))
    assert r1.status_code == r2.status_code == 401
    assert "revoked" in r1.json()["error"]["message"]
    assert "expired" in r2.json()["error"]["message"]


async def test_a_key_can_only_use_its_allowed_routes() -> None:
    lookup = DictLookup()
    secret = lookup.add(KeyRecord(id="k1", team_id="t1", allowed_routes=("chat",)))
    app = app_with(ScriptedAdapter("a"), lookup=lookup, routes=("chat", "other"))
    async with client_for(app) as client:
        allowed = await client.post("/v1/chat/completions", json=BODY, headers=bearer(secret))
        denied = await client.post(
            "/v1/chat/completions", json={**BODY, "model": "other"}, headers=bearer(secret)
        )
        models = (await client.get("/v1/models", headers=bearer(secret))).json()
    assert allowed.status_code == 200
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "permission_denied"
    assert [m["id"] for m in models["data"]] == ["chat"]


async def test_a_key_with_no_route_list_sees_every_route() -> None:
    lookup = DictLookup()
    secret = lookup.add(KeyRecord(id="k1", team_id="t1"))
    app = app_with(ScriptedAdapter("a"), lookup=lookup, routes=("chat", "other"))
    async with client_for(app) as client:
        models = (await client.get("/v1/models", headers=bearer(secret))).json()
    assert [m["id"] for m in models["data"]] == ["chat", "other"]


async def test_the_openapi_spec_documents_the_v1_routes_and_auth() -> None:
    async with client_for(app_with(ScriptedAdapter("a"))) as client:
        spec = (await client.get("/openapi.json")).json()
    chat = spec["paths"]["/v1/chat/completions"]["post"]
    assert chat["security"]
    assert "ChatRequest" in json.dumps(chat["requestBody"])


async def test_the_example_config_builds_a_real_gateway(example_config_path: Path) -> None:
    gateway = build_gateway(load_config(example_config_path), {"GROQ_KEY_1": "x"})
    assert gateway.route_names() == ["fast-chat"]
    assert {a.name for a in gateway.adapters.values()} == {"groq", "gemini", "local-ollama"}
    await gateway.aclose()


def test_a_policy_from_a_later_phase_is_a_config_error() -> None:
    config = parse_config(config_for(["a"], [route("chat", "a", policy="cost")]))
    with pytest.raises(ConfigError, match="not available yet"):
        build_gateway(config, {})


def test_a_retired_provider_is_a_config_error() -> None:
    config = parse_config(
        {
            "providers": [{"id": "gh", "kind": "github_models", "keys": [{"env": "GH"}]}],
            "routes": [{"name": "chat", "targets": [{"provider": "gh", "model": "m"}]}],
        }
    )
    with pytest.raises(ConfigError, match="retired"):
        build_gateway(config, {})


def _upstream(request: httpx.Request) -> httpx.Response:
    payload = json.loads(request.content)
    assert request.headers["authorization"] == "Bearer groq-secret"
    assert payload["model"] == "llama-test"
    if not payload.get("stream"):
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1,
                "model": "llama-test",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "real hello"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            },
        )
    base = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "llama-test"}
    lines = [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}}]},
        {**base, "choices": [{"index": 0, "delta": {"content": "real "}}]},
        {**base, "choices": [{"index": 0, "delta": {"content": "stream"}}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {**base, "choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2}},
    ]
    body = "".join(f"data: {json.dumps(line)}\n\n" for line in lines) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)


async def test_end_to_end_through_a_real_adapter() -> None:
    from prism.providers.openai_compat import OpenAICompatAdapter
    from prism.providers.registry import PRESETS

    config = parse_config(
        {
            "providers": [{"id": "groq", "kind": "groq", "keys": [{"env": "GROQ"}]}],
            "routes": [{"name": "chat", "targets": [{"provider": "groq", "model": "llama-test"}]}],
        }
    )
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(_upstream))
    gateway = build_gateway(
        config,
        {"GROQ": "groq-secret"},
        adapter_factory=lambda p: OpenAICompatAdapter(p.id, PRESETS[p.kind], client=upstream),
    )
    async with client_for(create_app(config, gateway=gateway, auth_disabled=True)) as client:
        plain = await client.post("/v1/chat/completions", json=BODY)
        streamed = await client.post("/v1/chat/completions", json={**BODY, "stream": True})
    await upstream.aclose()

    assert plain.status_code == 200
    assert plain.json()["choices"][0]["message"]["content"] == "real hello"
    assert plain.json()["model"] == "chat"
    events = sse_events(streamed.text)
    chunks = [json.loads(e) for e in events[:-1]]
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in chunks) == "real stream"
    assert all("usage" not in c for c in chunks)
    assert events[-1] == "[DONE]"


async def test_the_app_starts_and_stops_governance_services() -> None:
    events: list[str] = []

    class Recorder:
        def __init__(self, name: str) -> None:
            self.name = name

        async def start(self) -> None:
            events.append(f"start {self.name}")

        async def aclose(self) -> None:
            events.append(f"stop {self.name}")

    governance = Governance(
        Authenticator(DictLookup(), InMemoryKeyCache(), PEPPER),
        [Recorder("watcher"), Recorder("db")],
    )
    app = create_app(governance=governance)
    async with app.router.lifespan_context(app):
        assert events == ["start watcher", "start db"]
    assert events[2:] == ["stop db", "stop watcher"]


class _ListSink:
    def __init__(self) -> None:
        self.records: list[UsageRecord] = []

    async def write(self, records: Sequence[UsageRecord]) -> None:
        self.records.extend(records)


async def _recorded(*adapters: ScriptedAdapter, body: dict[str, Any]) -> list[UsageRecord]:
    """Send one request through an app with a usage recorder; return what it recorded."""
    names = [a.name for a in adapters]
    config = config_for(names, [route("chat", *names)])
    for entry in config["providers"]:
        entry["prices"] = {f"{entry['id']}-model": {"input": 2, "output": 6}}
    h = build(config, {a.name: a for a in adapters})
    sink = _ListSink()
    recorder = BatchingUsageRecorder(sink)
    app = create_app(h.gateway.config, gateway=h.gateway, usage=recorder, auth_disabled=True)
    async with client_for(app) as client:
        await client.post("/v1/chat/completions", json=body)
    await recorder.flush()
    return sink.records


async def test_a_successful_request_is_recorded_with_its_cost() -> None:
    (record,) = await _recorded(ScriptedAdapter("a"), body=BODY)
    assert (record.route, record.provider, record.model) == ("chat", "a", "a-model")
    assert (record.input_tokens, record.output_tokens) == (10, 5)
    assert record.cost_usd == Decimal("0.00005")
    assert (record.status, record.attempts, record.cache_hit) == ("success", 1, False)


async def test_a_failed_request_is_recorded_with_its_error() -> None:
    failing = ScriptedAdapter("a", errors=[FakeProviderError(400)])
    (record,) = await _recorded(failing, body=BODY)
    assert (record.status, record.provider, record.cost_usd) == ("invalid_request", "a", 0)


async def test_an_unknown_route_is_recorded() -> None:
    (record,) = await _recorded(ScriptedAdapter("a"), body={**BODY, "model": "nope"})
    assert (record.route, record.status, record.provider) == ("nope", "route_not_found", None)


async def test_a_stream_is_recorded_when_it_ends() -> None:
    (record,) = await _recorded(ScriptedAdapter("a"), body={**BODY, "stream": True})
    assert (record.status, record.output_tokens) == ("success", 5)
    assert record.cost_usd == Decimal("0.00005")


async def test_a_stream_that_breaks_is_recorded_with_its_error() -> None:
    broken = ScriptedAdapter("a", pieces=["one", "two"], break_stream_after=1)
    (record,) = await _recorded(broken, body={**BODY, "stream": True})
    assert record.status == "upstream_unavailable"


async def test_a_stream_that_never_starts_is_recorded() -> None:
    failing = ScriptedAdapter("a", errors=[FakeProviderError(400)])
    (record,) = await _recorded(failing, body={**BODY, "stream": True})
    assert record.status == "invalid_request"


async def test_a_broken_recorder_never_breaks_the_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Broken(BatchingUsageRecorder):
        def record(self, record: UsageRecord) -> None:
            raise RuntimeError("recorder bug")

    h = build(config_for(["a"], [route("chat", "a")]), {"a": ScriptedAdapter("a")})
    app = create_app(
        h.gateway.config, gateway=h.gateway, usage=Broken(_ListSink()), auth_disabled=True
    )
    async with client_for(app) as client:
        response = await client.post("/v1/chat/completions", json=BODY)
    assert response.status_code == 200
    assert "Could not record usage" in caplog.text


async def test_without_a_recorder_nothing_is_recorded() -> None:
    async with client_for(app_with(ScriptedAdapter("a"))) as client:
        response = await client.post("/v1/chat/completions", json=BODY)
    assert response.status_code == 200
