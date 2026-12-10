[简体中文](README.zh-CN.md)

# OpenCitadel Helm Chart

This chart deploys the greenfield OpenCitadel runtime: API, universal execution
kernel, UI, sandbox integration, PostgreSQL/Redis options, and optional Ops
Collector/Actuator.

## Prerequisites

- Kubernetes 1.24+
- Helm 3.x
- `opencitadel-api`, `opencitadel-execution-kernel`, `opencitadel-ui`, and
  `opencitadel-sandbox` images
- Persistent volume provisioning for bundled stateful services, or external PostgreSQL (pgvector), Redis and object storage

The chart can create PostgreSQL, Redis, and MinIO for a self-contained install.
The built-in PostgreSQL and Redis are single-replica, evaluation-grade only; for
production use an external/managed service or an operator such as CloudNativePG,
and set `postgresql.enabled=false` / `redis.enabled=false` with `env.POSTGRES_HOST`,
`env.REDIS_HOST` (and related credentials in `secrets.*`) pointing at it.

## Install

For a self-contained install, supply the public HTTPS origin:

```bash
helm lint deploy/helm/opencitadel --set publicUrl=https://citadel.example.com
helm upgrade --install opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --create-namespace \
  --set publicUrl=https://citadel.example.com
```

PostgreSQL, Redis and MinIO are enabled by default. Service addresses, database
names/users, sandbox namespace and egress proxy address follow chart values and
the release. Images default to the GHCR release repositories and chart version.
A fresh install generates independent random credentials in role-specific
Secrets; upgrades reuse existing values. NOTES provides `kubectl` commands to
retrieve the initial administrator email/password. Keep these Secrets with
persistent data when backing up or restoring.

Migration seeds basic knowledge processing on a fresh database: text extraction
and keyword search, with vector search, reranking, GraphRAG, and OCR off. Add a
chat binding in **Settings → Inference** for Ask/Agent answers; enable optional
models and Runtime policy fields as described in the
[knowledge tutorial](../../../docs/tutorials/02-internal-knowledge-base.md).
Upgrades preserve existing policies.

Ingress is disabled by default: route `/api` to the API service and `/` to the
UI at the configured origin, or enable `ingress.enabled` and supply your
controller's class/TLS settings. An explicit enabled `ingress.host`
can supply the origin when `publicUrl` is empty. Production rendering rejects
an absent or non-HTTPS origin; the chart cannot obtain certificates or infer a
real domain. For local chart evaluation use `--set env.ENV=development`
(and port-forward or route the services).

Legacy `env.FRONTEND_BASE_URL`, OAuth and cookie overrides remain available;
the legacy frontend origin override takes precedence over `publicUrl`. Complete
legacy `env.COS_REGION` and `env.COS_BUCKET` settings retain COS when no explicit
`env.STORAGE_PROVIDER` is set; disable `minio.enabled` if that service is unused.
COS and external services remain optional overrides. See `values.yaml` / `values.schema.json` for the grouped
complete reference. Built-in stateful services simplify startup; production
availability and backups still depend on the selected storage/services.

## Runtime topology

| Workload         | Responsibility                                                              | PostgreSQL role                |
| ---------------- | --------------------------------------------------------------------------- | ------------------------------ |
| API              | HTTP, auth, admission, public SSE                                           | `postgresql.user`              |
| Migration init   | greenfield Alembic lineage upgraded to current head and initial config seed | `postgresql.migrationUser`     |
| Execution kernel | commands, decisions, Activities, timers, outbox, projectors, scheduler      | `executionKernel.databaseUser` |
| UI               | Next.js application                                                         | none                           |

Every migration invocation acquires the same PostgreSQL advisory lock across
schema upgrade and initial seed, so concurrent API initContainers serialize.
API and kernel credentials cannot migrate the schema; the kernel has only the
append/claim/projection grants required by its runtime role.

## Important values

| Parameter                                | Default                                | Description                                                        |
| ---------------------------------------- | -------------------------------------- | ------------------------------------------------------------------ |
| `replicaCount.api`                       | `2`                                    | API replicas                                                       |
| `executionKernel.replicas`               | `2`                                    | execution-kernel replicas                                          |
| `executionKernel.databaseUser`           | `opencitadel_execution_kernel_runtime` | dedicated kernel role                                              |
| `executionKernel.metricsPort`            | `9108`                                 | internal Prometheus port                                           |
| `shutdown.timeoutSeconds`                | `90`                                   | bounded application task drain                                     |
| `shutdown.terminationGracePeriodSeconds` | `120`                                   | pod grace; must exceed drain timeout                               |
| `autoscaling.api.enabled`                | `true`                                 | API HPA                                                            |
| `autoscaling.executionKernel.enabled`    | `true`                                 | kernel HPA                                                         |
| `postgresql.enabled`                     | `true`                                 | chart-managed greenfield PostgreSQL                                |
| `redis.enabled`                          | `true`                                 | chart-managed Redis                                                |
| `minio.enabled`                          | `true`                                | chart-managed MinIO                                       |
| `networkPolicy.enabled`                  | `true`                                 | workload network isolation                                         |
| `egressProxy.enabled`                    | `true`                                 | sandbox egress proxy (squid) required by the sandbox NetworkPolicy |
| `pdb.enabled`                            | `false`                                | PodDisruptionBudget (minAvailable:1) for api/kernel                |
| `topologySpread.enabled`                 | `true`                                 | spread api/kernel replicas across nodes                            |
| `monitoring.prometheusRule.enabled`      | `false`                                | render baseline PrometheusRule alerts                              |
| `backup.enabled`                         | `false`                                | scheduled pg_dump CronJob to a PVC                                 |
| `monitoring.grafanaDashboards.enabled`   | `false`                                | render the three Grafana dashboards as a sidecar ConfigMap         |
| `observability.otel.enabled`             | `false`                                | export GenAI spans over OTLP/gRPC (needs `exporterEndpoint`)       |
| `opsCollector.enabled`                   | `false`                                | fixed read-only Patrol Collector                                   |
| `opsActuator.enabled`                    | `false`                                | allowlisted Patrol writes and capability discovery                 |
| `sandbox.runtimeClassName`               | `""`                                   | seed for sandbox Pod `runtimeClassName` (e.g. `gvisor`, `kata`)     |
| `sandbox.runtimeClassUserNamespaces`     | `false`                                | seed: runtime provides user namespaces for Chromium               |
| `sandbox.chromiumSandbox`                | `auto`                                 | seed: `auto` / `enabled` / `disabled` (`--no-sandbox` decision)    |
| `mcpRunner.enabled`                      | `true`                                 | run stdio MCP servers in mcp-runner Pods (not in the kernel)       |
| `mcpRunner.image`                        | `""`                                   | runner image (empty = `image.mcpRunner`, tag = appVersion)         |
| `mcpRunner.runtimeClassName`             | `""`                                   | runner Pod `runtimeClassName` (e.g. `gvisor`)                      |
| `mcpRunner.stdioInProcess`               | `false`                                | development only: spawn stdio MCP inside the kernel (warns)        |
| `migrate.enabled`                        | `true`                                 | run the serialized migration initContainer                         |

`sandbox.*` values are passed as `SANDBOX_RUNTIME_CLASS_NAME`,
`SANDBOX_RUNTIME_CLASS_USER_NAMESPACES` and `SANDBOX_CHROMIUM_SANDBOX` to the
migration, API and execution kernel, and win over the same keys in `env`. They
are seed defaults: the migration writes them into the first Operations Policy
only; after that the live policy (`sandbox.runtime_class_name`,
`runtime_class_user_namespaces`, `chromium_sandbox`) is authoritative, so an
existing installation is unchanged by an upgrade. When `runtimeClassName` is set
and `rbac.create=true`, the chart also renders a ClusterRole/ClusterRoleBinding
granting the execution-kernel ServiceAccount `get` on that one `node.k8s.io`
RuntimeClass (`resourceNames`, cluster-scoped, read-only, no list/watch):
RuntimeClass is a cluster-scoped object, so installing it needs permission to
create cluster RBAC. A live Operations Policy that names a different class
also needs the Helm value updated, otherwise the check fails closed with
`RUNTIME_CLASS_UNVERIFIABLE`.
The kernel checks the RuntimeClass before each Pod and fails the tool call with
`RUNTIME_CLASS_MISSING` (`RUNTIME_CLASS_UNVERIFIABLE` without that grant,
`RUNTIME_CLASS_PREFLIGHT_UNAVAILABLE` when the API server errors or throttles).
See `sandbox/README.md` for the Chromium decision table. Real gVisor/Kata start-up
is not covered by the chart tests (`external_evidence_required`).

`mcpRunner.*` becomes `MCP_RUNNER_*` / `MCP_STDIO_IN_PROCESS` on the API and
execution kernel. For each stdio MCP integration the kernel creates one runner
Pod per record, workspace and kernel MCP manager, with the sandbox Pod's
securityContext (plus `runtimeClassName`; empty = `sandbox.runtimeClassName`),
`activeDeadlineSeconds` (`mcpRunner.maxLifetimeSeconds`) and a per-runner
Secret, owned by the Pod, that holds the integration's `env` and the runner's
bearer token; the kernel's Role may only `create` Secrets. At most
`mcpRunner.maxRunners` runners per kernel process (`MCP_RUNNER_LIMIT_REACHED`
beyond). The kernel deletes untracked runner Pods of this deployment that are
Succeeded/Failed or still Pending past their annotated start deadline (the Secret is
garbage-collected with its Pod). `networkpolicy-mcp-runner` admits only the kernel on
8090 and lets runners reach DNS and the egress proxy only. With
`mcpRunner.enabled=false` stdio integrations fail with
`MCP_RUNNER_NOT_CONFIGURED`. See `mcp-runner/README.md`. Runner Pods under
gVisor/Kata are not covered by the chart tests (`external_evidence_required`).

The schema in `values.schema.json` validates the execution-kernel contract and
rejects obsolete deployment keys.

## Resilience and observability

- `pdb.enabled=true` keeps at least one api/kernel pod during voluntary
  disruptions; use it only with multiple replicas.
- `topologySpread.enabled` (default on) spreads api/kernel across nodes with a
  soft (`ScheduleAnyway`) hostname constraint, so single-node clusters still
  schedule.
- `monitoring.prometheusRule.enabled=true` renders a `PrometheusRule` (requires
  the Prometheus Operator) with baseline alerts: approval-decision timeout rate,
  audit-chain verification failure, execution outbox lag/redelivery backlog,
  sandbox admission rejection rate, HTTP 5xx rate, and rate-limit rejection rate,
  plus the phase-4 governance alerts: policy drift (`policy_drift_total` > 0 in
  5m), blocked credential leaks (`credential_leak_blocked_total` > 0), evidence
  anchoring failures (`evidence_anchor_unavailable_total`, 1h window) and parked
  approval audit rows (`execution_approval_audit_parked_rows`).
  API instrumentation implements `http_requests_total` and `rate_limit_rejected_total`; the rules require actual scrapes to have data.
- `backup.enabled=true` and `postgresql.enabled=true` render the `<release>-postgres-backup` CronJob/PVC with retained `pg_dump` files. This template exposes no HTTP status endpoint: `opsCollector.registeredBackups` still needs a separately provided `status_url`, not a CronJob name. The PVC dump covers only the database and is evaluation-grade; production needs consistent database/object-storage backup.

OpenTelemetry export is configured under `observability.otel`: `enabled`,
`serviceName`, `exporterEndpoint` (an OTLP/gRPC collector URL), `captureContent`
(`none` or `redacted_preview`), `reexportOnRebuild` and `traceUrlTemplate`. They
render `OTEL_ENABLED`, `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_ENDPOINT`,
`OTEL_CAPTURE_CONTENT`, `OTEL_REEXPORT_ON_REBUILD` and `OTEL_TRACE_URL_TEMPLATE`;
explicit `env.OTEL_*` values win. `monitoring.grafanaDashboards.enabled=true`
renders `<release>-grafana-dashboards` (label `grafana_dashboard: "1"`, extra
labels via `monitoring.grafanaDashboards.labels`) with the kernel-health,
model-usage-cost and governance dashboards. See the
[observability runbook](../../../docs/operations/observability.md).

Enable `monitoring.serviceMonitor.enabled=true` to scrape with the generated strong metrics token (or explicit `secrets.metricsToken` override) from `/api/metrics` with bearer auth; an empty token returns 404. The ServiceMonitor currently scrapes only API; configure a separate Prometheus scrape for the kernel metrics Service on 9108. Match monitoring CRDs, selectors, and metrics network policies to your Prometheus deployment.

## Persistent secrets and overrides

Empty values generate credentials on first installation and reuse the existing
Secret on upgrades. This includes the database roles, Redis, MinIO,
`secrets.apiKeySecret`, `secrets.auditSigningKey`, `secrets.jwtSecret`,
`secrets.sessionSecret`, `secrets.databaseAuthorizationSigningSecret`,
`secrets.publicCursorSecret`, `secrets.bootstrapAdminPassword`,
`secrets.sandboxTokenSeed`, and metrics credentials when ServiceMonitor is
enabled. Collector/Actuator tokens
are generated when their workloads are first enabled. Explicit `secrets.*`
values and `opsCollector.token` / `opsActuator.token` still take precedence.

For a secret manager, set `existingSecrets.application`, `postgresBootstrap`,
`migration`, `executionKernel`, `opsCollector`, or `opsActuator` to pre-provisioned
Secret names; use the corresponding generated template's environment-key names.
The chart omits the selected Secret resource. Preserve the role split: the
PostgreSQL administrator credential belongs only to bootstrap and optional
backup, and migration credentials never enter runtime API/kernel containers.

### Integration-secret KEK (`SECRETS_KEK`)

`secrets.secretsKek` encrypts integration credentials (`integration_secrets`).
It must be URL-safe base64 of at least 32 random bytes
(`python -c "import secrets; print(secrets.token_urlsafe(48))"`). Left empty,
it is generated once (48 random bytes) and never regenerated: the stored value
always wins, and an upgrade of a release that already had a KEK but lost it
fails instead of generating a new one. With `existingSecrets.application` the
Secret must contain `SECRETS_KEK`.

To rotate, set a new `secrets.secretsKek`, a new `secrets.secretsKekId`
(lowercase, at most 32 characters) and
`secrets.secretsPreviousKeks: '{"<stored id>": "<stored key>"}'`; keep the
previous key until rotation reports complete. A new key under the stored id is
refused. `helm template` and GitOps renders cannot read the stored Secret, so
they must pass `secrets.secretsKek` explicitly (or use `existingSecrets`);
otherwise every render generates a different KEK.

### Evidence signing key (Ed25519)

The API generates the evidence manifest signing key on first start and stores
its private key encrypted under `SECRETS_KEK` (table `evidence_signing_keys`);
no chart value is needed. Public keys are served at
`GET /api/compliance/signing-keys` and shipped in each package as
`signing-keys.json`.

To preset the key, use the API-only `evidenceSigning` values; never put it into
the shared application Secret (the kernel and migration pods read that one):

- `evidenceSigning.keyId` plus `evidenceSigning.existingSecret` /
  `existingSecretKey` (default `EVIDENCE_SIGNING_PRIVATE_KEY_B64`) naming a Secret
  you manage, or
- `evidenceSigning.keyId` plus `evidenceSigning.privateKeyB64` (standard base64 of
  a raw 32-byte Ed25519 private key); the chart renders a dedicated
  `<release>-evidence-signing` Secret.

For production and GitOps prefer `evidenceSigning.existingSecret` (managed by a
Secret Manager or sealed/external secrets): an inline `privateKeyB64` is stored in
the Helm release record and in every values file or rendered manifest that
carries it.

Only the API container receives `EVIDENCE_SIGNING_*` (via `secretKeyRef`).
Rotating a preset needs a new `keyId`; once a preset key is active, removing it
makes the API refuse to start.

Evidence anchoring and the `include_content` budget have no dedicated values:
set `env.EVIDENCE_ANCHOR` (`rfc3161` or `transparency_log`),
`env.EVIDENCE_ANCHOR_URL`, `env.EVIDENCE_ANCHOR_TIMEOUT_SECONDS` and
`env.EVIDENCE_MAX_CONTENT_BYTES` (see the deployment guide's governance settings
table). The `rfc3161` mode needs an API image built with `WITH_ANCHOR=1` (optional `anchor`
dependency group); a failed anchor never blocks an export.

Upgrades refuse to generate replacement required keys when an expected Secret
or key is missing. The previous database-signing fallback to `SESSION_SECRET`
is retained for legacy releases that did not have a separate key. Rendering
with `helm template --is-upgrade` without cluster access therefore needs explicit
credentials; actual upgrades use Kubernetes lookup. Rendered installation
manifests contain secrets: protect output files and do not commit them.
Use your secret manager's rotation process and retain encryption/signing key
rings as described in the [deployment guide](../../../docs/operations/deployment.md).

## Security requirements

- Keep `networkPolicy.enabled=true` and scope sandbox ingress to API/kernel.
- Keep `egressProxy.enabled=true`: it deploys the squid egress proxy that every
  sandbox must traverse for outbound traffic. The sandbox NetworkPolicy allows
  only DNS plus port 3128 to the proxy Pod (label
  `app.kubernetes.io/component=egress-proxy`), so the proxy resolves each
  destination and enforces the private-range/metadata blacklist from
  `deploy/squid/squid.conf`. The api/kernel `SANDBOX_HTTP_PROXY`,
  `SANDBOX_HTTPS_PROXY`, and `SANDBOX_CHROME_ARGS` default to
  `http://<release>-egress-proxy:3128`. Disabling it fail-closes all sandbox
  egress except DNS For an external proxy, override `env.SANDBOX_*` and update NetworkPolicy to permit that exact proxy destination. Squid denies unsafe ports and private/link-local/metadata addresses first,
  then includes the `<release>-egress-proxy-allowlist` ConfigMap, which carries
  the deployment-global egress mode (Operations Policy `egress_proxy.mode`):
  `denylist` (default, unchanged behaviour) allows every other destination;
  `allowlist` allows only `source_access.url_allowlist` hosts and their
  subdomains and denies the rest (an empty list denies all). The address
  denies still apply to allowlisted names that resolve into those ranges.
  `egressProxy.mode` only seeds the ConfigMap on first install and is passed to
  the proxy as `EGRESS_PROXY_MODE` (`allowlist` seeds deny-all, fail-closed). With `egressProxy.allowlist.managedByApi=true` (default;
  needs `rbac.create`) the API gets its own ServiceAccount with `get`/`update`
  on that one ConfigMap name, rewrites it on startup and on every Operations
  Policy publish, and upgrades keep its content. The proxy entrypoint polls the
  mounted directory every `egressProxy.allowlist.pollIntervalSeconds` and
  reconfigures Squid only on a content change that passes the strict include
  grammar and `squid -k parse` (a rejected file is logged as an error; a
  failed reload makes the proxy Pod unready). The API also re-publishes every
  ~5 minutes, so a Helm rollback or manual edit of the ConfigMap is reverted.
  Expect up to about a minute of kubelet ConfigMap propagation delay plus the
  poll interval before a change applies. Mode switches are audited as
  `runtime_policy.egress_proxy.publish`. The sandbox NetworkPolicy is
  unchanged (DNS plus the proxy only).
- Keep the Collector read-only and the Actuator separately allowlisted.
- Supply a real HTTPS `publicUrl`; OAuth and secure-cookie defaults follow it.
- Set exact trusted proxy CIDRs, outbound ports, and private-host allowlists.
- Do not grant `SUPERUSER` or `BYPASSRLS` to any runtime database role.
- Deploy into a new database. This chart contains no catalog conversion path.

Chart-managed PostgreSQL runs `files/postgres/init-app-role.sh` only during
fresh database initialization. It creates distinct migration, API, and kernel
roles before Alembic runs. For an external new database, provision equivalent
roles first and verify them with:

```sql
SELECT rolname, rolsuper, rolbypassrls
FROM pg_roles
WHERE rolname IN ('opencitadel_app', 'opencitadel_execution_kernel_runtime');
```

The dedicated migration login also needs `CREATE` on the application database to validate fixed DDL in a temporary scratch schema. This grant does not include `CREATEDB`, `SUPERUSER`, `BYPASSRLS`, or a database grant option; API and kernel logins must not receive database `CREATE`. Existing installations require an explicit operator-reviewed role provisioning update before migrations; application startup does not elevate roles automatically.

Scale through `autoscaling.executionKernel.minReplicas/maxReplicas` or replica values; HPA defaults on and can overwrite manual `kubectl scale`. API/kernel use separate process readiness/liveness probes; Collector/Actuator TCP probes prove listener reachability only. The kernel includes four critical evaluation lanes whose unexpected failure withdraws readiness; controlled local physical environments default off. Full AC21 capacity acceptance still requires measured evidence and remains incomplete.

## Scaling and verification

```bash
kubectl -n opencitadel rollout status deployment/opencitadel-api
kubectl -n opencitadel rollout status deployment/opencitadel-execution-kernel
kubectl -n opencitadel scale deployment/opencitadel-execution-kernel --replicas=4

helm template opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --set publicUrl=https://citadel.example.com >/dev/null
kubectl -n opencitadel get networkpolicy
```

Release tags publish
`ghcr.io/ocealong/opencitadel-{api,execution-kernel,migrate,ui,sandbox,ops-collector,ops-actuator}`.

See the [deployment guide](../../../docs/operations/deployment.md),
[execution-kernel architecture](../../../docs/architecture/execution-kernel.md),
and [Ops Patrol runbook](../../../docs/operations/ops-patrol.md).

Artifact upload cleanup intents use a separate runtime PostgreSQL pool (up to two
connections per process, no overflow). The same application/kernel database role
and signed request authorization apply. The pool has a 10-second acquisition
limit and each intent write has a 10-second overall deadline; runtime shutdown
disposes it. Budget these connections in addition to the ordinary pool. This
avoids waiting for a second ordinary connection while holding an artifact lock.

The execution kernel also gives the activity worker's lease path (claim,
heartbeat, defer, call start) its own PostgreSQL pool of
`EXECUTION_ACTIVITY_MAX_CONCURRENCY + 1` connections per kernel process (no
overflow, 10-second acquisition limit, same recycle interval as the ordinary
pool). Budget these connections too (9 at the default concurrency of 8): a lease
heartbeat must never queue behind long handler transactions in the ordinary pool.
