# 0017 Activate validated configuration snapshots

Status: proposed

## Context

Prism loads YAML at startup. [PRD 0.3](../PRD-v0.3.md#administration-observability-and-security)
adds live route management, presets, authorization policy, and rollback.

## Decision

- Keep YAML as a supported startup source. A control-plane edit produces an
  immutable version with validated routes, preset references, and policy. Validate
  the full candidate before it can be activated. Workers swap a whole version and
  expose which version they are serving. An invalid version leaves the previous
  one active, and rollback can activate a previously validated version.
- Keep an in-flight request on its routing snapshot. Check authorization against
  current security policy at the point of use so a stale snapshot cannot authorize
  a revoked key or forbidden target. Record the effective policy version in traces.
- Separate admin identity and permissions from inference keys. Start with read-only
  usage and spend, then add audited writes. Store references to provider secrets in
  snapshots. Apply payload retention and purge independently from route versioning.
- Keep deployment-specific notification and storage behind the same activation
  behavior. A single process can start from YAML without a distributed dependency.

## Consequences

An operator can preview, activate, and roll back a route without restarting the
gateway. Multi-replica rollout and security changes require tests for transient
version skew and loss of the notification channel.
