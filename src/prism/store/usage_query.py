"""Reading usage records from the usage_events table: pages and totals."""

from __future__ import annotations

from dataclasses import fields, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, and_, case, func, or_, select

from prism.core.usage.query import (
    MAX_PAGE_SIZE,
    StoredUsage,
    UsageFilter,
    UsageGroup,
    UsagePage,
    UsagePosition,
    UsageTotals,
)
from prism.core.usage.record import STATUS_SUCCESS, UsageRecord
from prism.store.admin import Sessions
from prism.store.models import UsageEvent

_GROUP_COLUMNS = {
    UsageGroup.TEAM: UsageEvent.team_id,
    UsageGroup.KEY: UsageEvent.key_id,
    UsageGroup.ROUTE: UsageEvent.route,
    UsageGroup.PROVIDER: UsageEvent.provider,
    UsageGroup.MODEL: UsageEvent.model,
    UsageGroup.STATUS: UsageEvent.status,
}
_RECORD_FIELDS = tuple(field.name for field in fields(UsageRecord))
# The cost column's precision. SQLite adds costs up as floats, so sums are rounded back to it.
_COST_PLACES = Decimal("0.000000000001")


class SqlUsageQuery:
    def __init__(self, sessions: Sessions) -> None:
        self._sessions = sessions

    async def page(
        self, where: UsageFilter, *, limit: int, after: UsagePosition | None = None
    ) -> UsagePage:
        limit = min(max(limit, 1), MAX_PAGE_SIZE)
        conditions = _conditions(where)
        if after is not None:
            ts = _utc(after.ts)
            conditions.append(
                or_(UsageEvent.ts < ts, and_(UsageEvent.ts == ts, UsageEvent.id < after.id))
            )
        query = (
            select(UsageEvent)
            .where(*conditions)
            .order_by(UsageEvent.ts.desc(), UsageEvent.id.desc())
            .limit(limit + 1)
        )
        async with self._sessions() as session:
            rows = list(await session.scalars(query))
        records = [StoredUsage(row.id, _record(row)) for row in rows[:limit]]
        last = records[-1] if len(rows) > limit else None
        return UsagePage(records, UsagePosition(last.record.ts, last.id) if last else None)

    async def totals(self, where: UsageFilter, group_by: UsageGroup | None) -> list[UsageTotals]:
        cost = func.coalesce(func.sum(UsageEvent.cost_usd), 0)
        measures = (
            func.count(),
            func.coalesce(func.sum(case((UsageEvent.status == STATUS_SUCCESS, 1), else_=0)), 0),
            func.coalesce(func.sum(case((UsageEvent.cache_hit, 1), else_=0)), 0),
            func.coalesce(func.sum(UsageEvent.input_tokens), 0),
            func.coalesce(func.sum(UsageEvent.output_tokens), 0),
            cost,
        )
        if group_by is None:
            query = select(*measures).where(*_conditions(where))
            async with self._sessions() as session:
                row = (await session.execute(query)).one()
            return [_totals(None, row)]
        column = _GROUP_COLUMNS[group_by]
        query = (
            select(column, *measures)
            .where(*_conditions(where))
            .group_by(column)
            .order_by(cost.desc(), column)
        )
        async with self._sessions() as session:
            rows = (await session.execute(query)).all()
        return [_totals(row[0], row[1:]) for row in rows]


def _conditions(where: UsageFilter) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if where.since is not None:
        conditions.append(UsageEvent.ts >= _utc(where.since))
    if where.until is not None:
        conditions.append(UsageEvent.ts < _utc(where.until))
    if where.team_id is not None:
        conditions.append(UsageEvent.team_id == where.team_id)
    if where.key_id is not None:
        conditions.append(UsageEvent.key_id == where.key_id)
    if where.route is not None:
        conditions.append(UsageEvent.route == where.route)
    if where.status is not None:
        conditions.append(UsageEvent.status == where.status)
    return conditions


def _record(row: UsageEvent) -> UsageRecord:
    record = UsageRecord(**{name: getattr(row, name) for name in _RECORD_FIELDS})
    return replace(record, ts=_utc(record.ts), cost_usd=_money(record.cost_usd))


def _totals(group: Any, values: Any) -> UsageTotals:
    requests, succeeded, cache_hits, input_tokens, output_tokens, cost = values
    return UsageTotals(
        group=None if group is None else str(group),
        requests=int(requests),
        succeeded=int(succeeded),
        cache_hits=int(cache_hits),
        input_tokens=int(input_tokens),
        output_tokens=int(output_tokens),
        cost_usd=_money(cost),
    )


def _money(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(_COST_PLACES).normalize()


def _utc(value: datetime) -> datetime:
    """SQLite gives back naive times. Prism stores UTC, so read and compare in UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
