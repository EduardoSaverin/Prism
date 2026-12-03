# 0018 Keep client protocols and provider capabilities explicit

Status: proposed

## Context

[ADR 0006](0006-provider-adapters.md) describes the provider adapter contract for
chat. [PRD 0.3](../PRD-v0.3.md#api-and-provider-coverage) adds native client
protocols, embeddings, and a catalog containing capability and pricing metadata.

## Decision

- Keep client request and streaming formats at API boundaries. Share route
  selection, admission, and usage contracts where operations have the same
  semantics. Use operation-specific adapters or types when a protocol has events
  or usage that the current chat representation cannot preserve.
- Describe supported operations and capabilities for each target in the
  versioned catalog. Validate capabilities before sending an attempt. Refer to
  explicit provider and operation pricing for admission and telemetry.
- Add Anthropic Messages and OpenAI Responses with real SDK contract tests.
  Add embeddings next. Preserve chat and model-listing behavior for existing
  clients and add modalities only when their contracts are exercised end to end.

## Consequences

Adding a provider or API format requires testing which targets can actually
serve each operation. The gateway can explain incompatibility and skip the
target before it incurs an upstream call.
