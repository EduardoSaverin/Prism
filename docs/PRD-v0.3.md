# Prism Product Requirements Document

**Revision 0.3 · Draft for review**

## What we are building

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart TB
    accTitle: Planned provider request flow
    accDescr: An app calls a stable Prism route. Prism finds an eligible provider, reserves budget, sends the call, and reports the result and cost.
    App["App calls<br/>support-chat"] --> Pick{"Eligible provider<br/>on the configured route?"}
    Pick -->|Yes| Budget["Reserve budget for the attempt"]
    Pick -->|No| Reject["Return an error"]
    Budget -->|Confirmed| Provider["Send the provider request"]
    Budget -->|Denied or unconfirmed| Block["Block this attempt"]
    Provider --> Reply["Return the reply<br/>Show the route decision and cost"]
```

Prism is one gateway for apps that use several AI providers. An app calls a stable name such as `support-chat`. Prism picks an allowed model, checks the limits before sending the request, and records what happened. The team can change the providers behind that name without changing the app.

The team configures which providers a route can use and how to choose among them. If a provider on that route runs out of quota, Prism automatically tries the next eligible provider under that policy. Prism reserves enough budget before sending the call and shows why it chose the provider, what the call cost, and any savings from prompt caching. If the route has no eligible alternative, Prism returns an error.

The release covers a gateway that teams can run themselves, with an admin API and dashboard. A hosted service, credit billing, a managed network across regions, and running the models themselves are separate decisions. Teams can still control which provider regions their gateway may use.

The linked architecture decision records (ADRs) explain how Prism plans to implement each feature.

## What is already working

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart TB
    accTitle: What Prism supports today
    accDescr: Prism provides a chat API, routes to hosted and private providers, and applies key, spend, rate-limit and cache controls.
    Prism["Prism today"] --> API["Chat and models API<br/>Streaming and tool calls"]
    Prism --> Routing["Hosted and private providers<br/>Routing, retries and failover"]
    Prism --> Controls["Team keys and rate limits<br/>Spend checks and exact cache"]
```

Prism supports OpenAI-style chat, streaming, tool calls, and model listing. It can use hosted and private providers, retry failed requests, switch to another provider, and skip a target that has repeatedly failed. Routes can try targets in order, split traffic by weight, rotate through targets, or prefer targets with faster recent responses.

Team keys, request and token limits, spend tracking, and exact-response caching are in the code. The current spend check looks at recorded spend. Two requests can still start before either records its charge. Usage records include the last target and the number of attempts. OpenTelemetry traces show each provider attempt with its outcome, tokens and cost. Prism reloads its YAML configuration when the file changes. A read-only admin API reports usage, totals and budget spend. A dashboard and versioned configuration with rollback are planned. [Current behavior and setup](../README.md) · [Original PRD](PRD.md)

## Milestones and release gates

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart TB
    accTitle: Prism v0.3 release milestones
    accDescr: Make each attempt visible first, then improve routing and spend control, expand APIs and live configuration, and add controls for more teams and workloads.
    A["A. See what happened<br/>Inspect attempts and cost"]
    B["B. Route and budget<br/>Fall back within limits"]
    C["C. APIs and live config<br/>Apply and undo changes"]
    D["D. More workloads<br/>Check access and retention"]
    A --> B --> C --> D
```

| Order | What we build | How we know it works |
| --- | --- | --- |
| **A. See what happened** | Finish integrating the exact cache. Add a trace for each provider attempt, a read-only usage and budget API, and a basic Docker Compose setup. | Start from a clean environment, make a cache miss and a hit, and see the attempts and cost. Run tests on SQLite and on real PostgreSQL and Redis. |
| **B. Route smarter and control spend** | Add provider quotas, nested routes, live ranking, versioned prices, spend reservations, simultaneous request limits, and provider prompt caching. Add a request view and policy preview. | Two gateways share the last available budget correctly. Prism skips an exhausted provider, uses an eligible fallback and its prompt cache, and shows the decision and final charge. |
| **C. Change settings live and support more clients** | Add configuration updates and rollback, maintained presets, Anthropic Messages, OpenAI Responses, embeddings, and more cloud providers. | Existing clients and configuration still work. SDK tests pass. An operator can preview, apply, and undo a change across gateways. |
| **D. Support more teams and workloads** | Add routing based on the first message, richer analytics, roles and service accounts, audit history, retention controls, and guardrails. Schedule prompt templates, MCP, and additional media support afterward. | Test which tasks benefit from prompt-based routing. Verify that permissions hold through fallbacks and that operators can audit policy changes and check what data was kept. |

Start with [exact cache #10](https://github.com/EduardoSaverin/Prism/issues/10), [admin API #15](https://github.com/EduardoSaverin/Prism/issues/15), [tracing #18](https://github.com/EduardoSaverin/Prism/issues/18), and [Compose #23](https://github.com/EduardoSaverin/Prism/issues/23). Milestone B builds on [provider quotas #12](https://github.com/EduardoSaverin/Prism/issues/12), [cost routing #13](https://github.com/EduardoSaverin/Prism/issues/13), and [quota routing #14](https://github.com/EduardoSaverin/Prism/issues/14). [Live config #16](https://github.com/EduardoSaverin/Prism/issues/16) and [dashboard #22](https://github.com/EduardoSaverin/Prism/issues/22) cover the operator workflow.

Track nested routes and loop checks, live scoring and replay, spend reservations and reconciliation, simultaneous request limits, provider cache accounting, per-attempt costs, Responses API compatibility, model catalog versions, preset updates and rollback, and conversation routing as separate work items with their own tests.

## Routing and reliability

A **route** is the name the app uses. A **policy** tells Prism how to choose among the route’s providers or subroutes. The operator selects it. A route without a strategy tries targets in order. Existing routes keep their behavior.

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart TB
    accTitle: Example of a route with a nested fallback
    accDescr: Route A tries the primary model. If it cannot be used, Route A hands off to Route B, which ranks two backup models by latency.
    RouteA["Route A<br/>Primary first, then Route B"] --> Primary["Primary model"]
    RouteA -->|Primary unavailable| RouteB["Route B<br/>Ranks backups by latency"]
    RouteB --> Backup1["Backup model 1"]
    RouteB --> Backup2["Backup model 2"]
```

- **Nested routes.** Route A can try its primary model and then hand off to Route B, which picks the fastest of its own models. A third route can use both A and B. Prism rejects a loop like A → B → A before applying the configuration. Any subroute uses the same request deadline, retry allowance, and access restrictions. Reaching a target again through another branch does not reset its retry allowance.
- **Maintained presets.** Ship ready-to-use policies that teams can inspect, pin to a version, and customize. Show what an update changes before applying it, keep the app-facing route name stable, and keep the last working version if an update fails. Prism can load installed presets without reaching the catalog.

### Provider quotas and failover

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart LR
    accTitle: How Prism handles provider quotas with or without headers
    accDescr: Prism reads quota headers when present. Without them, it uses its own counter if both the limit and reset time are configured. Otherwise the quota remains unknown. A provider 429 triggers cooldown and eligible fallback in all cases.
    Headers["Provider reports quota"] --> Reported["Use reported quota and reset time<br/>Skip while exhausted"]
    Configured["No headers<br/>Limit and reset are known"] --> Count["Count only Prism’s usage<br/>Skip when the allowance is used up"]
    Unknown["No headers<br/>Limit or reset is unknown"] --> Allow["Keep quota unknown<br/>Run the usual checks"]
    Throttled["Provider returns 429<br/>In any case"] --> Cooldown["Cool down<br/>Try an eligible fallback"]
```

**Start with one Groq project and one chat model.** Refresh quota from each response that reports remaining daily requests, tokens per minute, and reset times. If the provider reports that its allowance is exhausted, skip it until reset. Let one real request establish the first reading or check the allowance after reset. [Groq rate-limit headers](https://console.groq.com/docs/rate-limits#rate-limit-headers)

When a provider sends no quota headers, use the information Prism has:

- **Limit and reset time are known.** Count the requests or tokens Prism sends against the configured allowance. Skip the target when the counter is full and reset it on schedule. Keys and gateways using the same allowance share the counter. Traffic sent outside Prism can still use up the provider’s quota.
- **Limit or reset time is unknown.** Keep the remaining quota unknown and continue with the usual request checks. A `429` tells Prism the provider is throttling.

For any provider `429`, put the target on cooldown and try the next eligible target. Use `Retry-After` for the delay when present and Prism’s default cooldown otherwise. Check capabilities, permissions, region, key health, and quota before ranking any target. Retry only within the request’s remaining time and attempt limit. Once a streamed reply has started, a failure ends the stream with an error and records any available usage.

### Live ranking

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart TB
    accTitle: How Prism orders providers with live ranking
    accDescr: Prism filters eligible targets first, then ranks them by speed, cost and reliability when recent measurements are usable. Otherwise it uses the configured order.
    Eligible["Filter by access, quota and health"] --> Data{"20+ attempts in the last hour?<br/>Latest within 15 minutes?"}
    Data -->|Yes| Score["Score speed, cost and reliability<br/>Balanced weights are 0.5, 0.5 and 1"]
    Data -->|Sparse or stale| Order["Use the configured target order"]
    Score --> Try["Try the first eligible target<br/>Show how it was chosen"]
    Order --> Try
```

**Live ranking is opt-in.** When an operator selects it, use Balanced unless they choose other weights. Prism compares eligible targets by speed, estimated cost, and how often the provider succeeds. The gateway tries the best-scoring target first and shows the inputs and fallback order. Permission, quota, and circuit-breaker checks run before scoring.

| Preset | Speed | Cost | Reliability |
| --- | ---: | ---: | ---: |
| **Balanced** | 0.5 | 0.5 | 1 |
| **Fastest** | 1 | 0 | 1 |
| **Cheapest** | 0 | 1 | 1 |
| **Most reliable** | 0.5 | 0.5 | 2 |

- Use the last **60 minutes** of observations. A 10-minute-old measurement counts half as much as a new one. Treat data as stale after **15 minutes** without an observation, and start trusting a target’s measurements after **20 recent attempts**.
- For streaming, measure both how soon a reply starts and how fast it continues. Count provider throttles, timeouts, and server errors against reliability. Leave out malformed client requests and calls cancelled by the client.
- Use the configured target order when measurements are too sparse or stale. After establishing a baseline, use up to **5% of new conversations** to learn about eligible targets with sparse data.
- On cost-sensitive routes, try priced targets before targets with unknown prices. An operator must explicitly allow unknown prices on those routes. Strict budgets require a safe cost bound for every attempt.

The proposed score multiplies latency, estimated cost, and one divided by success rate, each raised to its own weight. **Lower is better**, and a zero weight ignores that factor. With equal weights, a target taking 0.6 seconds at $0.002 and 99% success beats one taking 0.4 seconds at $0.004 and 95% success. Replay past traffic to test the formula and starting weights before relying on the score.

### Conversation routing

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart TB
    accTitle: When Prism keeps or changes a conversation choice
    accDescr: A new, expired or changed conversation choice is selected again. A temporary failure uses a fallback for one call. A target that is no longer eligible is replaced only after a fallback succeeds.
    Turn["Message with conversation ID"] --> Pin{"Saved choice for<br/>this policy version?"}
    Pin -->|Missing or expired| Choose["Choose a route<br/>Remember it for 60 minutes"]
    Pin -->|Found| Check{"Check the saved target"}
    Check -->|Success| Renew["Renew the 60-minute idle timer"]
    Check -->|Temporary failure| Keep["Use a fallback for this call<br/>Keep the original choice"]
    Check -->|No longer eligible| Replace["Replace the choice after<br/>a fallback succeeds"]
```

An optional policy can use the first message to send a code review to one route and a routine summary to another. If the classifier is unsure, fails, or cannot handle the input, use the configured fallback. Record and budget for the classifier call too.

**Remember the chosen target for 60 minutes of inactivity.** Renew the timer after each successful turn. A new conversation ID, a new routing policy version, or expiry triggers a fresh choice. Keep the saved choice scoped to the team, route, and policy version.

Check permissions and provider availability on each turn. For a temporary failure, use a fallback for that call and keep the saved choice. If the provider’s circuit opens, its quota runs out, or it is no longer allowed, update the saved choice only after an eligible fallback succeeds. For first-message routing, keep fallbacks within the route chosen for the conversation. [Routing ADR](adr/0014-compose-routing-policies.md)

## Spend control and caching

### Spend and limits

```mermaid
%%{init: {"sequence": {"width": 100, "height": 44, "actorMargin": 34, "mirrorActors": false}}}%%
sequenceDiagram
    accTitle: Two requests share the same remaining budget
    accDescr: Prism reserves eight cents for the first request from a ten-cent balance. It rejects the second eight-cent request. The first request costs five cents, and Prism releases the unused three cents.
    participant App
    participant Prism
    participant Provider
    Note over Prism: 10¢ available
    App->>Prism: Request A may cost 8¢
    Note over Prism: Reserve 8¢. 2¢ left.
    Prism->>Provider: Send A
    App->>Prism: Request B may cost 8¢
    Prism-->>App: Reject B (2¢ left)
    Provider-->>Prism: A cost 5¢
    Note over Prism: Charge 5¢ and release 3¢
    Prism-->>App: Return A (5¢ left)
```

If a team has 10¢ left and two calls could each cost 8¢, Prism should reserve 8¢ for the first call before sending it. The second call sees only 2¢ available. If the first call actually costs 5¢, Prism records 5¢ and releases the other 3¢.

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart TB
    accTitle: What happens to a spend reservation
    accDescr: Prism settles confirmed usage, releases the full reservation for a request it never sent, and keeps an uncertain charge held for investigation.
    Outcome{"What do we know<br/>about the attempt?"}
    Outcome -->|Usage confirmed| Charge["Charge once<br/>Release the unused amount"]
    Outcome -->|Request never sent| Release["Release the full reservation"]
    Outcome -->|Charge still unknown| Hold["Keep the reservation<br/>Alert after 24 hours"]
```

- Apply limits to organizations, teams or projects, users or service accounts, and keys. The tightest applicable limit wins. Hard limits can block a request. Soft limits send alerts. Keep the existing budget reset periods and record who changes a limit.
- **Reserve the most each billable attempt could cost.** Check and reserve in one step across all applicable hard budgets. Include bounded input and output, possible cache-write charges, and other applicable provider fees. Assume the request gets no cache discount. For strict-budget chat, use a configurable **1,024-token output cap** when the caller omits one. Apply the same checks before a billable retry, fallback, or classifier call. Block the attempt if Prism cannot safely bound its cost or confirm the reservation.
- **Settle each charge once.** Use confirmed usage to record the charge and release the unused amount. If Prism knows it never sent the attempt, release the whole reservation. If the provider may have received it, keep the amount reserved while Prism checks the charge. Alert after **24 hours** without confirmation. Release or settle it when there is evidence or an operator records a decision in the audit log.
- Keep a version of the prices used for each charge. A free model has an explicit zero price. An unknown price stays unknown and cannot pass a strict budget check. Track cached input and cache writes where the provider reports them. Keep spending enforcement separate from analytics.
- Keep requests-per-minute and tokens-per-minute limits, and add a limit on **how many requests run at once**. A streaming request holds its slot until it finishes or is cancelled. A limit shared by the whole deployment needs a shared counter that can recover a slot if a gateway crashes.

[Spend reservation ADR](adr/0015-reserve-spend-before-provider-attempts.md) · [Pricing and usage ADR](adr/0016-record-provider-attempts-and-version-pricing.md)

### Three kinds of caching

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart TB
    accTitle: What each cache reuses
    accDescr: Exact caching returns a stored answer for the same request. Provider prompt caching reuses work on unchanged input and generates a fresh answer. Semantic caching may return a stored answer to an equivalent question.
    Cache["What can be reused?"] --> Exact["Exact response · first<br/>Same eligible request"]
    Cache --> Prompt["Provider prompt · next<br/>Same start of the prompt"]
    Cache --> Semantic["Semantic response · later<br/>Same meaning, different wording"]
    Exact --> Replay["Return the saved answer<br/>Skip the provider"]
    Prompt --> Generate["Reuse provider work<br/>Generate a fresh answer"]
    Semantic --> Match["Return a saved answer<br/>Only if the match qualifies"]
```

| Type | What it reuses | When we build it |
| --- | --- | --- |
| **Exact response** | A previous answer to the same eligible non-streaming chat request. Prism skips the provider call and records zero provider spend. | Finish first. Check access, request limits, and budgets before lookup. Bypass caching for tool requests. Keep entries separate by team and route, expire them, and allow a caller to bypass the cache. Route changes should stop old entries from being reused. |
| **Provider prompt** | Work the provider did on the unchanged start of a prompt, such as instructions or conversation history. The provider still writes a fresh answer. | Build next. Start with Anthropic and one OpenAI-compatible endpoint. Show cached input, uncached input, and cache-write cost. Test streams, tools, and fallbacks. |
| **Semantic response** | A previous answer to a differently worded question with the same meaning. | Evaluate later as opt-in work. Test that similar-looking questions receive the right answer and that stale or cross-tenant answers are never reused. |

[Cache design ADR](adr/0013-separate-response-and-provider-prompt-caching.md) · [Semantic cache #11](https://github.com/EduardoSaverin/Prism/issues/11)

## API and provider coverage

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart TB
    accTitle: The order Prism adds client APIs
    accDescr: Prism starts with Chat Completions and Models, adds Anthropic Messages and OpenAI Responses, and then adds embeddings and media support.
    Today["Today<br/>Chat Completions and Models"]
    Next["Next<br/>Anthropic Messages and OpenAI Responses"]
    Embed["Then<br/>Embeddings"]
    Media["Later<br/>Image and document inputs, then more media"]
    Today --> Next --> Embed --> Media
```

Keep Chat Completions and Models compatible with existing clients. Add Anthropic Messages and OpenAI Responses, then embeddings. Test each API with real SDKs, including streaming, tool calls, structured output, cancellation, errors, and usage reporting where supported.

Keep a versioned model list showing what each target supports, its limits, region, prices, and cache features. Use it to skip models that cannot handle a request. Prioritize Bedrock, Vertex AI, and Azure where they add capacity or cloud identity support. Keep private OpenAI-compatible endpoints supported. Add image and document inputs before expanding into audio and image generation. [API and provider ADR](adr/0018-keep-client-protocols-and-provider-capabilities-explicit.md)

## Administration, observability and security

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart TB
    accTitle: From configuration changes to request inspection
    accDescr: Prism validates admin changes before activation. A running gateway checks access and records attempts and costs for request inspection.
    Edit["Authorized admin proposes a change"] --> Validate{"Valid configuration?"}
    Validate -->|Yes| Activate["Activate the new version<br/>Keep rollback available"]
    Validate -->|No| Preserve["Keep using the last valid version"]
    Activate --> Gateway["Gateway checks access on each request"]
    Preserve --> Gateway
    Gateway --> Record["Record attempts, timing and cost<br/>Metadata by default"]
    Record --> Inspect["Operator looks up the request by ID"]
```

- **See a request.** Search by request ID. Show why Prism picked or skipped a provider, which attempts ran, when the reply started, which input was cached, and what is charged or still uncertain. Start with traces and basic metrics, then add views by team, key, app, user, and session. Add tool analytics and exports later. Keep request and response contents out of logs by default.
- **Change settings safely.** Start with read-only access to usage and budgets. Later, let authorized admins edit keys, budgets, routes, presets, and prices. Validate a complete configuration before applying it. Show which version each gateway is using and let admins roll back. A running request keeps one consistent route configuration while current access restrictions still apply.
- **Control access and data.** Separate admin roles from inference keys. Add scoped service accounts, sign-in through an identity provider, audit history, and allowlists for models, operations, and regions. Support turning content capture on explicitly, deleting stored content, and masking sensitive data. Keep credential values out of traces, configuration records, and exports. Gateway data retention and provider data retention are separate controls.
- **Install and operate Prism.** Ship Compose early, then add Helm, backup and restore, and upgrade and rollback checks before general availability.
- **Add agent tools later.** Add versioned prompt templates after config rollback works. Give the gateway for AI tools (MCP) its own milestone for tool registration, permissions, credentials, and an audit record of calls.

[Configuration ADR](adr/0017-activate-versioned-config-snapshots.md) · [Telemetry ADR](adr/0016-record-provider-attempts-and-version-pricing.md)

## Deployment and outages

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart TB
    accTitle: What Prism stores in single-process and multi-process deployments
    accDescr: One gateway can use memory for live state and SQLite for strict spend. Multiple gateways coordinate live state in Redis, use PostgreSQL for spend and configuration, and keep their last validated routes locally.
    Deploy{"How many gateway processes?"}
    Deploy -->|One| One["Local memory for live state<br/>SQLite for strict spend"]
    Deploy -->|Two or more| Many["Each gateway keeps its<br/>last validated routes locally"]
    Many --> Redis["Redis<br/>Quotas, request slots, session pins<br/>and live routing measurements"]
    Many --> SQL["PostgreSQL<br/>Spend ledger and config version"]
```

**One gateway process** can keep recent health readings, provider quotas, request slots, and conversation choices in memory. Store strict spend reservations in SQL so they survive a restart. SQLite is enough for this setup.

**Two or more gateway processes** share quota counters, request slots, conversation choices, and routing health readings in Redis. Use PostgreSQL for the spend ledger and the active configuration version. Each gateway keeps a local copy of its last validated routes.

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart LR
    accTitle: How Prism responds when a limit is reached or a shared service fails
    accDescr: Stale health data uses the configured order. A reached limit returns 429, and unconfirmed admission returns 503. Configuration and conversation stores each have a safe fallback.
    Health["Routing measurements go stale"] --> Order["Use configured order<br/>Keep access and limit checks"]
    Full["Strict limit reached"] --> TooMany["Return 429"]
    Unknown["Strict admission cannot be confirmed"] --> Unavailable["Return 503"]
    Config["Configuration store unavailable"] --> Last["Use last valid routes<br/>only if access can be checked"]
    Pin["Saved conversation choice unavailable"] --> Fallback["Use configured fallback<br/>Return 503 if none is eligible"]
```

| If this fails | What Prism does |
| --- | --- |
| **Telemetry or live health data** | Keep serving. When routing measurements go stale, use the configured target order and continue checking eligibility and limits. |
| **Strict request or spend limits** | Return `429` when the limit is reached. Return `503` when Prism cannot confirm it can admit the request. |
| **Configuration store** | Use the last validated routes while current access rules can still be checked. Reject affected traffic if Prism lacks a valid configuration or cannot verify access. |
| **Conversation store** | If Prism cannot read the saved choice, use the configured fallback for that call and record why. Return `503` if there is no eligible fallback. |

## Verification and success measures

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 28, "padding": 10, "wrappingWidth": 150}}}%%
flowchart LR
    accTitle: What we test before a milestone is ready
    accDescr: The release checks cover provider fallback, shared spend, cache behavior, and client compatibility during changes and outages.
    Outage["Primary provider outage"] --> Route["Goal of at least 99% success<br/>with an eligible, healthy fallback"]
    Race["Two gateways near a budget cap"] --> Spend["No double spending<br/>Settle each charge once"]
    Cache["Repeat requests and follow-up turns"] --> Reuse["Verify cache behavior<br/>Measure cost and latency"]
    Ops["SDK tests and dependency outages"] --> Safe["Verify access, rollback<br/>and safe failure behavior"]
```

- **Routing.** Simulate a primary outage with a healthy, eligible fallback. Keep the proposed goal of at least 99% request success in that test. Report latency, time to first token, and attempts per request.
- **Spend.** Run two gateways near the same budget cap. Verify that each charge is recorded once, including after a timeout, restart, price change, or budget reset.
- **Caching.** Test identical requests and changing messages in the same conversation. Measure skipped provider calls, cached tokens, cost, and latency. Check expiry, configuration changes, and isolation.
- **Compatibility and operations.** Run the SDK tests and exercise cancellation, access restrictions, upgrades, and configuration rollback. Simulate losing live measurements, shared limits, configuration, and saved conversation choices. Measure how much time Prism itself adds before and after new controls.

[Architecture decision records](adr/)
