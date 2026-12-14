# Architecture Overview

[中文](overview.zh-CN.md)

OpenCitadel is a self-hosted platform for governed AI agents. Users talk to
Agents in sessions, build knowledge bases, schedule automations, run Ops Patrol
checks and remediations, and evaluate agents against datasets. Every one of
these behaviors executes as a typed **Run** in one PostgreSQL-backed,
event-sourced execution kernel, so approvals, audit, budgets, sandboxing and
recovery are implemented once and apply everywhere.

This page describes the processes, the end-to-end path of one chat turn, how
the backend is layered, how a process composes its object graph, the
transaction rules, the health model, the main technology choices, and how the
Compose topology maps onto Kubernetes. The
execution protocol itself is covered in [Execution kernel](execution-kernel.md).

## Runtime topology

![Runtime topology](../assets/diagrams/overview-runtime-topology.png)

Two long-running Python processes share one code base (`api/app`) but never
share in-memory state:

- **API** (`opencitadel-api`) authenticates requests, admits typed commands,
  serves projections and SSE, and proxies sandbox VNC/file/shell traffic for the
  browser. It never runs Agent steps.
- **Execution kernel** (`opencitadel-execution-kernel`) decides Runs, appends
  events, executes Activities (model calls, tools, sandboxes, MCP, A2A,
  ingestion), fires timers, delivers the outbox, runs projectors and all
  background maintenance.

They coordinate only through PostgreSQL rows. Redis carries wake-up hints and
caches; losing it adds latency but cannot lose accepted work, because the
kernel always polls PostgreSQL (`api/app/execution_kernel_main.py`,
`_wait_for_hint`).

### Compose services

`docker-compose.yml` defines the bundled topology. Services without a profile
start with `docker compose up`; profiled services start only when the profile
is enabled.

| Service | Image / command | Profile | Port | Role |
| --- | --- | --- | --- | --- |
| `opencitadel-nginx` | `nginx:alpine` | — | `${NGINX_PORT:-8088}`, `${NGINX_HTTPS_PORT:-443}` | Single entry: `/api/` to api:8000, `/` to ui:3000 (`deploy/nginx/templates/`) |
| `opencitadel-ui` | `ui/Dockerfile`, `node server.js` | — | 3000 | Next.js standalone server; `/healthz` |
| `opencitadel-api` | `api/Dockerfile` target `api`, `run.sh` | — | 8000 | HTTP process (`ProcessRole.API`) |
| `opencitadel-execution-kernel` | `api/Dockerfile` target `execution-kernel`, `python -m app.execution_kernel_main` | — | 9108 (metrics) | Kernel process (`ProcessRole.EXECUTION_KERNEL`) |
| `opencitadel-migrate` | `api/Dockerfile` target `api`, `python -m app.migrate` | — | — | One-shot Alembic upgrade + seeds, runs with the migration DB role |
| `opencitadel-sandbox-broker` | `api/Dockerfile` target `sandbox-broker`, `python -m app.infrastructure.external.sandbox.broker` | — | 8090 | Only service with `/var/run/docker.sock`; token-authenticated lifecycle API for sandbox and mcp-runner containers |
| `opencitadel-sandbox-egress` | `ubuntu/squid` | — | 3128 | Egress proxy for sandboxes and mcp-runners. The API (`EGRESS_POLICY_PUBLISHER=file`) writes the egress include to the shared `squid-conf-d` volume; the entrypoint polls it every 5 s and reconfigures Squid. Empty-volume seed: `EGRESS_PROXY_MODE` (default `denylist`) |
| `opencitadel-postgres` | `pgvector/pgvector:pg16` | — | 5432 | Authoritative state, vectors |
| `opencitadel-redis` | `redis:7-alpine` | — | 6379 | Wake-up streams, hints, caches, rate-limit store |
| `opencitadel-minio` | `minio/minio` | `local` | 9000 | S3-compatible object storage (`STORAGE_PROVIDER=minio`) |
| `opencitadel-sandbox` | `sandbox/` image | `fixed-sandbox` | 8080 | One fixed sandbox; normally the broker creates one container per session from this image |
| `opencitadel-mcp-runner` | `mcp-runner/` image | `mcp-runner-image` | — | Build-only; the broker starts one container per stdio MCP integration |
| `opencitadel-ops-collector` | `ops-collector/` | `patrol` | 8090 | Read-only Ops Patrol MCP server |
| `opencitadel-ops-actuator` | `ops-actuator/` | `actuator` | 8091 | Approval-gated write MCP server (restart/scale/rollback) |
| `opencitadel-otel-collector` | `otel/opentelemetry-collector-contrib` | `observability` | 127.0.0.1:4317 | Local OTLP sink (`deploy/config/otel-collector.yaml`) |
| `ops-console` | `demo/ops-console` | `demo` | `${OPS_CONSOLE_PORT:-9099}` | Demo target for patrol tutorials |
| `acceptance-inference` | `e2e/fixtures/inference-provider` | `acceptance` | 8080 | Deterministic model endpoint for acceptance runs |

Networks enforce the trust boundaries: `opencitadel-sandbox-network` and
`opencitadel-mcp-runner-network` are `internal: true` (their only way out is the
Squid proxy on `opencitadel-egress-network`). api joins the sandbox network (VNC
/ file / shell proxy); execution-kernel joins both the sandbox and mcp-runner
networks. `opencitadel-ops-network` is joined only by api, execution-kernel and
the two ops services.

Database roles are separated per process: the API connects as
`POSTGRES_USER` (default `opencitadel_app`), the kernel as
`POSTGRES_KERNEL_USER` (default `opencitadel_execution_kernel_runtime`), and
migration as `POSTGRES_MIGRATION_USER` (default
`opencitadel_migration_runtime`). Compose blanks the migration and kernel
credentials inside the API container. Runtime roles do not own the schema.

## Process roles

`api/app/runtime_role.py` defines the closed set `ProcessRole`: `api`,
`execution-kernel`, `migrate`, `seed`, `sandbox-broker`. Each executable loads
`DeploymentSettings` (`api/core/config.py`) exactly once via
`load_deployment_settings()` and passes it explicitly; there is no global
settings getter or service locator.

| Role | Entry point | Composition root | Runtime bundle |
| --- | --- | --- | --- |
| api | `app.main:create_app --factory` (`api/run.sh`, `api/dev.sh`) | `app.composition.api.open_api_runtime` | `ApiRuntime` |
| execution-kernel | `app.execution_kernel_main` (`api/execution-kernel.sh`) | `app.composition.kernel.open_kernel_runtime` | `KernelRuntime` |
| migrate | `app.migrate` (`api/migrate.sh`) | — | — |
| seed | `app.seed_demo` | — | — |
| sandbox-broker | `app.infrastructure.external.sandbox.broker` | — | — |

### API process

`create_app()` (`api/app/main.py`) is side-effect free. Its lifespan:

1. verifies that the database is at the Alembic head (skipped for
   `ENV=test`; in `development` an unreachable database only logs a warning)
   and sets up OpenTelemetry;
2. enters `open_api_runtime()` (`api/app/composition/api.py`), which opens the
   process resources (PostgreSQL, Redis, object storage), builds the shared
   services, loads the runtime policy, verifies the physical budget policy,
   loads or creates the evidence signing key (when configured), publishes the current egress
   policy, and builds every service into a frozen `ApiRuntime` stored on
   `app.state.runtime`;
3. marks readiness only after the whole graph is built, then bootstraps the
   admin account and, when `SECRETS_KEK` is set, verifies the KEK against its
   registered id.

Middleware order, outermost first: request logging + HTTP metrics,
`ApiCachePolicyMiddleware` (no-store on API responses), rate limiting
(fail-closed in production), `CsrfMiddleware`, `AuthContextMiddleware`,
sessions, CORS. Routers mount at `/api`, `/api/a2a` and the root-level A2A
well-known entry. HTTP dependencies in `api/app/interfaces/service_dependencies.py`
only read services from `ApiRuntime`; they never construct infrastructure.

The API supervises two auxiliary loops: `egress-policy-resync` (re-publishes
the active egress policy about every 5 minutes; only when an egress publisher
is configured) and `runtime-policy-hints` (listens for runtime policy changes
over Redis; only when Redis is reachable at startup).

### Execution kernel process

`run_kernel()` opens `KernelRuntime` and starts two critical tasks:
`execution-kernel-heartbeat` (writes the liveness marker and refreshes
gauges) and `execution-kernel`, which runs two planes concurrently:

- **Control plane** — one loop over the lanes `projectors`, `inbox`,
  `decisions`, `timers`, `outbox` (each pass handles at most
  `EXECUTION_ACTIVITY_BATCH_SIZE`, default 100, items), each wrapped in an OTEL span and a
  per-lane duration histogram. A failing lane logs and counts as zero work;
  when every lane is idle the loop blocks on the Redis wake-up stream for at
  most `EXECUTION_IDLE_POLL_SECONDS` (default 1 s), or sleeps the same
  interval when Redis is down.
- **Activity plane** — `serve_activities` claims durable Activity tasks up to
  `EXECUTION_ACTIVITY_MAX_CONCURRENCY` (default 8) and drains in-flight handlers on
  shutdown for `0.8 × OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS`. An Activity that
  ignores cancellation exits the process with code 70.

`open_kernel_runtime()` (`api/app/composition/kernel.py`) also registers these
supervised tasks: `execution-definition-capabilities`, `runtime-policy-hints`
(only when Redis is reachable), four evaluation lanes (`evaluation-scheduler`,
`-reconciler`, `-scoring`, `-cleanup`), `scheduler` (cron jobs, resource-version
GC, patrol, recycle-bin and execution-queue retention), maintenance loops (`execution-definitions`, `execution-export`,
`execution-export-cleanup`, `comparison-artifact-diff`, `notification-delivery`,
`patrol-recheck`, `execution-recovery`, `execution-effects`,
`artifact-provenance`, `execution-usage`, `execution-object-retention`,
`execution-view-cache`) and, when no fixed `SANDBOX_ADDRESS` is configured,
`sandbox-pool` and `sandbox-maintenance`. Before readiness, the kernel checks
that every activity type declared by decisions has a registered handler,
validates the execution definitions against the registry, and publishes the
definition capabilities once (startup fails if a published artifact differs).

Kernel metrics are served on `EXECUTION_KERNEL_METRICS_PORT` (default 9108):
with `METRICS_TOKEN` set the port requires `Authorization: Bearer`; without it
the server binds to `127.0.0.1` only.

### TaskSupervisor

`api/app/composition/tasks.py` owns every background coroutine of both
processes. A task is either `CRITICAL` (no restart; its failure triggers
process shutdown) or `AUXILIARY` (restarted with `RestartPolicy`: 0.25 s
initial, ×2, capped at 5 s, 10 % jitter). Shutdown order is fixed: readiness
is withdrawn, the stop event is set, tasks drain within
`OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` (default 90), then process-owned
resources close. Compose gives api and execution-kernel a
`stop_grace_period` of `${OPENCITADEL_STOP_GRACE_PERIOD:-120s}` so the drain can
finish.

## Core request path

![Core request path](../assets/diagrams/overview-core-request-path.png)

One chat turn of an `agent`/`ask` Run, from the browser to the streamed reply.
API and kernel never call each other: they meet only in PostgreSQL rows and the
Redis stream `execution:wakeup`.

**API: admit (`opencitadel-api`)**

1. `useSessionStreams` (`ui/src/hooks/use-session-streams.ts`) calls
   `sessionApi.chat` (`ui/src/lib/api/session.ts`), which opens
   `POST /api/sessions/{session_id}/chat` with `createSSEStream`
   (`ui/src/lib/api/fetch.ts`).
2. The route `chat` (`api/app/interfaces/endpoints/session_routes.py`) checks
   the session and returns an `EventSourceResponse` driven by
   `AgentService.chat` (`api/app/application/services/agent_service.py`).
3. In one UoW, `AgentService.chat` locks the `sessions` row and calls
   `RunAdmissionService.admit` (`api/app/application/execution/admission.py`):
   it pins the execution definition and the runtime policy snapshot, writes
   the private input to object storage (`execution/inputs/{run_id}/…`),
   issues the Run grant, and submits `CreateRun` through
   `CommandIngress.submit` (`api/app/application/execution/command_ingress.py`)
   into `uow.execution_commands` (`PostgresInbox`,
   `api/app/infrastructure/execution/postgres_inbox.py`) — a row in
   `execution_command_inbox`. The session gets `active_execution_run_id`, then
   the UoW commits. The run id derives from the request idempotency key.

**Kernel: decide and execute (`opencitadel-execution-kernel`)**

4. The `inbox` lane (`InboxWorker.run_once`,
   `api/app/application/execution/inbox_worker.py`, source
   `PostgresInboxSource`) loads pending commands — on the next poll, at most
   `EXECUTION_IDLE_POLL_SECONDS` later; the API publishes no hint for new
   commands.
5. `SqlAlchemyExecutionOrchestrator.handle`
   (`api/app/infrastructure/execution/sqlalchemy_orchestrator.py`) claims the
   inbox row, replays the stream with `VerifiedAggregateLoader` (snapshot from
   `execution_snapshots` + `RunAggregate.evolve`), calls
   `RunAggregate.decide` (`api/app/domain/execution/run.py`), appends the
   events to `execution_events` (`PostgresEventStore`, optimistic version
   check), and in the same transaction writes one `execution_outbox` row per
   event (destination `execution.events`), any `execution_activity_tasks` and
   `execution_scheduled_commands` rows, and a snapshot every 50 events and at
   terminal events.
6. The `projectors` lane (`PostgresFormalProjector`,
   `api/app/infrastructure/execution/postgres_formal_projector.py`) folds new
   events per owner scope into `execution_run_projection` (arming
   `decision_due_at` while the Run is queued/running),
   `execution_activity_projection`, `execution_approval_projection`,
   `execution_public_events` and the `sessions` status.
7. The `decisions` lane (`DecisionWorker`,
   `api/app/application/execution/decision_worker.py`) loads armed Runs
   (`PostgresRunDecisionSource`) and asks the pinned family planner
   (`next_command`, `api/app/application/execution/decisions/`, e.g.
   `agent_v3.py`) for the next command — `StartRun`, `RequestActivity`
   (`model.call`, `tool.call`, …), `RequestApproval`/`WaitRun`, or
   `CompleteRun`. `RunService.submit` hands it straight to the orchestrator
   (step 5), which records it in the inbox as well.
8. The Activity plane (`ActivityWorker.serve`,
   `api/app/application/execution/activity_worker.py`) claims
   `execution_activity_tasks` rows (`PostgresActivityStore`, `SKIP LOCKED`,
   lease + heartbeat), submits `MarkActivityCallStarted`, and runs the
   registered handler:
   - `ModelCallActivityHandler`
     (`api/app/application/execution/activities/model_call.py`) calls the
     bound model (`invoke` / `stream_invoke`); streamed text goes through
     `PostgresActivityProgressSink` straight into `execution_public_events`.
     Proposed tool calls are normalized, scanned for credentials and frozen
     with a Cedar verdict per call (`freeze_calls`,
     `invocation_contracts.py` → `PolicyEvaluationService`).
   - `ToolCallActivityHandler` (`activities/tool_call.py`) re-checks the
     frozen verdict, then sends through `EffectService.invoke` (journaled
     effects) or the tool catalog (sandbox, MCP, A2A, knowledge base).
9. The worker reports the outcome as `CompleteActivity`, `FailActivity` or
   `MarkActivityOutcomeUnknown` via `RunService.submit` (step 5, fenced by the
   lease proof). The new events re-arm the Run and the planner continues.
10. **Governance and approval.** For a call whose verdict needs approval the
    planner (`approval_gate`, `decisions/tool_intent.py`) emits
    `RequestApproval` (or a `DeclareRoundBatch` for a batch) and the Run waits.
    The projector writes an `approval.notice` outbox row that the `outbox` lane
    delivers as an in-app notification; the chat stream ends on the blocking
    `approval` event. The approver calls
    `POST /api/approval-batches/{approval_id}/commands/decide`
    (`approval_routes.py`) → `AgentService.decide_approval`, which submits
    `DecideApproval` into `execution_command_inbox` together with an
    `execution_approval_audit_outbox` row; back to step 4. Approval TTLs fire
    from `execution_scheduled_commands` in the `timers` lane.
11. When the planner returns `CompleteRun`, `RunCompleted` is appended; the
    projector clears the session's `active_execution_run_id` and publishes the
    terminal public event.

**Back to the browser**

12. The `outbox` lane (`OutboxDispatcher`,
    `api/app/application/execution/outbox_dispatcher.py`) claims
    `execution.events` rows and `XADD`s a hint to `execution:wakeup`
    (`RedisWakeupAdapter`, `api/app/infrastructure/adapters/redis_capabilities.py`).
    Kernel replicas read the stream through the consumer group
    `execution-kernel`; each SSE request reads it with plain `XREAD`.
13. `AgentService.chat` re-queries `execution_public_events` through the public
    projection (`list_events`) on every hint (at most every 0.2 s; fallback
    poll every 30 s) and yields each event as an SSE frame (`id` = cursor,
    `event` = public type). It stops on `done`/`error`, a blocking approval,
    a `waiting`/`cancelled`/`failed` session status, or 120 s idle. The UI can
    resume with the last cursor (`event_id`) or page
    `GET /api/sessions/{session_id}/events`.

## Backend layering

![Backend layers](../assets/diagrams/overview-backend-layers.png)

| Package | Contents |
| --- | --- |
| `app/domain` | Pure models, `execution/` (commands, events, `RunAggregate` decide/evolve, Run families, store ports), runtime-policy and Cedar types, repository ABCs and external ports (`IUnitOfWork`, `SandboxFactoryPort`) |
| `app/application` | Services, execution workers (`execution/inbox_worker.py`, `decision_worker.py`, `activity_worker.py`, `outbox_dispatcher.py`), family planners (`execution/decisions/`) and Activities (`execution/activities/`), evaluation, security context, `ports/` protocols that infrastructure implements |
| `app/infrastructure` | SQLAlchemy models and `db_*` repositories, PostgreSQL execution stores and projectors, LLM/sandbox/tool adapters, storage, security, migrations helpers |
| `app/interfaces` | FastAPI endpoints, middleware, schemas, SSE streaming, auth dependencies |
| `app/composition` | Manual typed dependency injection: roots `api.py`, `kernel.py`, `kernel_runtime.py`, `resources.py`, `shared.py`, `uow.py`, `tasks.py`, `types.py`, plus per-feature builders (`evaluation.py`, `execution_*.py`, `effects.py`, `integration_secrets.py`, …) |
| `api/core` | `config.py` (`DeploymentSettings`) and `otel.py` (`app/observability/otel.py` is a re-export shim) |

The direction is enforced by import-linter contracts in `api/pyproject.toml`
(`uv run lint-imports`):

| Contract | Rule |
| --- | --- |
| domain must not import application | forbidden |
| domain must not import infrastructure | forbidden |
| application must not import interfaces | forbidden |
| application must not import infrastructure | forbidden |
| interfaces must not import infrastructure | forbidden (indirect imports included) |
| execution domain is isolated from upper layers | `app.domain.execution.**` cannot import application, infrastructure or interfaces |
| infrastructure must not import composition or process modules | forbids `app.composition`, `app.execution_kernel`, `app.execution_kernel_main`, `app.observability` |
| integration secrets resolve only in the credential proxy and runner startup | `integration_secret_resolver` importable only by `app.composition` and `credential_proxy` |

`exclude_type_checking_imports = true` lets `app/composition/types.py` annotate
runtime bundles with concrete infrastructure types without creating a runtime
dependency.

## Unit of work and post-commit semantics

`create_uow_factory()` (`api/app/composition/uow.py`) builds
`DBUnitOfWork` instances (`api/app/infrastructure/repositories/db_uow.py`):

- **Explicit commit.** A mutation calls `await uow.commit()`. Leaving the
  `async with` block in state `ACTIVE` rolls back, including on a normal
  return. Repositories never commit. States are `NEW → ACTIVE →
  COMMITTED | ROLLED_BACK → CLOSED`; calling an operation in the wrong state
  raises `UnitOfWorkStateError`.
- **Authorization binding.** On enter, the UoW binds the caller's
  `AuthorizationContext` to the transaction with `set_config(..., true)` for
  `app.auth_mode`, `app.user_id`, `app.team_id`, `app.is_admin`,
  `app.is_auditor`, `app.system_actor`, `app.request_id` and an HMAC
  `app.auth_signature` keyed by `DATABASE_AUTHORIZATION_SIGNING_SECRET`
  (falls back to `SESSION_SECRET`). Forced RLS policies validate the signature,
  so a runtime role cannot impersonate another scope by setting GUCs itself.
- **No nested writes.** A second write UoW in the same task raises
  `NestedUnitOfWorkError` before checking out a pooled connection.
- **Bounded cleanup.** Rollback and close must finish within 10 s, otherwise
  `UnitOfWorkCleanupTimeout`.
- **Post-commit side effects.** Anything outside PostgreSQL happens only after
  `commit()` returns: Redis hints (for example `SessionService` publishes the
  session-list hint after commit and only logs a failure), runtime-policy
  hint and egress publication, the `EffectReconciler.after_commit` hook, and
  SQLAlchemy `after_commit` listeners for usage and score observations. A hint
  failure can delay a UI refresh but never changes committed state. Execution
  commands and approval-audit entries are written through
  `uow.execution_commands` / `uow.approval_audit` inside the same transaction
  as the product change that caused them.

## Health endpoints

| Process | Liveness | Readiness |
| --- | --- | --- |
| API | `GET /api/health/live` → `{"status":"live"}` while the event loop serves | `GET /api/health/ready` → 200 only when `ApiRuntime.readiness.ready`, else 503; `Cache-Control: no-store` |
| Execution kernel | `python -m app.execution_kernel_health liveness`: heartbeat marker (`EXECUTION_KERNEL_HEALTH_FILE`, default `/tmp/opencitadel-execution-kernel.health`) exists, PID alive, age ≤ `EXECUTION_KERNEL_HEALTH_MAX_AGE_SECONDS` (default 30 s) | `... readiness`: liveness + runtime policy loaded + DB connects as the expected kernel role, execution tables exist, inbox/events are `SELECT,INSERT` and `execution_events` is not `UPDATE`/`DELETE`-able |
| Sandbox broker | `GET :8090/healthz` | same |
| UI | `GET :3000/healthz` | same |

`GET /api/status` is a dependency diagnostic (PostgreSQL, Redis, …); on error
it answers HTTP 200 with envelope `code` 503. It is not a lifecycle probe. `GET /api/metrics` returns 404 when
`METRICS_TOKEN` is unset and 401 without the matching bearer token.

## Key technology choices

| Choice | Where | Rationale |
| --- | --- | --- |
| PostgreSQL as the only workflow authority | `execution_command_inbox`, `execution_events`, `execution_activity_tasks`, `execution_scheduled_commands`, `execution_outbox`, `execution_snapshots`, projections | One durable store for commands, events, timers, outbox and projections keeps self-hosting small and makes process death, duplicate delivery and Redis loss ordinary recovery cases |
| Six closed Run families | `api/app/domain/execution/family.py`: `agent`, `ask`, `kb_ingest`, `automation`, `patrol`, `remediation` | Every feature reuses one lifecycle, approval and audit protocol; evaluation subjects and judges are `agent`/`ask` Runs |
| Forced RLS + signed claims + separate roles | migrations, `api/app/infrastructure/security/db_authorization.py` | Tenant isolation holds even if an application filter is missed |
| Redis as transport only | `RedisWakeupAdapter`, runtime-policy hints, session-list streams, rate-limit store | Lower latency without becoming state; startup tolerates Redis being unavailable (`RedisConnectivity`) |
| pgvector in the same database | `pgvector/pgvector:pg16` | Knowledge and memory vectors share transactions and RLS with their metadata |
| Object storage (MinIO or COS) | `STORAGE_PROVIDER=minio|cos`, `api/app/infrastructure/storage/` | Artifacts, attachments, large Activity payloads and evidence stay out of rows; rows hold references and digests |
| Cedar policies | `cedarpy`, `api/app/domain/runtime_policy/cedar.py` | Declarative, simulatable runtime policy |
| Versioned secret envelopes | `api/app/infrastructure/security/api_key_cipher.py` (`v2` Fernet), `kek_cipher.py` (`SECRETS_KEK`) | Key rotation with previous-key rings; integration credentials are resolved only at send time |
| Docker or Kubernetes sandbox drivers | `SANDBOX_DRIVER=auto|docker|kubernetes` (`driver_resolve.py`: `auto` picks kubernetes when `KUBERNETES_SERVICE_HOST` is set) | Same tool surface locally and in clusters; only the broker touches the Docker socket |
| Egress via Squid proxy | `deploy/squid/`, `opencitadel-sandbox-egress`, Operations Policy `egress_proxy.mode` (`denylist` default: private, link-local and metadata targets denied; `allowlist`: only `source_access.url_allowlist` hosts) | Sandboxes and MCP runners have no direct internet route |
| FastAPI + Pydantic 2 + SQLAlchemy 2 async | `api/pyproject.toml` | Typed contracts end to end; the UI generates its types from the OpenAPI schema |
| Next.js 16 / React 19 standalone | `ui/` | One server-rendered shell with next-intl; see [Frontend](frontend.md) |
| OpenTelemetry + Prometheus | `api/core/otel.py`, `/api/metrics`, kernel :9108 | Per-lane spans and histograms; export is opt-in (`OTEL_ENABLED`) |

## From Compose to Kubernetes

The Helm chart `deploy/helm/opencitadel` keeps the same process split and
credentials per trust domain; only the infrastructure around it changes.

| Compose | Kubernetes (Helm) |
| --- | --- |
| `opencitadel-api` | `Deployment` api + `Service`, `HorizontalPodAutoscaler` (2–10, CPU 70 %), optional `PodDisruptionBudget` |
| `opencitadel-migrate` | `migrate` init container of the api pod (`migrate.enabled`), using the migration Secret |
| `opencitadel-execution-kernel` | `Deployment` + metrics `Service`, HPA (2–20, CPU 75 %), optional PDB, `NetworkPolicy` |
| `opencitadel-ui` | `Deployment` + `Service` (`ui.enabled`) |
| `opencitadel-nginx` | `Ingress` (`ingress.enabled`): `/api` → api, `/` → ui |
| `opencitadel-sandbox-broker` | Not deployed. `SANDBOX_DRIVER=kubernetes`; the kernel creates sandbox and mcp-runner Pods through its RBAC (`rbac-execution-kernel.yaml`, `rbac-mcp-runner.yaml`), optional `RuntimeClass` |
| `opencitadel-sandbox-egress` | `Deployment` + `Service` + `ConfigMap` egress proxy; the API may manage the allowlist ConfigMap (`rbac-api.yaml`) |
| postgres / redis / minio | In-chart `StatefulSet`s (`postgresql.enabled`, `redis.enabled`, `minio.enabled`); disable to use managed services. Optional PostgreSQL backup `CronJob` (`backup.enabled`) |
| ops-collector / ops-actuator | `Deployment`s (`opsCollector.enabled`, `opsActuator.enabled`) or `deploy/kustomize/` |
| networks | `NetworkPolicy` per component (`networkPolicy.enabled`), `ResourceQuota` |
| otel-collector | `observability.otel.*` values point at your collector; `ServiceMonitor`, `PrometheusRule`, Grafana dashboards are opt-in under `monitoring` |

Scaling rules that follow from the architecture:

- API replicas are stateless; scale on CPU/latency.
- Kernel replicas compete for durable work with database fencing, so adding
  replicas is safe. Scale on oldest pending command/Activity age, projector lag
  and sandbox capacity rather than CPU alone.
- Redis may be lost at any time; PostgreSQL needs backups, connection and lock
  monitoring.

See [Deployment](../operations/deployment.md) and the
[Helm chart README](../../deploy/helm/opencitadel/README.md) for values.

## Related documentation

- [Execution kernel](execution-kernel.md) · [Agent capabilities](agent-capabilities.md) · [Governance](governance.md) · [Security](security.md)
- [Inference](inference.md) · [Knowledge base](knowledge-base.md) · [Automation and artifacts](automation-artifacts.md) · [Ops Patrol](ops-patrol.md)
- [Execution analysis](execution-analysis.md) · [Evaluation](evaluation.md) · [Frontend](frontend.md)
- [Observability](../operations/observability.md) · [API module](../../api/README.md)
