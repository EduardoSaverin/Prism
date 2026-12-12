# 0016 Record provider attempts and version pricing

Status: proposed

## Context

The [usage sink](0010-pricing-and-usage-sinks.md) records one summary per request.
A summary alone cannot explain a multi-provider fallback or reconcile cache
charges and a potentially billed failed attempt.

## Decision

- Keep the result summary and add per-attempt telemetry linked by request ID.
  Include the decision inputs, policy version, target, outcome, timing,
  upstream receipt certainty, and provider usage where available. Expose traces
  through OpenTelemetry, aggregate metrics through Prometheus, and metadata in
  structured logs. Omit request content and credentials by default.
- Use versioned provider and operation pricing. Carry price version and known or
  unknown usage through each attempt. Distinguish configured zero from missing
  price. Capture regular input, cache reads and writes, output, and additional
  provider-specific usage without double-counting token categories.
- Keep best-effort reporting separate from the enforcement ledger. Build the
  first read-only usage API over existing summaries and extend it with attempt
  details as those are persisted. Add schema only alongside code that needs it,
  following [ADR 0011](0011-schema-grows-with-the-code.md).

## Consequences

Operators can investigate a request even when its last target obscures earlier
failures. Replay and analytics can use the same routing evidence. Failed writes
to the reporting sink cannot change strict spend enforcement.

## Implementation notes

- Tracing for attempts is built ([#18](https://github.com/EduardoSaverin/Prism/issues/18)).
  The gateway reports each attempt through the `AttemptObserver` contract in
  `core/observability.py` and does not import OpenTelemetry. The OpenTelemetry
  observer lives in `telemetry/`. Each attempt is a client span under the
  request's server span, with route, target, attempt number, outcome, error kind,
  tokens and cost. Traces are exported over OTLP/HTTP when the standard
  `OTEL_EXPORTER_OTLP_*` variables are set (the `otel` extra).
- Upstream receipt certainty, the policy version, the decision inputs and
  versioned prices are not on spans yet. They arrive with spend reservations
  ([ADR 0015](0015-reserve-spend-before-provider-attempts.md)) and live ranking.
  Attempts are not persisted yet. The usage record is still one row per request.
