"""An AttemptObserver that records each provider attempt as a client span."""

from __future__ import annotations

from contextlib import AbstractContextManager
from decimal import Decimal

from opentelemetry.trace import Span, SpanKind, StatusCode, Tracer, use_span

from prism.core.errors import ErrorKind
from prism.core.observability import Attempt, AttemptOutcome
from prism.core.types import Target, Usage
from prism.telemetry.attributes import usage_attributes

ATTEMPT_SPAN = "prism.provider.attempt"


class SpanAttempt:
    def __init__(self, span: Span) -> None:
        self._span = span
        self._finished = False

    def active(self) -> AbstractContextManager[object]:
        return use_span(self._span, record_exception=False, set_status_on_exception=False)

    def finish(
        self,
        outcome: AttemptOutcome,
        *,
        error: ErrorKind | None = None,
        usage: Usage | None = None,
        cost_usd: Decimal | None = None,
    ) -> None:
        if self._finished:
            return
        self._finished = True
        self._span.set_attribute("prism.attempt.outcome", outcome.value)
        if error is not None:
            self._span.set_status(StatusCode.ERROR)
            self._span.set_attribute("error.type", error.value)
        self._span.set_attributes(usage_attributes(usage, cost_usd))
        self._span.end()


class TracingAttemptObserver:
    def __init__(self, tracer: Tracer) -> None:
        self._tracer = tracer

    def attempt_started(self, route: str, target: Target, number: int) -> Attempt:
        span = self._tracer.start_span(
            ATTEMPT_SPAN,
            kind=SpanKind.CLIENT,
            attributes={
                "prism.route": route,
                "prism.provider": target.provider_id,
                "prism.model": target.model,
                "prism.attempt": number,
            },
            record_exception=False,
            set_status_on_exception=False,
        )
        return SpanAttempt(span)
