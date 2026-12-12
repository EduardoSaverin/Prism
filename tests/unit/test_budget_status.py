from datetime import UTC, datetime
from decimal import Decimal

from prism.core.governance.budget_status import budget_status
from prism.core.governance.budgets import (
    Budget,
    BudgetMode,
    BudgetPeriod,
    BudgetScope,
    BudgetSpend,
)

BUDGET = Budget("b1", BudgetScope.TEAM, "t1", Decimal(10), BudgetMode.HARD, BudgetPeriod.DAILY)
RESET = datetime(2030, 1, 2, tzinfo=UTC)


def test_spend_in_the_current_period_is_reported() -> None:
    status = budget_status(
        BUDGET, BudgetSpend("b1", RESET, Decimal(4)), datetime(2030, 1, 1, 12, tzinfo=UTC)
    )
    assert (status.spent_usd, status.remaining_usd, status.reached) == (
        Decimal(4),
        Decimal(6),
        False,
    )
    assert status.resets_at == RESET


def test_a_finished_period_starts_again_at_zero() -> None:
    now = datetime(2030, 1, 5, 9, tzinfo=UTC)
    status = budget_status(BUDGET, BudgetSpend("b1", RESET, Decimal(12)), now)
    assert (status.spent_usd, status.remaining_usd, status.reached) == (
        Decimal(0),
        Decimal(10),
        False,
    )
    assert status.resets_at == datetime(2030, 1, 6, tzinfo=UTC)


def test_overspend_leaves_nothing_remaining() -> None:
    status = budget_status(
        BUDGET, BudgetSpend("b1", RESET, Decimal(12)), datetime(2030, 1, 1, tzinfo=UTC)
    )
    assert (status.remaining_usd, status.reached) == (Decimal(0), True)
