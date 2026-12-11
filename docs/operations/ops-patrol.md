# Ops Patrol operations

[中文](ops-patrol.zh-CN.md)

This runbook covers deploying the Ops Collector and the optional Ops Actuator, registering them with the platform, switching Patrol on and off, and recovering from failures. The design is in [Ops Patrol architecture](../architecture/ops-patrol.md); a guided first run is in [tutorial 06](../tutorials/06-ops-patrol.md).

## Components and prerequisites

| Component | Port | Ships as | Needed for |
| --- | --- | --- | --- |
| API + execution kernel | — | main stack | Packs, Runs, approvals, recheck |
| `opencitadel-ops-collector` | 8090 (`/mcp`) | Compose profile `patrol`, Helm `opsCollector`, Kustomize `deploy/kustomize/ops-collector` | Every Patrol Run |
| `opencitadel-ops-actuator` | 8091 (`/mcp`) | Compose profile `actuator`, Helm `opsActuator`, Kustomize `deploy/kustomize/ops-actuator` | Remediation only |

Before enabling Patrol in production:

- Migrations applied; API and execution kernel healthy (see [deployment](deployment.md)).
- `AUDIT_SIGNING_KEY` set and managed as a secret (it keys the evidence HMAC); optionally an Ed25519 evidence signing key (Helm `evidenceSigning`).
- Collector and Actuator use distinct tokens, ServiceAccounts and NetworkPolicies.
- Every namespace, workload, Prometheus query, HTTP/TLS probe, backup status URL and dependency the Packs need is registered in the Collector.
- `PATROL_FIXTURE_REPLAY_ENABLED` is unset (replay is refused when `ENV=production` regardless).

## Deploy

### Docker Compose

```bash
docker compose --profile patrol up -d --build opencitadel-ops-collector
docker compose --profile actuator up -d --build opencitadel-ops-actuator   # only for remediation
```

`make configure` (and `scripts/quickstart.sh`) generates distinct `OPS_COLLECTOR_TOKEN` and `OPS_ACTUATOR_TOKEN` values in `.env` on a fresh install and preserves them afterwards. `bash scripts/quickstart.sh --demo` adds the `local`, `patrol` and `demo` profiles and runs `python -m app.seed_demo` (see [tutorial 06](../tutorials/06-ops-patrol.md)).

What the Compose services pass (`docker-compose.yml`):

| Service | Environment | Notes |
| --- | --- | --- |
| Collector | `OPS_COLLECTOR_TARGET_REF` (default `opencitadel-local`), `OPS_COLLECTOR_ALLOWED_NAMESPACES`, `OPS_COLLECTOR_TOKEN`, `OPS_COLLECTOR_HTTP_PROBES`, `OPS_COLLECTOR_DEPENDENCIES` | Default probes: `primary-endpoint` → `http://opencitadel-api:8000/api/status`, `demo-console` → `http://ops-console:9099/health`; dependencies `primary-dependencies` (postgres:5432) and `demo-console-tcp` (ops-console:9099). No kubeconfig is mounted, so Kubernetes probes fail. Joins `opencitadel-ops-network` and `opencitadel-network`. |
| Actuator | `OPS_ACTUATOR_TARGET_REF`, `OPS_ACTUATOR_ALLOWED_NAMESPACES`, `OPS_ACTUATOR_TOKEN` | No workload registry and no kubeconfig: transport and authentication checks only. Joins `opencitadel-ops-network` only. |

Both run as UID 10001 with a read-only root filesystem, all capabilities dropped, `no-new-privileges`, a 32 MiB `/tmp` tmpfs and no published host port.

### Helm

Values (`deploy/helm/opencitadel/values.yaml`):

| Key | Default | Rendered as |
| --- | --- | --- |
| `opsCollector.enabled` | `false` | Deployment, Service, Secret, RBAC, NetworkPolicy |
| `opsCollector.targetRef` | `opencitadel-local` | `OPS_COLLECTOR_TARGET_REF` |
| `opsCollector.allowedNamespaces` | `[opencitadel]` | `OPS_COLLECTOR_ALLOWED_NAMESPACES`; one read-only Role/RoleBinding per namespace |
| `opsCollector.allowedWorkloads` | `{}` | `OPS_COLLECTOR_ALLOWED_WORKLOADS` |
| `opsCollector.registeredPrometheusQueries` / `registeredHttpProbes` / `registeredCertificateProbes` / `registeredBackups` / `registeredDependencies` | `{}` | `OPS_COLLECTOR_PROMETHEUS_QUERIES` / `_HTTP_PROBES` / `_CERTIFICATE_PROBES` / `_BACKUPS` / `_DEPENDENCIES` |
| `opsCollector.token` | `""` (generated once, ≥ 32 chars, kept on upgrade) | Secret key `OPS_COLLECTOR_TOKEN` |
| `opsActuator.enabled` | `false` | Deployment, Service, Secret, RBAC, NetworkPolicy |
| `opsActuator.targetRef` | `opencitadel-local` | `OPS_ACTUATOR_TARGET_REF` |
| `opsActuator.allowedNamespaces` | `[opencitadel]` | `OPS_ACTUATOR_ALLOWED_NAMESPACES`; one write Role per namespace |
| `opsActuator.allowedWorkloads` | `{}` | `OPS_ACTUATOR_ALLOWED_WORKLOADS` |
| `opsActuator.token` | `""` (generated) | Secret key `OPS_ACTUATOR_TOKEN` |
| `existingSecrets.opsCollector` / `existingSecrets.opsActuator` | `""` | Use your own Secret instead of the generated one |
| `*.serviceAccount.create` / `.name` | `true` / `""` | Bring your own ServiceAccount |

`OPS_ACTUATOR_JOURNAL_NAMESPACE` is the Pod namespace (downward API).

```bash
helm upgrade --install opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --create-namespace \
  --values values.production.yaml \
  --set opsCollector.enabled=true \
  --set opsCollector.targetRef=cluster-a \
  --set-json 'opsCollector.allowedNamespaces=["opencitadel"]'

# Only when approved remediation is required:
helm upgrade opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --values values.production.yaml \
  --set opsActuator.enabled=true \
  --set opsActuator.targetRef=cluster-a \
  --set-json 'opsActuator.allowedWorkloads={"opencitadel":{"opencitadel-api":{"kind":"deployment","min_replicas":2,"max_replicas":10}}}'
```

Registry values are native YAML in the values file; see [ops-collector/README.md](../../ops-collector/README.md#configuration) for a complete example.

### Kustomize

```bash
kubectl kustomize deploy/kustomize/ops-collector >/dev/null
kubectl kustomize deploy/kustomize/ops-actuator >/dev/null
```

Both bases target namespace `opencitadel`, use image `opencitadel-ops-{collector,actuator}:latest`, and ship an **empty** token Secret (`opencitadel-ops-collector-secret` / `opencitadel-ops-actuator-secret`); the process refuses to start until you provide a value of at least 32 characters. Patch image, `*_TARGET_REF`, allowlists and registries before `kubectl apply -k`.

## RBAC and network boundaries

| Identity | Grants | Never |
| --- | --- | --- |
| Collector | Role per allowed namespace: `get/list/watch` on `pods`, `pods/log`, `events`, `services`, `persistentvolumeclaims`, `deployments`, `statefulsets`, `daemonsets`, `replicasets`, `jobs`, `cronjobs`; ClusterRole: `get/list/watch` on `nodes` | Any write verb, Secrets, exec/attach |
| Actuator (workloads) | Role per allowed namespace: `get/list/watch/patch` on `deployments`, `statefulsets`; `get/list` on `replicasets` | create/delete, Secrets, exec/attach |
| Actuator (journal) | Role in its own namespace: `get/create/update` on `configmaps` | `list`, `watch`, `delete` (receipts are permanent tombstones) |

RBAC bounds namespaces; the Actuator's `allowedWorkloads` registry bounds the exact workload and replica range, and unregistered targets return `TARGET_DENIED` before any Kubernetes call.

NetworkPolicies (Helm and Kustomize):

- Collector ingress: TCP 8090 from Pods with `app.kubernetes.io/component` `api` or `execution-kernel`. Egress: kube-dns plus TCP 443, 5432, 6379, 9000, 9090 to any destination. Add ports your registered probes use (for example 8000 or 8080) and narrow destinations.
- Actuator ingress: TCP 8091 from `api`/`execution-kernel`. Egress: kube-dns plus TCP 443 and 6443 (Kubernetes API before/after Service DNAT).
- The chart's execution-kernel NetworkPolicy allows egress to the Collector on 8090 but has **no rule for the Actuator on 8091**. The `remediation.execute` Activity runs in the kernel, so with `networkPolicy.enabled=true` add an egress rule from the kernel to the `ops-actuator` Pods on 8091 before enabling remediation.

The platform's own outbound policy must also allow the internal hostnames: set `OUTBOUND_PRIVATE_HOST_ALLOWLIST` (Helm `env.OUTBOUND_PRIVATE_HOST_ALLOWLIST`) to include the Collector and Actuator Service hostnames, and keep 8090/8091 in `OUTBOUND_ALLOWED_PORTS` (default `80,443,8080,8443,8090,8091,11434`).

## Register the MCP servers

Both registrations need an administrator, because tool policies and global visibility are admin-only. Use the integrations API (`POST /api/integrations/mcp-servers`) or **Settings → Integrations**.

Collector (any visibility the Pack owner can see; global is simplest):

```json
{
  "name": "ops-collector",
  "transport": "streamable_http",
  "url": "http://opencitadel-ops-collector:8090/mcp",
  "enabled": true,
  "visibility": "global",
  "headers": {"Authorization": "Bearer <OPS_COLLECTOR_TOKEN>"},
  "tool_policies": {
    "get_capabilities":     {"capability": "integration_read", "effect": "read_only", "idempotency": "safe", "approval": "never", "concurrency_group": "ops-patrol"},
    "k8s_workload_summary": {"capability": "integration_read", "effect": "read_only", "idempotency": "safe", "approval": "never", "concurrency_group": "ops-patrol"}
  }
}
```

Repeat the same policy for `k8s_recent_events`, `k8s_pod_logs`, `prom_query`, `http_probe`, `certificate_status`, `backup_status` and `dependency_status`. Pack validation fails if any enabled probe tool or `get_capabilities` has no policy or a different one.

Actuator: the name must be exactly `ops-actuator` and visibility must be `global` (the remediation service looks it up by name without a workspace scope), URL `http://opencitadel-ops-actuator:8091/mcp`, with its own bearer header. Do not add Actuator tools to any Agent Skill or model tool catalog; only the backend calls them.

## Operations Policy switches

Change these as an administrator in **Settings → Runtime policy → Operations** (each save activates a new revision; `POST /api/runtime-policies/operations/revisions` is the API):

| Key | Values | Default | Effect |
| --- | --- | --- | --- |
| `patrol.admission` | `accepting`, `paused` | `accepting` | `paused` refuses new manual and scheduled Runs (`admissionPaused`); history stays readable |
| `patrol.remediation` | `disabled`, `propose_only`, `enabled` | `disabled` | `disabled` refuses proposals; `propose_only` allows proposals but refuses execution; `enabled` executes after approval |
| `patrol_retention.*` | see [architecture](../architecture/ops-patrol.md#retention) | 30/30/7 days, batch 100 | Retention ticks |
| `kill_switch` | Run ids / tools | — | A matching remediation Run or its Patrol execution Run never reaches the Actuator |

## Enablement checklist

1. Deploy the Collector, provide its token, confirm the Pod is ready.
2. Allow its hostname in `OUTBOUND_PRIVATE_HOST_ALLOWLIST`; register it with all nine tool policies.
3. Confirm `patrol.admission=accepting`.
4. Create a Pack (UI **Ops Patrol → Create patrol** or `POST /api/patrol-packs`); validation and activation must pass for the current version.
5. Trigger one manual Run and review results and the evidence ZIP.
6. Only then enable the Pack schedule.
7. Optional remediation: deploy the Actuator with a minimal `allowedWorkloads`, add the kernel egress rule, register `ops-actuator` (global), set `patrol.remediation=propose_only`, review one proposal, then `enabled`.

## Evidence verification

A downloaded `patrol-{run_id}.zip` contains the Session evidence files, `patrol/*.json`, `patrol/report.md`, `manifest.json`, `signing-keys.json`, `signatures.json` and `chain-signature.txt`. To verify offline:

1. Recompute SHA-256 of every member listed in `manifest.json.file_hashes`.
2. Verify `HMAC-SHA256(AUDIT_SIGNING_KEY for manifest.signing_key_id, exact manifest.json bytes)` against `chain-signature.txt` / `signatures.json`.
3. If `signatures.json` holds an Ed25519 signature, verify it with the public key in `signing-keys.json` against a key you trust.

Never send the HMAC key to a browser or third-party verifier.

## Backup and recovery

- Back up PostgreSQL (Packs, Runs, Findings, remediations, audit), object storage (report artifacts, Session evidence), the audit and evidence signing key history, and MCP server configuration from the same recovery point.
- Back up the Actuator journal namespace: ConfigMaps named `oca-op-*` (key bindings and receipts), `oca-id-*` (operation id bindings) and `oca-gate-*` (per-target gates). Keep `OPS_ACTUATOR_PROVIDER_NAMESPACE`, `OPS_ACTUATOR_TARGET_REF` and `OPS_ACTUATOR_CALLER_AUTHORITY` unchanged; they are hashed into journal names. Journals are never deleted, so budget namespace quota for their growth (each is capped at 512 KiB).

To stop new work without losing evidence: set `patrol.admission=paused` (and `patrol.remediation=disabled` if needed), pause affected Packs, fix the Collector or registry, revalidate, run once manually, then restore admission and schedules. Never widen a registry to a raw destination as a shortcut.

### Remediation with an unknown outcome

`unknown` means the platform cannot prove whether the write happened (lost response, invalid receipt, Session ended mid-call). The original operation identity (`rem:{id}`, operation id, payload digest, target UID) stays frozen; the only allowed follow-up is `get_operation`, issued by kernel recovery for the remediation's execution Run (see [execution kernel](../architecture/execution-kernel.md)). Matching current replicas is not proof. If the journal is unreadable, repair Actuator RBAC/storage first; missing annotations or a recreated target remain `unknown`. A `not_applied` outcome is terminal: a new attempt needs a new proposal and approval. Cancelling a Run never proves the effect absent.

### Stuck recheck

An `executed` remediation without a recheck Run is retried by the kernel `patrol-recheck` worker (up to 5 attempts with backoff); `POST /api/patrol-remediations/{id}/retry-recheck` forces another attempt. The Pack must not have another active Run at that moment.

## Verification

CI (`.github/workflows/ci.yml`) runs `uv run pytest -q` in `ops-collector/` and `ops-actuator/` (jobs "Ops Collector tests" and "Ops Actuator tests") and the full API suite. Locally:

```bash
make test-patrol        # ops-collector tests + Patrol API unit tests
make test-actuator      # ops-actuator tests + remediation API tests
helm template opencitadel deploy/helm/opencitadel --namespace opencitadel \
  --values values.production.yaml \
  --set opsCollector.enabled=true --set opsActuator.enabled=true >/dev/null
kubectl kustomize deploy/kustomize/ops-collector >/dev/null
kubectl kustomize deploy/kustomize/ops-actuator >/dev/null
```

`make test-patrol-fixtures` (`scripts/run-patrol-fixtures.sh`) is a **local-only** check that creates a disposable kind cluster and runs the fault fixtures in [demo/patrol](../../demo/patrol/README.md); it is not part of CI.

After deploying, check with `kubectl auth can-i --as=system:serviceaccount:<ns>:<sa>` that the Collector has no write verbs and no Secret reads, and that the Actuator can patch only Deployments/StatefulSets in allowed namespaces. TCP readiness proves only that the listener is up; validate a Pack to prove authenticated access and registered targets.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Collector Pod exits at start | `OPS_*_TOKEN` empty or shorter than 32 characters |
| `401 {"error":"unauthorized"}` | Integration `Authorization: Bearer` header differs from the Secret |
| Registration or call rejected by outbound policy | `OUTBOUND_PRIVATE_HOST_ALLOWLIST`, `OUTBOUND_ALLOWED_PORTS` |
| Validation: `Collector tool policy missing` / `not fixed read-only` | Tool policies on the MCP server |
| Validation: `output schema hash mismatch` | Collector image changed its envelope schema; update `output_schema_hash` in the Pack |
| Validation: `namespace outside Pack scope` / `raw probe arguments are forbidden` | Pack probe args |
| Check `error` with `PROBE_DENIED` / `NAMESPACE_DENIED` | Id not registered or namespace not allowlisted in the Collector |
| Check `error` with `EVIDENCE_INCOMPLETE` | Probe did not return a required evidence type |
| Check `error` with `UPSTREAM_*`, `AUTH_FAILED`, `TARGET_NOT_FOUND` | Registered target reachability and NetworkPolicy egress |
| `collectorCapabilityMismatch` on finalize | Collector redeployed with a different manifest; revalidate and reactivate |
| Trigger: `runAlreadyActive` / `packNotActive` / `admissionPaused` | Active Run, Pack state, Operations Policy |
| Scheduled Runs absent | Pack `active` with `schedule.enabled`, scheduler running, timezone |
| Proposal: `actuatorServerMissing` | `ops-actuator` not registered as global, or disabled |
| Proposal: `actionNotAllowed` | Finding's probe is not `k8s_*` |
| Proposal: `workloadMissing` | Pass `workload` in the request |
| Proposal: `disabled` / `policyDenied` | `patrol.remediation`, policy tier/quorum, `PREVIEW_REQUIRED` |
| Activity `POLICY_DENIED` / `POLICY_DRIFT` / `KILL_SWITCH` | Mode changed to non-`enabled`, policy revision changed, kill switch |
| Remediation `failed` with `CAPABILITY_DRIFT` / `TOOL_PREVIEW_CHANGED` | Actuator redeployed or workload changed since approval; propose again |
| Actuator `TARGET_DENIED` / `KIND_MISMATCH` / `REPLICAS_OUT_OF_BOUNDS` | `OPS_ACTUATOR_ALLOWED_WORKLOADS` |
| Actuator `OPERATION_JOURNAL_UNAVAILABLE` | Journal Role, namespace quota, API server reachability |
| Retention not running | Scheduler leader lease, `patrol_retention` values |

Logs and audit rows carry Run, Pack, Session, check and remediation ids but never tokens or headers.
