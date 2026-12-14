# OpenCitadel Helm Chart

[English](README.md)

`deploy/helm/opencitadel`（chart `0.3.0`，appVersion `1.0.0`）在 Kubernetes 上部署
OpenCitadel 运行时：API、执行内核、UI、Kubernetes 沙箱驱动及其出站代理与 MCP runner、
可选的内置 PostgreSQL/Redis/MinIO，以及可选的 Ops Patrol Collector 与 Actuator。
进程角色、迁移和密钥的原理见 [部署指南](../../../docs/operations/deployment.zh-CN.md)；
本文只说明 Chart 的取值和 Kubernetes 特有行为。

## 前提

- Kubernetes 1.24+ 与 Helm 3。
- 能拉取发布镜像（默认 `ghcr.io/ocealong/opencitadel-*`，tag 为空时取
  `Chart.appVersion`）：`api`、`execution-kernel`、`ui`、`sandbox`、`mcp-runner`，
  启用时还需 `ops-collector` / `ops-actuator`。迁移 initContainer 使用 `api` 镜像。
- 内置 StatefulSet 需要 StorageClass；或使用外部 PostgreSQL（含 pgvector）、Redis 与
  对象存储。
- 只有启用 `monitoring.serviceMonitor` 或 `monitoring.prometheusRule` 时才需要
  Prometheus Operator CRD。

## 安装

```bash
helm lint deploy/helm/opencitadel --set publicUrl=https://citadel.example.com
helm upgrade --install opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --create-namespace \
  --set publicUrl=https://citadel.example.com
```

自包含安装只需要 `publicUrl`。Chart 默认 `env.ENV=production`，因此必须能从
`publicUrl`、`env.FRONTEND_BASE_URL`（优先）或启用的 `ingress.host` 得到 HTTPS
Origin，否则渲染失败；Origin 不得包含路径、查询或凭据。`COOKIE_SECURE` 与 OAuth 回调
跟随该 Origin。本地评估可加 `--set env.ENV=development` 并用 port-forward 访问。

Chart 不会申请证书。Ingress 默认关闭：把 `/api` 路由到 `<release>-api:8000`、`/`
路由到 `<release>-ui:3000`，或设置 `ingress.enabled=true` 并提供 `ingress.host`、
`ingress.className`、`ingress.tls`。NOTES 会给出从 application Secret 读取
`BOOTSTRAP_ADMIN_EMAIL` / `BOOTSTRAP_ADMIN_PASSWORD` 的 `kubectl` 命令。登录后在
**设置 → 推理管理** 中添加 Endpoint、Model 和 chat 绑定。

## 工作负载

| 工作负载 | 模板 | 说明 |
| --- | --- | --- |
| API | `deployment-api.yaml` | `replicaCount.api`（2），HPA `autoscaling.api`；探针 `/api/health/ready` 与 `/api/health/live`；`migrate.enabled` 时 initContainer `migrate` 执行 `python -m app.migrate` |
| 执行内核 | `deployment-execution-kernel.yaml` | `executionKernel.replicas`（2），HPA `autoscaling.executionKernel`；exec 探针 `python -m app.execution_kernel_health readiness/liveness`；指标 Service 端口 `executionKernel.metricsPort`（9108） |
| UI | `deployment-ui.yaml` | 探针为 3000 端口 `/healthz`；`ui.enabled` |
| 出站代理 | `deployment-egress-proxy.yaml` | Squid，`egressProxy.*` |
| PostgreSQL / Redis / MinIO | `statefulset-*.yaml` | 单副本，仅评估级；`postgresql.enabled`、`redis.enabled`、`minio.enabled` |
| Ops Collector / Actuator | `deployment-ops-*.yaml` | `opsCollector.enabled`、`opsActuator.enabled`（均为 `false`） |
| 备份 | `cronjob-postgres-backup.yaml` | `backup.enabled`（false）；需要 Chart 内置 PostgreSQL |

每个进程使用独立数据库登录：`postgresql.migrationUser`
（`opencitadel_migration_runtime`）、`postgresql.user`（`opencitadel_app`）、
`executionKernel.databaseUser`（`opencitadel_execution_kernel_runtime`）。内置
PostgreSQL 首次初始化时运行 `files/postgres/init-app-role.sh` 创建它们。每次迁移都
获取同一个 advisory lock，多个 API initContainer 并发时会串行执行。

HPA 默认开启，会覆盖手动 `kubectl scale`，请改 `autoscaling.*.minReplicas/maxReplicas`。
`topologySpread.enabled`（默认开）以 `ScheduleAnyway` 把 API 与内核 Pod 分散到不同节点。
`pdb.enabled` 添加 `minAvailable: 1` 的 PodDisruptionBudget，仅在至少两副本时使用。
`shutdown.timeoutSeconds`（90）是应用排水时长，`shutdown.terminationGracePeriodSeconds`
（120）必须更大，否则渲染失败。

## 主要取值

| 取值 | 默认 | 说明 |
| --- | --- | --- |
| `publicUrl` | `""` | 公开 HTTPS Origin |
| `env` | `ENV=production`、`LOG_LEVEL=INFO`、`SANDBOX_DRIVER=kubernetes` | 注入 API、内核、迁移的额外环境变量；可用 `deploy/config/.env.reference` 中任一部署变量 |
| `image.*` | GHCR 仓库，tag `""` | 各组件镜像 |
| `replicaCount.api`、`replicaCount.ui` | `2`、`1` | 副本数 |
| `executionKernel.replicas` | `2` | 内核副本数 |
| `resources.{api,executionKernel,ui}` | 见 `values.yaml` | requests 与 limits |
| `postgresql.*`、`redis.*`、`minio.*` | 启用 | 内置服务；使用外部服务时设 `enabled=false` 并提供 `env.POSTGRES_HOST` / `env.REDIS_HOST` / `env.MINIO_ENDPOINT`（缺失则渲染失败） |
| `resourceQuota.enabled` | `true` | `maxSandboxPods: "20"`、`requestsMemory: "20Gi"` |
| `networkPolicy.enabled` | `true` | 工作负载网络隔离 |
| `egressProxy.enabled`、`egressProxy.mode` | `true`、`denylist` | 沙箱出站代理及其种子模式 |
| `sandbox.runtimeClassName`、`runtimeClassUserNamespaces`、`chromiumSandbox` | `""`、`false`、`auto` | 首个 Operations Policy 的种子值 |
| `mcpRunner.enabled` | `true` | stdio MCP 服务在 runner Pod 中运行 |
| `ingress.*` | 关闭 | `host`、`className`、`annotations`、`tls`、`securityHeaders`（true） |
| `securityHeaders.contentSecurityPolicy` | 与 Nginx 模板相同的 CSP | 供 Ingress annotation 使用 |
| `observability.otel.*` | 关闭 | 渲染 `OTEL_*`；显式 `env.OTEL_*` 优先 |
| `monitoring.*` | 全部关闭 | ServiceMonitor、PrometheusRule、Grafana 面板 |
| `evidenceSigning.*` | 空 | 可选的 API 专用 Ed25519 预置密钥 |
| `existingSecrets.*`、`secrets.*` | 空 | 自带 Secret 或显式凭据 |
| `migrate.enabled` | `true` | 迁移 initContainer |

`values.schema.json` 校验取值，并在封闭的配置段中拒绝未知键。证据锚定与内容预算没有
专门取值，请设置 `env.EVIDENCE_ANCHOR`、`env.EVIDENCE_ANCHOR_URL`、
`env.EVIDENCE_ANCHOR_TIMEOUT_SECONDS`、`env.EVIDENCE_MAX_CONTENT_BYTES`。

## 沙箱、RuntimeClass 与 MCP runner

沙箱是 Release 命名空间（`SANDBOX_K8S_NAMESPACE`）中的 Pod，由内核 ServiceAccount 通过
只允许 `pods`、`pods/log` 的 Role 创建。API 与内核经
`http://<release>-egress-proxy:3128` 访问代理（`SANDBOX_HTTP_PROXY`、
`SANDBOX_HTTPS_PROXY`、`SANDBOX_CHROME_ARGS`）。

`sandbox.*` 渲染为 `SANDBOX_RUNTIME_CLASS_NAME`、
`SANDBOX_RUNTIME_CLASS_USER_NAMESPACES`、`SANDBOX_CHROMIUM_SANDBOX`，只作为首个
Operations Policy 的种子；之后以在线策略字段 `sandbox.runtime_class_name`、
`runtime_class_user_namespaces`、`chromium_sandbox` 为准。设置 `runtimeClassName` 且
`rbac.create=true` 时，Chart 额外渲染 ClusterRole，只授予内核对该 RuntimeClass 的
`get`。内核每次建 Pod 前检查它，失败时返回 `RUNTIME_CLASS_MISSING`、
`RUNTIME_CLASS_UNVERIFIABLE`（无权限，例如策略改成了另一个类名）或
`RUNTIME_CLASS_PREFLIGHT_UNAVAILABLE`（API server 出错）。

`mcpRunner.enabled=true` 时渲染 `MCP_RUNNER_*`：每个 stdio MCP 集成由内核创建一个
runner Pod，使用沙箱 securityContext、`runtimeClassName`（`mcpRunner.runtimeClassName`，
为空则取 `sandbox.runtimeClassName`）、`activeDeadlineSeconds`
（`mcpRunner.maxLifetimeSeconds`，86400）以及归属于该 Pod 的独立 Secret。内核对 Secret
只有 `create` 权限（`rbac-mcp-runner.yaml`）。限制：`memoryLimit` 512m、`cpuLimit` 0.5、
`pidsLimit` 256、`idleSeconds` 600、`maxSessions` 4，每个内核进程最多 `maxRunners` 32 个
（超出报 `MCP_RUNNER_LIMIT_REACHED`）。`networkpolicy-mcp-runner.yaml` 只允许内核访问
8090，runner 只能访问 DNS 和代理。`mcpRunner.enabled=false` 时 stdio 集成报
`MCP_RUNNER_NOT_CONFIGURED`；`stdioInProcess: true` 仅限开发。

## 出站代理

沙箱 NetworkPolicy 只放行 DNS 和到代理 Pod 的 3128 端口。Squid 先拒绝非安全端口以及
私网、链路本地、元数据地址（规则同 `deploy/squid/squid.conf`），再 include
`<release>-egress-proxy-allowlist` ConfigMap，其中是 Operations Policy 的
`egress_proxy.mode`：`denylist` 放行其余目的地，`allowlist` 只放行
`source_access.url_allowlist` 中的主机及子域。

- `egressProxy.mode` 只在首次安装时为 ConfigMap 播种，并以 `EGRESS_PROXY_MODE` 传给
  代理（`allowlist` 播种为全部拒绝，直到 API 发布）。
- `egressProxy.allowlist.managedByApi=true`（默认，需要 `rbac.create`）为 API 创建独立
  ServiceAccount，只对这一个 ConfigMap 有 `get`/`update`。API 在启动、每次发布策略以及
  约每 5 分钟改写它，因此 Helm 回滚或手工修改都会被纠正；升级保留其内容。设为 `false`
  时每次升级按 `mode` 重新渲染。
- 代理每 `egressProxy.allowlist.pollIntervalSeconds`（5）秒轮询挂载目录，只有通过校验和
  `squid -k parse` 才重新加载；reload 失败时 Pod 变为未就绪。生效延迟约为 kubelet
  ConfigMap 同步（约 1 分钟）加轮询间隔。
- `egressProxy.enabled=false` 时沙箱只剩 DNS。使用外部代理时覆盖 `env.SANDBOX_*` 并调整
  NetworkPolicy。

## 密钥

为空的凭据在安装时生成一次，写入按角色拆分的 Secret（application、PostgreSQL bootstrap、
migration、execution kernel、Collector、Actuator），升级时通过 `lookup` 复用。显式的
`secrets.*`、`opsCollector.token`、`opsActuator.token` 优先，且从不自动轮换。升级时找不到
预期的 Secret 键会直接失败，而不是生成替代值。`helm template`（无集群访问）无法查询
Secret，需要显式传入凭据或使用 `existingSecrets`。渲染出的清单包含密钥，不要提交。

`existingSecrets.application`、`postgresBootstrap`、`migration`、`executionKernel`、
`opsCollector`、`opsActuator` 指向预先创建、键名与生成模板一致的 Secret，Chart 随即
不再渲染对应 Secret。请保持角色拆分：PostgreSQL 管理员凭据只给 bootstrap 和备份
CronJob，迁移凭据绝不进入 API 或内核 Pod。

`secrets.secretsKek`（`SECRETS_KEK`）加密集成凭据，必须是至少 32 字节随机数的 URL-safe
base64（`python -c "import secrets; print(secrets.token_urlsafe(48))"`）。为空时只生成
一次；若 Release 已有 `SECRETS_KEK_ID` 但密钥丢失，升级失败。轮换时设置新的
`secretsKek`、新的 `secretsKekId`（小写，最多 32 字符）以及
`secretsPreviousKeks: '{"<旧 id>": "<旧 key>"}'`；在旧 id 下换新密钥会被拒绝。之后按部署
指南调用 KEK 轮换接口。

证据签名 Ed25519 密钥由 API 生成，以 `SECRETS_KEK` 加密存储。如需预置，设置
`evidenceSigning.keyId`，再二选一：`evidenceSigning.existingSecret`（+
`existingSecretKey`，默认 `EVIDENCE_SIGNING_PRIVATE_KEY_B64`），或
`evidenceSigning.privateKeyB64`（Chart 渲染 `<release>-evidence-signing`）。只有 API
容器能拿到它。推荐 `existingSecret`：内联密钥会保存在 Helm release 记录中。轮换时使用
新的 `keyId`。

## 监控与备份

- `monitoring.serviceMonitor.enabled` 以 `METRICS_TOKEN`（启用时生成，或
  `secrets.metricsToken`）作为 Bearer 抓取 API Service 的 `/api/metrics`；不抓取内核，
  需另配对 9108 内核指标 Service 的抓取。
- `monitoring.prometheusRule.enabled` 渲染以下告警：审批超时、审计链校验、策略漂移、
  被拦截的凭据泄露、证据锚定、积压的审批审计行、结果未知或冲突的外部写入、副作用校验、
  Activity 租约失败、outbox 延迟与重投积压、沙箱准入拒绝、HTTP 5xx、限流拒绝。
- `monitoring.grafanaDashboards.enabled` 把 `kernel-health`、`model-usage-cost`、
  `governance` 面板渲染进带 `grafana_dashboard: "1"` 标签的 ConfigMap。
- `backup.enabled` 渲染 `<release>-postgres-backup`：把 `pg_dump` 写入 PVC 的 CronJob
  （`schedule` `0 2 * * *`，`retention` 7），只覆盖数据库。

参见 [可观测性](../../../docs/operations/observability.zh-CN.md)。

## Ops Patrol

`opsCollector.enabled` 部署只读 Collector，`opsActuator.enabled` 部署写权限受限的
Actuator。两者按 `allowedNamespaces` 中每个命名空间渲染 Role（Collector 另有一个只读
`nodes` 的 ClusterRole），并各自有 NetworkPolicy 与 Bearer token。在
**设置 → 协议集成** 中把它们注册为 MCP 集成。详见
[Ops Patrol 运维](../../../docs/operations/ops-patrol.zh-CN.md)。

## 数据库连接预算

每个内核进程需预留：普通连接池（`POSTGRES_POOL_SIZE` 5 + `POSTGRES_MAX_OVERFLOW` 5）、
两个各 `EXECUTION_ACTIVITY_MAX_CONCURRENCY + 1` 个连接的专用池（活动租约池与运行授权守卫池，
默认并发 8 时各 9 个），以及最多 2 个制品上传意图连接。`EXECUTION_ACTIVITY_MAX_CONCURRENCY`
超过 `POSTGRES_POOL_SIZE + POSTGRES_MAX_OVERFLOW` 时内核拒绝启动。API 进程使用普通连接池加 2 个上传意图连接。

## 验证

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

运行时角色必须 `rolsuper = false` 且 `rolbypassrls = false`。Chart 不包含旧数据库
catalog 的转换路径，请安装到新数据库。
