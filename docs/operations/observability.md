# Observability

[中文](observability.zh-CN.md)

OpenCitadel produces four kinds of telemetry: OpenTelemetry GenAI traces derived
from the execution kernel's event log, Prometheus metrics from the API and the
kernel, structured logs with request correlation, and health endpoints. All of
them are observations: a collector that is down, a full export queue or a
missing scraper never changes Run state or fails a request.

![Telemetry pipeline](../assets/diagrams/observability-telemetry-pipeline.png)

## GenAI traces

### Where spans come from

Spans are not produced by request handlers. The execution kernel's formal
projector (`api/app/infrastructure/execution/postgres_formal_projector.py`)
feeds every committed event, together with the evolved `RunState`, through
`GenAISpanDeriver` (`api/app/infrastructure/observability/genai_spans.py`).
Only a few event types close a span:

| Event | Span name | Key attributes |
| --- | --- | --- |
| `RunCompleted` / `RunFailed` / `RunCancelled` | `invoke_agent <family>` | `gen_ai.operation.name=invoke_agent`, `gen_ai.agent.id` (manifest digest), `gen_ai.agent.name`, `gen_ai.conversation.id`, `opencitadel.run.id`, `opencitadel.run.parent_id`, `opencitadel.run.purpose` |
| `ActivityCompleted` / `ActivityFailed` / `ActivityOutcomeUnknown` / `ActivityCancelled` (tool and child-run activities) | `execute_tool <tool>` | `gen_ai.tool.name`, `gen_ai.tool.call.id`, `gen_ai.tool.type` (`mcp`, `a2a`, `code` for `code.execute`, otherwise native), `opencitadel.effect`, `opencitadel.effect.state` |
| `ModelUsageRecorded` with `phase=settlement` | `chat <model>`, or `compact` for context compaction | `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.response.finish_reasons`, `gen_ai.usage.input_tokens` / `output_tokens` / `cache_read_input_tokens`, `opencitadel.stream.ttft_ms`, `opencitadel.context.manifest_digest`, `opencitadel.budget.reserved`; `compact` also `opencitadel.compaction.ordinal` |
| `ApprovalDecided` / `ApprovalExpired` | `approval.wait` | `opencitadel.approval.batch_id`, `opencitadel.approval.decision`, `opencitadel.approval.wait_ms`, `opencitadel.approval.tier`, `opencitadel.policy.decision` |

Rules the deriver follows:

- **Deterministic identity.** `trace_id = sha256("opencitadel:trace:" + root_run_id)[:32]`,
  `span_id = sha256("opencitadel:span:<kind>:<identity>")[:16]`
  (`api/app/domain/execution/trace_identity.py`). A replayed or duplicated
  projector pass yields the same IDs, and the MCP client can put a W3C
  `traceparent` into the outbound `_meta` before the projector has seen the event
  (`api/app/infrastructure/external/tools/mcp_client.py`).
- **No content.** Attributes carry identifiers, digests, counts, model/tool
  names and reason codes. Prompt, argument and result text never enter an
  attribute. With `OTEL_CAPTURE_CONTENT=redacted_preview` an `execute_tool`
  span also carries `opencitadel.content.preview`, a sanitized preview of at most
  1 KiB.
- **Unknown stays absent.** Token counts the provider did not report, an
  unknown approval request time or an unknown TTFT are omitted, never written as 0.
- Each span's resource carries `service.name` and
  `opencitadel.workspace.hash` (first 16 hex chars of a SHA-256 of the owner
  scope; the plaintext scope never leaves the process).

### Export path

`setup_observability` (`api/core/otel.py`, re-exported by
`api/app/observability/otel.py`) runs in both the API lifespan
(`api/app/main.py`) and the kernel entry point
(`api/app/execution_kernel_main.py`). With `OTEL_ENABLED=true` it installs a
tracer provider with a `BatchSpanProcessor` + OTLP/gRPC span exporter, an OTLP
log exporter, an OTLP metric reader, and FastAPI auto-instrumentation in the API
process.

In the kernel, `build_genai_span_projection`
(`api/app/composition/kernel_runtime.py`) wraps that tracer provider in a
`GenAISpanExporter` (`api/app/infrastructure/observability/genai_exporter.py`):

1. `export()` drops spans whose `span_id` was already queued (LRU of 100,000
   IDs), rebuilds the rest as `ReadableSpan` values with the explicit IDs, and
   hands them to a `BatchSpanProcessor` (queue 8,192, batch 512). It never blocks
   or raises.
2. After each projector pass the projector calls `flush()` off the event loop;
   a flush waits at most 250 ms on a helper thread, and a still-running flush
   is not stacked.
3. Failures, a full queue and derivation errors all increment
   `execution_otel_export_errors_total` and record `last_error`; delivered spans
   increment `execution_otel_spans_exported_total`.

The API process builds no `GenAISpanExporter`; its OTLP traffic is FastAPI
request spans only.

### Evaluation result events

When an evaluation score is written,
`api/app/infrastructure/repositories/db_evaluation_score_repository.py` emits a
`gen_ai.evaluation.result` OTel log record
(`api/app/infrastructure/observability/genai_events.py`) on the installed log
provider. It is bound to the root Run's trace and the subject Run's span and
carries `gen_ai.evaluation.name`, `gen_ai.evaluation.score.value` / `.label`,
`opencitadel.evaluation.source` (`rule` / `model` / `human`),
`opencitadel.evaluation.batch_id` and `opencitadel.evaluation.rubric_dimension`.
No rubric text, subject output or judge rationale is sent. Emission failures
log `evaluation_event_emit_failed` and are otherwise ignored. See
[evaluation](../architecture/evaluation.md).

### Trace links in the UI

When `OTEL_TRACE_URL_TEMPLATE` is set (a URL containing `{trace_id}`), the Run
view (`GET /api/execution-runs/{run_id}/view`) returns `trace_url` next to
`trace_id`; the Run page (`ui/src/app/runs/[id]/run-page-client.tsx`) shows the
trace ID and links to the viewer. Without the template `trace_url` is `null`.

### Re-export after a projection rebuild

A rebuild exports no spans by default, because they reached the collector
when first projected. Re-export only when the backend lost data or a new
backend must be backfilled:

```bash
python -m app.rebuild_execution_projection --scope user:<user_id> --reexport-spans
```

`--no-reexport-spans` forces the default; without either flag
`OTEL_REEXPORT_ON_REBUILD` applies. Re-export requires `OTEL_ENABLED=true` and
is skipped with `--view-only`. Run the CLI with the execution-kernel database
credentials (`api/app/rebuild_execution_projection.py`).

## Configuration

| Key | Default | Meaning |
| --- | --- | --- |
| `OTEL_ENABLED` | `false` | Install the OTel providers; without it no span, log or OTLP metric leaves any process. |
| `OTEL_SERVICE_NAME` | `opencitadel-api` | `service.name` resource attribute (the kernel uses the same value unless overridden). |
| `OTEL_EXPORTER_ENDPOINT` | empty | OTLP/gRPC endpoint, e.g. `http://opencitadel-otel-collector:4317`. Empty: no span or log exporter is attached; the OTLP metric reader then uses the SDK default endpoint. |
| `OTEL_CAPTURE_CONTENT` | `none` | `none` or `redacted_preview` (see above). |
| `OTEL_REEXPORT_ON_REBUILD` | `false` | Default for `--reexport-spans` of the rebuild CLI. |
| `OTEL_TRACE_URL_TEMPLATE` | empty | Trace viewer URL with `{trace_id}`. |
| `METRICS_TOKEN` | empty | Bearer token for `/api/metrics` and the kernel metrics port. Empty disables `/api/metrics`. |
| `EXECUTION_KERNEL_METRICS_PORT` | `9108` | Kernel Prometheus port; `0` disables it. |
| `LOG_LEVEL` | `INFO` | Root and uvicorn log level. |
| `LOG_FORMAT` | `text` | `text` or `json`. |

Settings live in `api/core/config.py`. In `docker-compose.yml` the anchor
`x-runtime-environment` passes the first five `OTEL_*` keys;
`OTEL_TRACE_URL_TEMPLATE`, `LOG_FORMAT` and the rest reach the containers through
`env_file` (`.env`). Helm maps `observability.otel.{enabled, serviceName,
exporterEndpoint, captureContent, reexportOnRebuild, traceUrlTemplate}` to the six
`OTEL_*` variables (`deploy/helm/opencitadel/templates/_helpers.tpl`); an explicit
`env.OTEL_*` value still wins.

## Local collector (Compose profile)

```bash
mkdir -p tmp/otel && chmod 777 tmp/otel   # the collector uid must be able to write
OTEL_ENABLED=true OTEL_EXPORTER_ENDPOINT=http://opencitadel-otel-collector:4317 \
  docker compose --profile observability up -d
```

The `observability` profile starts `opencitadel-otel-collector`
(`otel/opentelemetry-collector-contrib:0.123.0`, published on
`127.0.0.1:4317`). `deploy/config/otel-collector.yaml` defines only a `traces`
pipeline (OTLP receiver -> `debug` + `file` exporters); spans are appended to
`./tmp/otel/traces.jsonl`. It is a verification sink, not a production backend.
Because it has no `logs` or `metrics` pipeline, evaluation events and OTLP
metrics sent to it are rejected; point `OTEL_EXPORTER_ENDPOINT` at a full
collector when you need them.

## Prometheus metrics

### Endpoints

| Process | Endpoint | Auth |
| --- | --- | --- |
| API | `GET /api/metrics` (`api/app/interfaces/endpoints/metrics_routes.py`) | `METRICS_TOKEN` unset -> 404; missing or wrong `Authorization: Bearer` -> 401; correct token -> Prometheus text. Not exempt from rate limiting. |
| Execution kernel | `:EXECUTION_KERNEL_METRICS_PORT/` (`start_kernel_metrics_server` in `api/app/execution_kernel_main.py`) | With `METRICS_TOKEN` it listens on `0.0.0.0` and requires the same bearer token; without it it binds to `127.0.0.1` only and logs a warning. |

Most execution, governance and LLM series are recorded in the kernel, so
Prometheus must scrape both. In Compose the kernel `expose`s `9108` on the
internal network. In Helm the `<release>-execution-kernel-metrics` Service exposes
`executionKernel.metricsPort` (default `9108`) and the kernel NetworkPolicy
admits ingress on that port. The chart's ServiceMonitor
(`monitoring.serviceMonitor.enabled`) scrapes only the API Service at
`/api/metrics`, using the `METRICS_TOKEN` key of the application Secret (generated
on first install when the ServiceMonitor is enabled); add a separate scrape job
for the kernel Service.

### Metric inventory

| Family | Defined in | Examples |
| --- | --- | --- |
| HTTP | `api/app/interfaces/observability/http_metrics.py` | `http_requests_total{method,route,status}`, `http_request_duration_seconds{method,route}`; `route` is the templated path or `<unmatched>`, never the raw path. |
| Auth / security | `api/app/interfaces/observability/security_metrics.py` | `auth_login_failures_total`, `auth_token_rejected_total`, `csrf_failures_total`, `rate_limit_rejected_total`, `service_key_auth_failures_total` |
| Kernel health | `api/app/infrastructure/observability/execution_metrics.py` | `execution_inbox_rows`, `execution_inbox_oldest_age_seconds`, `execution_activity_oldest_age_seconds`, `execution_outbox_lag_seconds`, `execution_outbox_redelivery_rows`, `execution_timer_lag_seconds`, `execution_activity_rows`, `execution_effect_*`, `execution_projector_cursor_lag`, `execution_activity_lease_events_total`, `execution_replay_failures_total`, `execution_poisoned_runs_total`, `execution_poisoned_scopes_total`, `execution_optimistic_conflicts_total`, `execution_projection_credential_redactions_total`, `execution_lane_duration_seconds`, `execution_approval_audit_parked_rows` |
| Model latency | same | `execution_model_ttft_seconds{provider}`, `execution_stream_result_mismatch_total{provider}`, `execution_round_parallelism`, `execution_policy_decisions_total{decision,tier}` |
| Tokens | `api/app/infrastructure/observability/llm_metrics.py` | `llm_tokens_total{model,type}` with `type` in `input`, `output`, `cache_read`, `cache_write`; `model` is the configured model, never the provider revision. |
| OTel export | `api/app/infrastructure/observability/genai_exporter.py` | `execution_otel_spans_exported_total`, `execution_otel_export_errors_total` |
| Governance | `api/app/infrastructure/observability/governance_metrics.py` | see below |
| Sandbox | `api/app/infrastructure/observability/admission_metrics.py` | `sandbox_quota_inuse`, `sandbox_admission_rejected_total`, `task_lease_conflicts_total`, `sandbox_reclaimed_total`, `sandbox_chromium_sandbox_fallback_total` |
| Browser | `api/app/infrastructure/observability/browser_metrics.py` | `browser_vision_fallback_total`, `browser_vision_fallback_seconds` |
| Ops Patrol | `api/app/infrastructure/observability/patrol_metrics.py` | `opencitadel_patrol_runs_total`, `opencitadel_patrol_run_duration_seconds`, `opencitadel_patrol_check_results_total`, `opencitadel_patrol_findings_total`, `opencitadel_patrol_collector_errors_total` |

TTFT and token metrics are recorded when a model dispatch settles
(`_record_settlement_metrics` in
`api/app/infrastructure/execution/postgres_execution_usage.py`).
`execution_policy_decisions_total` takes its `tier` from `ApprovalDecided`;
events that do not carry a tier are counted as `unknown`.

### Governance counters

Labels take values from closed sets; anything else is recorded as `other`, so no
caller can create a series per identifier or matched text.
`credential_leak_blocked_total` and `evidence_anchor_unavailable_total` are
pre-created at zero for every label combination so that the first event is
visible to `increase()`.

| Metric | Labels and allowed values |
| --- | --- |
| `policy_decisions_total` | `tier` (`T0`–`T3`, `unknown`), `outcome` derived from tier (T0 `allow`, T1/T2 `require_approval`, T3 `deny`); one per `PolicyEvaluated` |
| `policy_drift_total` | none; `ActivityFailed` with `POLICY_DRIFT` |
| `approval_escalations_total` | `level` (`approver_group`, `team_owner`, `webhook`) |
| `credential_leak_blocked_total` | `surface` (`tool_arguments`, `model_tool_call`, `remediation_arguments`, `mcp_send`), `kind` (secret pattern kind) |
| `secret_redactions_total` | `source_kind`, `kind` |
| `credential_redactions_total` | `surface` (`activity_public_data`, `activity_result_summary`, `activity_progress`), `kind` |
| `injection_classifier_fallbacks_total` | `reason` (`classifier_unconfigured`, `external_timeout`, `external_refused`, `external_unavailable`, `external_invalid`) |
| `evidence_anchor_unavailable_total` | `kind` (`rfc3161`, `transparency_log`, `none`) |

The older `governance_*` series (`governance_approval_decision_seconds`,
`governance_policy_denials_total`, `governance_tool_executions_total`,
`governance_tool_execution_seconds`, `governance_remediation_transitions_total`,
`governance_audit_chain_verifications_total`) live in the same module.

### Dashboards and alerts

Three Grafana dashboards ship in `deploy/helm/opencitadel/files/grafana/`:
`kernel-health.json`, `model-usage-cost.json`, `governance.json`. With
`monitoring.grafanaDashboards.enabled=true` the chart renders them into one
ConfigMap `<release>-grafana-dashboards` labelled `grafana_dashboard: "1"` for
the Grafana sidecar (extra labels via `monitoring.grafanaDashboards.labels`).
Without Helm, import the JSON files through Grafana.

`monitoring.prometheusRule.enabled` renders
`deploy/helm/opencitadel/templates/prometheusrule.yaml` with these alerts:
approval decision timeout rate, audit chain verification failed, policy drift,
credential leak blocked, evidence anchor unavailable, approval audit rows parked,
external write outcome unknown for more than 15 minutes, effect integrity
conflict, effect verification unavailable, activity lease failures, outbox lag,
outbox redelivery backlog, sandbox admission rejection rate, HTTP 5xx rate and
rate-limit rejection rate. Most of them read kernel series, so they stay silent
until the kernel is scraped.

## Logs

`setup_logging` (`api/app/infrastructure/logging/logging.py`) replaces the root
handlers with one stderr handler at `LOG_LEVEL` and then installs
`CorrelationContextFilter` (`api/app/infrastructure/observability/logging_context.py`).
Every record carries `session_id`, `task_id`, `worker_id` and `request_id` from
context variables (`-` when unset). `LOG_FORMAT=json` emits one JSON object per
line (`timestamp`, `level`, `logger`, `message`, the four IDs, `exception`); the
default text format prints them in a `[session=… task=… worker=… request=…]`
prefix.

`RequestLoggingMiddleware` (`api/app/interfaces/middleware/request_logging.py`)
is the outermost API middleware: it accepts or generates `X-Request-ID`, binds it
for the request, writes one access line (method, templated route, status,
duration, user, workspace, client IP), feeds the HTTP metrics and returns the ID
in the `x-request-id` response header. Requests rejected by rate limiting or
CSRF are logged too.

## Health and status

| Endpoint | Purpose |
| --- | --- |
| `GET /api/health/live` | Process liveness; always `{"status":"live"}`. |
| `GET /api/health/ready` | 200 when the lifespan-owned runtime is ready, otherwise 503. Used by the Helm API probes. |
| `GET /api/status` | Component checks (PostgreSQL, Redis and runtime policy readiness); 503 when any check reports `error`. Shown by the admin dashboard's system health card (`ui/src/components/admin/system-health-card.tsx`). |
| `GET /healthz` (UI) | Next.js liveness route (`ui/src/app/healthz/route.ts`). |
| `python -m app.execution_kernel_health liveness\|readiness` | Kernel probes: liveness checks the heartbeat file (`EXECUTION_KERNEL_HEALTH_FILE`, max age `EXECUTION_KERNEL_HEALTH_MAX_AGE_SECONDS`, default 30 s); readiness also checks runtime policy and database access (`api/app/execution_kernel_health.py`). |

## What users and admins see

- **Admin observability page** (`/admin/observability`, `ui/src/app/admin/observability/page.tsx`,
  backed by admin-only `GET /api/admin/observability` in
  `api/app/interfaces/endpoints/observability_admin_routes.py`): whether OTel is
  enabled, the exporter endpoint as `host:port` only (no credentials, path or
  query), `capture_content`, whether `/api/metrics` is enabled, and exporter
  counters. The API process holds no span exporter, so `exporter.in_process` is
  `false` and the counters read zero, meaning "unknown here", not "healthy"; the
  page then shows "not in process". Read live export counts from the kernel's
  `execution_otel_*` metrics.
- **Run usage and latency**: the Run view's `usage` block
  (`api/app/application/dto/execution_view.py`) groups model calls by purpose
  (`production`, `evaluation_subject`, `evaluation_judge`) and kind, with token
  categories (`input`, `output`, `cache_read`, `cache_write`) and stage latency
  (`queue_wait_ms`, `ttft_ms`, `stream_ms`, `total_ms`). `null` means "not
  reported", never zero. The UI renders it in
  `ui/src/components/execution/usage-summary.tsx`, and per-call detail in
  `ui/src/components/execution/invocation-detail.tsx`. TTFT and stream time are
  measured by the dispatcher (`with_latency` in
  `api/app/infrastructure/external/llm/dispatch.py`); `queue_wait_ms` is
  `ActivityCallStarted − ActivityRequested` for the dispatch's own attempt and is
  unknown otherwise.
- **Session token usage**: `GET /api/sessions/{session_id}/token-usage`, shown in
  the session header.
- **Admin usage reports**: `GET /api/admin/usage`, `/usage/summary`,
  `/usage/timeseries`, `/usage/breakdown` (auditor or admin).

## Operational notes

- The kernel does not shut down the tracer provider on exit, so spans queued in
  the last projector pass before a stop can be lost.
- Deduplication happens at queue time: a span whose delivery later fails is not
  retried; use a rebuild with `--reexport-spans` to backfill.
- The SDK stores `export_timeout_millis=5000` without enforcing it, so a hung
  collector is bounded only by the 250 ms flush budget per pass, not per export.
- With `networkPolicy.enabled`, the kernel's egress rules allow only DNS,
  PostgreSQL, Redis, MinIO, ops-collector, mcp-runner and public
  80/443. An in-cluster OTLP collector on 4317 needs an extra egress rule.
- The mapping of these signals to the architecture is in
  [execution kernel](../architecture/execution-kernel.md) and
  [governance](../architecture/governance.md); deployment values are in
  [deployment](deployment.md).
