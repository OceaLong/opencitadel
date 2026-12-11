# 架构总览

[English](overview.md)

OpenCitadel 是一个可自托管的受治理 AI Agent 平台。用户在会话里与 Agent
对话、构建知识库、编排自动化任务、执行 Ops 巡检与修复、用数据集评测 Agent。
这些行为全部以带类型的 **Run** 运行在同一个以 PostgreSQL 为底座的事件溯源执行
内核里，因此审批、审计、预算、沙箱和故障恢复只实现一次，处处生效。

本文说明进程划分、后端分层、进程如何装配对象图、事务规则、健康模型、主要技术
选型，以及 Compose 拓扑如何迁移到 Kubernetes。执行协议本身见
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
| `opencitadel-nginx` | `nginx:alpine` | — | `${NGINX_PORT:-8088}`、443 | 统一入口：`/api/` 转 api:8000，`/` 转 ui:3000（`deploy/nginx/templates/`） |
| `opencitadel-ui` | `ui/Dockerfile`，`node server.js` | — | 3000 | Next.js standalone 服务；`/healthz` |
| `opencitadel-api` | `api/Dockerfile` 的 `api` 目标，`run.sh` | — | 8000 | HTTP 进程（`ProcessRole.API`） |
| `opencitadel-execution-kernel` | `python -m app.execution_kernel_main` | — | 9108（指标） | 内核进程（`ProcessRole.EXECUTION_KERNEL`） |
| `opencitadel-migrate` | `python -m app.migrate` | — | — | 一次性执行 Alembic 升级和种子数据，使用迁移数据库角色 |
| `opencitadel-sandbox-broker` | `python -m app.infrastructure.external.sandbox.broker` | — | 8090 | 唯一挂载 `/var/run/docker.sock` 的服务；以 token 鉴权的沙箱 / mcp-runner 容器生命周期 API |
| `opencitadel-sandbox-egress` | `ubuntu/squid` | — | 3128 | 沙箱和 mcp-runner 的出站代理；API 把白名单写入共享卷 `squid-conf-d`，代理轮询后重载 |
| `opencitadel-postgres` | `pgvector/pgvector:pg16` | — | 5432 | 权威状态与向量 |
| `opencitadel-redis` | `redis:7-alpine` | — | 6379 | 唤醒流、提示、缓存、限流存储 |
| `opencitadel-minio` | `minio/minio` | `local` | 9000 | S3 兼容对象存储（`STORAGE_PROVIDER=minio`） |
| `opencitadel-sandbox` | `sandbox/` 镜像 | `fixed-sandbox` | 8080 | 单个固定沙箱；常规情况下由 broker 按会话用该镜像创建容器 |
| `opencitadel-mcp-runner` | `mcp-runner/` 镜像 | `mcp-runner-image` | — | 只用于构建镜像；broker 为每个 stdio MCP 集成启动一个容器 |
| `opencitadel-ops-collector` | `ops-collector/` | `patrol` | 8090 | 只读的 Ops 巡检 MCP 服务 |
| `opencitadel-ops-actuator` | `ops-actuator/` | `actuator` | 8091 | 需审批的写操作 MCP 服务（重启 / 扩缩容 / 回滚） |
| `opencitadel-otel-collector` | `otel/opentelemetry-collector-contrib` | `observability` | 127.0.0.1:4317 | 本地 OTLP 接收端（`deploy/config/otel-collector.yaml`） |
| `ops-console` | `demo/ops-console` | `demo` | 9099 | 巡检教程用的演示目标 |
| `acceptance-inference` | — | `acceptance` | 8080 | 验收运行用的确定性模型端点 |

网络划分即信任边界：`opencitadel-sandbox-network` 和
`opencitadel-mcp-runner-network` 都是 `internal: true`，唯一出口是挂在
`opencitadel-egress-network` 上的 Squid 代理；`opencitadel-ops-network` 只有
api、execution-kernel 和两个 ops 服务加入。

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
   只记警告）；
2. 进入 `open_api_runtime()`：打开 `ResourceBundle`（PostgreSQL、Redis、对象存储），
   把所有服务构建进冻结的 `ApiRuntime`，挂到 `app.state.runtime`；
3. 整个对象图构建完成后才标记就绪。

中间件从外到内：请求日志与 HTTP 指标、`ApiCachePolicyMiddleware`（API 响应
no-store）、限流（生产环境 fail-closed）、`CsrfMiddleware`、
`AuthContextMiddleware`、Session、CORS。路由挂在 `/api`、`/api/a2a` 以及根路径的
A2A well-known 入口。`api/app/interfaces/service_dependencies.py` 中的 HTTP 依赖只从
`ApiRuntime` 取服务，从不构造基础设施。

API 监管两个辅助循环：`egress-policy-resync`（重新发布当前出站白名单）和
`runtime-policy-hints`（经 Redis 监听运行时策略变更）。

### 执行内核进程

`run_kernel()` 打开 `KernelRuntime` 后启动两个关键任务：
`execution-kernel-heartbeat`（写存活标记并刷新指标）和 `execution-kernel`，后者
并发运行两个平面：

- **控制平面**：单循环依次跑 `projectors`、`inbox`、`decisions`、`timers`、
  `outbox` 五条 lane，每条都包一个 OTEL span 和按 lane 的耗时直方图。某条 lane
  失败只记日志、按零工作量计；所有 lane 都空闲时，在 Redis 唤醒流上最多阻塞
  `EXECUTION_IDLE_POLL_SECONDS`（默认 1 秒），Redis 不可用时则休眠同样时长。
- **Activity 平面**：`serve_activities` 按 `EXECUTION_ACTIVITY_MAX_CONCURRENCY`
  领取持久化 Activity 任务；关停时给在途 handler
  `0.8 × OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` 的排水时间。忽略取消的 Activity
  会让进程以退出码 70 直接退出。

`open_kernel_runtime()`（`api/app/composition/kernel.py`）还注册以下受监管任务：
`execution-definition-capabilities`、`runtime-policy-hints`、四条评测 lane
（`evaluation-scheduler`、`-reconciler`、`-scoring`、`-cleanup`）、`scheduler`
（定时任务、资源版本 GC、巡检与回收站保留期）、维护循环（`execution-definitions`、
`execution-export`、`execution-export-cleanup`、`comparison-artifact-diff`、
`notification-delivery`、`patrol-recheck`、`execution-recovery`、
`execution-effects`、`artifact-provenance`、`execution-usage`、
`execution-object-retention`、`execution-view-cache`），以及未配置固定
`SANDBOX_ADDRESS` 时的 `sandbox-pool` 和 `sandbox-maintenance`。就绪前，内核会
校验决策侧声明的每种 activity 类型都已注册 handler。

内核指标在 `EXECUTION_KERNEL_METRICS_PORT`（默认 9108）暴露：设置了
`METRICS_TOKEN` 时要求 `Authorization: Bearer`；未设置时只绑定 `127.0.0.1`。

### TaskSupervisor

`api/app/composition/tasks.py` 托管两个进程的全部后台协程。任务分为 `CRITICAL`
（不重启，失败即触发进程关停）和 `AUXILIARY`（按 `RestartPolicy` 重启：初始
0.25 秒、×2 退避、上限 5 秒、10% 抖动）。关停顺序固定：撤销就绪 → 设置停止事件
→ 在 `OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS`（默认 90）内排水 → 关闭进程持有的
资源。Compose 给 API 配了 120 秒 `stop_grace_period`，保证排水能完成。

## 后端分层

![后端分层](../assets/diagrams/overview-backend-layers.png)

| 包 | 内容 |
| --- | --- |
| `app/domain` | 纯模型、`execution/`（命令、事件、聚合、family 决策）、运行时策略与 Cedar 类型、仓储抽象基类和外部端口（`IUnitOfWork`、`SandboxFactoryPort`） |
| `app/application` | 服务、执行编排与 Activity、评测、安全上下文，以及由基础设施实现的 `ports/` 协议 |
| `app/infrastructure` | SQLAlchemy 模型与 `db_*` 仓储、PostgreSQL 执行存储与投影器、LLM / 沙箱 / 工具适配器、存储、安全、迁移辅助 |
| `app/interfaces` | FastAPI 端点、中间件、schema、SSE 流、认证依赖 |
| `app/composition` | 手写的带类型依赖注入：`api.py`、`kernel.py`、`kernel_runtime.py`、`resources.py`、`shared.py`、`uow.py`、`tasks.py`、`types.py` |
| `api/core` | `config.py`（`DeploymentSettings`）和 `otel.py` |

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
| 执行内核 | `python -m app.execution_kernel_health liveness`：心跳标记（`EXECUTION_KERNEL_HEALTH_FILE`，默认 `/tmp/opencitadel-execution-kernel.health`）存在、PID 存活、时间差 ≤ 30 秒 | `... readiness`：存活 + 运行时策略已加载 + 以预期内核角色连上数据库、执行表存在、inbox/events 具备 `SELECT,INSERT` 且 `execution_events` 不可 `UPDATE`/`DELETE` |
| Sandbox broker | `GET :8090/healthz` | 同左 |
| UI | `GET :3000/healthz` | 同左 |

`GET /api/status` 是依赖诊断（PostgreSQL、Redis 等），出错返回 503，不是生命周期
探针。`GET /api/metrics` 在未设置 `METRICS_TOKEN` 时返回 404，bearer token 不匹配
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
| 经 Squid 白名单出站 | `deploy/squid/`、`opencitadel-sandbox-egress` | 沙箱与 MCP runner 没有直连公网的路由 |
| FastAPI + Pydantic 2 + SQLAlchemy 2 async | `api/pyproject.toml` | 端到端类型化契约；UI 从 OpenAPI schema 生成类型 |
| Next.js 16 / React 19 standalone | `ui/` | 统一的服务端渲染外壳 + next-intl；见 [前端](frontend.zh-CN.md) |
| OpenTelemetry + Prometheus | `api/app/observability/otel.py`、`/api/metrics`、内核 :9108 | 按 lane 的 span 与直方图；导出需显式开启（`OTEL_ENABLED`） |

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
| postgres / redis / minio | chart 内置 `StatefulSet`（`postgresql.enabled`、`redis.enabled`、`minio.enabled`）；关闭后改用托管服务 |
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
