# Prism Product Requirements Document

**Revision 0.3 · Draft for review**

Prism gives application and platform teams one API for model traffic. Teams can choose how requests are routed, set limits before invoking providers, and see which targets were attempted, what the request cost, and why the gateway made each decision.

The next milestone is a gateway that can skip a quota-exhausted target, select and budget for an eligible alternative, use provider prompt caching, and explain the result in one request view. These capabilities apply whether the operator uses public providers, private inference endpoints, or both.

This draft extends [revision 0.2](PRD.md). The [README](../README.md) describes the current product. Accepted [architecture decisions](adr/) govern implementation until they are amended. Requirements and targets in this document describe proposed behavior.

## Users and scope

| User | What Prism should let them do |
| --- | --- |
| Application developer | Use a supported SDK and a stable route name while switching models or providers behind it. |
| AI or platform engineer | Combine routing strategies, preview policy changes, control reliability and cost, and diagnose a failed or expensive call. |
| Team administrator | Provision scoped keys, limit spend and concurrency, and audit configuration and access changes. |
| Infrastructure operator | Install, upgrade, and monitor the gateway with a documented single-node or replicated deployment. |

The first release remains a deployable gateway with an admin API and dashboard. Providing hosted accounts, reselling provider credits, operating a managed multi-region network, and serving model weights are separate product decisions. Regional restrictions on outbound targets apply to the gateway regardless of deployment model.

## Implementation baseline

Prism already supports OpenAI-style chat, streaming, tool calls, and route listing. Nine named provider integrations and a generic OpenAI-compatible adapter cover hosted and local inference. A route currently selects from provider and model targets using priority, weighted, round-robin, or latency ordering. Latency ordering uses a process-local moving average. Provider-key pools, retries, fallbacks, circuit breakers, hashed team keys, per-key request and token limits, and shared team and key spend checks are implemented.

The exact-response cache is implemented in the local working tree and is pending integration. Current hard budgets check recorded spend and charge reported usage after the call, so concurrent admissions can overshoot. Current pricing treats a missing price as zero with a warning. Usage reporting stores a request summary and attempt count. The admin API, live configuration, dashboard, and per-attempt traces are planned. [Current configuration and endpoints](../README.md#configuration) · [Budget decisions](adr/0009-budgets-and-shared-state.md) · [Pricing and usage decisions](adr/0010-pricing-and-usage-sinks.md)

## Routing and reliability

### R1. Route selection and policy composition

The client's model field names the entry route. Operators configure a strategy on that route or import a preset. Existing routes retain their configured strategies, and an omitted strategy continues to use priority ordering. Composite scoring and prompt classification run when selected by the effective route or inherited from an explicitly configured preset. A direct provider target, where exposed, uses that target and still goes through the same access and spend checks.

Prism must support ordered fallback, weighted load balancing, round robin, latency ranking, cost ordering, quota-aware eligibility, composite scoring, and prompt-based routing. Every strategy applies the same eligibility checks. Nested routes combine strategies. Presets distribute tested policy definitions.

A route target may reference a provider model or another route. The parent chooses which child policy to try. The child applies its own strategy and can run its own fallback sequence within the parent request's remaining time and attempt budget. For example, **Route A** tries its primary model and then **Route B**, which orders two other providers by latency. A separate **Route C** can use A and B as targets. A reference from A to B and back to A is a cycle and must fail validation.

Validate missing references, cycles, and configured depth and expansion limits before activation. Allow a shared child to be referenced by different parents. If a provider target is reached twice through different branches, reuse its attempt history and apply the same retry allowance across both paths. Permit reference-only children that do not appear as client routes. Apply the caller's effective model, capability, provider, and region policy to every leaf, including nested fallbacks and classifier requests. A parent route must never broaden those permissions.

### R2. Eligibility, quotas and failover

Filter on endpoint capability, explicit policy, provider-key health, circuit state, and available upstream quota before ordering eligible targets. Model quota ownership at the provider account, key, or model level as appropriate. Two credentials sharing one allowance must debit the same counter. Use provider reset and remaining-quota signals where supported. Start with one provider whose quota and reset semantics are documented.

Add a request-wide deadline and attempt budget that nested routes and retries share. Respect retry hints within the remaining deadline. Release resources on cancel and keep fallback before the first event committed to the client. After that event, finish with the appropriate stream error and track partial usage. Record the outcome, timing, and potential cost of each attempt, including requests that may have reached a provider before a network failure.

### R3. Live ranking by latency, cost and reliability

The gateway must use the score to order upstream attempts. The dashboard and preview show the inputs, ranking, and exclusion reasons. Collect recent latency and provider-caused success by provider, model, and operation. Treat time to first token and generation speed as separate observations for streaming, and account for request size when sufficient samples are available. Exclude invalid client requests from provider failure rates. Define how cold, stale, or sparse signals affect rankings and keep the fallback order reproducible from the policy version and inputs.

Estimate the cost of this request from its input size, expected output, and versioned provider prices. Incorporate expected cache discounts when there is credible evidence. Keep the ranking estimate distinct from the conservative estimate used for budget admission. Configure independent speed, cost, and reliability weights, with named presets for common trade-offs. A zero weight ignores that signal. Keep hard constraints, such as quota and data policy, ahead of scoring.

An initial scoring candidate is the following weighted product. The lowest score ranks first. The routing ADR must specify normalization, handling of explicit zero prices and near-zero success, and stable tie-breaking. Missing prices and insufficient data must be visible in the trace. The formula and default weights are design choices to validate with replay before broad rollout.

```text
score = latency^speed_weight × estimated_cost^cost_weight
        × (1 / success_rate)^reliability_weight
```

| Illustrative candidate | Recent latency | Estimated cost | Recent success | Score with each weight set to 1 |
| --- | ---: | ---: | ---: | ---: |
| Target A | 0.40 s | $0.004 | 95% | 0.001684 |
| Target B | 0.60 s | $0.002 | 99% | 0.001212 |

The gateway tries B first. A remains a fallback if eligible. With a zero cost weight, A moves ahead under the same observations. Unpinned requests can use new health observations without a configuration change or application deployment.

### R4. Classify the first user message and reuse the decision

For an opt-in prompt-based route, classify the first user message of a new conversation against operator-defined labels. Each label leads to a model or child route. A short request and a long initial brief follow the same rule. The selected destination may run its own latency, cost, or fallback policy. Below the configured confidence threshold, on classifier errors, or when the message exceeds its supported input limit, use a deterministic fallback.

Accept a stable conversation identifier. Scope the stored choice to the caller's authorized tenant, route, and policy version, and give it a configurable expiry. With a valid choice, subsequent turns reuse the destination without re-running the classifier. A lost or absent session identifier provides no affinity guarantee. Apply current access and eligibility on every turn and fall back when a pinned target becomes unavailable. Include classifier failure, latency, estimated cost, and billed usage in the parent request trace and budget. Test task quality and cost on labeled workloads ahead of enabling this strategy by default on any preset.

### R5. Versioned routing presets

Ship maintained presets for common workloads as versioned definitions that operators can inspect, install, customize, and pin. Give each installed route a stable application-facing name. Show which targets and strategies a new preset version changes and allow a preview before promotion. Define whether administrators accept updates manually or opt into an update channel. An invalid update keeps the last valid definition in service. The gateway can run with installed presets and no external catalog connection.

## Spend control and caching

### G1. Hierarchical spend, pricing and concurrency

Support hard and soft limits for organizations, teams or projects, users or service accounts, and keys. Preserve existing budget periods. Document which policies apply at each level and the precedence of the most restrictive rule. Support audited live changes and configurable notifications with delivery status, deduplication, and signed webhooks.

Before a governed upstream attempt, atomically reserve a bounded amount across every applicable hard budget. Account for any classifier, retry, and fallback that can incur a charge. Release a reservation only when the attempt's state and the provider's reporting permit it. Settle using reported usage and the version of pricing used for the attempt. Make reservations, settlement, and recovery idempotent. Handle cancellation, absent usage, provider receipt uncertainty, worker crashes, and period rollover explicitly. A strict policy must refuse an attempt when a safe bound or the coordination state is unavailable. Expose settled spend, reserved amounts, and usage awaiting reconciliation.

Version provider, model, tier, and operation prices. Distinguish explicitly free targets from unpriced ones. Account for cache reads and writes and provider-specific token or other usage categories where reported. Prevent unpriced targets from passing strict admission solely because they currently appear free. Update the pricing and budget ADRs before changing default behavior. Keep the enforcement ledger independent of the best-effort analytics sink and surface reporting gaps.

Keep per-key request and token rate limits. Add configurable limits on simultaneous requests at applicable scopes, covering the full request and stream lifetime. Return the slot on completion or cancellation and recover abandoned slots after a worker fault. Document the difference between client concurrency, per-key rate limits, provider quotas, and spend limits. Document which distributed controls may degrade to local enforcement. Strict limits require shared state across replicas.

### C1. Exact-response caching

Integrate the existing opt-in cache for eligible authenticated, non-streaming chat. Preserve team and route isolation, expiry, tool-call exclusions, and rate and budget checks. Add a cache namespace tied to the effective route and response-affecting configuration, a bypass, and a clear hit or miss reason. Verify behavior against a real Redis instance, including sharing, expiry, and failure fallback. A hit should record that no provider request was sent and no provider spend accrued.

### C2. Provider prompt caching

Support provider-specific cache controls and automatic prefix reuse where available. Start with Anthropic and an OpenAI-compatible path with cache usage reporting. A conversation can reuse a stable prefix while its new turn generates a fresh answer. Preserve explicit controls, measure cached and uncached input and cache-write charges, and expose separate metrics for response-cache hits and provider prefix reuse. Test streaming, tool definitions, session affinity, and fallback behavior. Respect upstream cache policy and the operator's separate rules for storing response content inside Prism.

Consider semantic response reuse after prefix caching. Require opt-in, tenant and route isolation, scoped invalidation, and a workload evaluation of incorrect matches and stale answers before release.

## API and provider coverage

| Priority | Requirements |
| --- | --- |
| Current compatibility | Preserve `/v1/chat/completions` and `/v1/models` behavior, existing route naming, streaming semantics, and supported tools. |
| Core API expansion | Add Anthropic Messages (`/v1/messages`) and OpenAI Responses (`/v1/responses`), including SDK-compatible streaming, tool events, errors, cancellation, and usage. Add `/v1/embeddings` as the next operation and verify vector dimensions and billing. |
| Provider expansion | Maintain a versioned catalog of aliases, endpoint and model capabilities, context limits, prices, regions, and cache support. Prioritize Bedrock, Vertex AI, and Azure where they provide independent capacity and enterprise credentials. Keep private OpenAI-compatible endpoints first-class. |
| Later workloads | Add image and document inputs first, then audio, image generation and editing, other modalities, and provider-specific tools according to tested use cases. |

Maintain an adapter and SDK contract matrix across operations, including structured outputs, reasoning, request translation, and streaming. Validate required route capabilities before invoking providers. Expand quickstarts for supported SDKs and coding tools as their compatibility checks pass.

## Administration, observability and security

| Area | Requirements |
| --- | --- |
| Request inspection | Add OpenTelemetry per-attempt spans, structured logs, Prometheus metrics, and request lookup by ID. Show policy version, signal age, candidate exclusions, attempt order, time to first token, token and cache usage, and estimated, settled, or unknown cost. Add team, key, application, user, and session views, then tool analytics and export. Keep payload capture off by default. |
| Control plane | Ship authenticated read access to usage and budgets first. Add audited writes for keys, budgets, routes, presets, and price versions. Validate complete snapshots, activate and roll them back atomically, and expose the active version on each replica. Keep in-flight requests on a consistent routing snapshot while enforcing revocation and the current request's security policy. |
| Identity and governance | Separate gateway keys from admin privileges. Add scoped service accounts, role-based access, OIDC, audit history, and inherited allowlists for models, operations, and provider regions. Assess directory sync, SAML, and network restrictions in the enterprise milestone. |
| Privacy and credentials | Add policy-driven retention, purge controls, opt-in payload inspection, guardrails for personally identifiable information and secrets, and auditable provider-credential rotation. Keep secrets out of config snapshots, traces, and exports. Treat gateway data handling and upstream retention or residency as separate controls. |
| Prompts and MCP | Add versioned prompt templates once config activation and rollback are reliable. Treat MCP as a separate milestone with server registration, scoped tool authorization, credential references, and per-call telemetry and audit. |
| Deployment | Publish Docker and Compose early, retain SQLite for single-node operation, and test PostgreSQL and Redis for replicated operation. Add Helm, backup and restore, upgrade and rollback checks, and operational docs before general availability. |

## Milestones and release gates

| Milestone | Build | Exit criteria |
| --- | --- | --- |
| **A · Observable gateway** | Integrate the exact cache and add per-attempt traces, a read-only usage and budget API, and a minimal Compose deployment. | An operator can start Prism from a clean environment, exercise a cache miss and hit, and inspect attempts, outcomes, and cost. Run SQLite plus real PostgreSQL and Redis integration tests for the supported topologies. |
| **B · Routing and cost** | Implement quota-aware eligibility, nested routes, composite ranking, versioned prices, hard-budget reservations, concurrency, and provider prompt caching. Add a focused request inspector and policy preview. | Two replicas near a hard cap admit only covered attempts. A quota-exhausted target is skipped. An eligible fallback uses a cached prefix and a trace explains the ranked choice, attempts, and reconciled cost. |
| **C · Control plane and API compatibility** | Add atomic config activation, rollback, maintained presets, Anthropic Messages, OpenAI Responses, embeddings, and additional cloud providers. | Older config and clients remain usable. New SDK contract suites pass. An operator can preview, activate, and roll back a preset or route change across replicas. |
| **D · Broader coverage** | Add session-pinned classification, richer analytics, enterprise identity and policy, retention controls, and guardrails. Schedule MCP, prompt templates, and additional modalities as follow-on work. | Labeled workloads show which intents benefit from classification. Authorization tests cover inherited restrictions at each call boundary. Operators can audit policy changes and verify retention across logs, traces, caches, and stores. |

Start with [exact caching #10](https://github.com/EduardoSaverin/Prism/issues/10), [admin API #15](https://github.com/EduardoSaverin/Prism/issues/15), and [tracing #18](https://github.com/EduardoSaverin/Prism/issues/18), pulling [Compose #23](https://github.com/EduardoSaverin/Prism/issues/23) into Milestone A. Carry [provider quotas #12](https://github.com/EduardoSaverin/Prism/issues/12), [cost policy #13](https://github.com/EduardoSaverin/Prism/issues/13), and [quota routing #14](https://github.com/EduardoSaverin/Prism/issues/14) into Milestone B. Use [live config #16](https://github.com/EduardoSaverin/Prism/issues/16) and [dashboard #22](https://github.com/EduardoSaverin/Prism/issues/22) for the control plane and operator experience. Put [semantic caching #11](https://github.com/EduardoSaverin/Prism/issues/11) behind provider prefix caching.

Add backlog items with distinct acceptance criteria for nested routes and cycle validation, composite scoring and replay, budget reservations and reconciliation, in-flight limits, provider cache accounting, per-attempt cost records, the Responses API contract, model catalog versioning, preset publication and rollback, and session-pinned classification.

## Verification and success measures

- **Routing.** Reject invalid route graphs while continuing to serve the last valid configuration. Replay healthy, throttled, and failing targets with fixed inputs. Measure eventual success, attempts per request, time to first token, and tail latency. Retain revision 0.2's proposed goal of at least 99% request success in an injected primary outage with an eligible, healthy fallback. Publish the workload and failure conditions with results.
- **Spend.** Drive concurrent attempts from two replicas, simulate provider uncertainty, and restart a worker. Verify atomic admission, idempotent settlement, and reconciliation across price changes and period rollover. Report any uncertainty separately from settled spend.
- **Caching.** Repeat identical requests and run multi-turn workloads with changing user messages. Measure upstream calls avoided, provider cache-read and cache-write tokens, net cost, and latency. Verify expiry, tenant isolation, policy invalidation, and retention.
- **Compatibility and operations.** Test real SDKs, streamed cancellation, route and preset rollback, and least-privilege access. Establish the current overhead baseline on a mock upstream and publish the effect of each new request-path control under the same load.

## Design decisions to confirm

- The first provider for quota integration, and how frequently its observations can be trusted or refreshed.
- The scoring window, normalization and zero-price behavior, reliability sample minimum, and initial preset weights.
- The strict-budget upper-bound estimator, reservation expiry and ambiguity policy, and settled-charge reconciliation data model.
- Conversation affinity expiry, supported classifier inputs, and policy for changing a pinned route mid-session.
- Which deployment sizes require shared telemetry, concurrency, and route state, and how each behaves during dependency failure.
