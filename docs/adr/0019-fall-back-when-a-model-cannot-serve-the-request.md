# 0019 Fall back when a model cannot serve the request

Status: accepted

## Context

Providers answer 400 both for a broken request and for a valid one this model
cannot take: a prompt longer than its context window, a `max_tokens` above its
output limit, or a parameter it does not support. Prism treated every 400 as
broken and stopped, so a route whose first target had a small context window
failed even when a later target could answer. A provider 404 for a model name it
does not know is a mistake in Prism's configuration, yet it also stopped the
request as if the caller had sent a bad body.

Falling back on every 400 is not right either. A request that is broken for one
provider is broken for all of them, and trying each would only add latency.

## Decision

- Add three error kinds. None retries the same target, all try the next one,
  and none counts towards the circuit breaker, because the provider is healthy.
  - `context_too_long`: the prompt does not fit this model. If every target says
    so, the caller gets 400 with code `context_length_exceeded`, the code OpenAI
    clients already check before trimming history.
  - `target_unsuitable`: this model or adapter cannot serve the request as sent,
    such as a parameter it rejects or an output limit below `max_tokens`. 400
    with code `unsupported_by_model`.
  - `upstream_model_not_found`: the provider does not know the configured model.
    502 with the provider message hidden, like a failed provider key.
- Recognise a model limit only from explicit signals: an OpenAI-style error code
  where the provider sends one, and the provider's own wording where it does
  not. A 400 that matches neither stays `invalid_request` and stops, as before.
  A provider 413 is a model limit, since body size limits differ by provider.
- Split adapter rejections before sending. `UnsupportedRequestError` means this
  adapter cannot express the request and tries the next target.
  `MalformedRequestError` means the request is broken for any provider and stops.
- When targets fail for different reasons, report the last failure that was not
  a model limit. A target that was down might have served the request, so a 502
  or 429 is the honest answer and invites a retry. Report a model limit only
  when every attempt hit one.

## Consequences

A long conversation on a route with mixed context windows now reaches the model
that can hold it, at the cost of one failed call per smaller model. The catalog
in [ADR 0018](0018-keep-client-protocols-and-provider-capabilities-explicit.md)
removes that cost by skipping targets that cannot fit the request before sending.

Matching provider wording can miss when a provider rewords an error. A miss
falls back to the old behaviour, a 400 that stops, so it is safe but should be
caught by the adapter tests when providers change their messages.
