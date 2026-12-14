# OpenCitadel Helm Chart

[中文](README.zh-CN.md)

`deploy/helm/opencitadel` (chart `0.3.0`, appVersion `1.0.0`) deploys the
OpenCitadel runtime on Kubernetes: API, execution kernel, UI, the Kubernetes
sandbox driver with its egress proxy and MCP runners, optional bundled
PostgreSQL/Redis/MinIO, and the optional Ops Patrol Collector and Actuator.
Process roles, migrations and secrets are explained in the
[deployment guide](../../../docs/operations/deployment.md); this file documents
the chart's values and Kubernetes-specific behavior.

## Prerequisites

- Kubernetes 1.24+ and Helm 3.
- Access to the release images (default `ghcr.io/ocealong/opencitadel-*`, tag
  empty = `Chart.appVersion`): `api`, `execution-kernel`, `ui`, `sandbox`,
  `mcp-runner`, and `ops-collector` / `ops-actuator` when enabled. The migration
  initContainer uses the `api` image.
- A storage class for the bundled StatefulSets, or external PostgreSQL with
  pgvector, Redis and object storage.
- Prometheus Operator CRDs only if `monitoring.serviceMonitor` or
  `monitoring.prometheusRule` is enabled.

## Install

```bash
helm lint deploy/helm/opencitadel --set publicUrl=https://citadel.example.com
helm upgrade --install opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --create-namespace \
  --set publicUrl=https://citadel.example.com
```

`publicUrl` is the only required value for a self-contained install. The chart
defaults to `env.ENV=production`, so rendering fails unless an HTTPS origin is
available from `publicUrl`, `env.FRONTEND_BASE_URL` (takes precedence) or an
enabled `ingress.host`; the origin must not contain a path, query or
credentials. `COOKIE_SECURE` and the OAuth redirect follow the origin. For a
local evaluation set `--set env.ENV=development` and port-forward.

The chart cannot obtain certificates. Ingress is disabled by default: route
`/api` to `<release>-api:8000` and `/` to `<release>-ui:3000`, or set
`ingress.enabled=true` with `ingress.host`, `ingress.className` and
`ingress.tls`. NOTES prints the `kubectl` commands that read
`BOOTSTRAP_ADMIN_EMAIL` / `BOOTSTRAP_ADMIN_PASSWORD` from the application
Secret. After login, add an endpoint, model and chat binding in
**Settings → Inference**.

## Workloads

| Workload | Template | Notes |
| --- | --- | --- |
| API | `deployment-api.yaml` | `replicaCount.api` (2), HPA `autoscaling.api`; probes `/api/health/ready` and `/api/health/live`; initContainer `migrate` runs `python -m app.migrate` when `migrate.enabled` |
| Execution kernel | `deployment-execution-kernel.yaml` | `executionKernel.replicas` (2), HPA `autoscaling.executionKernel`; exec probes `python -m app.execution_kernel_health readiness/liveness`; metrics Service on `executionKernel.metricsPort` (9108) |
| UI | `deployment-ui.yaml` | Probes `/healthz` on 3000; `ui.enabled` |
| Egress proxy | `deployment-egress-proxy.yaml` | Squid, `egressProxy.*` |
| PostgreSQL / Redis / MinIO | `statefulset-*.yaml` | Single replica, evaluation-grade; `postgresql.enabled`, `redis.enabled`, `minio.enabled` |
| Ops Collector / Actuator | `deployment-ops-*.yaml` | `opsCollector.enabled`, `opsActuator.enabled` (both `false`) |
| Backup | `cronjob-postgres-backup.yaml` | `backup.enabled` (false); needs chart-managed PostgreSQL |

Each process uses its own database login: `postgresql.migrationUser`
(`opencitadel_migration_runtime`), `postgresql.user` (`opencitadel_app`) and
`executionKernel.databaseUser` (`opencitadel_execution_kernel_runtime`). The
bundled PostgreSQL runs `files/postgres/init-app-role.sh` on first
initialization to create them. Every migration takes the same advisory lock, so
concurrent API initContainers serialize.

HPAs are enabled by default and overwrite a manual `kubectl scale`; change
`autoscaling.*.minReplicas/maxReplicas` instead. `topologySpread.enabled`
(default on) spreads API and kernel Pods across nodes with `ScheduleAnyway`.
`pdb.enabled` adds `minAvailable: 1` PodDisruptionBudgets; use it only with at
least two replicas. `shutdown.timeoutSeconds` (90) sets the application drain;
`shutdown.terminationGracePeriodSeconds` (120) must be larger or rendering fails.

## Main values

| Value | Default | Description |
| --- | --- | --- |
| `publicUrl` | `""` | Public HTTPS origin |
| `env` | `ENV=production`, `LOG_LEVEL=INFO`, `SANDBOX_DRIVER=kubernetes` | Extra environment for API, kernel and migration; any deployment variable from `deploy/config/.env.reference` |
| `image.*` | GHCR repositories, tag `""` | Per-component image |
| `replicaCount.api`, `replicaCount.ui` | `2`, `1` | Replicas |
| `executionKernel.replicas` | `2` | Kernel replicas |
| `resources.{api,executionKernel,ui}` | see `values.yaml` | Requests and limits |
| `postgresql.*`, `redis.*`, `minio.*` | enabled | Bundled services; set `enabled=false` and `env.POSTGRES_HOST` / `env.REDIS_HOST` / `env.MINIO_ENDPOINT` for external services (rendering fails without them) |
| `resourceQuota.enabled` | `true` | `maxSandboxPods: "20"`, `requestsMemory: "20Gi"` |
| `networkPolicy.enabled` | `true` | Workload isolation |
| `egressProxy.enabled`, `egressProxy.mode` | `true`, `denylist` | Sandbox egress proxy and its seed mode |
| `sandbox.runtimeClassName`, `runtimeClassUserNamespaces`, `chromiumSandbox` | `""`, `false`, `auto` | Seeds for the first Operations Policy |
| `mcpRunner.enabled` | `true` | Run stdio MCP servers in runner Pods |
| `ingress.*` | disabled | `host`, `className`, `annotations`, `tls`, `securityHeaders` (true) |
| `securityHeaders.contentSecurityPolicy` | same CSP as the Nginx templates | Used by the Ingress annotations |
| `observability.otel.*` | disabled | Renders `OTEL_*`; explicit `env.OTEL_*` wins |
| `monitoring.*` | all disabled | ServiceMonitor, PrometheusRule, Grafana dashboards |
| `evidenceSigning.*` | empty | Optional API-only Ed25519 preset |
| `existingSecrets.*`, `secrets.*` | empty | Bring-your-own Secrets or explicit credentials |
| `migrate.enabled` | `true` | Migration initContainer |

`values.schema.json` validates the values and rejects unknown keys in its
closed sections. Evidence anchoring and the content budget have no dedicated
values; set `env.EVIDENCE_ANCHOR`, `env.EVIDENCE_ANCHOR_URL`,
`env.EVIDENCE_ANCHOR_TIMEOUT_SECONDS` and `env.EVIDENCE_MAX_CONTENT_BYTES`.

## Sandboxes, runtime classes and MCP runners

Sandboxes are Pods in the release namespace (`SANDBOX_K8S_NAMESPACE`), created
by the kernel's ServiceAccount through a Role limited to `pods` and `pods/log`.
The API and kernel reach the proxy at `http://<release>-egress-proxy:3128`
(`SANDBOX_HTTP_PROXY`, `SANDBOX_HTTPS_PROXY`, `SANDBOX_CHROME_ARGS`).

`sandbox.*` values become `SANDBOX_RUNTIME_CLASS_NAME`,
`SANDBOX_RUNTIME_CLASS_USER_NAMESPACES` and `SANDBOX_CHROMIUM_SANDBOX` and only
seed the first Operations Policy; afterwards the live policy fields
`sandbox.runtime_class_name`, `runtime_class_user_namespaces` and
`chromium_sandbox` win. When `runtimeClassName` is set and `rbac.create=true`,
the chart adds a ClusterRole granting the kernel `get` on exactly that
RuntimeClass. Before each Pod the kernel checks it and fails the call with
`RUNTIME_CLASS_MISSING`, `RUNTIME_CLASS_UNVERIFIABLE` (no permission, for
example after the policy names another class) or
`RUNTIME_CLASS_PREFLIGHT_UNAVAILABLE` (API server error).

With `mcpRunner.enabled=true` the chart renders `MCP_RUNNER_*` for each stdio
MCP integration: the kernel creates a runner Pod with the sandbox
securityContext, `runtimeClassName` (`mcpRunner.runtimeClassName`, else
`sandbox.runtimeClassName`), `activeDeadlineSeconds`
(`mcpRunner.maxLifetimeSeconds`, 86400) and a per-runner Secret owned by the
Pod. The kernel may only `create` Secrets (`rbac-mcp-runner.yaml`). Limits:
`memoryLimit` 512m, `cpuLimit` 0.5, `pidsLimit` 256, `idleSeconds` 600,
`maxSessions` 4, `maxRunners` 32 per kernel process (`MCP_RUNNER_LIMIT_REACHED`
beyond). `networkpolicy-mcp-runner.yaml` admits only the kernel on 8090 and
lets runners reach DNS and the proxy. With `mcpRunner.enabled=false`, stdio
integrations fail with `MCP_RUNNER_NOT_CONFIGURED`; `stdioInProcess: true` is
for development only.

## Egress proxy

The sandbox NetworkPolicy allows only DNS and port 3128 to the proxy Pod.
Squid denies unsafe ports and private, link-local and metadata addresses first
(same rules as `deploy/squid/squid.conf`), then includes the
`<release>-egress-proxy-allowlist` ConfigMap, which carries the Operations
Policy `egress_proxy.mode`: `denylist` allows the rest, `allowlist` allows only
`source_access.url_allowlist` hosts and subdomains.

- `egressProxy.mode` seeds the ConfigMap on first install and is passed as
  `EGRESS_PROXY_MODE` (`allowlist` seeds deny-all until the API publishes).
- `egressProxy.allowlist.managedByApi=true` (default, needs `rbac.create`)
  gives the API its own ServiceAccount with `get`/`update` on that one
  ConfigMap. The API rewrites it on startup, on every policy publish and every
  ~5 minutes, so a Helm rollback or manual edit is reverted; upgrades keep its
  content. With `false` the ConfigMap is re-rendered from `mode` on each upgrade.
- The proxy polls the mounted directory every
  `egressProxy.allowlist.pollIntervalSeconds` (5) and reconfigures only after
  validation and `squid -k parse`; a failed reload makes the Pod unready. Expect
  kubelet ConfigMap propagation (about a minute) plus the poll interval.
- `egressProxy.enabled=false` leaves sandboxes with DNS only. For an external
  proxy override `env.SANDBOX_*` and adjust the NetworkPolicy.

## Secrets

Empty credentials are generated once on install into role-specific Secrets
(application, PostgreSQL bootstrap, migration, execution kernel, Collector,
Actuator) and reused on upgrade through `lookup`. Explicit `secrets.*`,
`opsCollector.token` and `opsActuator.token` values take precedence and are
never rotated automatically. An upgrade that cannot find an expected Secret key
fails instead of generating a replacement. `helm template` (no cluster access)
cannot look up Secrets: pass credentials explicitly or use `existingSecrets`.
Rendered manifests contain secrets; do not commit them.

`existingSecrets.application`, `postgresBootstrap`, `migration`,
`executionKernel`, `opsCollector` and `opsActuator` name pre-provisioned
Secrets that use the same keys as the generated templates; the chart then omits
that Secret. Keep the role split: the PostgreSQL admin credential belongs only
to bootstrap and the backup CronJob, and migration credentials never reach API
or kernel Pods.

`secrets.secretsKek` (`SECRETS_KEK`) encrypts integration credentials. It must
be URL-safe base64 of at least 32 random bytes
(`python -c "import secrets; print(secrets.token_urlsafe(48))"`). An empty value
is generated once; if the release already has `SECRETS_KEK_ID` but the key is
missing, the upgrade fails. To rotate, set a new `secretsKek`, a new
`secretsKekId` (lowercase, at most 32 characters) and
`secretsPreviousKeks: '{"<stored id>": "<stored key>"}'`; a new key under the
stored id is refused. Then run the KEK rotation endpoint described in the
deployment guide.

The evidence-signing Ed25519 key is generated by the API and stored encrypted
under `SECRETS_KEK`. To preset it, set `evidenceSigning.keyId` plus either
`evidenceSigning.existingSecret` (+ `existingSecretKey`, default
`EVIDENCE_SIGNING_PRIVATE_KEY_B64`) or `evidenceSigning.privateKeyB64` (the
chart then renders `<release>-evidence-signing`). Only the API container
receives it. Prefer `existingSecret`: an inline key is stored in the Helm
release record. Rotate with a new `keyId`.

## Monitoring and backup

- `monitoring.serviceMonitor.enabled` scrapes `/api/metrics` on the API Service
  with a bearer token from `METRICS_TOKEN` (generated when enabled, or
  `secrets.metricsToken`). It does not scrape the kernel; add a scrape for the
  kernel metrics Service on 9108.
- `monitoring.prometheusRule.enabled` renders alerts for approval timeouts,
  audit-chain verification, policy drift, blocked credential leaks, evidence
  anchoring, parked approval audit rows, unknown or conflicting external
  writes, effect verification, activity lease failures, outbox lag and
  redelivery, sandbox admission rejections, HTTP 5xx and rate-limit rejections.
- `monitoring.grafanaDashboards.enabled` renders the `kernel-health`,
  `model-usage-cost` and `governance` dashboards into a ConfigMap labelled
  `grafana_dashboard: "1"`.
- `backup.enabled` renders `<release>-postgres-backup`: a `pg_dump` CronJob
  (`schedule` `0 2 * * *`, `retention` 7) to a PVC. It covers the database only.

See [observability](../../../docs/operations/observability.md).

## Ops Patrol

`opsCollector.enabled` deploys the read-only Collector; `opsActuator.enabled`
the write-scoped Actuator. Both get namespaced Roles rendered per entry of
`allowedNamespaces` (the Collector additionally gets a read-only ClusterRole for
`nodes`), their own NetworkPolicies, and bearer tokens. Register them as MCP
integrations in **Settings → Integrations**. Details:
[Ops Patrol operations](../../../docs/operations/ops-patrol.md).

## Database connection budget

Per kernel process, plan for the ordinary pool (`POSTGRES_POOL_SIZE` 5 +
`POSTGRES_MAX_OVERFLOW` 5), two dedicated pools (activity leases and run-grant
guards) of `EXECUTION_ACTIVITY_MAX_CONCURRENCY + 1` connections each (9 each at
the default 8) and up to two connections for artifact upload intents. The
kernel refuses to start when `EXECUTION_ACTIVITY_MAX_CONCURRENCY` exceeds
`POSTGRES_POOL_SIZE + POSTGRES_MAX_OVERFLOW`. API processes use the ordinary
pool plus the two upload-intent connections.

## Verification

```bash
helm template opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --set publicUrl=https://citadel.example.com >/dev/null
kubectl -n opencitadel rollout status deployment/opencitadel-api
kubectl -n opencitadel rollout status deployment/opencitadel-execution-kernel
kubectl -n opencitadel get networkpolicy
```

```sql
SELECT rolname, rolsuper, rolbypassrls FROM pg_roles
WHERE rolname IN ('opencitadel_app', 'opencitadel_execution_kernel_runtime');
```

Runtime roles must report `rolsuper = false` and `rolbypassrls = false`. The
chart contains no conversion path for an older database catalog; install into a
new database.
