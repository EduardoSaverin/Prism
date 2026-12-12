"""Read-only admin routes: teams, keys, usage records, usage totals and budgets."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from prism.api.admin.access import Admin, require_admin
from prism.api.admin.cursor import decode_cursor, encode_cursor
from prism.api.admin.schemas import (
    BudgetList,
    BudgetOut,
    KeyList,
    KeyOut,
    TeamList,
    TeamOut,
    UsageOut,
    UsagePageOut,
    UsageSummary,
    UsageTotalsOut,
)
from prism.core.errors import ErrorKind, PrismError
from prism.core.governance.budget_status import budget_status
from prism.core.governance.budgets import BudgetScope
from prism.core.usage.query import MAX_PAGE_SIZE, UsageFilter, UsageGroup

DEFAULT_PAGE_SIZE = 100

router = APIRouter(prefix="/admin/v1", tags=["Admin"], dependencies=[Depends(require_admin)])


def usage_filter(
    since: Annotated[
        datetime | None, Query(description="Start, inclusive. UTC if no offset.")
    ] = None,
    until: Annotated[
        datetime | None, Query(description="End, exclusive. UTC if no offset.")
    ] = None,
    team_id: str | None = None,
    key_id: str | None = None,
    route: str | None = None,
    status: Annotated[
        str | None, Query(description='"success", "cancelled" or an error kind')
    ] = None,
) -> UsageFilter:
    since, until = _utc(since), _utc(until)
    if since is not None and until is not None and since >= until:
        raise PrismError(ErrorKind.INVALID_REQUEST, "since must be earlier than until.")
    return UsageFilter(since, until, team_id, key_id, route, status)


Filter = Annotated[UsageFilter, Depends(usage_filter)]


@router.get("/teams", summary="List teams")
async def list_teams(admin: Admin) -> TeamList:
    return TeamList(data=[TeamOut.of(team) for team in await admin.teams_and_keys.teams()])


@router.get("/keys", summary="List virtual keys")
async def list_keys(admin: Admin, team_id: str | None = None) -> KeyList:
    """Keys with their display prefix and status. Secrets are never returned."""
    return KeyList(data=[KeyOut.of(key) for key in await admin.teams_and_keys.keys(team_id)])


@router.get("/usage", summary="List usage records")
async def list_usage(
    admin: Admin,
    where: Filter,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query(description="next_cursor from the previous page")] = None,
) -> UsagePageOut:
    """One record per request, newest first."""
    after = decode_cursor(cursor) if cursor else None
    page = await admin.usage.page(where, limit=limit, after=after)
    return UsagePageOut(
        data=[UsageOut.of(stored) for stored in page.records],
        next_cursor=encode_cursor(page.next) if page.next else None,
    )


@router.get("/usage/summary", summary="Total usage and cost")
async def usage_summary(
    admin: Admin, where: Filter, group_by: UsageGroup | None = None
) -> UsageSummary:
    """Requests, tokens and cost in total, or per group, largest cost first."""
    totals = await admin.usage.totals(where, group_by)
    return UsageSummary(group_by=group_by, data=[UsageTotalsOut.of(row) for row in totals])


@router.get("/budgets", summary="List budgets and their spend")
async def list_budgets(
    admin: Admin, scope: BudgetScope | None = None, scope_id: str | None = None
) -> BudgetList:
    """Spend in the current period. A period that has ended shows zero until charged again."""
    now = admin.now()
    statuses = [
        budget_status(budget, spend, now)
        for budget, spend in await admin.budgets.load()
        if (scope is None or budget.scope is scope)
        and (scope_id is None or budget.scope_id == scope_id)
    ]
    return BudgetList(data=[BudgetOut.of(status) for status in statuses])


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
