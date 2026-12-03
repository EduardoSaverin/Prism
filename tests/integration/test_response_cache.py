from contextlib import AsyncExitStack
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fakeredis import FakeAsyncRedis, FakeServer
from redis.asyncio import Redis
from sqlalchemy import select

from prism.config import parse_config
from prism.core.context import RequestContext
from prism.core.governance.budgets import BudgetMode, BudgetPeriod, BudgetScope
from prism.core.governance.rate_limits import InMemoryRateLimiter
from prism.core.response_cache import InMemoryResponseCache, cache_skip_reason
from prism.core.types import ChatMessage, ChatRequest, ChatResponse, Choice
from prism.main import build_governance, build_usage_recorder, connect_database, create_app
from prism.store.budgets import SqlBudgetStore, create_budget
from prism.store.key_admin import create_key
from prism.store.migrate import upgrade
from prism.store.models import UsageEvent
from prism.store.redis_response_cache import RedisResponseCache
from prism.store.team_admin import create_team
from tests.scripted import ScriptedAdapter, build, config_for, route


async def test_exact_cache_preserves_governance_and_expires_per_team(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'cache.db'}"
    upgrade(url)
    pepper = "p" * 32
    env = {"PRISM_DATABASE_URL": url, "PRISM_KEY_PEPPER": pepper}
    database = connect_database(env)
    for name in ("first", "second"):
        await create_team(database.sessions, name)
    first = await create_key(
        database.sessions,
        pepper=pepper,
        team_name="first",
        name="first",
        rpm=60,
        burst_capacity=2,
        tpm=70,
    )
    second = await create_key(
        database.sessions,
        pepper=pepper,
        team_name="second",
        name="second",
        tpm=70,
    )
    budget = await create_budget(
        database.sessions,
        BudgetScope.TEAM,
        "first",
        Decimal("0.00003"),
        BudgetPeriod.MONTHLY,
        BudgetMode.HARD,
    )

    provider = ScriptedAdapter("a", reply="initial")
    config = config_for(["a"], [route("chat", "a", cache={"exact": True, "ttl_s": 60})])
    config["providers"][0]["prices"] = {"a-model": {"input": 1, "output": 1}}
    gateway = build(config, {"a": provider}).gateway
    app = create_app(
        gateway.config,
        gateway=gateway,
        governance=build_governance(env, database),
        usage=build_usage_recorder(database),
        database=database,
    )
    now = 0
    app.state.rate_limiter = InMemoryRateLimiter(clock=lambda: now * 1_000_000_000)
    app.state.response_cache = InMemoryResponseCache(clock=lambda: now)
    message = {"role": "user", "content": "hi"}
    body = {"model": "chat", "messages": [message]}

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):

        async def post(secret: str, rid: str, **changes: object) -> httpx.Response:
            return await client.post(
                "/v1/chat/completions",
                json={**body, **changes},
                headers={"Authorization": f"Bearer {secret}", "x-request-id": rid},
            )

        initial = await post(first.secret, "initial")
        assert initial.status_code == 200
        assert initial.headers["x-prism-cache"] == "miss"
        assert initial.headers["x-prism-cache-reason"] == "no_match"
        provider.reply = "fresh"
        # The first request left 55 TPM tokens. The same 70-token reservation
        # would be rejected here if the hit went through the TPM limiter.
        hit = await post(first.secret, "hit", messages=[{"content": "hi", "role": "user"}])
        assert hit.status_code == 200
        assert hit.headers["x-prism-cache"] == "hit"
        assert hit.headers["x-prism-cache-reason"] == "exact_match"
        assert hit.headers["x-prism-request-id"] == "hit"
        assert hit.json() == initial.json()
        assert len(provider.calls) == 1

        rate_limited = await post(first.secret, "rpm-denial")
        assert rate_limited.status_code == 429
        assert rate_limited.json()["error"]["code"] == "rate_limited"
        assert "request rate limit" in rate_limited.json()["error"]["message"]

        spends = {item.id: spend for item, spend in await SqlBudgetStore(database.sessions).load()}
        assert spends[budget.id].spent_usd == Decimal("0.000015")

        other_team = await post(second.secret, "other-team")
        assert other_team.status_code == 200
        assert other_team.headers["x-prism-cache"] == "miss"
        assert other_team.json()["choices"][0]["message"]["content"] == "fresh"
        now = 13
        changed = await post(second.secret, "changed", messages=[{**message, "content": "bye"}])
        assert changed.status_code == 200
        assert changed.headers["x-prism-cache"] == "miss"
        assert len(provider.calls) == 3

        now = 60
        expired = await post(first.secret, "expired")
        assert expired.status_code == 200
        assert expired.headers["x-prism-cache"] == "miss"
        assert expired.json()["choices"][0]["message"]["content"] == "fresh"
        assert len(provider.calls) == 4

        budget_denied = await post(first.secret, "budget-denial")
        assert budget_denied.status_code == 429
        assert budget_denied.json()["error"]["code"] == "budget_exceeded"
        assert len(provider.calls) == 4

    async with database.sessions() as session:
        rows = {event.request_id: event for event in await session.scalars(select(UsageEvent))}
        assert rows["hit"].cache_hit is True
        assert rows["hit"].attempts == 0
        assert rows["hit"].input_tokens == rows["hit"].output_tokens == 0
        assert rows["hit"].cost_usd == 0
        assert rows["initial"].cost_usd == Decimal("0.000015")
    await database.aclose()


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"stream": True}, "streaming"),
        ({"temperature": 0.9}, "temperature"),
        ({"tools": [{"type": "function", "function": {"name": "lookup"}}]}, "tools"),
        ({"messages": [{"role": "tool", "content": "result", "tool_call_id": "call_1"}]}, "tools"),
    ],
)
def test_exact_cache_bypasses_ineligible_requests(fields: dict[str, object], reason: str) -> None:
    config = parse_config(config_for(["a"], [route("chat", "a", cache={"exact": True})]))
    request = ChatRequest.model_validate(
        {"model": "chat", "messages": [{"role": "user", "content": "hi"}], **fields}
    )
    assert cache_skip_reason(RequestContext(request, "chat", team_id="team"), config.routes[0]) == (
        reason
    )


@pytest.mark.parametrize("use_redis", [False, True], ids=["memory", "redis"])
async def test_cache_bypass_and_config_invalidation_across_gateways(
    tmp_path: Path, request: pytest.FixtureRequest, use_redis: bool
) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'cache.db'}"
    pepper = "p" * 32
    env = {"PRISM_DATABASE_URL": url, "PRISM_KEY_PEPPER": pepper}
    if use_redis:
        env["PRISM_REDIS_URL"] = request.getfixturevalue("redis_url")
    upgrade(url)
    database = connect_database(env)
    try:
        await create_team(database.sessions, "ml")
        key = await create_key(database.sessions, pepper=pepper, team_name="ml", name="client")
    finally:
        await database.aclose()

    headers = {"Authorization": f"Bearer {key.secret}"}
    endpoint = "/v1/chat/completions"
    body = {"model": "chat", "messages": [{"role": "user", "content": "hi"}]}
    memory_cache = InMemoryResponseCache()
    async with AsyncExitStack() as stack:

        async def connect(host: str, reply: str) -> httpx.AsyncClient:
            config = config_for(["a"], [route("chat", "a", cache={"exact": True})])
            config["providers"][0]["base_url"] = f"https://{host}.example.test/v1"
            gateway = build(config, {"a": ScriptedAdapter("a", reply=reply)}).gateway
            db = connect_database(env)
            app = create_app(
                gateway.config, gateway=gateway, governance=build_governance(env, db), database=db
            )
            if not use_redis:
                app.state.response_cache = memory_cache
            await stack.enter_async_context(app.router.lifespan_context(app))
            return await stack.enter_async_context(
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
            )

        first = await connect("original", "initial")
        replica = await connect("original", "bypassed")
        changed = await connect("changed", "new provider configuration")

        initial = await first.post(endpoint, json=body, headers=headers)
        assert initial.status_code == 200
        shared = await replica.post(endpoint, json=body, headers=headers)
        assert shared.headers["x-prism-cache-reason"] == "exact_match"
        assert shared.json() == initial.json()

        bypassed = await replica.post(
            endpoint, json=body, headers={**headers, "x-prism-cache-bypass": "1"}
        )
        assert bypassed.headers["x-prism-cache-reason"] == "bypass"
        assert bypassed.json()["choices"][0]["message"]["content"] == "bypassed"
        after_bypass = await replica.post(endpoint, json=body, headers=headers)
        assert after_bypass.json() == initial.json()

        refreshed = await changed.post(endpoint, json=body, headers=headers)
        assert refreshed.headers["x-prism-cache-reason"] == "no_match"
        assert refreshed.json()["choices"][0]["message"]["content"] == "new provider configuration"
        old_replica = await replica.post(endpoint, json=body, headers=headers)
        assert old_replica.json() == initial.json()


@pytest.mark.parametrize("use_redis", [False, True], ids=["fake", "redis"])
async def test_redis_response_cache_shares_entries_and_sets_expiry(
    request: pytest.FixtureRequest, use_redis: bool
) -> None:
    response = ChatResponse(
        model="chat", choices=[Choice(message=ChatMessage(role="assistant", content="hi"))]
    )
    digest = uuid4().hex
    async with AsyncExitStack() as stack:
        if use_redis:
            url = request.getfixturevalue("redis_url")
            writer = await stack.enter_async_context(Redis.from_url(url))
            reader = await stack.enter_async_context(Redis.from_url(url))
        else:
            server = FakeServer()
            writer = await stack.enter_async_context(FakeAsyncRedis(server=server))
            reader = await stack.enter_async_context(FakeAsyncRedis(server=server))

        await RedisResponseCache(writer).put(digest, response, 60)
        cache = RedisResponseCache(reader)
        assert await cache.get(digest) == response
        [entry] = await reader.keys(f"prism:response:*:{digest}")
        assert 0 < await reader.ttl(entry) <= 60
        await reader.expire(entry, 0)
        assert await cache.get(digest) is None


async def test_redis_response_cache_treats_unavailable_store_as_miss() -> None:
    server = FakeServer()
    response = ChatResponse(
        model="chat", choices=[Choice(message=ChatMessage(role="assistant", content="hi"))]
    )
    async with FakeAsyncRedis(server=server) as client:
        cache = RedisResponseCache(client)
        await cache.put("digest", response, 60)
        server.connected = False
        assert await cache.get("digest") is None
        await cache.put("unavailable", response, 60)
        server.connected = True
        assert await cache.get("digest") == response
        assert await cache.get("unavailable") is None
