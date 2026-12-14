# OpenCitadel API 与执行内核

[English](README.md)

`api/` 是 Python 3.12 后端。同一套代码构建两个常驻进程（HTTP **API** 和**执行内核**），
外加一次性的 **migrate** 任务和只在 Compose 中使用的 **sandbox broker**。进程之间
共享 PostgreSQL 而不共享内存；PostgreSQL 执行事件是唯一的工作流权威，Redis 只是
可丢弃的唤醒通道。

架构背景见 [架构总览](../docs/architecture/overview.zh-CN.md)、
[执行内核](../docs/architecture/execution-kernel.zh-CN.md)。

![后端分层](../docs/assets/diagrams/overview-backend-layers.png)

## 目录结构

| 路径 | 内容 |
| --- | --- |
| `app/main.py` | `create_app()` FastAPI 工厂（API 进程） |
| `app/execution_kernel_main.py` | 内核进程：控制平面、Activity 平面、心跳、指标服务 |
| `app/execution_kernel_health.py` | 内核的 `liveness` / `readiness` 探针 CLI |
| `app/migrate.py` | 在 advisory lock 下执行 Alembic `upgrade head`，再写 Runtime Policy 与执行定义种子 |
| `app/seed_demo.py` | 幂等的 Ops 巡检演示数据种子（`docker compose exec opencitadel-api python -m app.seed_demo`） |
| `app/eval_gate.py` | 离线评测门禁 CLI（见 [`evaluation_gate/README.md`](evaluation_gate/README.md)） |
| `app/rebuild_execution_projection.py`、`app/rotate_db_signing_secret.py`、`app/migrate_storage.py` | 运维工具 |
| `app/domain/` | 纯模型、执行命令 / 事件 / 决策、仓储抽象基类、端口 |
| `app/application/` | 服务、执行编排与 Activity、评测、`ports/` |
| `app/infrastructure/` | SQLAlchemy 模型与仓储、执行存储、LLM / 沙箱 / 工具适配器、存储、安全 |
| `app/interfaces/` | FastAPI 端点、中间件、schema、SSE |
| `app/composition/` | 手写的带类型 DI：`ApiRuntime`、`KernelRuntime`、`TaskSupervisor`、UoW 工厂 |
| `core/config.py` | `DeploymentSettings`（全部环境变量） |
| `alembic/versions/` | 单条线性迁移链，`0001greenfield_initial` … `0070delegated_usage_summary` |
| `scripts/` | CI 数据库角色准备（`prepare_ci_database.py`）和策略生成脚本 |
| `tests/` | `tests/app/{domain,application,infrastructure,interfaces,composition,contracts,alembic,integration,deploy}`、`tests/core`（配置）、`tests/scripts`（容量辅助） |
| `evaluation_gate/` | `make eval-gate` 用的带版本回放 bundle 与阈值 |

分层规则由 `pyproject.toml` 中的 import-linter 契约强制（`uv run lint-imports`），
完整列表见架构总览。

## 进程入口

| 角色 | 脚本 | 命令 |
| --- | --- | --- |
| API | `run.sh` | `uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --no-proxy-headers --timeout-graceful-shutdown ${OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS:-90}` |
| API（开发，自动重载） | `dev.sh` | 同上，改为 `--reload --timeout-graceful-shutdown 0` |
| 执行内核 | `execution-kernel.sh` | `python -m app.execution_kernel_main` |
| 迁移 | `migrate.sh` | `python -m app.migrate` |
| Sandbox broker | — | `python -m app.infrastructure.external.sandbox.broker` |

数据库不在 Alembic head 时 API 拒绝启动（`ENV=test` 除外；`development` 下数据库
不可达只记警告），所以要先跑迁移。

## 本地运行

最简单的方式是在仓库根目录启动整套服务：

```bash
make quickstart        # 生成带持久密钥的 .env，构建并启动 Compose
```

如果要在宿主机上连自己的 PostgreSQL（pgvector）和 Redis 运行后端：

```bash
cd api
uv sync --all-groups               # 包含 dev 和 execution-kernel 依赖组
# 导出下表中的配置，或写入 api/.env
uv run ./migrate.sh                # 需要 POSTGRES_ADMIN_USER/PASSWORD 指向迁移角色
uv run ./dev.sh                    # API 监听 :8000，自动重载
uv run ./execution-kernel.sh       # 另开一个终端
```

`DeploymentSettings` 读取进程环境变量和 `api/.env`。根目录的 Compose `.env` 只由
Compose 传给容器；`opencitadel-postgres` 这类 Docker 服务名在宿主机上无法解析。

迁移前数据库角色必须存在。对一次性数据库，可以复用 CI 脚本创建迁移、应用和内核
三个角色：

```bash
POSTGRES_ADMIN_PASSWORD=... \
POSTGRES_MIGRATION_USER=opencitadel_migration_runtime POSTGRES_MIGRATION_PASSWORD=... \
POSTGRES_APP_USER=opencitadel_app POSTGRES_APP_PASSWORD=... \
POSTGRES_KERNEL_USER=opencitadel_execution_kernel_runtime POSTGRES_KERNEL_PASSWORD=... \
uv run python scripts/prepare_ci_database.py
```

可选 extra `k8s`（`kubernetes` SDK）只在 `SANDBOX_DRIVER=kubernetes` 时需要；
extra `anchor` 用于 `EVIDENCE_ANCHOR=rfc3161`。

## 关键环境变量

所有字段定义在 `core/config.py`；Compose 默认值在 `docker-compose.yml`，可选覆盖项
集中在 [`deploy/config/.env.reference`](../deploy/config/.env.reference)。

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `ENV` | `development` | `development`、`test` 或 `production`（生产环境启用 fail-closed 校验） |
| `POSTGRES_HOST`、`POSTGRES_DB`、`POSTGRES_USER`、`POSTGRES_PASSWORD` | `localhost`、`opencitadel`、`postgres`、`postgres` | 运行时连接（API 用应用角色，内核用内核角色） |
| `POSTGRES_ADMIN_USER`、`POSTGRES_ADMIN_PASSWORD` | `postgres`、空 | `app.migrate` 使用的角色 |
| `SQLALCHEMY_DATABASE_URI`、`SQLALCHEMY_MIGRATION_DATABASE_URI` | 由上述字段推导 | 显式 DSN，替代上面的分项配置 |
| `REDIS_HOST`、`REDIS_PORT`、`REDIS_DB`、`REDIS_PASSWORD` | `localhost` 等 | 唤醒提示、缓存、限流 |
| `STORAGE_PROVIDER` | `cos`（Compose 为 `minio`） | `minio`（`MINIO_*`）或 `cos`（`COS_*`） |
| `JWT_SECRET`、`SESSION_SECRET`、`API_KEY_SECRET`、`AUDIT_SIGNING_KEY` | — | token、session、API key 与审计链密钥（Compose 中必填） |
| `DATABASE_AUTHORIZATION_SIGNING_SECRET` | `SESSION_SECRET` | RLS 授权声明的 HMAC 密钥 |
| `SECRETS_KEK`、`SECRETS_KEK_ID`、`SECRETS_PREVIOUS_KEKS` | — | 集成凭据 KEK；生产环境必填 |
| `SANDBOX_DRIVER` | `auto` | `docker`、`kubernetes` 或自动探测 |
| `SANDBOX_BROKER_URL`、`SANDBOX_BROKER_TOKEN`、`SANDBOX_TOKEN_SEED` | — | Docker 驱动经 broker 访问 |
| `MCP_STDIO_IN_PROCESS` | `false` | 仅开发用：stdio MCP 服务在内核进程内启动，而不是 mcp-runner 容器 |
| `FRONTEND_BASE_URL`、`CORS_ORIGINS`、`COOKIE_SECURE` | `http://localhost:8088`、空、自动 | 链接 / OAuth 回跳的浏览器源、CORS、cookie 标志 |
| `EXECUTION_ACTIVITY_MAX_CONCURRENCY`、`EXECUTION_ACTIVITY_BATCH_SIZE`、`EXECUTION_IDLE_POLL_SECONDS` | `8`、`100`、`1.0` | 内核吞吐与空闲节奏 |
| `OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` | `90` | 两个进程的排水窗口 |
| `METRICS_TOKEN`、`EXECUTION_KERNEL_METRICS_PORT` | 空、`9108` | `/api/metrics` 与内核指标端口的 Bearer token |
| `OTEL_ENABLED`、`OTEL_EXPORTER_ENDPOINT`、`OTEL_CAPTURE_CONTENT` | `false`、空、`none` | OpenTelemetry 导出 |
| `LOG_LEVEL`、`LOG_FORMAT` | `INFO`、`text` | `LOG_FORMAT=json` 输出结构化日志 |

## HTTP 接口面

所有应用路由都在 `/api` 下（`app/interfaces/endpoints/routes.py`）；以
`/openapi.json` 为权威路由清单。

| 前缀 | 模块 |
| --- | --- |
| `/auth`、`/teams`、`/invitations`、`/service-keys` | 身份、工作区、邀请、服务 API key |
| `/sessions` | 会话、对话（SSE）、会话列表流、回收站、文件、Shell、VNC WebSocket、资源绑定 |
| `/execution-runs`、`/execution-artifacts`、`/execution-sources` | 执行工作台、事件与事件流、外部效果、输入请求 |
| `/approval-batches`、`/approvals`、`/service/approval-batches` | 审批决策、审批收件箱、服务密钥审批 |
| `/execution-analysis`、`/execution-comparisons`、`/execution-analysis/exports` | 捕获式分析、对比、导出 |
| `/evaluation/*` | 数据集、配置、录制、环境、批次、汇总、复核、归档 |
| `/knowledge-bases`、`/memories`、`/skills`、`/files`、`/artifacts`、`/share` | 产品资源 |
| `/inference`、`/integrations`、`/capabilities`、`/runtime-policies` | 推理端点 / 模型 / 绑定、MCP/A2A 集成、能力报告、策略修订 |
| `/scheduled-jobs`、`/webhooks/{job_token}`、`/notifications`、`/patrol-packs`、`/patrol-runs` | 自动化及其入站 webhook 触发、通知（SSE）、Ops 巡检 |
| `/admin/*`、`/compliance` | 用户、用量、审计、可观测性、执行定义、KEK 轮换、Cedar 策略、合规 |
| `/health/live`、`/health/ready`、`/status`、`/metrics` | 探针、依赖诊断、Prometheus |
| `/api/a2a` + 根路径 `/.well-known` | 入站 A2A JSON-RPC（`X-Api-Key`）与发现 |

## 测试与检查

| 命令（在 `api/` 下） | 检查内容 |
| --- | --- |
| `uv run pytest -q --ignore=tests/app/integration/test_execution_visualization_closed_loop.py` | 全量测试（`make test-api`）；PostgreSQL/Redis 不可用时相关用例跳过 |
| `OPENCITADEL_REQUIRE_POSTGRES_TESTS=1 OPENCITADEL_REQUIRE_REDIS_TESTS=1 uv run pytest …` | 严格模式（`make test-api-strict`）：依赖缺失直接失败而不是跳过 |
| `uv run lint-imports` | 分层契约 |
| `make lint`（仓库根） | 用 `../ruff.toml` 对全部一方 Python 代码跑 `ruff check` + `ruff format --check` |
| `make quality-check`（仓库根） | lint、导入契约、架构契约测试、UI 格式 / i18n / API / 类型 / lint 检查 |
| `make eval-gate`（仓库根） | 离线评测门禁回放，仅限 `ENV=test` |

CI 把测试拆成 6 个 "API tests (shard i/6)" job。每个分片各自带 PostgreSQL 16
（pgvector）和 Redis 7，以 `ENV=test` 运行：先用 `scripts/prepare_ci_database.py`
创建三个角色，再以迁移角色执行 `python -m app.migrate`，然后跑
`uv run pytest --shard i/6`。`tests/sharding.py` 按 `tests/shard_durations.json`
里的单文件耗时分配测试文件（分片耗时偏差变大时用一次 CI 运行刷新该文件；未记录的文件按中位数计）。
另有 "API lint and import boundaries" job 负责 `make lint`、`lint-imports`、
`test_architecture_debt.py` / `test_explicit_composition_boundaries.py` 和 `../scripts/tests`
下的备份工具测试；"Evaluation gate" job 在迁移好的数据库上跑 `app.eval_gate`，并验证规则不达标时门禁确实拦截。

不在 CI 中运行：`test_execution_visualization_closed_loop.py` 依赖本地全栈验收
（`make acceptance-e2e`）产出的工件；`tests/app/integration/test_long_session_context.py`
与 `test_long_running_agent.py` 中的规模浸泡用例（150/250 轮会话、200 轮工具）只在
`OPENCITADEL_LONG_SOAK=1` 时运行。

## 容器镜像

`Dockerfile` 的构建目标：`api`（`run.sh`）、`execution-kernel`（额外安装
`execution-kernel` 依赖组：Playwright、MCP、文档处理工具）和 `sandbox-broker`
（额外带 Docker CLI）。构建参数 `WITH_K8S`（默认 `1`）和 `WITH_ANCHOR`（默认 `1`）
控制可选 extra；Compose 构建时传 `WITH_K8S=0`。所有目标都以 uid 10001 运行。

## 相关文档

- [架构总览](../docs/architecture/overview.zh-CN.md) · [执行内核](../docs/architecture/execution-kernel.zh-CN.md) · [安全](../docs/architecture/security.zh-CN.md)
- [部署](../docs/operations/deployment.zh-CN.md) · [可观测性](../docs/operations/observability.zh-CN.md) · [UI 模块](../ui/README.zh-CN.md)
