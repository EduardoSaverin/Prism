"""Response bodies of the admin API. Dollar amounts are decimal strings, never floats."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel

from prism.core.governance.budget_status import BudgetStatus
from prism.core.governance.budgets import BudgetMode, BudgetPeriod, BudgetScope
from prism.core.governance.teams_and_keys import KeyEntry, TeamEntry
from prism.core.usage.query import StoredUsage, UsageGroup, UsageTotals


def usd(amount: Decimal) -> str:
    """Plain decimal notation without trailing zeros: "10", "0.000015"."""
    return format(amount.normalize(), "f")


class TeamOut(BaseModel):
    id: str
    name: str

    @classmethod
    def of(cls, team: TeamEntry) -> TeamOut:
        return cls(id=team.id, name=team.name)


class TeamList(BaseModel):
    data: list[TeamOut]


class KeyOut(BaseModel):
    id: str
    prefix: str
    name: str
    team_id: str
    team_name: str
    routes: list[str]
    status: str
    created_at: datetime
    expires_at: datetime | None
    rpm: int | None
    tpm: int | None

    @classmethod
    def of(cls, key: KeyEntry) -> KeyOut:
        return cls(
            id=key.id,
            prefix=key.prefix,
            name=key.name,
            team_id=key.team_id,
            team_name=key.team_name,
            routes=key.routes,
            status=key.status,
            created_at=key.created_at,
            expires_at=key.expires_at,
            rpm=key.rpm,
            tpm=key.tpm,
        )


class KeyList(BaseModel):
    data: list[KeyOut]


class UsageOut(BaseModel):
    id: str
    ts: datetime
    request_id: str
    route: str
    key_id: str | None
    team_id: str | None
    provider: str | None
    model: str | None
    input_tokens: int
    output_tokens: int
    cost_usd: str
    latency_ms: int
    status: str
    cache_hit: bool
    attempts: int
    budget_threshold: int | None

    @classmethod
    def of(cls, stored: StoredUsage) -> UsageOut:
        r = stored.record
        return cls(
            id=stored.id,
            ts=r.ts,
            request_id=r.request_id,
            route=r.route,
            key_id=r.key_id,
            team_id=r.team_id,
            provider=r.provider,
            model=r.model,
            input_tokens=r.input_tokens,
            output_tokens=r.output_tokens,
            cost_usd=usd(r.cost_usd),
            latency_ms=r.latency_ms,
            status=r.status,
            cache_hit=r.cache_hit,
            attempts=r.attempts,
            budget_threshold=r.budget_threshold,
        )


class UsagePageOut(BaseModel):
    data: list[UsageOut]
    next_cursor: str | None


class UsageTotalsOut(BaseModel):
    group: str | None
    requests: int
    succeeded: int
    cache_hits: int
    input_tokens: int
    output_tokens: int
    cost_usd: str

    @classmethod
    def of(cls, totals: UsageTotals) -> UsageTotalsOut:
        return cls(
            group=totals.group,
            requests=totals.requests,
            succeeded=totals.succeeded,
            cache_hits=totals.cache_hits,
            input_tokens=totals.input_tokens,
            output_tokens=totals.output_tokens,
            cost_usd=usd(totals.cost_usd),
        )


class UsageSummary(BaseModel):
    group_by: UsageGroup | None
    data: list[UsageTotalsOut]


class BudgetOut(BaseModel):
    id: str
    scope: BudgetScope
    scope_id: str
    mode: BudgetMode
    period: BudgetPeriod
    limit_usd: str
    spent_usd: str
    remaining_usd: str
    reached: bool
    resets_at: datetime

    @classmethod
    def of(cls, status: BudgetStatus) -> BudgetOut:
        budget = status.budget
        return cls(
            id=budget.id,
            scope=budget.scope,
            scope_id=budget.scope_id,
            mode=budget.mode,
            period=budget.period,
            limit_usd=usd(budget.limit_usd),
            spent_usd=usd(status.spent_usd),
            remaining_usd=usd(status.remaining_usd),
            reached=status.reached,
            resets_at=status.resets_at,
        )


class BudgetList(BaseModel):
    data: list[BudgetOut]
