import asyncio
import os
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fakeredis import FakeAsyncRedis
from redis.asyncio import Redis
from redis.exceptions import ConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from prism.core.context import RequestContext
from prism.core.errors import ErrorKind, PrismError
from prism.core.governance.keys import KeyRecord
from prism.core.types import ChatMessage, ChatRequest, Usage
from prism.main import build_governance, connect_database, create_app
from prism.store.key_admin import create_key
from prism.store.migrate import upgrade
from prism.store.redis_rate_limits import RedisRateLimiter
from prism.store.team_admin import create_team
from tests.scripted import ScriptedAdapter, build, config_for, route


@pytest.fixture
def redis_url() -> str:
    url = os.environ.get("PRISM_TEST_REDIS_URL")
    if url is None:
        pytest.skip("Set PRISM_TEST_REDIS_URL to run the Redis integration tests.")
    return url


@pytest.mark.parametrize("metric", ["rpm", "tpm"])
@pytest.mark.parametrize("stream", [False, True])
async def test_two_gateways_share_the_last_allowance(
    tmp_path: Path, redis_url: str, metric: str, stream: bool
) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'limits.db'}"
    upgrade(url)
    pepper = "p" * 32
    env = {"PRISM_DATABASE_URL": url, "PRISM_KEY_PEPPER": pepper, "PRISM_REDIS_URL": redis_url}
    setup = connect_database(env)
    try:
        await create_team(setup.sessions, "ml")
        key = await create_key(
            setup.sessions,
            pepper=pepper,
            team_name="ml",
            name="limited",
            rpm=1 if metric == "rpm" else None,
            tpm=70 if metric == "tpm" else None,
        )
    finally:
        await setup.aclose()

    async with AsyncExitStack() as stack:
        providers = [ScriptedAdapter("a"), ScriptedAdapter("a")]
        clients = []
        for provider in providers:
            database = connect_database(env)
            gateway = build(config_for(["a"], [route("chat", "a")]), {"a": provider}).gateway
            app = create_app(
                gateway.config,
                gateway=gateway,
                governance=build_governance(env, database),
                database=database,
            )
            await stack.enter_async_context(app.router.lifespan_context(app))
            clients.append(
                await stack.enter_async_context(
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://test",
                    )
                )
            )
        body = {
            "model": "chat",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": stream,
        }
        headers = {"Authorization": f"Bearer {key.secret}"}
        responses = await asyncio.gather(
            *(client.post("/v1/chat/completions", json=body, headers=headers) for client in clients)
        )
        assert sorted(result.status_code for result in responses) == [200, 429]
        rejected = next(i for i, response in enumerate(responses) if response.status_code == 429)
        assert responses[rejected].json()["error"]["code"] == "rate_limited"
        assert int(responses[rejected].headers["Retry-After"]) > 0
        assert providers[rejected].calls == []
        assert len(providers[1 - rejected].calls) == 1

        if metric == "tpm":
            # A 15-token result leaves enough shared TPM for a smaller reservation.
            refunded = await clients[rejected].post(
                "/v1/chat/completions", json={**body, "max_tokens": 35}, headers=headers
            )
            assert refunded.status_code == 200
            assert len(providers[rejected].calls) == 1


def _request(cap: int | None = None) -> RequestContext:
    return RequestContext(
        ChatRequest(
            model="chat", messages=[ChatMessage(role="user", content="hi")], max_tokens=cap
        ),
        route_name="chat",
    )


async def test_tpm_retries_lost_settlement_reply_only_once(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    execute = Redis.execute_command
    settlements = 0

    async def lose_first_reply(self: Redis, *args: Any, **kwargs: Any) -> Any:
        nonlocal settlements
        result = await execute(self, *args, **kwargs)
        if args[0] == "EVAL" and args[5] == "settle":
            settlements += 1
            if settlements == 1:
                raise RedisTimeoutError("reply lost after applying settlement")
        return result

    async with Redis.from_url(redis_url) as first, Redis.from_url(redis_url) as second:
        monkeypatch.setattr(Redis, "execute_command", lose_first_reply)
        key = KeyRecord(id=uuid4().hex, team_id="ml", tpm=60)
        ctx = _request()
        await RedisRateLimiter(first).reserve(key, ctx)
        ctx.usage = Usage(total_tokens=40)
        await RedisRateLimiter(first).settle(ctx)
        assert settlements == 2
        assert ctx.token_reservation is None

        # One refund leaves ~20 tokens. A duplicate would leave ~40.
        limiter = RedisRateLimiter(second)
        with pytest.raises(PrismError, match="token rate limit"):
            await limiter.reserve(key, _request(25))
        await limiter.reserve(key, _request(1))


async def test_outage_fallback_and_settlement_stay_local(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def unavailable():
        raise ConnectionError("Redis unavailable before dispatch")
        yield

    async with FakeAsyncRedis() as client:
        limiter = RedisRateLimiter(client)
        key = KeyRecord(id="local", team_id="ml", rpm=1, tpm=60)
        ctx = _request()
        with monkeypatch.context() as patch:
            patch.setattr(client, "client", unavailable)
            await limiter.consume(key)
            with pytest.raises(PrismError, match="request rate limit"):
                await limiter.consume(key)
            await limiter.reserve(key, ctx)
            with pytest.raises(PrismError, match="token rate limit"):
                await limiter.reserve(key, _request())

        assert ctx.token_reservation is not None
        assert ctx.token_reservation.redis_id is None
        ctx.usage = Usage(total_tokens=15)
        await limiter.settle(ctx)

        with monkeypatch.context() as patch:
            patch.setattr(client, "client", unavailable)
            await limiter.reserve(key, _request(30))


async def test_ambiguous_redis_debit_cannot_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    operation_ids: list[str] = []
    connections = 0

    class LostReply:
        async def execute_command(self, *args: Any) -> int:
            operation_ids.append(args[4])
            raise RedisTimeoutError("Redis may have applied the debit")

    @asynccontextmanager
    async def connection():
        nonlocal connections
        connections += 1
        if connections == 2:
            raise ConnectionError("Redis unavailable before retry")
        yield LostReply()

    async with FakeAsyncRedis() as client:
        monkeypatch.setattr(client, "client", connection)
        limiter = RedisRateLimiter(client)
        with pytest.raises(PrismError) as error:
            await limiter.consume(KeyRecord(id="key", team_id="ml", rpm=1))
        assert error.value.kind is ErrorKind.RATE_LIMIT_UNAVAILABLE
        assert error.value.http_status == 503
        assert connections == 2
        assert len(operation_ids) == 1
