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
