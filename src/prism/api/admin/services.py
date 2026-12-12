"""What the admin routes read from, kept on app.state.admin."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from prism.core.governance.admin_token import AdminToken
from prism.core.governance.budget_status import BudgetSource
from prism.core.governance.teams_and_keys import TeamsAndKeys
from prism.core.usage.query import UsageQuery


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class AdminServices:
    token: AdminToken
    usage: UsageQuery
    budgets: BudgetSource
    teams_and_keys: TeamsAndKeys
    now: Callable[[], datetime] = field(default=_utcnow)
