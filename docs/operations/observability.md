[简体中文](observability.zh-CN.md)

# Observability and OpenTelemetry export

The execution kernel can export each Run as an OpenTelemetry GenAI trace over
OTLP/gRPC. Spans are derived from formal events by the projector, so they are
observations only: an export failure never changes Run state. Export is off by
default. The derivation rules are in the
[execution kernel](../architecture/execution-kernel.md#genai-span-derivation-and-deterministic-identity)
architecture.

## Configuration keys

| Key | Default | Meaning |
| --- | --- | --- |
| `OTEL_ENABLED` | `false` | Turn OTLP export on. |
| `OTEL_SERVICE_NAME` | `opencitadel-api` | `service.name` resource attribute. |
| `OTEL_EXPORTER_ENDPOINT` | empty | OTLP/gRPC collector URL, for example `http://opencitadel-otel-collector:4317`. |
| `OTEL_CAPTURE_CONTENT` | `none` | `none` exports digests, counts, names and reason codes only. `redacted_preview` adds a bounded (at most 1 KB) redacted preview to `execute_tool` spans. Prompts, responses and raw arguments are never exported. |
| `OTEL_REEXPORT_ON_REBUILD` | `false` | Default for `--reexport-spans` of the projection rebuild CLI. |

`OTEL_TRACE_URL_TEMPLATE` (default empty) is a sixth, optional key. It is a
trace viewer URL containing `{trace_id}`; when set, the Run view returns a
`trace_url`, otherwise `trace_url` is `null`.

The same keys are present in `docker-compose.yml` (`x-runtime-environment`
carries the first five; `OTEL_TRACE_URL_TEMPLATE` reaches the containers through
`env_file`) and in Helm as `observability.otel.{enabled, serviceName,
exporterEndpoint, captureContent, reexportOnRebuild, traceUrlTemplate}`. An
explicit `env.OTEL_*` Helm value still wins.

## Local collector (Compose profile)

```bash
mkdir -p tmp/otel && chmod 777 tmp/otel   # the collector uid must be able to write
OTEL_ENABLED=true OTEL_EXPORTER_ENDPOINT=http://opencitadel-otel-collector:4317 \
  docker compose --profile observability up -d
```

The `observability` profile starts `opencitadel-otel-collector`
(`otel/opentelemetry-collector-contrib:0.123.0`, listening on
`127.0.0.1:4317`). Its configuration is `deploy/config/otel-collector.yaml`: an
OTLP receiver with a `debug` and a `file` exporter; traces are appended to
`./tmp/otel/traces.jsonl`. It is a local sink for verification, not a
production backend. In production point `OTEL_EXPORTER_ENDPOINT` at your own
OTLP collector.

## What is exported and from where

Spans are produced by the execution kernel process (the projector), not by the
API process. `gen_ai.evaluation.result` events are emitted when an evaluation
score is written. Trace and span IDs are deterministic functions of kernel
identities, so a restarted or duplicated projector pass does not create
duplicate spans, and MCP `_meta.traceparent` matches the parent span.

Limits worth knowing:

- Export is queued and delivered by a background thread. The kernel does not
  yet drain the exporter at shutdown, so spans queued in the last projector
  pass before a stop can be lost.
- Deduplication is at queue time: a span whose delivery fails is not retried
  unless a rebuild is run with re-export.
- `queue_wait_ms` is measured from `ActivityRequested` to `ActivityCallStarted`
  (there is no claim timestamp), and cache token fields are `null` when the
  provider did not report them.

## Admin page `/admin/observability`

Administrators see `GET /admin/observability` in the UI: whether OTLP is
enabled, the exporter endpoint host (host and port only, never credentials or
path), the `capture_content` setting, whether the metrics endpoint is enabled,
and exporter counters (exported, deduplicated, errors, last error).

The API process holds no span exporter, so the page reports
`in_process = false` and zero counters there. Zero means "not known from the
API process", not "healthy". Read live export counts from the kernel metrics
endpoint (`EXECUTION_KERNEL_METRICS_PORT`, default `9108`), for example `execution_otel_spans_exported_total` and `execution_otel_export_errors_total`.

## Re-exporting after a projection rebuild

A rebuild of a scope's execution projection exports no spans by default,
because they already reached the collector when first projected. Use re-export
only when the backend lost data or a new backend must be backfilled:

```bash
python -m app.rebuild_execution_projection --scope user:<user_id> --reexport-spans
```

`--no-reexport-spans` forces the default; without either flag the value of
`OTEL_REEXPORT_ON_REBUILD` applies. Run the CLI with the execution-kernel
database credentials. With OTLP disabled the flag exports nothing and gives no
warning.

## Grafana dashboards

Three dashboards ship under `deploy/helm/opencitadel/files/grafana/`:
`kernel-health.json`, `model-usage-cost.json` and `governance.json`. They read
the Prometheus metrics the ServiceMonitor scrapes (note the ServiceMonitor
scrapes the API only; scrape the kernel metrics Service on port 9108
separately).

- Helm: set `monitoring.grafanaDashboards.enabled=true` (default `false`). The
  chart renders one ConfigMap `<release>-grafana-dashboards` labelled
  `grafana_dashboard: "1"` for the Grafana sidecar; add selector labels with
  `monitoring.grafanaDashboards.labels`.
- Without Helm: import the three JSON files through Grafana's **Dashboards ->
  Import**.

New metrics behind the panels: `execution_model_ttft_seconds`,
`execution_round_parallelism`, `execution_policy_decisions_total{decision,tier}`
and `execution_stream_result_mismatch_total`. The `tier` label stays `unknown`
and the policy panels stay empty until the phase-4 policy plane emits that
fact; `execution_round_parallelism` records only Runs that declared a round
batch.

## Governance counters (phase 4)

Prometheus counters of the governance policy plane. Labels take values from
closed sets (anything else is `other`), never identifiers or matched text. The
alerted series are pre-created at zero at process start so the first event is
visible to `increase()`.

| Metric | Labels | Recorded by |
| --- | --- | --- |
| `policy_decisions_total` | `tier` (T0–T3), `outcome` | kernel (projector, one per `PolicyEvaluated`) |
| `policy_drift_total` | none | kernel (projector, `ActivityFailed` with `POLICY_DRIFT`) |
| `approval_escalations_total` | `level` | kernel (projector, `ApprovalEscalated`) |
| `credential_leak_blocked_total` | `surface`, `kind` | kernel (tool and model tool-call arguments, MCP sends); API and kernel (remediation arguments) |
| `secret_redactions_total` | `source_kind`, `kind` | kernel (context preparation) |
| `credential_redactions_total` | `surface`, `kind` | kernel (Activity outputs and progress) |
| `injection_classifier_fallbacks_total` | `reason` (`classifier_unconfigured`, `external_timeout`, `external_refused`, `external_unavailable`, `external_invalid`) | kernel (`safety.classify` fell back to the heuristic score) |
| `evidence_anchor_unavailable_total` | `kind` | API (evidence export) |
| `sandbox_chromium_sandbox_fallback_total` | `reason` | process that resolves sandbox settings (API, kernel) |
| `execution_approval_audit_parked_rows` (gauge) | none | kernel (metrics refresh) |

`outcome` adds no information beyond `tier`: it is derived from it (T0 `allow`,
T1/T2 `require_approval`, T3 `deny`) for readable queries.

Most of these are recorded in the execution kernel, so Prometheus must scrape
the kernel metrics port (`EXECUTION_KERNEL_METRICS_PORT`, default `9108`, the
`<release>-execution-kernel-metrics` Service) in addition to `/api/metrics`;
the chart's ServiceMonitor covers the API only. Without the kernel scrape the
policy-drift alert and most leak/redaction series stay empty. The optional
PrometheusRule (`monitoring.prometheusRule.enabled`) alerts on policy drift,
blocked credential leaks, evidence anchoring failures and parked approval audit
rows.
