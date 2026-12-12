# 0020 Start the admin API read-only, behind its own token

Status: accepted

## Context

Usage records and budget spend are in the database, but the only way to read
them was SQL or `prism budgets list`. Milestone A of [PRD 0.3](../PRD-v0.3.md)
asks for a read-only API for usage and budgets before admin writes, and
[ADR 0017](0017-activate-versioned-config-snapshots.md) keeps admin identity
separate from inference keys.

## Decision

- Serve `/admin/v1` from the gateway, with only `GET` routes: teams, keys, usage
  records, usage totals and budgets. Writes, roles, audit history and a separate
  listening port come with the first admin write.
- Authenticate with one shared secret, `PRISM_ADMIN_TOKEN`, of at least 32
  characters, compared in constant time. It is not a virtual key and a virtual
  key is never accepted. Without the variable every admin request is refused,
  and a token that is too short stops `prism serve`.
- Read everything from the database through three contracts, so the routes do
  not depend on SQL: `UsageQuery` (pages and totals), `BudgetSource` (budgets
  and their stored spend) and `TeamsAndKeys` (teams and keys without secrets).
- Report budget spend for the current period. A stored row keeps the spend of
  the period it was last charged in, so a period that has ended is reported as
  zero with its next reset.
- Page usage records newest first with an opaque cursor over time and id, so
  pages stay stable while new records arrive. Totals are computed in the
  database, grouped by one column, largest cost first.
- Send dollar amounts as decimal strings. Floats would lose the precision the
  cost column keeps.

## Consequences

Operators and the future dashboard can see spend without database access. One
token means anyone holding it can read every team's usage, so it suits a single
operator until roles arrive.

SQLite adds costs up as floating point. Totals are rounded back to the column's
12 decimal places, which is exact for realistic volumes. PostgreSQL adds them
exactly.

Usage records are written in batches, so the newest second of traffic may not
be visible yet. Budget spend is written as each request settles.
