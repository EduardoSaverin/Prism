"""The read-only admin API, through the app, over a real (SQLite) database."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from prism.api.admin.services import AdminServices
from prism.core.governance.admin_token import AdminToken
from prism.core.governance.budgets import BudgetMode, BudgetPeriod, BudgetScope
from prism.core.usage.record import UsageRecord
from prism.main import Database, build_admin, create_app
from prism.store.admin import Sessions
from prism.store.budgets import SqlBudgetStore, create_budget
from prism.store.db import make_engine, make_session_factory
from prism.store.key_admin import create_key, revoke_key
from prism.store.migrate import upgrade
from prism.store.models import BudgetRow
from prism.store.team_admin import create_team
from prism.store.teams_and_keys import SqlTeamsAndKeys
from prism.store.usage import SqlUsageSink
from prism.store.usage_query import SqlUsageQuery

TOKEN = "admin-" + "t" * 32
PEPPER = "p" * 32
NOW = datetime(2030, 1, 1, 12, tzinfo=UTC)


@dataclass
class Setup:
    sessions: Sessions
    client: httpx.AsyncClient
    team_ids: dict[str, str]
    key_ids: dict[str, str]

    async def get(self, path: str, token: str | None = TOKEN, **params: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return await self.client.get(f"/admin/v1{path}", headers=headers, params=params)


def record(request_id: str, minute: int, team_id: str, key_id: str, **changes: Any) -> UsageRecord:
    values: dict[str, Any] = {
        "ts": NOW + timedelta(minutes=minute),
        "request_id": request_id,
        "route": "chat",
        "key_id": key_id,
        "team_id": team_id,
        "provider": "groq",
        "model": "m",
        "input_tokens": 10,
        "output_tokens": 5,
        "cost_usd": Decimal("0.000015"),
        "latency_ms": 42,
        "status": "success",
        "cache_hit": False,
        "attempts": 1,
    }
    values.update(changes)
    return UsageRecord(**values)


@pytest.fixture
async def setup(tmp_path: Path) -> AsyncIterator[Setup]:
    url = f"sqlite+aiosqlite:///{tmp_path / 'admin.db'}"
    upgrade(url)
    engine = make_engine(url)
    sessions = make_session_factory(engine)
    ml = await create_team(sessions, "ml")
    web = await create_team(sessions, "web")
    app_key = (await create_key(sessions, pepper=PEPPER, team_name="ml", name="app")).key
    old_key = (await create_key(sessions, pepper=PEPPER, team_name="web", name="old")).key
    await revoke_key(sessions, old_key.id)
    await SqlUsageSink(sessions).write(
        [
            record("r1", 0, ml.id, app_key.id),
            record("r2", 1, ml.id, app_key.id, status="rate_limited", cost_usd=0),
            record("r3", 2, web.id, old_key.id, route="code", cost_usd=Decimal("0.5")),
        ]
    )
    services = AdminServices(
        AdminToken(TOKEN),
        SqlUsageQuery(sessions),
        SqlBudgetStore(sessions),
        SqlTeamsAndKeys(sessions),
        now=lambda: NOW,
    )
    app = create_app(admin=services)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield Setup(
            sessions,
            client,
            {"ml": ml.id, "web": web.id},
            {"app": app_key.id, "old": old_key.id},
        )
    await engine.dispose()


async def test_the_admin_api_is_off_without_a_token() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/admin/v1/teams", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 401
    assert "PRISM_ADMIN_TOKEN" in response.json()["error"]["message"]


@pytest.mark.parametrize("token", [None, "wrong", TOKEN + "x", "pk-prism-not-an-admin-token"])
async def test_every_admin_route_needs_the_admin_token(setup: Setup, token: str | None) -> None:
    for path in ("/teams", "/keys", "/usage", "/usage/summary", "/budgets"):
        response = await setup.get(path, token=token)
        assert response.status_code == 401
        assert response.json()["error"]["message"] == "Invalid or missing admin token."


async def test_the_admin_token_is_not_a_virtual_key(setup: Setup) -> None:
    response = await setup.client.get("/v1/models", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 401


async def test_teams_are_listed_by_name(setup: Setup) -> None:
    response = await setup.get("/teams")
    assert response.json() == {
        "data": [
            {"id": setup.team_ids["ml"], "name": "ml"},
            {"id": setup.team_ids["web"], "name": "web"},
        ]
    }


async def test_keys_are_listed_without_their_secrets(setup: Setup) -> None:
    keys = (await setup.get("/keys")).json()["data"]
    assert [(k["name"], k["team_name"], k["status"]) for k in keys] == [
        ("app", "ml", "active"),
        ("old", "web", "revoked"),
    ]
    assert keys[0]["prefix"].startswith("pk-prism-")
    assert not {"key_hash", "secret"} & set(keys[0])

    web_only = (await setup.get("/keys", team_id=setup.team_ids["web"])).json()["data"]
    assert [k["name"] for k in web_only] == ["old"]


async def test_usage_records_page_through_with_a_cursor(setup: Setup) -> None:
    first = (await setup.get("/usage", limit=2)).json()
    assert [r["request_id"] for r in first["data"]] == ["r3", "r2"]
    assert first["data"][0]["cost_usd"] == "0.5"
    assert first["data"][0]["ts"] == "2030-01-01T12:02:00Z"
    second = (await setup.get("/usage", limit=2, cursor=first["next_cursor"])).json()
    assert [r["request_id"] for r in second["data"]] == ["r1"]
    assert second["next_cursor"] is None


async def test_usage_records_can_be_filtered(setup: Setup) -> None:
    ml = await setup.get("/usage", team_id=setup.team_ids["ml"], status="success")
    assert [r["request_id"] for r in ml.json()["data"]] == ["r1"]
    since = await setup.get("/usage", since="2030-01-01T17:31:00+05:30")
    assert [r["request_id"] for r in since.json()["data"]] == ["r3", "r2"]


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"cursor": "not-a-cursor"}, "cursor is not valid"),
        ({"since": "2030-01-02T00:00:00Z", "until": "2030-01-01T00:00:00Z"}, "since must be"),
        ({"limit": 1001}, "limit"),
        ({"since": "yesterday"}, "since"),
    ],
)
async def test_bad_usage_queries_are_400(
    setup: Setup, params: dict[str, Any], message: str
) -> None:
    response = await setup.get("/usage", **params)
    assert response.status_code == 400
    assert message in response.json()["error"]["message"]


async def test_usage_summary_totals_everything_or_per_group(setup: Setup) -> None:
    total = (await setup.get("/usage/summary")).json()
    assert total == {
        "group_by": None,
        "data": [
            {
                "group": None,
                "requests": 3,
                "succeeded": 2,
                "cache_hits": 0,
                "input_tokens": 30,
                "output_tokens": 15,
                "cost_usd": "0.500015",
            }
        ],
    }
    by_team = (await setup.get("/usage/summary", group_by="team")).json()
    assert [(row["group"], row["requests"]) for row in by_team["data"]] == [
        (setup.team_ids["web"], 1),
        (setup.team_ids["ml"], 2),
    ]
    assert (await setup.get("/usage/summary", group_by="colour")).status_code == 400


async def test_budgets_show_the_spend_of_their_current_period(setup: Setup) -> None:
    team_budget = await create_budget(
        setup.sessions, BudgetScope.TEAM, "ml", Decimal(10), BudgetPeriod.DAILY, BudgetMode.HARD
    )
    key_budget = await create_budget(
        setup.sessions,
        BudgetScope.KEY,
        setup.key_ids["app"],
        Decimal("0.5"),
        BudgetPeriod.MONTHLY,
        BudgetMode.SOFT,
    )
    async with setup.sessions() as session, session.begin():
        await session.execute(
            update(BudgetRow)
            .where(BudgetRow.id == team_budget.id)
            .values(spent_usd=Decimal("2.25"), reset_at=NOW + timedelta(hours=12))
        )
        await session.execute(
            update(BudgetRow)
            .where(BudgetRow.id == key_budget.id)
            .values(spent_usd=Decimal("0.75"), reset_at=NOW - timedelta(days=1))
        )

    budgets = {b["id"]: b for b in (await setup.get("/budgets")).json()["data"]}
    assert budgets[team_budget.id] == {
        "id": team_budget.id,
        "scope": "team",
        "scope_id": setup.team_ids["ml"],
        "mode": "hard",
        "period": "daily",
        "limit_usd": "10",
        "spent_usd": "2.25",
        "remaining_usd": "7.75",
        "reached": False,
        "resets_at": "2030-01-02T00:00:00Z",
    }
    ended = budgets[key_budget.id]
    assert (ended["spent_usd"], ended["remaining_usd"], ended["resets_at"]) == (
        "0",
        "0.5",
        "2030-02-01T00:00:00Z",
    )

    keys_only = (await setup.get("/budgets", scope="key")).json()["data"]
    assert [b["id"] for b in keys_only] == [key_budget.id]
    ml_only = (await setup.get("/budgets", scope_id=setup.team_ids["ml"])).json()["data"]
    assert [b["id"] for b in ml_only] == [team_budget.id]


async def test_the_openapi_spec_puts_admin_routes_behind_the_admin_token() -> None:
    spec = create_app().openapi()
    assert "AdminToken" in spec["components"]["securitySchemes"]
    for path, item in spec["paths"].items():
        if path.startswith("/admin/v1"):
            assert item["get"]["security"] == [{"AdminToken": []}]


def test_the_admin_api_is_built_only_when_a_token_is_set(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'x.db'}")
    database = Database(engine, make_session_factory(engine))
    assert build_admin({}, database) is None
    services = build_admin({"PRISM_ADMIN_TOKEN": TOKEN}, database)
    assert services is not None
    assert services.token.matches(TOKEN)
    with pytest.raises(ValueError, match="at least 32"):
        build_admin({"PRISM_ADMIN_TOKEN": "short"}, database)
