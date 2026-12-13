# 0039. The compact route is a Responses call

Date: 2026-12-13
Status: Accepted

## Context

ADR-0029 put the Responses route behind the plugin by acting on the call types `responses` and
`aresponses`. LiteLLM also serves `POST /v1/responses/compact`, the compaction of a Responses
conversation, and hands it to callbacks with a call type of its own, `acompact_responses`. The
plugin did not know that type, so it treated the call like an embedding and let it through.

Measured on a LiteLLM proxy (1.108.0 and 1.112.6, PostgreSQL store, a fake OpenAI upstream with
fixed usage), with the same five calls on both routes (#115): where `/v1/responses` answered
400 `missing_attribution`, 403 `model_not_allowed`, 422 for a model without a price and 403
`budget_exceeded`, the compact route answered 200 every time, and the plugin's ledger had no
row for it. A compact call sends the whole conversation to the model and is billed for it.

## Decision

- **`compact_responses` and `acompact_responses` are Responses call types.** The call runs the
  same path as `/v1/responses`: attribution, registry, price book, allow-lists, rate limit and
  the budget reservations before the upstream call, the cost settled from the success event,
  a rejection that speaks as on every plugin route (ADR-0034). The proxy was seen to send
  `acompact_responses`; `compact_responses` is its synchronous twin in LiteLLM's list of call
  types and is covered for the same reason `responses` is.
- **The estimate needs nothing new.** A compact request carries `input` and optionally
  `instructions`, and no `max_output_tokens`, so the budget's `reserve_output_tokens` (bounded
  by `reserve_output_tokens_max`, ADR-0028) stands in for the output.
- Plugin only; the gateway has no Responses route. No schema revision.

Measured with the change, on both LiteLLM versions: the five calls answer on the compact route
as they do on `/v1/responses`; the marker travels under `litellm_metadata` and reaches the
success event; the usage arrives there in the chat shape (`prompt_tokens`,
`completion_tokens`); the response carries `X-FinOps-Request-Id`, `X-FinOps-Currency` and the
budget headers; the upstream receives the request body unchanged (`model`, `input`).

Considered and not chosen:

- Refusing every call type the plugin does not know. It would have closed this gap before
  anyone found it, but it would also stop embeddings, images and audio, which pass through by
  design today (ADR-0029), in every deployment that upgrades. That is a change of contract
  that deserves a release of its own, not a fix.

## Consequences

- A compact call is attributed, checked and in the ledger like any other call on the route. A
  client that sends no `X-Project` on it is now refused with 400 where it was served before;
  a key with a default project in its metadata is not affected.
- The route list stays a list of call types the plugin knows. A model-calling route that
  LiteLLM adds under a new call type passes through until it is added here. A LiteLLM upgrade
  is the moment to compare LiteLLM's call types with this list.
- Not measured: a real upstream, and which clients call this route.
