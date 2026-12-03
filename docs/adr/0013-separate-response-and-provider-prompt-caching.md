# 0013 Separate response caching from provider prompt caching

Status: proposed

## Context

[PRD 0.3](../PRD-v0.3.md#spend-control-and-caching) defines two cost-saving paths.
An exact response hit avoids inference. A provider prompt hit reuses computation
for unchanged input while generating a new answer.

## Decision

- Keep exact caching opt-in per route. Authenticate and authorize the route,
  then check RPM and the applicable hard budgets before lookup. On a hit, skip
  TPM reservation and the provider call. Record zero provider spend and attempts.
- Scope the key to the team, route configuration, normalized request, and any
  key-level limit that affects the request sent upstream. Version the key format.
  For the YAML deployment, derive the route namespace from the route, its provider
  configurations, and circuit-breaker configuration. Hash these inputs and keep
  credential values out of the namespace. The control plane must also invalidate
  entries on response-affecting policy or plugin changes when it adds them.
- Cache successful eligible non-streaming chat responses under the route TTL.
  Tool interactions and explicit temperatures above 0.2 bypass the cache. Give
  callers a request-level bypass and report the lookup outcome. A cache-store
  failure takes the normal upstream path subject to all governance checks.
- Handle provider prompt caching in provider adapters. Preserve explicit cache
  controls on supported operations. Record cache read, write, and uncached usage
  separately. Use provider-confirmed usage for settlement and a conservative
  bound for admission. Keep exact-response hits and provider cache metrics distinct.
- Evaluate semantic response reuse separately after provider prompt caching.
  An evaluation must cover false matches, stale dependencies, and tenant isolation.

## Consequences

Replicas with the same config can share cached responses. A deployment that
changes a route or its upstream provider stops reading old entries for that route.
The existing TTL evicts those entries. Storing response content is an explicit
opt-in and remains subject to Prism's retention controls.
