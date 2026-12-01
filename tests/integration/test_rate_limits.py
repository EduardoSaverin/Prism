import asyncio
from pathlib import Path

import httpx
import pytest

from prism.core.governance.rate_limits import InMemoryRateLimiter
from prism.main import build_governance, connect_database, create_app
from prism.store.key_admin import create_key
from prism.store.migrate import upgrade
from prism.store.team_admin import create_team
from tests.scripted import ScriptedAdapter, build, config_for, route


@pytest.mark.parametrize("stream", [False, True])
async def test_rpm_burst_refill_and_key_isolation(tmp_path: Path, stream: bool) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'rpm.db'}"
    upgrade(url)
    pepper = "p" * 32
    env = {"PRISM_DATABASE_URL": url, "PRISM_KEY_PEPPER": pepper}
    database = connect_database(env)
    await create_team(database.sessions, "ml")
    burst = await create_key(
        database.sessions, pepper=pepper, team_name="ml", name="burst", rpm=60, burst_capacity=5
    )
    default = await create_key(
        database.sessions, pepper=pepper, team_name="ml", name="default", rpm=20
    )
    provider = ScriptedAdapter("a")
    gateway = build(config_for(["a"], [route("chat", "a")]), {"a": provider}).gateway
    app = create_app(
        gateway.config,
        gateway=gateway,
        governance=build_governance(env, database),
        database=database,
    )
    now_ns = 0
    app.state.rate_limiter = InMemoryRateLimiter(clock=lambda: now_ns)
    body = {"model": "chat", "messages": [{"role": "user", "content": "hi"}], "stream": stream}

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):

        async def post(secret: str) -> httpx.Response:
            return await client.post(
                "/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {secret}"}
            )

        responses = await asyncio.gather(*(post(burst.secret) for _ in range(6)))
        assert sorted(response.status_code for response in responses) == [200] * 5 + [429]
        denied = next(response for response in responses if response.status_code == 429)
        assert denied.json()["error"]["code"] == "rate_limited"
        assert denied.headers["Retry-After"] == "1"
        assert len(provider.calls) == 5

        assert (await post(default.secret)).status_code == 200
        now_ns = 800_000_000
        denied = await post(default.secret)
        assert denied.status_code == 429
        assert denied.headers["Retry-After"] == "3"

        now_ns = 999_999_999
        assert (await post(burst.secret)).status_code == 429
        now_ns += 1
        assert (await post(burst.secret)).status_code == 200
        assert (await post(burst.secret)).status_code == 429
        assert (await post(default.secret)).status_code == 429
        now_ns = 3_000_000_000
        assert (await post(default.secret)).status_code == 200
        assert len(provider.calls) == 8


@pytest.mark.parametrize("stream", [False, True])
async def test_tpm_blocks_with_rpm_remaining_and_refunds_unused_tokens(
    tmp_path: Path, stream: bool
) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'tpm.db'}"
    upgrade(url)
    pepper = "p" * 32
    env = {"PRISM_DATABASE_URL": url, "PRISM_KEY_PEPPER": pepper}
    database = connect_database(env)
    await create_team(database.sessions, "ml")
    key = await create_key(
        database.sessions,
        pepper=pepper,
        team_name="ml",
        name="both",
        rpm=60,
        burst_capacity=5,
        tpm=70,
    )
    provider = ScriptedAdapter("a")
    gateway = build(config_for(["a"], [route("chat", "a")]), {"a": provider}).gateway
    app = create_app(
        gateway.config,
        gateway=gateway,
        governance=build_governance(env, database),
        database=database,
    )
    now_ns = 0
    app.state.rate_limiter = InMemoryRateLimiter(clock=lambda: now_ns)
    headers = {"Authorization": f"Bearer {key.secret}"}
    body = {
        "model": "chat",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 35,
        "stream": stream,
    }

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        # Each reservation exceeds 40 tokens. Actual usage is 15, so the second
        # request fits only after unused tokens from the first are returned.
        for _ in range(2):
            response = await client.post("/v1/chat/completions", json=body, headers=headers)
            assert response.status_code == 200
            if stream:
                assert "data: [DONE]" in response.text

        denied = await client.post("/v1/chat/completions", json=body, headers=headers)
        assert denied.status_code == 429
        assert denied.json()["error"]["code"] == "rate_limited"
        assert "token rate limit" in denied.json()["error"]["message"]
        assert int(denied.headers["Retry-After"]) > 0
        assert len(provider.calls) == 2

        now_ns = int(denied.headers["Retry-After"]) * 1_000_000_000
        assert (
            await client.post("/v1/chat/completions", json=body, headers=headers)
        ).status_code == 200
        assert len(provider.calls) == 3
