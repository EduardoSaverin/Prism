# 0009: Budgets, rate limits and where their state lives

Status: accepted

[ADR 0015](0015-reserve-spend-before-provider-attempts.md) proposes a reservation
mode for strict budgets. The existing spend check remains the deployed behavior.

## Context

Budgets and rate limits need counters that change on every request. Prism runs
as one instance by default and as several instances in production.

## Decision

- **Hard budgets reject a request when `spent >= limit`.** Cost is only known
  after a call, so requests already in flight can push spend slightly past the
  limit. Reserving an estimated cost up front was rejected as too complex and as
  rejecting requests whose worst-case estimate is far above their real cost.
- **Soft budgets never block.** They log and flag usage at 80% and 100%.
- **Periods are calendar periods in UTC:** daily resets at 00:00, weekly on
  Monday, monthly on the 1st. They match invoices and the existing `reset_at`
  column. Rolling windows were rejected as expensive to compute.
- **State backend follows the deployment:**
  - One instance (no `PRISM_REDIS_URL`): counters and token buckets live in
    memory. Spend is saved to `budgets.spent_usd` every few seconds and at
    shutdown, and loaded at startup.
  - Gateways with the same `PRISM_REDIS_URL` share RPM and TPM buckets.
    Redis refills and debits each bucket in one atomic Lua script.
  - A connection failure before a Redis debit falls back to the gateway's
    local limit. An ambiguous debit is retried with the same ID. If it
    still cannot be confirmed, admission returns HTTP 503.
- Budget and rate-limit errors return 429, with codes `budget_exceeded` and
  `rate_limited`, because OpenAI SDKs handle 429 well.

## Consequences

- Migration `0003` enables single-process budgets. It loads key and team budgets
  at startup and saves changed counters to SQL every five seconds and at
  graceful shutdown. Shared hard-budget admission reads committed SQL spend.
- A request applies its reported cost to the UTC budget period in effect when
  it completes. If a request crosses more than one soft threshold, its usage
  event stores the highest percentage and the gateway logs each crossing.
- Single-node installs need no extra infrastructure.
- Redis is an optional extra: `prismgw[redis]`.
- Running several instances without Redis gives each instance its own limits.
  This is documented, not detected.
