import asyncio
from pathlib import Path

import httpx
import pytest

from prism.config import parse_config
from prism.core.governance.rate_limits import InMemoryRateLimiter
from prism.main import build_governance, connect_database, create_app
from prism.providers.anthropic import AnthropicAdapter
from prism.providers.base import ProviderAdapter
from prism.providers.openai_compat import OpenAICompatAdapter
from prism.providers.registry import PRESETS, build_gateway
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


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [("validation", 400), ("connection", 502), ("timeout", 504), ("timeout_then_validation", 400)],
)
async def test_tpm_refund_depends_on_whether_any_attempt_may_have_sent(
    tmp_path: Path, stream: bool, failure: str, expected_status: int
) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'tpm-failures.db'}"
    upgrade(url)
    pepper = "p" * 32
    env = {"PRISM_DATABASE_URL": url, "PRISM_KEY_PEPPER": pepper}
    database = connect_database(env)
    await create_team(database.sessions, "ml")
    key = await create_key(database.sessions, pepper=pepper, team_name="ml", name="app", tpm=70)
    providers = ["a", "b"] if failure == "timeout_then_validation" else ["b"]
    config = parse_config(
        config_for(providers, [route("chat", *providers, retry={"max_retries": 0})])
    )
    transport_calls: list[str] = []

    def fail_transport(request: httpx.Request) -> httpx.Response:
        transport_calls.append(request.url.path)
        if failure == "connection":
            raise httpx.ConnectError("connection refused", request=request)
        raise httpx.ReadTimeout("timed out waiting for provider", request=request)

    body = {
        "model": "chat",
        "messages": [{"role": "user", "content": "hi"}],
        "n": 1 if failure in {"connection", "timeout"} else 2,
        "stream": stream,
    }
    headers = {"Authorization": f"Bearer {key.secret}"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_transport)) as upstream:
        adapters: dict[str, ProviderAdapter] = {
            "a": OpenAICompatAdapter("a", PRESETS[config.providers[0].kind], client=upstream),
            "b": AnthropicAdapter("b", client=upstream),
        }
        gateway = build_gateway(config, env, adapter_factory=lambda provider: adapters[provider.id])
        app = create_app(
            config, gateway=gateway, governance=build_governance(env, database), database=database
        )
        app.state.rate_limiter = InMemoryRateLimiter(clock=lambda: 0)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            first = await client.post("/v1/chat/completions", json=body, headers=headers)
            assert first.status_code == expected_status
            first_calls = 0 if failure == "validation" else 1
            assert len(transport_calls) == first_calls
            second = await client.post(
                "/v1/chat/completions", json={**body, "n": 1}, headers=headers
            )
            if failure == "validation":
                assert second.status_code == 504
                assert len(transport_calls) == first_calls + 1
            elif failure == "connection":
                assert second.status_code == 502
                assert len(transport_calls) == first_calls + 1
            else:
                assert second.status_code == 429
                assert "token rate limit" in second.json()["error"]["message"]
                assert len(transport_calls) == first_calls
