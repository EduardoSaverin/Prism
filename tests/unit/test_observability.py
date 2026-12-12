"""The gateway reports every provider attempt to its observer, and finishes each once."""

from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from decimal import Decimal

from prism.core.context import RequestContext
from prism.core.errors import ErrorKind
from prism.core.observability import NO_OBSERVER, Attempt, AttemptOutcome
from prism.core.types import Target, Usage
from tests.scripted import RetryAfterError, ScriptedAdapter, build, chat_request, config_for, route


@dataclass
class Finished:
    outcome: AttemptOutcome
    error: ErrorKind | None
    usage: Usage | None
    cost_usd: Decimal | None


@dataclass
class RecordedAttempt:
    route: str
    provider: str
    number: int
    finishes: list[Finished] = field(default_factory=lambda: [])

    def active(self) -> AbstractContextManager[object]:
        return nullcontext()

    def finish(
        self,
        outcome: AttemptOutcome,
        *,
        error: ErrorKind | None = None,
        usage: Usage | None = None,
        cost_usd: Decimal | None = None,
    ) -> None:
        self.finishes.append(Finished(outcome, error, usage, cost_usd))


@dataclass
class RecordingObserver:
    attempts: list[RecordedAttempt] = field(default_factory=lambda: [])

    def attempt_started(self, route: str, target: Target, number: int) -> Attempt:
        attempt = RecordedAttempt(route, target.provider_id, number)
        self.attempts.append(attempt)
        return attempt


def ctx(stream: bool = False) -> RequestContext:
    return RequestContext(request=chat_request(stream=stream), route_name="chat")


def gateway(*adapters: ScriptedAdapter):
    names = [a.name for a in adapters]
    config = config_for(names, [route("chat", *names)])
    for provider in config["providers"]:
        provider["prices"] = {f"{provider['id']}-model": {"input": 1, "output": 1}}
    return build(config, {a.name: a for a in adapters}).gateway


async def test_the_default_observer_does_nothing() -> None:
    attempt = NO_OBSERVER.attempt_started("chat", Target(provider_id="a", model="m"), 1)
    with attempt.active():
        pass
    attempt.finish(AttemptOutcome.SUCCESS)
    result = await gateway(ScriptedAdapter("a")).chat(chat_request(), ctx())
    assert result.attempts == 1


async def test_a_failed_attempt_then_a_fallback_each_finish_once() -> None:
    observer = RecordingObserver()
    primary = ScriptedAdapter("a", errors=[RetryAfterError(429, 60)])
    await gateway(primary, ScriptedAdapter("b")).chat(chat_request(), ctx(), observer=observer)

    failed, succeeded = observer.attempts
    assert (failed.route, failed.provider, failed.number) == ("chat", "a", 1)
    assert failed.finishes == [Finished(AttemptOutcome.ERROR, ErrorKind.RATE_LIMITED, None, None)]
    assert (succeeded.provider, succeeded.number) == ("b", 2)
    (finished,) = succeeded.finishes
    assert finished.outcome is AttemptOutcome.SUCCESS
    assert finished.usage == Usage(prompt_tokens=10, completion_tokens=5)
    assert finished.cost_usd == Decimal("0.000015")


async def test_a_stream_attempt_finishes_when_the_stream_ends() -> None:
    observer = RecordingObserver()
    c = ctx(stream=True)
    result = await gateway(ScriptedAdapter("a")).stream(
        chat_request(stream=True), c, observer=observer
    )
    (attempt,) = observer.attempts
    assert attempt.finishes == []  # still open while the client reads
    chunks = [chunk async for chunk in result.chunks]
    assert chunks
    await result.aclose()  # closing again after the end changes nothing
    (finished,) = attempt.finishes
    assert finished.outcome is AttemptOutcome.SUCCESS
    assert finished.usage == Usage(prompt_tokens=10, completion_tokens=5)
