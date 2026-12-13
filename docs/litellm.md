# Running the FinOps rules inside LiteLLM

The gateway's rules can run inside an existing LiteLLM proxy as a callback plugin (ADR-0019):
no second proxy, the same price book, policy file and ledger. This page is the plugin's guide;
the last section records what the LiteLLM hooks can see, as measured on 2026-11-05 with
LiteLLM 1.108.0 (`ghcr.io/berriai/litellm:main-stable`, digest
`sha256:c560d317136880ea92d62334d4367ab10955b1af189dd3ea24f6551290b1d6c1`), and
will become the plugin's user guide.

![The FinOps plugin inside LiteLLM](images/architecture-litellm.svg)

## Install

```bash
pip install "llm-finops-gateway[litellm]"   # LiteLLM 1.108 to 1.112, tested on both ends
```

In the proxy config, register the plugin instance (an instance, not the class):

```yaml
litellm_settings:
  callbacks: llm_finops_gateway.litellm_plugin.plugin
```

The plugin reads the gateway's settings from the environment: `LFG_PRICING_PATH`,
`LFG_POLICIES_PATH` and `LFG_DATABASE_URL`. Point them at the same files and database the
gateway uses, or at a copy; `examples/litellm/` has a complete compose stack, a Dockerfile
that installs the package into the official LiteLLM image, and `demo.sh`.

## What it does per chat call

The same steps run for `/v1/chat/completions`, for the Anthropic `/v1/messages` route, which
is what Claude Code calls (ADR-0027; a ready stack is in `examples/claude-code/`), and for the
OpenAI Responses route `/v1/responses`, which GitHub Copilot can call (ADR-0029).

| Step | LiteLLM hook | Behaviour |
| --- | --- | --- |
| Attribution | `async_pre_call_hook` | Team = the `team_alias` of the LiteLLM team the key belongs to; project from `X-Project`, use case from `X-Use-Case`, falling back to the key's metadata (`{"finops": {"project": ..., "use_case": ...}}` on `/key/generate`). A key without a team, or a call without a project from either source: `400 missing_attribution`, before the call |
| Price | same hook | Model not in the price book: `422`, before the call. LiteLLM's own cost map is not consulted |
| Policy | same hook | Project registry (`403 project_not_registered`, `403 use_case_not_registered`), allow-lists (team, project, use case), rate limit (`429` with `Retry-After`) and the atomic team, project, model and use case budget reservations (`403 budget_exceeded`, or a warning at the warn threshold), exactly as in the gateway |
| Settle | `async_post_call_response_headers_hook` (non-streaming chat completions) or `async_log_success_event` (streaming, and every `/v1/messages` and `/v1/responses` call) | Usage from the response, cost from the price book with cache reads and cache writes at their own prices, one ledger row and the reservation settled in one transaction |
| Release | `async_log_failure_event` | The reservation is given back when the upstream call fails |

On `/v1/messages` the project and use case come from the same headers (Claude Code sends
them through `ANTHROPIC_CUSTOM_HEADERS`) and `/v1/messages/count_tokens` passes through
without the plugin.

A rejection carries its explanation in the error message on every route
(`budget_exceeded: team 'dev' has used ...`), with the bare code in
`provider_specific_fields.code` (ADR-0034): LiteLLM passes only that message on, and editors
and coding agents show the developer nothing else.

On `/v1/responses` the estimate reads `input`, `instructions`, `tools` and
`max_output_tokens`. What the developer sees of a rejection depends on the client: Copilot
CLI shows the message of a `400` and replaces a `403` with a generic authentication message;
VS Code shows the message of a `403` and the whole body of a `400`, after five retries.
GitHub Copilot CLI sends no custom
headers, so give its LiteLLM key the project and the use case in the key metadata; VS Code's
Custom Endpoint provider can set `X-Project` and `X-Use-Case` per model with `requestHeaders`.
`/v1/responses/compact` runs the same checks and is settled the same way (ADR-0039); it has no
`max_output_tokens`, so the budget's `reserve_output_tokens` stands in for the output.
Other call types (embeddings, images, audio) pass through without the plugin.

Headers on every settled non-streaming response: `X-FinOps-Request-Id` (prefix `lt-`),
`X-FinOps-Cost-USD`, `X-FinOps-Currency`, `X-FinOps-Cached-Input-Tokens`, `X-FinOps-Budget-*`,
`X-FinOps-Warning`. Streamed
responses, `/v1/messages` and `/v1/responses` responses carry the request id and the budget state as of the
start of the call; their cost
is settled when the stream ends and is visible in the ledger and the report page. The response
body is never modified: there is no `x_finops` block in LiteLLM mode.

The ledger row holds metadata only: team, project, use case, key alias, provider, model,
token counts, cost and the price book version. Prompts, completions and tool payloads are never
stored by the plugin; LiteLLM's own request log is a separate, configurable feature.

The price book does not update itself: `llm-finops-gateway pricing sync` compares the file
with the Azure Retail Prices API and prints the differences, `--write` rewrites the rows and
bumps the version, and the change goes through a pull request like any other policy change.
Run it on whatever cadence the organisation reviews prices (weekly, or when a model is added).
The plugin watches both files and picks an edit up on the next call, no restart (ADR-0022);
mount the directory, not the single file, so that a rename-based edit is visible.
The ledger grows by one row per served call and one counter per team, project and month, and
is never pruned by the plugin.

The team name in `policies.yaml` must equal the LiteLLM `team_alias`. LiteLLM's own key and
team budgets keep working next to the plugin; pick one of the two as the number teams are
told about.

A key that serves one application can carry its attribution itself, so the application sends
no header:

```bash
curl -s -X POST $LITELLM/key/generate -H "Authorization: Bearer $MASTER" \
  -H "Content-Type: application/json" \
  -d '{"team_id":"<team id>","key_alias":"support-bot","metadata":{"finops":{"project":"chat-assistant","use_case":"faq"}}}'
```

`X-Project` and `X-Use-Case` still win when a call sends them. An optional `X-Run-Id` header
is stored on the ledger row and echoed as `X-FinOps-Run-Id` (ADR-0030).

Add `"pin": true` to the block and the key's values are binding instead of defaults (ADR-0035):

```bash
  -d '{"team_id":"<team id>","key_alias":"alice-plan","metadata":{"finops":{"project":"my-repo","use_case":"plan","pin":true}}}'
```

A call with that key and `X-Use-Case: implement` is refused with `403 use_case_not_allowed`,
another project with `403 project_not_allowed`, before any provider call; a header that agrees
with the key, or none, is served. Use it for one key per phase of a development cycle: what a
client's settings say then cannot move a call into another phase. The pin is as strong as key
issuance, so hand out keys, not the right to create them.

Pinned keys suit pipelines and agents. For people, one key each is enough when the model name
carries the phase (ADR-0036): give the alias a use case in the price book and a `model_name`
in LiteLLM's config,

```yaml
# pricing.yaml
  sdd-plan: { alias_of: claude-opus-5-5, use_case: plan }
# LiteLLM config
  - model_name: sdd-plan
    litellm_params: { model: anthropic/claude-opus-5-5, api_key: os.environ/ANTHROPIC_API_KEY }
```

and a call to `sdd-plan` is recorded and governed under `plan` without any header. A call to
it that says another use case, by header or by a pinned key, is `403 use_case_not_allowed`.

## Try it locally

`examples/litellm/docker-compose.yml` starts four services next to a PostgreSQL store for
LiteLLM: the proxy with a probe callback only (port 4000, the "before" picture), the proxy with
the plugin (port 4001), the gateway's report page over the plugin's ledger (port 8081) and the
Streamlit assistant (port 8501, `examples/assistant/`: sign in with a key, receipt, docs Q&A).

```bash
cd examples/litellm
docker compose --env-file ../../.env up -d --build      # Azure OpenAI endpoint and key from .env
./demo.sh                                               # creates two teams and keys, runs six calls
open http://localhost:8081/finops                       # the same report page the gateway serves
open http://localhost:8501                              # the assistant: sign in with a key, ask, read the receipt
open http://localhost:4001/ui                           # LiteLLM admin UI, admin / the master key
```

`demo.sh` keeps the virtual keys in `.demo-keys/` (git-ignored) and writes them for the
assistant container, which reads them on its next start. The example policies also define
three role teams for the assistant: `ceo` (any model, a budget it will not reach),
`team-leads` (two models, a small budget) and `employees` (the cheapest model, the smallest
budget). The calls by hand, with the customer-support key:

```bash
KEY=$(cat .demo-keys/customer-support.key)
curl -s -D - -o /dev/null http://localhost:4001/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "X-Project: chat-assistant" -H "X-Use-Case: faq" \
  -H "Content-Type: application/json" \
  -d '{"model":"gpt-4.1-mini","messages":[{"role":"user","content":"Say OK"}],"max_tokens":5}' \
  | grep -i x-finops
curl -s http://localhost:8081/v1/finops/summary | python3 -m json.tool
```

The plugin publishes the gateway's own `lfg_*` metrics (requests by outcome, cost, tokens,
upstream latency, budget ratio) into the registry LiteLLM serves on `/metrics/` (trailing
slash; the master key as bearer token), next to LiteLLM's `litellm_*` series. The shipped
Grafana dashboard therefore shows LiteLLM traffic unchanged. The local Prometheus of
`docker-compose.observability.yml` scrapes it with this job (already in
`observability/prometheus.yml`):

```yaml
  - job_name: litellm
    metrics_path: /metrics/
    authorization: { credentials: sk-lfg-master-local-only }
    static_configs:
      - targets: ["host.docker.internal:4001"]
```

Enable LiteLLM's own `prometheus` callback in `litellm_settings.callbacks` next to the plugin
(as `config.plugin.yaml` does) so that the endpoint exists; the plugin's series are served
there regardless of which callbacks are on.

## The report page inside the LiteLLM dashboard

![The report page as a LiteLLM dashboard plugin](images/litellm-dashboard-finops.png)

The gateway's report page can be a LiteLLM dashboard plugin (ADR-0024): the dashboard shows
"FinOps" in its mode switcher, loads the report in a frame and signs the viewer in with the
identity it holds, so admins get one console. Two settings on the report service and one
entry in the proxy config:

```yaml
# LiteLLM config.yaml
general_settings:
  plugins:
    - name: finops
      display_name: FinOps
      url: https://finops.example.com      # the URL browsers reach the report at
```

```bash
# the report service (the gateway, pip install "llm-finops-gateway[litellm-ui]")
LFG_LITELLM_PLUGIN_NAME=finops
LFG_LITELLM_SALT_KEY=<the proxy's LITELLM_SALT_KEY>
```

LiteLLM derives a key per plugin from its salt key and encrypts a 30-second identity claim
with it; the report service verifies the claim, admits `proxy_admin` and `proxy_admin_viewer`
only, and sets an HttpOnly session cookie (`SameSite=None; Secure`, eight hours) that gives
the report the scope of a `role: finops` key. Because the report is a third-party frame, the
cookie needs HTTPS or `localhost`; the example stack serves it on `http://localhost:8081`.
Nothing changes for team keys and finops keys outside the dashboard.

## Deploy to Azure Container Apps

`deploy/azure/litellm.bicep` adds the LiteLLM direction to an environment created by
`deploy/azure/main.bicep`: the proxy with the plugin (`examples/litellm/Dockerfile`), the report
page as a dashboard plugin and the assistant, a `litellm` database on the existing PostgreSQL
server, and an Azure Files share with `pricing.yaml`, `policies.yaml` and the LiteLLM config
mounted read-only into the proxy and the report. `deploy/azure/litellm-deploy.sh` runs the whole
thing (images built with `az acr build`, secrets from Key Vault, Bicep, config upload, demo
teams and keys); `deploy/azure/push-config.sh` uploads an edited policy or price book and the
hot reload makes it live on the next call. Details and cost in
[deploy/azure/README.md](../deploy/azure/README.md).

## Alerts

The plugin posts the gateway's webhook alerts (ADR-0017) from the same events: `budget_warn`
when a team crosses `warn_at`, `budget_block` when a call is refused for the budget,
`upstream_error` when LiteLLM reports a failed call. Set `LFG_ALERT_WEBHOOK_URL` (and
optionally `LFG_ALERT_FORMAT=teams`, `LFG_ALERT_COOLDOWN_SECONDS`) in the proxy's environment;
nothing is posted without the URL. LiteLLM's own alerting keeps working next to it.

## What it does not do (yet)

- Chat completions, `/v1/messages` and `/v1/responses` are priced; embeddings and other call
  types pass through untouched.
- Per-user attribution: the plugin keys calls by team; a user id from LiteLLM is not
  recorded on the ledger row.

## Latency

Measured on 2026-11-05 against Azure OpenAI from a laptop, 40 calls each after warm-up,
through the same LiteLLM image with and without the plugin: median 816 ms versus 759 ms,
p95 1296 ms versus 905 ms. The difference is within the run-to-run noise of the upstream call;
the plugin's own work is in-memory checks plus one SQLite or PostgreSQL transaction.

## What the hooks see (spike, 2026-11-05)

Measured with `examples/litellm/` (a LiteLLM proxy, a PostgreSQL store and a probe callback
that prints every hook call), a team `customer-support` created with `/team/new` and a key
created with `/key/generate` under it.

| Fact | Result |
| --- | --- |
| Request headers in `async_pre_call_hook` | Yes: `data["proxy_server_request"]["headers"]`, lower-cased keys (`x-project`, `x-use-case`) |
| Team of the calling key | Yes: `user_api_key_dict.team_alias` (`customer-support`), `team_id`, `key_alias` |
| Metadata set in the pre-call hook | Reaches the headers hook (`data["metadata"]`) and the success and failure events (`kwargs["litellm_params"]["metadata"]`). LiteLLM fills `metadata` with many keys of its own, so the plugin uses one namespaced key |
| Headers hook, non-streaming | Runs after the upstream call with the `ModelResponse` (usage available); headers it returns reach the client |
| Headers hook, streaming | Runs before the stream completes (a stream wrapper, no usage yet): only the request id can be set, cost is settled from the success event |
| Success event, streaming | Fires once the stream ends, with the final usage (`prompt_tokens`, `completion_tokens`, `cached_tokens`) and `response_cost` |
| Model names in the success event | `kwargs["model"]` is the deployment (`gpt-4.1-mini-dev`), `standard_logging_object["model"]` is `azure/gpt-4.1-mini-dev`; the name the client used comes from the pre-call metadata |
| Unpriced model (`input_cost_per_token: 0`) | 200 OK, `x-litellm-response-cost: 0`: nothing stops it |
| Call without `X-Project` | 200 OK: LiteLLM has no notion of a project |

Two configuration notes from the same run:

- With `STORE_MODEL_IN_DB=True` and a PostgreSQL store, the `model_list` of `config.yaml`
  was not served on this version (only logged); without it all three models load. The
  example compose file does not set it.
- `callbacks:` must point at an instance (`spike_probe.probe`), not the class.
