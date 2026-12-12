"""How much of each budget is spent in its current period, for reporting.

The database keeps the spend of the period a budget was last charged in. Once that
period is over, the budget is back to zero even if nothing has been charged since,
so the stored row alone would overstate the spend.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from prism.core.governance.budgets import Budget, BudgetSpend


class BudgetSource(Protocol):
    async def load(self) -> list[tuple[Budget, BudgetSpend]]: ...


@dataclass(frozen=True)
class BudgetStatus:
    budget: Budget
    spent_usd: Decimal
    resets_at: datetime

    @property
    def remaining_usd(self) -> Decimal:
        return max(self.budget.limit_usd - self.spent_usd, Decimal(0))

    @property
    def reached(self) -> bool:
        return self.spent_usd >= self.budget.limit_usd


def budget_status(budget: Budget, spend: BudgetSpend, now: datetime) -> BudgetStatus:
    if now >= spend.reset_at:
        return BudgetStatus(budget, Decimal(0), budget.period.next_reset(now))
    return BudgetStatus(budget, spend.spent_usd, spend.reset_at)
