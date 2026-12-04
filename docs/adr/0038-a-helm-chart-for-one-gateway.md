# 0038. A Helm chart for one gateway

Date: 2026-12-04
Status: Accepted

## Context

Teams that run Kubernetes asked for a standard way to deploy the gateway (#59). Without a
chart each team writes its own manifests: where the config files go, how
`LFG_DATABASE_URL` and the provider key get in, where the SQLite ledger lives and how
Prometheus finds `/metrics`. The reference deployment on Azure (`deploy/azure/`) answers the
same questions for Container Apps; a chart answers them once for Kubernetes.

The gateway has two kinds of ledger. SQLite is a file and is for one process only. PostgreSQL
serves several replicas (`docs/database.md`). Rate limits are in memory per replica
(ADR-0008) either way.

## Decision

- **A minimal chart in `deploy/helm/llm-finops-gateway/`:** Deployment, Service,
  ServiceAccount, Secret, an optional ConfigMap, an optional PersistentVolumeClaim and an
  optional Prometheus ServiceMonitor. The pod runs as UID 10001 like the image, without a
  service account token, with `/healthz` as liveness and readiness probe.
- **The image's config is the default; the ConfigMap is optional** (`config.enabled: false`).
  The image ships the project's price book and policies and an empty `keys.yaml`, so a default
  install starts and answers `401` until keys are added. A ConfigMap that is turned on replaces
  all three files at `/app/config`; an empty price book in a default ConfigMap would reject
  every model, which is worse than the shipped one. A checksum annotation restarts the pod when
  the ConfigMap changes, although the gateway reloads the price book and policies itself
  (ADR-0022), because the key file is not reloaded.
- **The chart's Secret, or `existingSecret`.** The chart can create a Secret from
  `secret.databaseUrl` and `secret.providerApiKey`, which is enough for a first install. A
  production install names a Secret it manages itself (sealed secrets, an external secrets
  operator, Key Vault) with the keys `database-url` and `provider-api-key`, so no credential
  sits in a values file. The provider key's variable name is a value, because each adapter
  reads its own (`LFG_OPENAI_COMPAT_API_KEY`, `LFG_AZURE_OPENAI_API_KEY`).
- **The default image tag is `v` plus `appVersion`.** `appVersion` stays the package version
  (`0.5.3`, what `/healthz` reports); the release workflow publishes `v0.5.3`. A test holds
  `appVersion` equal to the version in `pyproject.toml`, so a release cannot leave the chart
  behind.
- **One replica on SQLite, with `Recreate`.** `persistence.enabled: true` is the default: the
  SQLite ledger lives on a `ReadWriteOnce` volume at `/data` and survives pod restarts. With
  it the Deployment uses the `Recreate` strategy, so `helm upgrade` stops the old pod before
  the new one starts. A rolling update ran two pods on one `gateway.db` for about ten seconds
  on a single node, and on several nodes the new pod can wait for the volume. The chart fails
  to render `replicaCount` above 1 together with `persistence.enabled`.
- **PostgreSQL for more than one replica,** with `persistence.enabled: false` and the rolling
  update. The documentation says that rate limits then count per replica (ADR-0008).

Left out on purpose:

- **Ingress.** The gateway is meant to sit behind internal networking, and every cluster has
  its own ingress controller, TLS and auth in front of it. A Service is the common part.
- **Autoscaling.** An HPA on SQLite would break the one-replica rule, and on PostgreSQL every
  added replica multiplies the effective rate limit. Scaling is a decision for the operator,
  not a default.
- **A PostgreSQL subchart.** The database outlives the gateway and has its own roles
  (`docs/database.md`); the chart takes a URL.
- **A migration job.** An empty database is migrated at start; an existing one is migrated with
  `llm-finops-gateway ledger migrate` (ADR-0026), which stays an explicit step.

## Consequences

- `helm install` with no values gives a working gateway on Ollama with a persistent ledger, at
  the tag that matches the chart.
- An upgrade on SQLite has a short gap between the old pod stopping and the new one being
  ready. That is the price of one writer on the file.
- CI runs `helm lint --strict` and `helm template` with the defaults and with a values file
  that turns on the ConfigMap, `existingSecret` and the ServiceMonitor, and checks that two
  replicas with persistence do not render.
- The chart's `version` is separate from `appVersion` and is bumped when the chart changes.
  The chart is not published to a Helm repository; it is installed from a checkout.
