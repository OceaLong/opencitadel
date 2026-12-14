# OpenCitadel API and Execution Kernel

[中文](README.zh-CN.md)

`api/` is the Python 3.12 backend. One code base builds two long-running
processes — the HTTP **API** and the **execution kernel** — plus the one-shot
**migrate** job and the Compose-only **sandbox broker**. The processes share
PostgreSQL, not memory; PostgreSQL execution events are the only workflow
authority and Redis is a disposable wake-up channel.

Architecture background: [Architecture overview](../docs/architecture/overview.md),
[Execution kernel](../docs/architecture/execution-kernel.md).

![Backend layers](../docs/assets/diagrams/overview-backend-layers.png)

## Layout

| Path | Contents |
| --- | --- |
| `app/main.py` | `create_app()` FastAPI factory (API process) |
| `app/execution_kernel_main.py` | Kernel process: control plane, activity plane, heartbeat, metrics server |
| `app/execution_kernel_health.py` | `liveness` / `readiness` probe CLI for the kernel |
| `app/migrate.py` | Alembic `upgrade head` under an advisory lock, then Runtime Policy and execution-definition seeds |
| `app/seed_demo.py` | Idempotent Ops Patrol demo seed (`docker compose exec opencitadel-api python -m app.seed_demo`) |
| `app/eval_gate.py` | Offline evaluation gate CLI (see [`evaluation_gate/README.md`](evaluation_gate/README.md)) |
| `app/rebuild_execution_projection.py`, `app/rotate_db_signing_secret.py`, `app/migrate_storage.py` | Operator utilities |
| `app/domain/` | Pure models, execution commands/events/decisions, repository ABCs, ports |
| `app/application/` | Services, execution orchestration and Activities, evaluation, `ports/` |
| `app/infrastructure/` | SQLAlchemy models and repositories, execution stores, LLM/sandbox/tool adapters, storage, security |
| `app/interfaces/` | FastAPI endpoints, middleware, schemas, SSE |
| `app/composition/` | Manual typed DI: `ApiRuntime`, `KernelRuntime`, `TaskSupervisor`, UoW factory |
| `core/config.py` | `DeploymentSettings` (all environment variables) |
| `alembic/versions/` | One linear lineage, `0001greenfield_initial` … `0070delegated_usage_summary` |
| `scripts/` | CI database role provisioning (`prepare_ci_database.py`) and policy generators |
| `tests/` | `tests/app/{domain,application,infrastructure,interfaces,composition,contracts,alembic,integration,deploy}`, `tests/core` (settings), `tests/scripts` (capacity helpers) |
| `evaluation_gate/` | Versioned replay bundle and thresholds for `make eval-gate` |

Layer rules are enforced by import-linter contracts in `pyproject.toml`
(`uv run lint-imports`); see the overview for the full list.

## Process entry points

| Role | Script | Command |
| --- | --- | --- |
| API | `run.sh` | `uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --no-proxy-headers --timeout-graceful-shutdown ${OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS:-90}` |
| API (dev, auto-reload) | `dev.sh` | same with `--reload --timeout-graceful-shutdown 0` |
| Execution kernel | `execution-kernel.sh` | `python -m app.execution_kernel_main` |
| Migrate | `migrate.sh` | `python -m app.migrate` |
| Sandbox broker | — | `python -m app.infrastructure.external.sandbox.broker` |

The API refuses to start when the database is not at the Alembic head (except
`ENV=test`; in `development` an unreachable database only logs a warning), so
run migrate first.

## Running locally

The simplest path is the full stack from the repository root:

```bash
make quickstart        # generates .env with persistent secrets, builds and starts Compose
```

To run the backend on the host against your own PostgreSQL (pgvector) and Redis:

```bash
cd api
uv sync --all-groups               # dev + execution-kernel dependency groups
# export settings (see table below) or write them to api/.env
uv run ./migrate.sh                # needs POSTGRES_ADMIN_USER/PASSWORD = migration role
uv run ./dev.sh                    # API on :8000 with reload
uv run ./execution-kernel.sh       # in a second terminal
```

`DeploymentSettings` reads process environment variables and `api/.env`. The
root Compose `.env` is only passed to containers by Compose; Docker service
names such as `opencitadel-postgres` do not resolve on the host.

Database roles must exist before migrating. For a disposable database you can
reuse the CI script, which creates the migration, application and kernel roles:

```bash
POSTGRES_ADMIN_PASSWORD=... \
POSTGRES_MIGRATION_USER=opencitadel_migration_runtime POSTGRES_MIGRATION_PASSWORD=... \
POSTGRES_APP_USER=opencitadel_app POSTGRES_APP_PASSWORD=... \
POSTGRES_KERNEL_USER=opencitadel_execution_kernel_runtime POSTGRES_KERNEL_PASSWORD=... \
uv run python scripts/prepare_ci_database.py
```

The optional `k8s` extra (`kubernetes` SDK) is needed only for
`SANDBOX_DRIVER=kubernetes`; the `anchor` extra enables `EVIDENCE_ANCHOR=rfc3161`.

## Key environment variables

All fields live in `core/config.py`; Compose defaults are in
`docker-compose.yml`, optional overrides in
[`deploy/config/.env.reference`](../deploy/config/.env.reference).

| Variable | Default | Purpose |
| --- | --- | --- |
| `ENV` | `development` | `development`, `test` or `production` (production enables fail-closed checks) |
| `POSTGRES_HOST`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | `localhost`, `opencitadel`, `postgres`, `postgres` | Runtime connection (API role for the API, kernel role for the kernel) |
| `POSTGRES_ADMIN_USER`, `POSTGRES_ADMIN_PASSWORD` | `postgres`, empty | Role used by `app.migrate` |
| `SQLALCHEMY_DATABASE_URI`, `SQLALCHEMY_MIGRATION_DATABASE_URI` | derived | Explicit DSNs instead of the parts above |
| `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`, `REDIS_PASSWORD` | `localhost`… | Wake-up hints, caches, rate limiting |
| `STORAGE_PROVIDER` | `cos` (Compose: `minio`) | `minio` (`MINIO_*`) or `cos` (`COS_*`) |
| `JWT_SECRET`, `SESSION_SECRET`, `API_KEY_SECRET`, `AUDIT_SIGNING_KEY` | — | Token, session, API-key and audit-chain keys (Compose requires them) |
| `DATABASE_AUTHORIZATION_SIGNING_SECRET` | `SESSION_SECRET` | HMAC for the RLS authorization claims |
| `SECRETS_KEK`, `SECRETS_KEK_ID`, `SECRETS_PREVIOUS_KEKS` | — | Integration-credential KEK; required in production |
| `SANDBOX_DRIVER` | `auto` | `docker`, `kubernetes`, or auto-detect |
| `SANDBOX_BROKER_URL`, `SANDBOX_BROKER_TOKEN`, `SANDBOX_TOKEN_SEED` | — | Docker driver via the broker |
| `MCP_STDIO_IN_PROCESS` | `false` | Dev only: spawn stdio MCP servers in the kernel instead of mcp-runner containers |
| `FRONTEND_BASE_URL`, `CORS_ORIGINS`, `COOKIE_SECURE` | `http://localhost:8088`, empty, auto | Browser origin for links/OAuth, CORS, cookie flags |
| `EXECUTION_ACTIVITY_MAX_CONCURRENCY`, `EXECUTION_ACTIVITY_BATCH_SIZE`, `EXECUTION_IDLE_POLL_SECONDS` | `8`, `100`, `1.0` | Kernel throughput and idle cadence |
| `OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` | `90` | Drain window for both processes |
| `METRICS_TOKEN`, `EXECUTION_KERNEL_METRICS_PORT` | empty, `9108` | Bearer token for `/api/metrics` and the kernel metrics port |
| `OTEL_ENABLED`, `OTEL_EXPORTER_ENDPOINT`, `OTEL_CAPTURE_CONTENT` | `false`, empty, `none` | OpenTelemetry export |
| `LOG_LEVEL`, `LOG_FORMAT` | `INFO`, `text` | `LOG_FORMAT=json` for structured logs |

## HTTP surface

All application routes are under `/api` (`app/interfaces/endpoints/routes.py`);
`/openapi.json` is the authoritative route list.

| Prefix | Module |
| --- | --- |
| `/auth`, `/teams`, `/invitations`, `/service-keys` | Identity, workspaces, invitations, service API keys |
| `/sessions` | Sessions, chat (SSE), session list stream, recycle bin, files, shell, VNC WebSocket, resource bindings |
| `/execution-runs`, `/execution-artifacts`, `/execution-sources` | Execution workbench, events and event stream, effects, input requests |
| `/approval-batches`, `/approvals`, `/service/approval-batches` | Approval decisions, reviewer inbox, service-key decisions |
| `/execution-analysis`, `/execution-comparisons`, `/execution-analysis/exports` | Captured analysis, comparisons, exports |
| `/evaluation/*` | Datasets, configurations, recordings, environments, batches, summaries, reviews, archives |
| `/knowledge-bases`, `/memories`, `/skills`, `/files`, `/artifacts`, `/share` | Product resources |
| `/inference`, `/integrations`, `/capabilities`, `/runtime-policies` | Inference endpoints/models/bindings, MCP/A2A integrations, capability report, policy revisions |
| `/scheduled-jobs`, `/webhooks/{job_token}`, `/notifications`, `/patrol-packs`, `/patrol-runs` | Automation and its inbound webhook trigger, notifications (SSE), Ops Patrol |
| `/admin/*`, `/compliance` | Users, usage, audit, observability, execution definitions, KEK rotation, Cedar policy, compliance |
| `/health/live`, `/health/ready`, `/status`, `/metrics` | Probes, dependency diagnostic, Prometheus |
| `/api/a2a` + root `/.well-known` | Inbound A2A JSON-RPC (`X-Api-Key`) and discovery |

## Tests and checks

| Command (from `api/`) | What it checks |
| --- | --- |
| `uv run pytest -q --ignore=tests/app/integration/test_execution_visualization_closed_loop.py` | Full suite (`make test-api`); PostgreSQL/Redis suites skip when unavailable |
| `OPENCITADEL_REQUIRE_POSTGRES_TESTS=1 OPENCITADEL_REQUIRE_REDIS_TESTS=1 uv run pytest …` | Strict mode (`make test-api-strict`): missing services fail instead of skip |
| `uv run lint-imports` | Layer contracts |
| `make lint` (repo root) | `ruff check` + `ruff format --check` with `../ruff.toml` over all first-party Python |
| `make quality-check` (repo root) | Lint, import contracts, architecture contract tests, UI format/i18n/API/type/lint checks |
| `make eval-gate` (repo root) | Offline evaluation gate replay, `ENV=test` only |

CI splits the suite into six "API tests (shard i/6)" jobs. Each shard gets its
own PostgreSQL 16 (pgvector) and Redis 7, runs with `ENV=test`, provisions the
three roles with `scripts/prepare_ci_database.py`, applies `python -m app.migrate`
as the migration role, then runs `uv run pytest --shard i/6`. `tests/sharding.py`
partitions test files by the per-file timings in `tests/shard_durations.json`
(refresh it from a CI run when shards drift apart; unknown files get the median).
A separate "API lint and import boundaries" job runs `make lint`, `lint-imports`,
`test_architecture_debt.py` / `test_explicit_composition_boundaries.py` and the
backup tooling tests in `../scripts/tests`; "Evaluation gate" runs `app.eval_gate`
against a migrated database and also proves the gate blocks a failing rule.

Not part of CI: `test_execution_visualization_closed_loop.py` consumes artifacts
from the local full-stack acceptance run (`make acceptance-e2e`), and the scale
soaks in `tests/app/integration/test_long_session_context.py` and
`test_long_running_agent.py` (150/250 turns, 200 rounds) run only with
`OPENCITADEL_LONG_SOAK=1`.

## Container images

`Dockerfile` targets: `api` (`run.sh`), `execution-kernel` (adds the
`execution-kernel` dependency group: Playwright, MCP, document tooling) and
`sandbox-broker` (adds the Docker CLI). Build args `WITH_K8S` (default `1`) and
`WITH_ANCHOR` (default `1`) control the optional extras; Compose builds with
`WITH_K8S=0`. All targets run as uid 10001.

## Related documentation

- [Architecture overview](../docs/architecture/overview.md) · [Execution kernel](../docs/architecture/execution-kernel.md) · [Security](../docs/architecture/security.md)
- [Deployment](../docs/operations/deployment.md) · [Observability](../docs/operations/observability.md) · [UI module](../ui/README.md)
