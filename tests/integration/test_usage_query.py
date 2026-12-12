"""Reading usage records back from a real (SQLite) database."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from prism.core.usage.query import UsageFilter, UsageGroup, UsagePosition
from prism.core.usage.record import UsageRecord
from prism.store.admin import Sessions
from prism.store.db import make_engine, make_session_factory
from prism.store.migrate import upgrade
from prism.store.usage import SqlUsageSink
from prism.store.usage_query import SqlUsageQuery

NOON = datetime(2030, 1, 1, 12, tzinfo=UTC)
IST = timezone(timedelta(hours=5, minutes=30))


@pytest.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[Sessions]:
    url = f"sqlite+aiosqlite:///{tmp_path / 'usage.db'}"
    upgrade(url)
    engine = make_engine(url)
    yield make_session_factory(engine)
    await engine.dispose()


def record(request_id: str, minute: int = 0, **changes: object) -> UsageRecord:
    values: dict[str, object] = {
        "ts": NOON + timedelta(minutes=minute),
        "request_id": request_id,
        "route": "chat",
        "key_id": "k1",
        "team_id": "t1",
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
    return UsageRecord(**values)  # type: ignore[arg-type]


async def store(sessions: Sessions, *records: UsageRecord) -> SqlUsageQuery:
    await SqlUsageSink(sessions).write(records)
    return SqlUsageQuery(sessions)


async def test_records_come_back_newest_first_as_written(sessions: Sessions) -> None:
    written = record("r1", 0, budget_threshold=80)
    query = await store(sessions, written, record("r2", 5))
    page = await query.page(UsageFilter(), limit=10)
    assert [stored.record.request_id for stored in page.records] == ["r2", "r1"]
    assert page.records[1].record == written
    assert page.next is None


async def test_pages_follow_on_without_gaps_even_at_the_same_time(sessions: Sessions) -> None:
    query = await store(sessions, *(record(f"r{i}", minute=i // 2) for i in range(5)))
    seen: list[str] = []
    after: UsagePosition | None = None
    for _ in range(5):
        page = await query.page(UsageFilter(), limit=2, after=after)
        seen += [stored.record.request_id for stored in page.records]
        after = page.next
        if after is None:
            break
    assert sorted(seen) == [f"r{i}" for i in range(5)]
    assert len(seen) == len(set(seen))


async def test_the_page_size_is_kept_within_bounds(sessions: Sessions) -> None:
    query = await store(sessions, record("r1"), record("r2", 1))
    assert len((await query.page(UsageFilter(), limit=0)).records) == 1


@pytest.mark.parametrize(
    ("where", "expected"),
    [
        (UsageFilter(since=NOON + timedelta(minutes=1)), {"late", "other-team", "failed"}),
        (UsageFilter(until=NOON + timedelta(minutes=1)), {"early"}),
        (UsageFilter(since=datetime(2030, 1, 1, 12, 1)), {"late", "other-team", "failed"}),
        (
            UsageFilter(since=datetime(2030, 1, 1, 17, 31, tzinfo=IST)),
            {"late", "other-team", "failed"},
        ),
        (UsageFilter(team_id="t2"), {"other-team"}),
        (UsageFilter(key_id="k2"), {"other-team"}),
        (UsageFilter(route="code"), {"late"}),
        (UsageFilter(status="rate_limited"), {"failed"}),
    ],
)
async def test_filters_choose_the_records(
    sessions: Sessions, where: UsageFilter, expected: set[str]
) -> None:
    query = await store(
        sessions,
        record("early", 0),
        record("late", 2, route="code"),
        record("other-team", 3, team_id="t2", key_id="k2"),
        record("failed", 4, status="rate_limited"),
    )
    page = await query.page(where, limit=10)
    assert {stored.record.request_id for stored in page.records} == expected


async def test_totals_add_up_every_record(sessions: Sessions) -> None:
    query = await store(
        sessions,
        record("a"),
        record("b", cache_hit=True),
        record("c", status="upstream_unavailable", input_tokens=0, output_tokens=0, cost_usd=0),
    )
    [totals] = await query.totals(UsageFilter(), None)
    assert totals.group is None
    assert (totals.requests, totals.succeeded, totals.cache_hits) == (3, 2, 1)
    assert (totals.input_tokens, totals.output_tokens) == (20, 10)
    assert totals.cost_usd == Decimal("0.00003")


async def test_totals_of_nothing_are_zero(sessions: Sessions) -> None:
    [totals] = await SqlUsageQuery(sessions).totals(UsageFilter(), None)
    assert (totals.requests, totals.input_tokens, totals.cost_usd) == (0, 0, Decimal(0))


async def test_totals_per_group_put_the_largest_cost_first(sessions: Sessions) -> None:
    query = await store(
        sessions,
        record("a", route="chat", cost_usd=Decimal("0.1")),
        record("b", route="code", cost_usd=Decimal("0.2")),
        record("c", route="code", cost_usd=Decimal("0.3")),
        record("d", route="chat", team_id="t2", cost_usd=Decimal("0.4")),
    )
    by_route = await query.totals(UsageFilter(team_id="t1"), UsageGroup.ROUTE)
    assert [(row.group, row.requests, row.cost_usd) for row in by_route] == [
        ("code", 2, Decimal("0.5")),
        ("chat", 1, Decimal("0.1")),
    ]


async def test_records_without_a_key_are_one_group(sessions: Sessions) -> None:
    query = await store(sessions, record("a", key_id=None), record("b", key_id=None))
    [row] = await query.totals(UsageFilter(), UsageGroup.KEY)
    assert (row.group, row.requests) == (None, 2)
