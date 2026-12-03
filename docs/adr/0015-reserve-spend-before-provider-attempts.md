# 0015 Reserve spend before governed provider attempts

Status: proposed

## Context

[ADR 0009](0009-budgets-and-shared-state.md) checks recorded spend at admission.
Two gateways can both admit requests against the same remaining balance before
either charge settles. [PRD 0.3](../PRD-v0.3.md#spend-control-and-caching) calls
for an explicit strict mode.

## Decision

- Use a durable SQL ledger for strict reservations. Before a billable attempt,
  reserve a conservative bound in one transaction across the applicable hard
  scopes. An upstream request can be sent only after that reservation commits.
  Admit each retry, fallback, and classifier call that could incur a separate charge.
- Key reservations and settlements by a gateway-generated attempt identifier.
  Pin the budget periods and price version used by the reservation. Settle
  provider-reported charges once and release the unused amount. Record uncertain
  usage for reconciliation when receipt or billing cannot be established.
  Expiry can surface an unresolved reservation for review. It cannot release
  money that may already have been spent.
- Block strict admission when a price or safe cost bound is unavailable or the
  authoritative store cannot confirm the reservation. Present committed spend,
  reserved amounts, and unresolved usage separately. Keep already configured
  budgets on their existing behavior until an explicit migration is designed.
- Keep client RPM and TPM. Add a separate in-flight request limit with shared
  admission and recoverable leases in replicated deployments. Hold the lease
  through the stream lifetime. Upstream quota accounting remains part of routing.

## Consequences

The strict guarantee applies to attempts with defensible upper bounds. A strict
admission may reject a request whose eventual charge would have fit. The ledger
remains independent of analytics. The release gate exercises simultaneous
admissions, ambiguous writes, worker crashes, and calendar rollover across replicas.
