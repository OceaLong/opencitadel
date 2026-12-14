# Ops Patrol 运维手册

[English](ops-patrol.md)

本手册覆盖 Ops Collector 与可选 Ops Actuator 的部署、在平台上的注册、巡检的开关，以及故障恢复。设计见 [Ops Patrol 架构](../architecture/ops-patrol.zh-CN.md)；首次上手见[教程 06](../tutorials/06-ops-patrol.zh-CN.md)。

## 组件与前提

| 组件 | 端口 | 交付形式 | 用途 |
| --- | --- | --- | --- |
| API + 执行内核 | — | 主栈 | Pack、Run、审批、复检 |
| `opencitadel-ops-collector` | 8090（`/mcp`） | Compose profile `patrol`、Helm `opsCollector`、Kustomize `deploy/kustomize/ops-collector` | 每次巡检 |
| `opencitadel-ops-actuator` | 8091（`/mcp`） | Compose profile `actuator`、Helm `opsActuator`、Kustomize `deploy/kustomize/ops-actuator` | 仅修复 |

生产启用巡检前：

- 迁移已执行，API 和执行内核健康（见[部署](deployment.zh-CN.md)）。
- 已设置 `AUDIT_SIGNING_KEY` 并按机密管理（证据 HMAC 用它）。Ed25519 证据签名密钥由 API 首次启动时生成；如需预置，只通过 Helm `evidenceSigning`。
- Collector 与 Actuator 使用不同的 token、ServiceAccount 和 NetworkPolicy。
- Pack 需要的每个命名空间、workload、Prometheus 查询、HTTP/TLS 探针、备份状态 URL 和依赖都已在 Collector 中登记。
- 未设置 `PATROL_FIXTURE_REPLAY_ENABLED`（`ENV=production` 时无论如何都会拒绝重放）。

## 部署

### Docker Compose

```bash
docker compose --profile patrol up -d --build opencitadel-ops-collector
docker compose --profile actuator up -d --build opencitadel-ops-actuator   # 仅修复需要
```

`make configure`（以及 `scripts/quickstart.sh`）在全新安装时于 `.env` 生成互不相同的 `OPS_COLLECTOR_TOKEN` 和 `OPS_ACTUATOR_TOKEN`，之后保持不变。`bash scripts/quickstart.sh --demo` 会追加 `local`、`patrol`、`demo` profile 并执行 `python -m app.seed_demo`（见[教程 06](../tutorials/06-ops-patrol.zh-CN.md)）。

Compose 服务传入的配置（`docker-compose.yml`）：

| 服务 | 环境变量 | 说明 |
| --- | --- | --- |
| Collector | `OPS_COLLECTOR_TARGET_REF`（默认 `opencitadel-local`）、`OPS_COLLECTOR_ALLOWED_NAMESPACES`、`OPS_COLLECTOR_TOKEN`、`OPS_COLLECTOR_HTTP_PROBES`、`OPS_COLLECTOR_DEPENDENCIES` | 默认探针：`primary-endpoint` → `http://opencitadel-api:8000/api/status`，`demo-console` → `http://ops-console:9099/health`；依赖 `primary-dependencies`（`opencitadel-postgres:5432`）和 `demo-console-tcp`（`ops-console:9099`）。不挂载 kubeconfig，Kubernetes 探针会失败。加入 `opencitadel-ops-network` 和 `opencitadel-network`。 |
| Actuator | `OPS_ACTUATOR_TARGET_REF`、`OPS_ACTUATOR_ALLOWED_NAMESPACES`、`OPS_ACTUATOR_TOKEN` | 无 workload 登记、无 kubeconfig：只能验证传输和认证。只加入 `opencitadel-ops-network`。 |

两者都以 UID 10001 运行，根文件系统只读，丢弃全部 capability，`no-new-privileges`，`/tmp` 为 32 MiB tmpfs，不映射宿主端口。

### Helm

取值（`deploy/helm/opencitadel/values.yaml`）：

| 键 | 默认 | 渲染结果 |
| --- | --- | --- |
| `opsCollector.enabled` | `false` | Deployment、Service、Secret、RBAC、NetworkPolicy |
| `opsCollector.targetRef` | `opencitadel-local` | `OPS_COLLECTOR_TARGET_REF` |
| `opsCollector.allowedNamespaces` | `[opencitadel]` | `OPS_COLLECTOR_ALLOWED_NAMESPACES`；每个命名空间一套只读 Role/RoleBinding |
| `opsCollector.allowedWorkloads` | `{}` | `OPS_COLLECTOR_ALLOWED_WORKLOADS` |
| `opsCollector.registeredPrometheusQueries` / `registeredHttpProbes` / `registeredCertificateProbes` / `registeredBackups` / `registeredDependencies` | `{}` | `OPS_COLLECTOR_PROMETHEUS_QUERIES` / `_HTTP_PROBES` / `_CERTIFICATE_PROBES` / `_BACKUPS` / `_DEPENDENCIES` |
| `opsCollector.token` | `""`（首次生成，≥ 32 字符，升级时保留） | Secret 键 `OPS_COLLECTOR_TOKEN` |
| `opsActuator.enabled` | `false` | Deployment、Service、Secret、RBAC、NetworkPolicy |
| `opsActuator.targetRef` | `opencitadel-local` | `OPS_ACTUATOR_TARGET_REF` |
| `opsActuator.allowedNamespaces` | `[opencitadel]` | `OPS_ACTUATOR_ALLOWED_NAMESPACES`；每个命名空间一套写 Role |
| `opsActuator.allowedWorkloads` | `{}` | `OPS_ACTUATOR_ALLOWED_WORKLOADS` |
| `opsActuator.token` | `""`（自动生成） | Secret 键 `OPS_ACTUATOR_TOKEN` |
| `existingSecrets.opsCollector` / `existingSecrets.opsActuator` | `""` | 用自有 Secret 代替生成的 Secret |
| `*.serviceAccount.create` / `.name` | `true` / `""` | 使用自有 ServiceAccount |

`OPS_ACTUATOR_JOURNAL_NAMESPACE` 取 Pod 所在命名空间（downward API）。

```bash
helm upgrade --install opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --create-namespace \
  --set publicUrl=https://citadel.example.com \
  --set opsCollector.enabled=true \
  --set opsCollector.targetRef=cluster-a \
  --set-json 'opsCollector.allowedNamespaces=["opencitadel"]'

# 仅在需要审批修复时：
helm upgrade opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --reuse-values \
  --set opsActuator.enabled=true \
  --set opsActuator.targetRef=cluster-a \
  --set-json 'opsActuator.allowedWorkloads={"opencitadel":{"opencitadel-api":{"kind":"deployment","min_replicas":2,"max_replicas":10}}}'
```

登记表在 values 文件里写原生 YAML；完整示例见 [ops-collector/README.zh-CN.md](../../ops-collector/README.zh-CN.md#配置)。

### Kustomize

```bash
kubectl kustomize deploy/kustomize/ops-collector >/dev/null
kubectl kustomize deploy/kustomize/ops-actuator >/dev/null
```

两个 base 的目标命名空间都是 `opencitadel`，镜像为 `opencitadel-ops-{collector,actuator}:latest`，token Secret（`opencitadel-ops-collector-secret` / `opencitadel-ops-actuator-secret`）为**空**；不提供至少 32 字符的值，进程拒绝启动。`kubectl apply -k` 前需 patch 镜像、`*_TARGET_REF`、白名单和登记表。

## RBAC 与网络边界

| 身份 | 授权 | 绝不授予 |
| --- | --- | --- |
| Collector | 每个允许的命名空间一个 Role：对 `pods`、`pods/log`、`events`、`services`、`persistentvolumeclaims`、`deployments`、`statefulsets`、`daemonsets`、`replicasets`、`jobs`、`cronjobs` 的 `get/list/watch`；ClusterRole：`nodes` 的 `get/list/watch` | 任何写动词、Secret、exec/attach |
| Actuator（工作负载） | 每个允许的命名空间一个 Role：`deployments`、`statefulsets` 的 `get/list/watch/patch`；`replicasets` 的 `get/list` | create/delete、Secret、exec/attach |
| Actuator（日志） | 自身命名空间内的 Role：`configmaps` 的 `get/create/update` | `list`、`watch`、`delete`（回执是永久墓碑） |

RBAC 限定命名空间；Actuator 的 `allowedWorkloads` 登记表限定具体 workload 和副本范围，未登记目标在任何 Kubernetes 调用前返回 `TARGET_DENIED`。

NetworkPolicy（Helm 与 Kustomize 一致）：

- Collector 入站：只放行 `app.kubernetes.io/component` 为 `api` 或 `execution-kernel` 的 Pod 访问 TCP 8090。出站：kube-dns，加上到任意目的地的 TCP 443、5432、6379、9000、9090。登记探针用到的其他端口（如 8000、8080）需自行添加，并收窄目的地。
- Actuator 入站：只放行 `api`/`execution-kernel` 访问 TCP 8091。出站：kube-dns 加 TCP 443 和 6443（Service DNAT 前后的 Kubernetes API）。
- Chart 里执行内核的 NetworkPolicy 放行了到 Collector 8090 的出站，但**没有到 Actuator 8091 的规则**。`remediation.execute` Activity 在内核中运行，所以 `networkPolicy.enabled=true` 时，启用修复前要补一条内核到 `ops-actuator` Pod 8091 的出站规则。

平台自身的出站策略也要放行内部主机名：把 Collector、Actuator 的 Service 主机名加入 `OUTBOUND_PRIVATE_HOST_ALLOWLIST`（Helm 用 `env.OUTBOUND_PRIVATE_HOST_ALLOWLIST`），并保证 `OUTBOUND_ALLOWED_PORTS` 含 8090/8091（默认 `80,443,8080,8443,8090,8091,11434`）。

## 注册 MCP 服务器

两者都需要管理员注册，因为工具策略和 global 可见性只有管理员能设置。使用集成 API（`POST /api/integrations/mcp-servers`）或 **设置 → 集成**。

Collector（Pack 属主能看到的任意可见性均可，global 最省事）：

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

对 `k8s_recent_events`、`k8s_pod_logs`、`prom_query`、`http_probe`、`certificate_status`、`backup_status`、`dependency_status` 重复同样的策略。只要 `get_capabilities` 或任一启用探针缺少策略或策略不同，Pack 验证就失败。

Actuator：名字必须恰为 `ops-actuator`，可见性必须为 `global`（修复服务按名字、不带工作区 scope 查找），URL `http://opencitadel-ops-actuator:8091/mcp`，带它自己的 bearer 头。不要把 Actuator 工具加进任何 Agent Skill 或模型工具目录；只有后端会调用它们。

## Operations Policy 开关

管理员在 **设置 → 运行时策略 → Operations** 中修改（每次保存激活一个新修订版；对应 API 为 `POST /api/runtime-policies/operations/revisions`）：

| 键 | 取值 | 默认 | 作用 |
| --- | --- | --- | --- |
| `patrol.admission` | `accepting`、`paused` | `accepting` | `paused` 拒绝新的手动和定时 Run（`admissionPaused`）；历史仍可读 |
| `patrol.remediation` | `disabled`、`propose_only`、`enabled` | `disabled` | `disabled` 拒绝提案；`propose_only` 允许提案但拒绝执行；`enabled` 审批后执行 |
| `patrol_retention.*` | 见[架构](../architecture/ops-patrol.zh-CN.md#保留期) | 30/30/7 天，批量 100 | 保留期清理 |
| `kill_switch` | Run id / 工具 | — | 命中的修复 Run 或其巡检执行 Run 永远到不了 Actuator |

## 启用清单

1. 部署 Collector，提供 token，确认 Pod 就绪。
2. 把它的主机名加入 `OUTBOUND_PRIVATE_HOST_ALLOWLIST`；注册并配齐 9 条工具策略。
3. 确认 `patrol.admission=accepting`。
4. 创建 Pack（UI **Ops Patrol → 创建巡检** 或 `POST /api/patrol-packs`）；当前版本必须通过验证并激活。
5. 手动触发一次 Run，检查结果和证据 ZIP。
6. 之后再开启 Pack 定时。
7. 可选修复：用最小的 `allowedWorkloads` 部署 Actuator，补上内核出站规则，以 global 注册 `ops-actuator`，先设 `patrol.remediation=propose_only` 审一条提案，再改为 `enabled`。

## 证据校验

下载的 `patrol-{run_id}.zip` 包含会话证据文件、`patrol/*.json`、`patrol/report.md`、`manifest.json`、`signing-keys.json`、`signatures.json` 和 `chain-signature.txt`。用与会话证据包相同的工具离线校验：

```bash
python scripts/verify_evidence_package.py patrol-<run_id>.zip --public-keys signing-keys.trusted.json
```

`--public-keys` 是 `GET /api/compliance/signing-keys` 的存档副本（也可用 `--keys-url`）；环境变量里设置 `AUDIT_SIGNING_KEY` 时同时校验 HMAC。该工具：

1. 按 `manifest.json.file_hashes` 重算每个成员的 SHA-256（未列出的成员判失败）。
2. 用受信公钥校验 `signatures.json` 中的 Ed25519 签名；包内 `signing-keys.json` 的每个公钥都必须在受信集合中。
3. 提供密钥时校验 `HMAC-SHA256(AUDIT_SIGNING_KEY, manifest.json 原始字节)`。

不要把 HMAC 密钥发到浏览器或第三方校验工具。

## 备份与恢复

- 从同一恢复点备份 PostgreSQL（Pack、Run、Finding、修复、审计）、对象存储（报告产物、会话证据）、审计与证据签名密钥历史、MCP 服务器配置。
- 备份 Actuator 日志命名空间：名为 `oca-op-*`（键绑定与回执）、`oca-id-*`（operation id 绑定）、`oca-gate-*`（按目标的闸门）的 ConfigMap。不要修改 `OPS_ACTUATOR_PROVIDER_NAMESPACE`、`OPS_ACTUATOR_TARGET_REF`、`OPS_ACTUATOR_CALLER_AUTHORITY`，它们参与日志名哈希。日志永不删除，需为其增长预留命名空间配额（单个上限 512 KiB）。

在不丢证据的前提下停止新工作：设 `patrol.admission=paused`（必要时 `patrol.remediation=disabled`），暂停受影响的 Pack，修好 Collector 或登记表，重新验证，手动跑一次，再恢复准入和定时。不要为图省事把登记表放宽成任意目的地。

### 结果未知的修复

`unknown` 表示平台无法证明写操作是否发生（响应丢失、回执无效、查询时 Actuator 不可达、已应用但缺执行后观测）。原操作身份（`rem:{id}`、operation id、payload digest、目标 UID）保持冻结；唯一允许的后续动作是 `get_operation`，由内核 effect reconciler（lane `execution-effects`）针对该修复执行 Run 发起（见[执行内核](../architecture/execution-kernel.zh-CN.md)）。`ACTUATOR_EVIDENCE_CONFLICT`（回执互相矛盾）永远不会自动结清，需人工审阅证据。当前副本数对得上不算证明。日志读不到时先修 Actuator 的 RBAC/存储；注解丢失或目标被重建的情况保持 `unknown`。`not_applied` 是终态：重试需要新提案和新审批。取消 Run 永远不能证明效果未发生。

### 复检卡住

没有复检 Run 的 `executed` 修复由内核 lane `patrol-recheck` 重试（最多 5 次，带退避；每次失败记 `recheck_dispatch_failed`，第五次之后不再自动重试）。`POST /api/patrol-remediations/{id}/retry-recheck` 会清零计数并再强制一次。此时该 Pack 不能有其他活跃 Run。

## 验证

CI（`.github/workflows/ci.yml`）在 `ops-collector/`、`ops-actuator/` 中执行 `uv run pytest -q`（"Ops Collector tests"、"Ops Actuator tests" 两个 job），跑完整 API 测试，并在 "Deployment render" 中分别启用两个服务渲染 Helm、渲染两个 Kustomize base。本地：

```bash
make test-patrol        # ops-collector 测试 + 巡检 API 单测
make test-actuator      # ops-actuator 测试 + 修复相关 API 测试
helm template opencitadel deploy/helm/opencitadel --namespace opencitadel \
  --set publicUrl=https://citadel.example.com \
  --set opsCollector.enabled=true --set opsActuator.enabled=true >/dev/null
kubectl kustomize deploy/kustomize/ops-collector >/dev/null
kubectl kustomize deploy/kustomize/ops-actuator >/dev/null
```

`make test-patrol-fixtures`（`scripts/run-patrol-fixtures.sh`）是**仅限本地**的检查：创建一次性 kind 集群并运行 [demo/patrol](../../demo/patrol/README.zh-CN.md) 中的故障夹具，不在 CI 中运行。

部署后用 `kubectl auth can-i --as=system:serviceaccount:<ns>:<sa>` 确认 Collector 没有写动词、读不到 Secret，Actuator 只能 patch 允许命名空间里的 Deployment/StatefulSet。TCP 就绪只说明监听端口已起；要证明认证和登记目标可用，需验证一次 Pack。

## 故障排查

| 现象 | 检查项 |
| --- | --- |
| Collector Pod 启动即退出 | `OPS_*_TOKEN` 为空或不足 32 字符 |
| `401 {"error":"unauthorized"}` | 集成里的 `Authorization: Bearer` 头与 Secret 不一致 |
| 注册或调用被出站策略拒绝 | `OUTBOUND_PRIVATE_HOST_ALLOWLIST`、`OUTBOUND_ALLOWED_PORTS` |
| 验证：`Collector tool policy missing` / `not fixed read-only` | MCP 服务器上的工具策略 |
| 验证：`output schema hash mismatch` | Collector 镜像改了 envelope schema；更新 Pack 的 `output_schema_hash` |
| 验证：`namespace outside Pack scope` / `raw probe arguments are forbidden` | Pack 探针参数 |
| 验证：`Validation Run terminated: <code>` | 内核验证 Run 失败或被取消；检查内核健康后重新验证 |
| 检查 `error`，错误码 `PROBE_DENIED` / `NAMESPACE_DENIED` | Collector 中 id 未登记或命名空间不在白名单 |
| 检查 `error`，错误码 `EVIDENCE_INCOMPLETE` | 探针没有返回必需的证据类型 |
| 检查 `error`，错误码 `UPSTREAM_*`、`AUTH_FAILED`、`TARGET_NOT_FOUND` | 登记目标是否可达、NetworkPolicy 出站 |
| 检查 `error`，错误码 `COLLECTOR_CALL_FAILED` | 对 Collector 的 MCP 调用失败（连接、超时、响应格式错误） |
| Run `failed`，带 `summary.error_code` | 内核 Run 在定稿前结束；查看执行 Run 的失败码 |
| 定稿时 `collectorCapabilityMismatch` | Collector 以不同清单重新部署；重新验证并激活 |
| 触发：`runAlreadyActive` / `packNotActive` / `admissionPaused` | 活跃 Run、Pack 状态、Operations Policy |
| 没有定时 Run | Pack 为 `active` 且 `schedule.enabled`、调度器在运行、时区 |
| 提案：`actuatorServerMissing` | `ops-actuator` 未以 global 注册或已停用 |
| 提案：`capabilityBaselineUnavailable` / 契约错误 | Actuator 不可达，或其清单缺 `effect_contract` v2、所请求动作或 Pack 的 `target_ref` |
| 提案：`actionNotAllowed` | Finding 的探针不是 `k8s_*` |
| 提案：`workloadMissing` | 请求中传 `workload` |
| 提案：`disabled` / `policyDenied` | `patrol.remediation`、策略等级/法定人数、`PREVIEW_REQUIRED` |
| Activity `POLICY_DENIED` / `POLICY_DRIFT` / `KILL_SWITCH` | 模式已改为非 `enabled`、策略修订版变化、kill switch |
| Activity `TOOL_PREPARATION_FAILED` | `plan_operation` 重算失败（Actuator 或 API server 不可达）；会重试，不发送 |
| 修复 `failed`，错误码 `CAPABILITY_DRIFT` | 提案后 Actuator 重新部署；重新提案 |
| `TOOL_PREVIEW_CHANGED` 后再次要求审批 | 审批后 workload 已变化；审批新计划。超过预览变更上限时 Run 失败（`TOOL_PREVIEW_UNSTABLE`） |
| Actuator `TARGET_DENIED` / `KIND_MISMATCH` / `REPLICAS_OUT_OF_BOUNDS` | `OPS_ACTUATOR_ALLOWED_WORKLOADS` |
| Actuator `OPERATION_JOURNAL_UNAVAILABLE` | 日志 Role、命名空间配额、API server 可达性 |
| 保留期清理不运行 | 执行内核调度租约（`scheduler:patrol-retention`）、`patrol_retention` 取值 |

日志和审计记录带 Run、Pack、会话、检查和修复 id，但从不包含 token 或请求头。
