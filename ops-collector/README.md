# OpenCitadel Ops Collector

[中文](README.zh-CN.md)

The Ops Collector is the read-only MCP service behind Ops Patrol. It is deployed separately from the platform, holds the only credentials that can read the cluster and registered endpoints, and exposes nine fixed tools that accept registered identifiers instead of raw PromQL, URLs, paths or commands. The platform calls it from the execution kernel (`patrol.validate`, `patrol.execute`) and evaluates every result itself; see [Ops Patrol architecture](../docs/architecture/ops-patrol.md).

![Ops Patrol read path](../docs/assets/diagrams/patrol-read-funnel.png)

## Tools

All tools are annotated `readOnlyHint=true`, `destructiveHint=false`, `idempotentHint=true`, `openWorldHint=false` (`src/opencitadel_ops_collector/server.py`).

| Tool | Arguments (bounds) | Upstream | `data` fields | Evidence types |
| --- | --- | --- | --- | --- |
| `get_capabilities` | — | none | capability manifest (returned directly, not enveloped) | — |
| `k8s_workload_summary` | `namespace`, `workload_ids` (≤ 100), `window_seconds` (60–3600, 3600), `pvc_query_id` | Kubernetes read API (+ registered Prometheus query when `pvc_query_id` is set) | `unavailable_replicas`, `not_ready_workloads`, `workloads`, `restart_count_1h`, `pending_pods`, `failed_jobs`, `stale_cronjobs`, `node_pressures`, `max_pvc_utilization_percent` | `summary`, `resource_refs` (+ `metric_sample`) |
| `k8s_recent_events` | `namespace`, `since_seconds` (60–86400, 3600), `limit` (1–200, 100) | Kubernetes events | `warning_events`, `high_risk_count` (`FailedMount`, `FailedScheduling`, `FailedAttachVolume`, `BackOff`) | `summary`, `resource_refs` |
| `k8s_pod_logs` | `namespace`, `pod`, `container`, `tail_lines` (1–200, 100), `since_seconds` (1–3600, 600) | Pod logs (≤ 32 KiB read) | `pod`, `container`, `log_excerpt` | `log_excerpt` |
| `prom_query` | `query_id`, `window_seconds` (60–3600, 300) | Registered Prometheus `/api/v1/query` | `query_id`, `value` (first sample), `samples`, `window_seconds` | `metric_sample` |
| `http_probe` | `probe_id` | Registered URL, `GET`, redirects refused | `probe_id`, `status_code`, `latency_ms`, `healthy`, `body_fingerprint` | `summary` |
| `certificate_status` | `probe_id` | TLS handshake to a registered `https` URL | `probe_id`, `subject`, `issuer`, `not_after`, `days_remaining` | `tls_chain` |
| `backup_status` | `backup_id` | Registered status URL (JSON with `last_success_at`, `state`) | `backup_id`, `last_success_at`, `age_hours`, `state` | `backup_metadata` |
| `dependency_status` | `dependency_id` | TCP connect to each registered host:port | `dependency_id`, `healthy`, `dependencies[]` (`kind`, `healthy`, `latency_ms`, `error`) | `summary` |

Workload and pod references in `data` use the form `kind/name` (for example `deployment/opencitadel-api`). `workload_ids` filters the summary to those references; with an empty list every workload in the namespace is summarized.

### Envelope

Every probe returns a `CollectorEnvelope` (`contracts.py`): `schema_version` 1, `request_id`, `target_ref`, `collected_at`, `duration_ms`, `status` (`ok`, `error`, `unavailable`, `denied`), `data`, `evidence`, `warnings` (truncation markers) and on failure `error_code` / `error_message`.

| Error code | Status | Cause |
| --- | --- | --- |
| `NAMESPACE_DENIED`, `PROBE_DENIED` | `denied` | Namespace not allowlisted, workload not allowlisted, id not registered, cross-host or private redirect |
| `AUTH_FAILED`, `TARGET_NOT_FOUND`, `RATE_LIMITED`, `UPSTREAM_UNAVAILABLE` | `unavailable` | Upstream HTTP 401/403, 404, 429, ≥ 500 or network error |
| `UPSTREAM_TIMEOUT` | `unavailable` | Timeout |
| `OUTPUT_TOO_LARGE`, `SCHEMA_MISMATCH` | `error` | Serialized output above `MAX_OUTPUT_BYTES`; other value errors |
| `INTERNAL_ERROR` | `error` | OS/runtime failure (message redacted) |

Rate-limited and unavailable upstream calls are retried once. Each evidence item is `{type, ref: collector://evidence/<uuid>/<type>, sha256, target_ref, expires_at}`; `sha256` is the digest of the canonical (sorted, compact) JSON of `data`, and `expires_at` is seven days out. The platform recomputes that digest before it trusts the evidence.

### Capability manifest

`get_capabilities` returns `schema_version` 1, `collector_version`, `target_ref`, `enabled_tools`, `input_schema_hashes`, `output_schema_hashes` and `overall_capability_hash` (SHA-256 over the rest). Every probe shares the same output schema hash (the envelope's JSON schema). Pack checks pin it in `output_schema_hash`, and Runs pin `overall_capability_hash`; changing the Collector version or tool schemas therefore requires revalidating Packs.

## Configuration

Environment only, prefix `OPS_COLLECTOR_`, structured values as JSON (`config.py`).

| Variable | Default / range | Purpose |
| --- | --- | --- |
| `OPS_COLLECTOR_TARGET_REF` | `opencitadel-local` | Identity stamped on every envelope; must equal the Pack `target_ref` |
| `OPS_COLLECTOR_ALLOWED_NAMESPACES` | `["opencitadel"]` | Non-empty, unique namespace allowlist |
| `OPS_COLLECTOR_ALLOWED_WORKLOADS` | `{}` | `{namespace: ["deployment/name", ...]}`; when set for a namespace, every requested `workload_ids` entry must be listed |
| `OPS_COLLECTOR_PROMETHEUS_QUERIES` | `{}` | `{id: {base_url, promql, timeout_seconds≤120}}` |
| `OPS_COLLECTOR_HTTP_PROBES` | `{}` | `{id: {url, expected_statuses (default 200–299), timeout_seconds≤120}}` |
| `OPS_COLLECTOR_CERTIFICATE_PROBES` | `{}` | Same shape; URL must be `https` |
| `OPS_COLLECTOR_BACKUPS` | `{}` | `{id: {status_url, timeout_seconds≤120}}` |
| `OPS_COLLECTOR_DEPENDENCIES` | `{}` | `{id: target or [targets]}`, target `{kind: postgres|redis|minio|tcp, host, port, timeout_seconds≤30}` |
| `OPS_COLLECTOR_TOKEN` | `""` | Bearer token; HTTP transport refuses to start below 32 characters |
| `OPS_COLLECTOR_TRANSPORT` | `streamable-http` | Or `stdio` (development) |
| `OPS_COLLECTOR_ALLOW_STDIO` | `false` | Must be `true` before stdio starts |
| `OPS_COLLECTOR_HOST` / `OPS_COLLECTOR_PORT` | `0.0.0.0` / `8090` | Listener; MCP path `/mcp` |
| `OPS_COLLECTOR_CONCURRENCY` | `4` (1–8) | Concurrent probes |
| `OPS_COLLECTOR_MAX_OUTPUT_BYTES` | `65536` (1 KiB–1 MiB) | Serialized `data` cap |
| `OPS_COLLECTOR_MAX_ROWS` / `_MAX_ARRAY_ITEMS` | `200` (≤ 1000) | Object-key and array caps |
| `OPS_COLLECTOR_MAX_STRING_CHARS` | `32768` (256–131072) | Per-string cap |
| `PATROL_DEMO_CONTEXT` | — | Outside a cluster, kubeconfig context to use (otherwise the current context) |

Helm values (`opsCollector.*`) render to these variables:

```yaml
opsCollector:
  enabled: true
  targetRef: cluster-a
  allowedNamespaces: [opencitadel]
  registeredPrometheusQueries:
    app-5xx-ratio:
      base_url: http://prometheus.monitoring.svc:9090
      promql: sum(rate(http_requests_total{status=~"5.."}[5m])) / sum(rate(http_requests_total[5m]))
    pvc-utilization:
      base_url: http://prometheus.monitoring.svc:9090
      promql: max(kubelet_volume_stats_used_bytes / kubelet_volume_stats_capacity_bytes) * 100
  registeredHttpProbes:
    primary-endpoint: {url: "http://opencitadel-api:8000/api/status", expected_statuses: [200]}
  registeredCertificateProbes:
    primary-tls: {url: "https://opencitadel.example.com"}
  registeredBackups:
    primary-database: {status_url: "http://backup-status.internal/latest"}
  registeredDependencies:
    primary-dependencies:
      - {kind: postgres, host: opencitadel-postgres, port: 5432}
      - {kind: redis, host: opencitadel-redis, port: 6379}
```

These ids are the ones the built-in `kubernetes-baseline-v1` template references. Registered probes send no credentials: point them at internal, minimal status endpoints and never put secrets in a URL.

## Security properties

- Kubernetes access uses the Pod ServiceAccount (in-cluster config); the reader never requests Secrets, exec or attach (`k8s_client.py`).
- Redaction before bounding: bearer/authorization values, `password|token|secret|api_key=` pairs, database connection URLs, cookies and JWT-shaped strings in text; keys containing `password`, `secret`, `token`, `authorization`, `cookie` or `dsn` are replaced (`redaction.py`).
- HTTP probes do not follow redirects; a redirect is `PROBE_DENIED`.
- HTTP transport requires `Authorization: Bearer <token>` compared in constant time (`http_auth.py`); a missing or weak token aborts startup.
- Container: UID/GID 10001, read-only root filesystem, all capabilities dropped, `RuntimeDefault` seccomp (Kubernetes), 32 MiB `/tmp`.

## Run

```bash
docker compose --profile patrol up -d --build opencitadel-ops-collector
```

The Compose service passes only target ref, namespaces, token, HTTP probes and dependencies, and mounts no kubeconfig; Kubernetes tools return errors there. Its defaults register the probes `primary-endpoint` and `demo-console` and the dependencies `primary-dependencies` and `demo-console-tcp`, which is what the built-in `compose-services-baseline-v1` template checks. The HTTP process needs `OPS_COLLECTOR_TOKEN` (32+ characters); `make configure` / `make quickstart` generate it in a new `.env`. For a real cluster use Helm (`opsCollector.enabled=true`) or `deploy/kustomize/ops-collector` (empty token Secret, must be filled). Deployment, RBAC and NetworkPolicy details: [Ops Patrol operations](../docs/operations/ops-patrol.md).

Development over stdio:

```bash
cd ops-collector
uv sync --frozen
OPS_COLLECTOR_ALLOW_STDIO=true uv run opencitadel-ops-collector --transport stdio
```

## Tests

```bash
cd ops-collector
uv run pytest -q
```

CI runs this in the "Ops Collector tests" job; `make test-patrol` adds the API-side Pack, assertion-engine and Patrol Run tests. `tests/integration/test_golden_fixtures.py` checks the fixture structure in CI; its live cases only run inside the local kind lab (`make test-patrol-fixtures`, see [demo/patrol](../demo/patrol/README.md)).

## Related

- [Ops Patrol architecture](../docs/architecture/ops-patrol.md)
- [Ops Patrol operations](../docs/operations/ops-patrol.md)
- [Tutorial 06](../docs/tutorials/06-ops-patrol.md)
- [Ops Actuator](../ops-actuator/README.md)
