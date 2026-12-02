import pytest

from prism.core.context import RequestContext
from prism.core.errors import ErrorKind, PrismError
from prism.core.governance.keys import KeyRecord
from prism.core.governance.rate_limits import InMemoryRateLimiter
from prism.core.types import ChatMessage, ChatRequest, Usage


def _request(cap: int | None = None) -> RequestContext:
    return RequestContext(
        ChatRequest(
            model="chat", messages=[ChatMessage(role="user", content="hi")], max_tokens=cap
        ),
        route_name="chat",
    )


async def test_tpm_reserves_in_flight_tokens_and_applies_actual_overage() -> None:
    limiter = InMemoryRateLimiter(clock=lambda: 0)
    key = KeyRecord(id="key", team_id="team", tpm=70)
    first = _request(35)
    await limiter.reserve(key, first)
    with pytest.raises(PrismError, match="token rate limit"):
        await limiter.reserve(key, _request(35))

    first.usage = Usage(total_tokens=75)
    await limiter.settle(first)
    with pytest.raises(PrismError, match="token rate limit"):
        await limiter.reserve(key, _request(1))


@pytest.mark.parametrize("may_have_sent", [False, True])
async def test_missing_usage_keeps_reservation_when_delivery_is_possible(
    may_have_sent: bool,
) -> None:
    limiter = InMemoryRateLimiter(clock=lambda: 0)
    key = KeyRecord(id="key", team_id="team", tpm=70)
    first = _request()
    await limiter.reserve(key, first)
    assert first.request.max_completion_tokens is not None
    assert 0 < first.request.max_completion_tokens < 70
    assert first.token_reservation
    assert first.token_reservation.tokens == 70
    first.attempt = 1
    first.provider_may_have_received_request = may_have_sent
    await limiter.settle(first)

    if may_have_sent:
        with pytest.raises(PrismError, match="token rate limit"):
            await limiter.reserve(key, _request())
    else:
        await limiter.reserve(key, _request())


async def test_impossible_reservation_reports_invalid_request() -> None:
    limiter = InMemoryRateLimiter(clock=lambda: 0)
    key = KeyRecord(id="key", team_id="team", tpm=70)
    with pytest.raises(PrismError, match="exceeds the virtual key") as error:
        await limiter.reserve(key, _request(70))
    assert error.value.kind is ErrorKind.INVALID_REQUEST
    await limiter.reserve(key, _request(35))
