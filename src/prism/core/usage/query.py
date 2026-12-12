"""The contract for reading stored usage records back: a page of records, or totals."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from prism.core.usage.record import UsageRecord

MAX_PAGE_SIZE = 1000


class UsageGroup(StrEnum):
    """A column to total usage by."""

    TEAM = "team"
    KEY = "key"
    ROUTE = "route"
    PROVIDER = "provider"
    MODEL = "model"
    STATUS = "status"


@dataclass(frozen=True)
class UsageFilter:
    """Which records to read. Every field left as None matches everything."""

    since: datetime | None = None  # inclusive
    until: datetime | None = None  # exclusive
    team_id: str | None = None
    key_id: str | None = None
    route: str | None = None
    status: str | None = None


@dataclass(frozen=True)
class UsagePosition:
    """Where a page ended: the time and id of its last record."""

    ts: datetime
    id: str


@dataclass(frozen=True)
class StoredUsage:
    id: str
    record: UsageRecord


@dataclass(frozen=True)
class UsagePage:
    """Records, newest first. `next` is set when more records follow."""

    records: list[StoredUsage]
    next: UsagePosition | None


@dataclass(frozen=True)
class UsageTotals:
    """Totals for one group, or for everything when `group` is None."""

    group: str | None
    requests: int
    succeeded: int
    cache_hits: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


class UsageQuery(Protocol):
    async def page(
        self, where: UsageFilter, *, limit: int, after: UsagePosition | None = None
    ) -> UsagePage: ...

    async def totals(self, where: UsageFilter, group_by: UsageGroup | None) -> list[UsageTotals]:
        """One row per group, largest cost first. Without a group, one row for everything."""
        ...
