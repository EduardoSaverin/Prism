"""How the gateway reports each provider attempt, without knowing who listens.

The gateway calls `AttemptObserver.attempt_started` before each provider call and
finishes the returned `Attempt` exactly once. Tracing (OpenTelemetry) is one
observer; the default observer does nothing.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from prism.core.errors import ErrorKind
from prism.core.types import Target, Usage


class AttemptOutcome(StrEnum):
    SUCCESS = "success"
    ERROR = "error"
    CANCELLED = "cancelled"


class Attempt(Protocol):
    """One call to one provider target. A stream's attempt lasts until the stream ends."""

    def active(self) -> AbstractContextManager[object]:
        """Make this attempt the current one while the provider is called."""
        ...

    def finish(
        self,
        outcome: AttemptOutcome,
        *,
        error: ErrorKind | None = None,
        usage: Usage | None = None,
        cost_usd: Decimal | None = None,
    ) -> None:
        """Record how the attempt ended. Calls after the first are ignored."""
        ...


class AttemptObserver(Protocol):
    def attempt_started(self, route: str, target: Target, number: int) -> Attempt: ...


class _NoAttempt:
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
        return None


class NoAttemptObserver:
    """The default: attempts are not reported anywhere."""

    def attempt_started(self, route: str, target: Target, number: int) -> Attempt:
        return _NoAttempt()


NO_OBSERVER: AttemptObserver = NoAttemptObserver()
