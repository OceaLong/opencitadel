# 架构总览

[English](overview.md)

OpenCitadel 是一个可自托管的受治理 AI Agent 平台。用户在会话里与 Agent
对话、构建知识库、编排自动化任务、执行 Ops 巡检与修复、用数据集评测 Agent。
这些行为全部以带类型的 **Run** 运行在同一个以 PostgreSQL 为底座的事件溯源执行
内核里，因此审批、审计、预算、沙箱和故障恢复只实现一次，处处生效。

本文说明进程划分、一次对话请求的端到端链路、后端分层、进程如何装配对象图、
事务规则、健康模型、主要技术选型，以及 Compose 拓扑如何迁移到 Kubernetes。执行协议本身见
[执行内核](execution-kernel.zh-CN.md)。

## 运行时拓扑

![运行时拓扑](../assets/diagrams/overview-runtime-topology.png)

两个常驻 Python 进程共用一套代码（`api/app`），但从不共享内存状态：

- **API**（`opencitadel-api`）负责认证、受理带类型的命令、提供投影查询和 SSE，
  并为浏览器代理沙箱的 VNC / 文件 / Shell 流量。它从不执行 Agent 步骤。
- **执行内核**（`opencitadel-execution-kernel`）负责 Run 决策、追加事件、执行
  Activity（模型调用、工具、沙箱、MCP、A2A、知识入库）、触发定时器、投递
  outbox、运行投影器以及全部后台维护任务。

两者只通过 PostgreSQL 行协作。Redis 只承载唤醒提示和缓存；Redis 丢失只会增加
延迟，不会丢已受理的工作，因为内核始终轮询 PostgreSQL
（`api/app/execution_kernel_main.py` 的 `_wait_for_hint`）。

### Compose 服务

`docker-compose.yml` 定义了内置拓扑。没有 profile 的服务随 `docker compose up`
启动；带 profile 的服务只在启用对应 profile 时启动。

| 服务 | 镜像 / 命令 | Profile | 端口 | 作用 |
| --- | --- | --- | --- | --- |
| `opencitadel-nginx` | `nginx:alpine` | — | `${NGINX_PORT:-8088}`、`${NGINX_HTTPS_PORT:-443}` | 统一入口：`/api/` 转 api:8000，`/` 转 ui:3000（`deploy/nginx/templates/`） |
| `opencitadel-ui` | `ui/Dockerfile`，`node server.js` | — | 3000 | Next.js standalone 服务；`/healthz` |
| `opencitadel-api` | `api/Dockerfile` 的 `api` 目标，`run.sh` | — | 8000 | HTTP 进程（`ProcessRole.API`） |
| `opencitadel-execution-kernel` | `api/Dockerfile` 的 `execution-kernel` 目标，`python -m app.execution_kernel_main` | — | 9108（指标） | 内核进程（`ProcessRole.EXECUTION_KERNEL`） |
| `opencitadel-migrate` | `api/Dockerfile` 的 `api` 目标，`python -m app.migrate` | — | — | 一次性执行 Alembic 升级和种子数据，使用迁移数据库角色 |
| `opencitadel-sandbox-broker` | `api/Dockerfile` 的 `sandbox-broker` 目标，`python -m app.infrastructure.external.sandbox.broker` | — | 8090 | 唯一挂载 `/var/run/docker.sock` 的服务；以 token 鉴权的沙箱 / mcp-runner 容器生命周期 API |
| `opencitadel-sandbox-egress` | `ubuntu/squid` | — | 3128 | 沙箱和 mcp-runner 的出站代理。API（`EGRESS_POLICY_PUBLISHER=file`）把出站 include 写入共享卷 `squid-conf-d`，entrypoint 每 5 秒轮询并重载 Squid。空卷初始值由 `EGRESS_PROXY_MODE` 决定（默认 `denylist`） |
| `opencitadel-postgres` | `pgvector/pgvector:pg16` | — | 5432 | 权威状态与向量 |
| `opencitadel-redis` | `redis:7-alpine` | — | 6379 | 唤醒流、提示、缓存、限流存储 |
| `opencitadel-minio` | `minio/minio` | `local` | 9000 | S3 兼容对象存储（`STORAGE_PROVIDER=minio`） |
| `opencitadel-sandbox` | `sandbox/` 镜像 | `fixed-sandbox` | 8080 | 单个固定沙箱；常规情况下由 broker 按会话用该镜像创建容器 |
| `opencitadel-mcp-runner` | `mcp-runner/` 镜像 | `mcp-runner-image` | — | 只用于构建镜像；broker 为每个 stdio MCP 集成启动一个容器 |
| `opencitadel-ops-collector` | `ops-collector/` | `patrol` | 8090 | 只读的 Ops 巡检 MCP 服务 |
| `opencitadel-ops-actuator` | `ops-actuator/` | `actuator` | 8091 | 需审批的写操作 MCP 服务（重启 / 扩缩容 / 回滚） |
| `opencitadel-otel-collector` | `otel/opentelemetry-collector-contrib` | `observability` | 127.0.0.1:4317 | 本地 OTLP 接收端（`deploy/config/otel-collector.yaml`） |
| `ops-console` | `demo/ops-console` | `demo` | `${OPS_CONSOLE_PORT:-9099}` | 巡检教程用的演示目标 |
| `acceptance-inference` | `e2e/fixtures/inference-provider` | `acceptance` | 8080 | 验收运行用的确定性模型端点 |

网络划分即信任边界：`opencitadel-sandbox-network` 和
`opencitadel-mcp-runner-network` 都是 `internal: true`，唯一出口是挂在
`opencitadel-egress-network` 上的 Squid 代理。api 加入沙箱网络（代理 VNC / 文件 /
Shell）；execution-kernel 同时加入沙箱网络和 mcp-runner 网络。
`opencitadel-ops-network` 只有 api、execution-kernel 和两个 ops 服务加入。

数据库角色按进程隔离：API 用 `POSTGRES_USER`（默认 `opencitadel_app`），内核用
`POSTGRES_KERNEL_USER`（默认 `opencitadel_execution_kernel_runtime`），迁移用
`POSTGRES_MIGRATION_USER`（默认 `opencitadel_migration_runtime`）。Compose 在 API
容器内把迁移和内核凭据置空。运行时角色不拥有 schema。

## 进程角色

`api/app/runtime_role.py` 定义了封闭的 `ProcessRole`：`api`、`execution-kernel`、
`migrate`、`seed`、`sandbox-broker`。每个可执行入口只通过
`load_deployment_settings()` 加载一次 `DeploymentSettings`（`api/core/config.py`），
再显式向下传递；没有全局配置 getter，也没有 service locator。

| 角色 | 入口 | 装配根 | 运行时 bundle |
| --- | --- | --- | --- |
| api | `app.main:create_app --factory`（`api/run.sh`、`api/dev.sh`） | `app.composition.api.open_api_runtime` | `ApiRuntime` |
| execution-kernel | `app.execution_kernel_main`（`api/execution-kernel.sh`） | `app.composition.kernel.open_kernel_runtime` | `KernelRuntime` |
| migrate | `app.migrate`（`api/migrate.sh`） | — | — |
| seed | `app.seed_demo` | — | — |
| sandbox-broker | `app.infrastructure.external.sandbox.broker` | — | — |

### API 进程

`create_app()`（`api/app/main.py`）本身没有副作用。其 lifespan 依次：

1. 校验数据库处于 Alembic head（`ENV=test` 时跳过；`development` 下数据库不可达
   只记警告），并初始化 OpenTelemetry；
2. 进入 `open_api_runtime()`（`api/app/composition/api.py`）：打开进程资源
   （PostgreSQL、Redis、对象存储），构建共享服务，加载运行时策略，校验物理预算
   策略，加载或创建证据签名密钥（已配置时），发布当前出站策略，再把所有服务构建进
   冻结的 `ApiRuntime`，挂到 `app.state.runtime`；
3. 整个对象图构建完成后才标记就绪，随后初始化管理员账号；设置了 `SECRETS_KEK`
   时校验 KEK 与已登记的 id 一致。

中间件从外到内：请求日志与 HTTP 指标、`ApiCachePolicyMiddleware`（API 响应
no-store）、限流（生产环境 fail-closed）、`CsrfMiddleware`、
`AuthContextMiddleware`、Session、CORS。路由挂在 `/api`、`/api/a2a` 以及根路径的
A2A well-known 入口。`api/app/interfaces/service_dependencies.py` 中的 HTTP 依赖只从
`ApiRuntime` 取服务，从不构造基础设施。

API 监管两个辅助循环：`egress-policy-resync`（约每 5 分钟重新发布当前出站策略；
仅在配置了出站发布器时启动）和 `runtime-policy-hints`（经 Redis 监听运行时策略
变更；仅在启动时 Redis 可达时启动）。

### 执行内核进程

`run_kernel()` 打开 `KernelRuntime` 后启动两个关键任务：
`execution-kernel-heartbeat`（写存活标记并刷新指标）和 `execution-kernel`，后者
并发运行两个平面：

- **控制平面**：单循环依次跑 `projectors`、`inbox`、`decisions`、`timers`、
  `outbox` 五条 lane（每轮每条最多处理 `EXECUTION_ACTIVITY_BATCH_SIZE`，默认 100
  条），每条都包一个 OTEL span 和按 lane 的耗时直方图。某条 lane
  失败只记日志、按零工作量计；所有 lane 都空闲时，在 Redis 唤醒流上最多阻塞
  `EXECUTION_IDLE_POLL_SECONDS`（默认 1 秒），Redis 不可用时则休眠同样时长。
- **Activity 平面**：`serve_activities` 按 `EXECUTION_ACTIVITY_MAX_CONCURRENCY`
  （默认 8）领取持久化 Activity 任务；关停时给在途 handler
  `0.8 × OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` 的排水时间。忽略取消的 Activity
  会让进程以退出码 70 直接退出。

`open_kernel_runtime()`（`api/app/composition/kernel.py`）还注册以下受监管任务：
`execution-definition-capabilities`、`runtime-policy-hints`（仅 Redis 可达时）、
四条评测 lane（`evaluation-scheduler`、`-reconciler`、`-scoring`、`-cleanup`）、
`scheduler`（定时任务、资源版本 GC、巡检 / 回收站 / 执行队列保留期）、维护循环（`execution-definitions`、
`execution-export`、`execution-export-cleanup`、`comparison-artifact-diff`、
`notification-delivery`、`patrol-recheck`、`execution-recovery`、
`execution-effects`、`artifact-provenance`、`execution-usage`、
`execution-object-retention`、`execution-view-cache`），以及未配置固定
`SANDBOX_ADDRESS` 时的 `sandbox-pool` 和 `sandbox-maintenance`。就绪前，内核会
校验决策侧声明的每种 activity 类型都已注册 handler、按注册表校验执行定义，并先
发布一次定义能力（已发布的产物不一致则启动失败）。

内核指标在 `EXECUTION_KERNEL_METRICS_PORT`（默认 9108）暴露：设置了
`METRICS_TOKEN` 时要求 `Authorization: Bearer`；未设置时只绑定 `127.0.0.1`。

### TaskSupervisor

`api/app/composition/tasks.py` 托管两个进程的全部后台协程。任务分为 `CRITICAL`
（不重启，失败即触发进程关停）和 `AUXILIARY`（按 `RestartPolicy` 重启：初始
0.25 秒、×2 退避、上限 5 秒、10% 抖动）。关停顺序固定：撤销就绪 → 设置停止事件
→ 在 `OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS`（默认 90）内排水 → 关闭进程持有的
资源。Compose 给 api 和 execution-kernel 配了
`${OPENCITADEL_STOP_GRACE_PERIOD:-120s}` 的 `stop_grace_period`，保证排水能完成。

## 核心链路

![核心链路](../assets/diagrams/overview-core-request-path.png)

以一次 `agent`/`ask` Run 的对话为例，从浏览器发消息到流式回复。API 与内核互不
调用，只通过 PostgreSQL 行和 Redis stream `execution:wakeup` 交汇。

**API：受理（`opencitadel-api`）**

1. `useSessionStreams`（`ui/src/hooks/use-session-streams.ts`）调用
   `sessionApi.chat`（`ui/src/lib/api/session.ts`），经 `createSSEStream`
   （`ui/src/lib/api/fetch.ts`）发起 `POST /api/sessions/{session_id}/chat`。
2. 路由 `chat`（`api/app/interfaces/endpoints/session_routes.py`）校验会话后
   返回由 `AgentService.chat`（`api/app/application/services/agent_service.py`）
   驱动的 `EventSourceResponse`。
3. `AgentService.chat` 在一个 UoW 内锁住 `sessions` 行并调用
   `RunAdmissionService.admit`（`api/app/application/execution/admission.py`）：
   钉住执行定义和运行时策略快照，把私有输入写入对象存储
   （`execution/inputs/{run_id}/…`），签发 Run grant，再经
   `CommandIngress.submit`（`api/app/application/execution/command_ingress.py`）
   把 `CreateRun` 写入 `uow.execution_commands`（`PostgresInbox`，
   `api/app/infrastructure/execution/postgres_inbox.py`），即
   `execution_command_inbox` 的一行。会话记下 `active_execution_run_id` 后 UoW
   提交。run id 由请求幂等键派生。

**内核：决策与执行（`opencitadel-execution-kernel`）**

4. `inbox` lane（`InboxWorker.run_once`，
   `api/app/application/execution/inbox_worker.py`，数据源 `PostgresInboxSource`）
   在下一次轮询时加载待处理命令，最多延迟 `EXECUTION_IDLE_POLL_SECONDS`；API
   写入新命令时不发唤醒提示。
5. `SqlAlchemyExecutionOrchestrator.handle`
   （`api/app/infrastructure/execution/sqlalchemy_orchestrator.py`）认领 inbox
   行，用 `VerifiedAggregateLoader` 重放事件流（`execution_snapshots` 快照 +
   `RunAggregate.evolve`），调用 `RunAggregate.decide`
   （`api/app/domain/execution/run.py`），把事件追加到 `execution_events`
   （`PostgresEventStore`，乐观版本校验），并在同一事务内为每个事件写一行
   `execution_outbox`（destination `execution.events`），写入需要的
   `execution_activity_tasks`、`execution_scheduled_commands` 行，每 50 个事件及
   终态时存快照。
6. `projectors` lane（`PostgresFormalProjector`，
   `api/app/infrastructure/execution/postgres_formal_projector.py`）按 owner
   scope 把新事件折叠进 `execution_run_projection`（Run 处于 queued/running 时
   设置 `decision_due_at`）、`execution_activity_projection`、
   `execution_approval_projection`、`execution_public_events` 以及 `sessions`
   状态。
7. `decisions` lane（`DecisionWorker`，
   `api/app/application/execution/decision_worker.py`）加载已就绪的 Run
   （`PostgresRunDecisionSource`），向钉住的 family 规划器（`next_command`，
   `api/app/application/execution/decisions/`，如 `agent_v3.py`）要下一条命令：
   `StartRun`、`RequestActivity`（`model.call`、`tool.call` 等）、
   `RequestApproval`/`WaitRun` 或 `CompleteRun`。`RunService.submit` 直接交给
   编排器（第 5 步），编排器同样把它记入 inbox。
8. Activity 平面（`ActivityWorker.serve`，
   `api/app/application/execution/activity_worker.py`）认领
   `execution_activity_tasks` 行（`PostgresActivityStore`，`SKIP LOCKED`，租约 +
   心跳），提交 `MarkActivityCallStarted` 后执行已注册的 handler：
   - `ModelCallActivityHandler`
     （`api/app/application/execution/activities/model_call.py`）调用绑定的模型
     （`invoke` / `stream_invoke`）；流式文本经 `PostgresActivityProgressSink`
     直接写入 `execution_public_events`。模型提出的工具调用经规范化、凭据扫描后
     逐条冻结 Cedar 裁决（`freeze_calls`，`invocation_contracts.py` →
     `PolicyEvaluationService`）。
   - `ToolCallActivityHandler`（`activities/tool_call.py`）复核冻结的裁决，再经
     `EffectService.invoke`（带日志的副作用）或工具目录（沙箱、MCP、A2A、知识库）
     发出调用。
9. worker 把结果作为 `CompleteActivity`、`FailActivity` 或
   `MarkActivityOutcomeUnknown` 经 `RunService.submit` 提交（回到第 5 步，由租约
   凭证 fencing）。新事件重新武装 Run，规划器继续推进。
10. **治理与审批。** 裁决要求审批的调用，由规划器（`approval_gate`，
    `decisions/tool_intent.py`）发出 `RequestApproval`（批量时为
    `DeclareRoundBatch`），Run 进入等待。投影器写一行 `approval.notice` outbox，
    由 `outbox` lane 投递为站内通知；对话流在阻塞型 `approval` 事件处结束。审批人
    调用 `POST /api/approval-batches/{approval_id}/commands/decide`
    （`approval_routes.py`）→ `AgentService.decide_approval`，后者把
    `DecideApproval` 写入 `execution_command_inbox`，并在同一事务写一行
    `execution_approval_audit_outbox`；回到第 4 步。审批超时由 `timers` lane 从
    `execution_scheduled_commands` 触发。
11. 规划器返回 `CompleteRun` 后追加 `RunCompleted`；投影器清空会话的
    `active_execution_run_id` 并发布终态公开事件。

**回到浏览器**

12. `outbox` lane（`OutboxDispatcher`，
    `api/app/application/execution/outbox_dispatcher.py`）认领
    `execution.events` 行，向 `execution:wakeup` `XADD` 一条提示
    （`RedisWakeupAdapter`，`api/app/infrastructure/adapters/redis_capabilities.py`）。
    内核副本通过消费组 `execution-kernel` 读取；每个 SSE 请求用普通 `XREAD` 读取。
13. `AgentService.chat` 每收到提示就经公开投影（`list_events`）重查
    `execution_public_events`（最快 0.2 秒一次；兜底每 30 秒轮询），把每个事件
    作为一帧 SSE 下发（`id` 为游标，`event` 为公开类型）。遇到 `done`/`error`、
    阻塞型审批、`waiting`/`cancelled`/`failed` 会话状态，或空闲 120 秒即结束。
    UI 可带上最后的游标（`event_id`）续接，或分页调用
    `GET /api/sessions/{session_id}/events`。

## 后端分层

![后端分层](../assets/diagrams/overview-backend-layers.png)

| 包 | 内容 |
| --- | --- |
| `app/domain` | 纯模型、`execution/`（命令、事件、`RunAggregate` 的 decide/evolve、Run family、存储端口）、运行时策略与 Cedar 类型、仓储抽象基类和外部端口（`IUnitOfWork`、`SandboxFactoryPort`） |
| `app/application` | 服务、执行 worker（`execution/inbox_worker.py`、`decision_worker.py`、`activity_worker.py`、`outbox_dispatcher.py`）、family 规划器（`execution/decisions/`）与 Activity（`execution/activities/`）、评测、安全上下文，以及由基础设施实现的 `ports/` 协议 |
| `app/infrastructure` | SQLAlchemy 模型与 `db_*` 仓储、PostgreSQL 执行存储与投影器、LLM / 沙箱 / 工具适配器、存储、安全、迁移辅助 |
| `app/interfaces` | FastAPI 端点、中间件、schema、SSE 流、认证依赖 |
| `app/composition` | 手写的带类型依赖注入：装配根 `api.py`、`kernel.py`、`kernel_runtime.py`、`resources.py`、`shared.py`、`uow.py`、`tasks.py`、`types.py`，以及按功能拆分的构建器（`evaluation.py`、`execution_*.py`、`effects.py`、`integration_secrets.py` 等） |
| `api/core` | `config.py`（`DeploymentSettings`）和 `otel.py`（`app/observability/otel.py` 只是转导出层） |

依赖方向由 `api/pyproject.toml` 里的 import-linter 契约强制（`uv run lint-imports`）：

| 契约 | 规则 |
| --- | --- |
| domain must not import application | 禁止 |
| domain must not import infrastructure | 禁止 |
| application must not import interfaces | 禁止 |
| application must not import infrastructure | 禁止 |
| interfaces must not import infrastructure | 禁止（间接导入也算） |
| execution domain is isolated from upper layers | `app.domain.execution.**` 不得导入 application、infrastructure、interfaces |
| infrastructure must not import composition or process modules | 禁止导入 `app.composition`、`app.execution_kernel`、`app.execution_kernel_main`、`app.observability` |
| integration secrets resolve only in the credential proxy and runner startup | `integration_secret_resolver` 只允许 `app.composition` 和 `credential_proxy` 导入 |

`exclude_type_checking_imports = true` 使 `app/composition/types.py` 可以用具体的
基础设施类型标注运行时 bundle，而不产生运行时依赖。

## 工作单元与提交后语义

`create_uow_factory()`（`api/app/composition/uow.py`）构造 `DBUnitOfWork`
（`api/app/infrastructure/repositories/db_uow.py`）：

- **显式提交。** 写操作必须调用 `await uow.commit()`。以 `ACTIVE` 状态离开
  `async with` 一律回滚，正常 return 也不例外。仓储从不提交。状态流转为
  `NEW → ACTIVE → COMMITTED | ROLLED_BACK → CLOSED`；状态不对时调用会抛
  `UnitOfWorkStateError`。
- **授权绑定。** 进入时用 `set_config(..., true)` 把调用方的
  `AuthorizationContext` 绑定到事务：`app.auth_mode`、`app.user_id`、
  `app.team_id`、`app.is_admin`、`app.is_auditor`、`app.system_actor`、
  `app.request_id`，以及用 `DATABASE_AUTHORIZATION_SIGNING_SECRET`（未设置时回落到
  `SESSION_SECRET`）计算的 HMAC `app.auth_signature`。强制 RLS 策略会校验签名，
  运行时角色无法通过自行设置 GUC 冒充其他作用域。
- **禁止嵌套写。** 同一任务里开第二个写 UoW 会在取连接之前抛
  `NestedUnitOfWorkError`。
- **清理有界。** 回滚和关闭必须在 10 秒内完成，否则抛
  `UnitOfWorkCleanupTimeout`。
- **提交后副作用。** PostgreSQL 之外的动作只在 `commit()` 返回后发生：Redis
  提示（例如 `SessionService` 提交后发布会话列表提示，失败只记日志）、运行时策略
  提示与出站白名单发布、`EffectReconciler.after_commit` 钩子，以及用量与评分观测
  的 SQLAlchemy `after_commit` 监听器。提示失败最多推迟 UI 刷新，不会改变已提交
  状态。执行命令和审批审计条目则通过 `uow.execution_commands` /
  `uow.approval_audit` 与引发它们的业务变更写在同一事务内。

## 健康端点

| 进程 | 存活 | 就绪 |
| --- | --- | --- |
| API | `GET /api/health/live`：事件循环可服务即返回 `{"status":"live"}` | `GET /api/health/ready`：仅当 `ApiRuntime.readiness.ready` 时 200，否则 503；`Cache-Control: no-store` |
| 执行内核 | `python -m app.execution_kernel_health liveness`：心跳标记（`EXECUTION_KERNEL_HEALTH_FILE`，默认 `/tmp/opencitadel-execution-kernel.health`）存在、PID 存活、时间差 ≤ `EXECUTION_KERNEL_HEALTH_MAX_AGE_SECONDS`（默认 30 秒） | `... readiness`：存活 + 运行时策略已加载 + 以预期内核角色连上数据库、执行表存在、inbox/events 具备 `SELECT,INSERT` 且 `execution_events` 不可 `UPDATE`/`DELETE` |
| Sandbox broker | `GET :8090/healthz` | 同左 |
| UI | `GET :3000/healthz` | 同左 |

`GET /api/status` 是依赖诊断（PostgreSQL、Redis 等），出错时 HTTP 仍为 200，
响应体 `code` 为 503；它不是生命周期探针。`GET /api/metrics` 在未设置 `METRICS_TOKEN` 时返回 404，bearer token 不匹配
返回 401。

## 关键技术选型

| 选型 | 位置 | 理由 |
| --- | --- | --- |
| PostgreSQL 是唯一工作流权威 | `execution_command_inbox`、`execution_events`、`execution_activity_tasks`、`execution_scheduled_commands`、`execution_outbox`、`execution_snapshots`、各投影表 | 命令、事件、定时器、outbox、投影共用一个持久化存储，自托管运维面小，进程崩溃、重复投递、Redis 丢失都成为常规恢复路径 |
| 六个封闭的 Run family | `api/app/domain/execution/family.py`：`agent`、`ask`、`kb_ingest`、`automation`、`patrol`、`remediation` | 所有功能复用同一套生命周期、审批、审计协议；评测的被测与评审都是 `agent`/`ask` Run |
| 强制 RLS + 签名声明 + 角色分离 | 迁移脚本、`api/app/infrastructure/security/db_authorization.py` | 应用层漏写过滤条件时租户隔离依然成立 |
| Redis 只做传输 | `RedisWakeupAdapter`、运行时策略提示、会话列表流、限流存储 | 降低延迟但不承载状态；启动时容忍 Redis 不可用（`RedisConnectivity`） |
| pgvector 与业务同库 | `pgvector/pgvector:pg16` | 知识库与记忆向量和元数据共享事务与 RLS |
| 对象存储（MinIO 或 COS） | `STORAGE_PROVIDER=minio|cos`、`api/app/infrastructure/storage/` | 交付物、附件、大体积 Activity 载荷和证据不进数据库行，行里只存引用和摘要 |
| Cedar 策略 | `cedarpy`、`api/app/domain/runtime_policy/cedar.py` | 声明式、可模拟的运行时策略 |
| 带版本的密钥信封 | `api/app/infrastructure/security/api_key_cipher.py`（`v2` Fernet）、`kek_cipher.py`（`SECRETS_KEK`） | 支持带旧密钥环的轮换；集成凭据只在发送时解析 |
| Docker / Kubernetes 双沙箱驱动 | `SANDBOX_DRIVER=auto|docker|kubernetes`（`driver_resolve.py`：存在 `KUBERNETES_SERVICE_HOST` 时 `auto` 选 kubernetes） | 本地与集群工具面一致；只有 broker 接触 Docker socket |
| 经 Squid 代理出站 | `deploy/squid/`、`opencitadel-sandbox-egress`、Operations Policy `egress_proxy.mode`（默认 `denylist`：拒绝私网、链路本地和元数据地址；`allowlist`：只放行 `source_access.url_allowlist` 中的主机） | 沙箱与 MCP runner 没有直连公网的路由 |
| FastAPI + Pydantic 2 + SQLAlchemy 2 async | `api/pyproject.toml` | 端到端类型化契约；UI 从 OpenAPI schema 生成类型 |
| Next.js 16 / React 19 standalone | `ui/` | 统一的服务端渲染外壳 + next-intl；见 [前端](frontend.zh-CN.md) |
| OpenTelemetry + Prometheus | `api/core/otel.py`、`/api/metrics`、内核 :9108 | 按 lane 的 span 与直方图；导出需显式开启（`OTEL_ENABLED`） |

## 从 Compose 演进到 Kubernetes

Helm chart `deploy/helm/opencitadel` 保持同样的进程拆分和按信任域划分的凭据，
变化的只是外围基础设施。

| Compose | Kubernetes（Helm） |
| --- | --- |
| `opencitadel-api` | api `Deployment` + `Service`、`HorizontalPodAutoscaler`（2–10，CPU 70%）、可选 `PodDisruptionBudget` |
| `opencitadel-migrate` | api Pod 的 `migrate` init 容器（`migrate.enabled`），使用迁移 Secret |
| `opencitadel-execution-kernel` | `Deployment` + 指标 `Service`、HPA（2–20，CPU 75%）、可选 PDB、`NetworkPolicy` |
| `opencitadel-ui` | `Deployment` + `Service`（`ui.enabled`） |
| `opencitadel-nginx` | `Ingress`（`ingress.enabled`）：`/api` → api，`/` → ui |
| `opencitadel-sandbox-broker` | 不部署。`SANDBOX_DRIVER=kubernetes`，由内核凭 RBAC（`rbac-execution-kernel.yaml`、`rbac-mcp-runner.yaml`）直接创建沙箱和 mcp-runner Pod，可选 `RuntimeClass` |
| `opencitadel-sandbox-egress` | 出站代理 `Deployment` + `Service` + `ConfigMap`；API 可托管白名单 ConfigMap（`rbac-api.yaml`） |
| postgres / redis / minio | chart 内置 `StatefulSet`（`postgresql.enabled`、`redis.enabled`、`minio.enabled`）；关闭后改用托管服务。可选 PostgreSQL 备份 `CronJob`（`backup.enabled`） |
| ops-collector / ops-actuator | `Deployment`（`opsCollector.enabled`、`opsActuator.enabled`）或 `deploy/kustomize/` |
| 网络 | 各组件 `NetworkPolicy`（`networkPolicy.enabled`）、`ResourceQuota` |
| otel-collector | 用 `observability.otel.*` 指向你的 collector；`ServiceMonitor`、`PrometheusRule`、Grafana 面板在 `monitoring` 下按需开启 |

由架构推出的扩缩容原则：

- API 副本无状态，按 CPU / 延迟扩容。
- 内核副本通过数据库 fencing 竞争持久化工作，加副本是安全的。扩容依据应是最老
  待处理命令 / Activity 的等待时长、投影延迟和沙箱容量，而不只是 CPU。
- Redis 随时可丢；PostgreSQL 需要备份以及连接与锁监控。

取值说明见 [部署](../operations/deployment.zh-CN.md) 和
[Helm chart README](../../deploy/helm/opencitadel/README.zh-CN.md)。

## 相关文档

- [执行内核](execution-kernel.zh-CN.md) · [Agent 能力](agent-capabilities.zh-CN.md) · [治理](governance.zh-CN.md) · [安全](security.zh-CN.md)
- [推理](inference.zh-CN.md) · [知识库](knowledge-base.zh-CN.md) · [自动化与交付物](automation-artifacts.zh-CN.md) · [Ops 巡检](ops-patrol.zh-CN.md)
- [执行分析](execution-analysis.zh-CN.md) · [评测](evaluation.zh-CN.md) · [前端](frontend.zh-CN.md)
- [可观测性](../operations/observability.zh-CN.md) · [API 模块](../../api/README.zh-CN.md)
