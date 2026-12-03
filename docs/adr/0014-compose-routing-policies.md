# 0014 Compose routing policies and rank eligible targets

Status: proposed

## Context

Routes currently select provider and model targets using one strategy. [PRD 0.3](../PRD-v0.3.md#routing-and-reliability)
adds reusable subroutes, upstream quota checks, composite scoring, and
session-pinned classification.

## Decision

- A validated route graph contains named policies and provider targets. A route
  may reference another route. Reject cycles, missing references, and graphs
  exceeding configured execution limits before activation. Keep a shared request
  deadline, attempt budget, and target attempt history across the graph.
- Apply model capabilities, permissions, region restrictions, key subsets,
  circuit state, and upstream quota on every eligible attempt. Keep key health
  per credential. Share quota by the upstream allowance owner where known, which
  can be a credential, account, or model. A nested route inherits calling constraints.
- Allow eligible targets to be ordered by a versioned weighted score over recent
  latency, observed provider success, and estimated request cost. Snapshot inputs
  for inspection and define a deterministic fallback for missing or stale signals.
  Validate the scoring function and presets with replay before enabling defaults.
- For opt-in prompt-based routing, classify the first user message and store its
  selected destination against tenant, route, policy version, and conversation ID.
  Use a configured fallback for low-confidence results or classifier failures.
  Apply eligibility to pinned routes on every request and trace classifier attempts.
- Expose explicit configuration for adaptive strategies. Existing route names and
  their priority default remain valid. Treat maintained presets as versioned route
  definitions. Operators can inspect, pin, preview, and roll back a preset.

## Consequences

An operator can combine different strategies while keeping a stable client-facing
route name. A new route shape requires graph validation and attempt tracing beyond
the existing retry tests. Config snapshots use [ADR 0017](0017-activate-versioned-config-snapshots.md).
