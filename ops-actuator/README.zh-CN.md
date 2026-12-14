# OpenCitadel Ops Actuator

[English](README.md)

Ops Actuator 是 [Ops Collector](../ops-collector/README.zh-CN.md) 的写侧兄弟服务：一个独立部署的 MCP 服务，只能对运维事先登记的 Kubernetes 工作负载做重启、扩缩容或回滚，别的什么都做不了。只有平台的 `remediation.execute` Activity 会调用它的写工具，而且必须在修复经过策略评估、（T1/T2）获得审批之后；模型永远拿不到这些工具。每次写操作都先记日志再发送，绑定平台冻结的操作身份，并返回一份由平台校验的回执。完整生命周期见 [Ops Patrol 架构](../docs/architecture/ops-patrol.zh-CN.md#修复)。

![审批修复时序](../docs/assets/diagrams/patrol-remediation-sequence.png)

## 工具

| 工具 | 标注 | 参数 | 结果 |
| --- | --- | --- | --- |
| `get_capabilities` | 只读 | — | 清单：`schema_version` 2、`actuator_version`、`target_ref`、`enabled_tools`、输入/输出 schema 哈希、`effect_contract`、`overall_capability_hash` |
| `get_target` | 只读 | `namespace`、`workload`、`kind`（`deployment`/`statefulset`） | `TargetIdentity`：`schema_version` 2、`target_ref`、命名空间、workload、kind、当前 `uid` |
| `plan_operation` | 只读 | `action`、`namespace`、`workload`、`kind`、`parameters` | `PlanEnvelope`：`target`、`capability_hash`、`before_snapshot`（含 `template_sha256`）、`planned_patch`、`impact_summary`、`plan_digest`；不打补丁，不写日志 |
| `get_operation` | 只读 | `operation_id` | 已保留的回执，或对未完成操作的保守判定；从不 patch 工作负载 |
| `restart_workload` | 破坏性 | `namespace`、`workload`、`kind`、`idempotency_key`、`operation_id`、`payload_digest`、`target_uid` | 设置 Pod 模板注解 `opencitadel.io/restarted-at` |
| `scale_workload` | 破坏性 | 同上 + `replicas`（0–1000，且在登记上下限内） | 设置 `spec.replicas` |
| `rollback_workload` | 破坏性 | 同 restart；仅 Deployment | 用上一个自有 ReplicaSet 的模板（按 `deployment.kubernetes.io/revision`）整体替换 Pod 模板；没有上一版时返回 `NO_ROLLBACK_REVISION` |

`plan_digest` 是规范化 JSON `{action, target, capability_hash, baseline, planned_patch}` 的 SHA-256，其中 `baseline` 取 before-snapshot 的 `uid`、`generation`、`replicas`、`template_sha256`。平台把它绑定进审批，并在发送前重算。

`payload_digest` 是规范化 JSON `{action, target_ref, namespace, workload, kind, target_uid, parameters}` 的 SHA-256（`contracts.operation_payload_digest`），扩缩容时 `parameters` 为 `{"replicas": N}`，其余为 `{}`。摘要重算不一致的写调用返回 `PAYLOAD_DIGEST_MISMATCH`。

## 写协议

每次写调用（`actuator.py: _run`）：

1. 校验参数；要求命名空间在 `ALLOWED_NAMESPACES` 中、workload 在 `ALLOWED_WORKLOADS` 中且 kind 一致（`TARGET_DENIED`、`KIND_MISMATCH`）、副本数在 `min_replicas..max_replicas` 内（`REPLICAS_OUT_OF_BOUNDS`）、身份字段非空且摘要匹配。
2. 创建或读取键日志 ConfigMap（名为 `oca-op-<哈希>`，哈希覆盖 provider namespace、target ref、caller authority、key），初始状态 `preparing`。已存在但绑定不同即 `OPERATION_CONFLICT`；已终结的直接作为重放返回（`action_outcome=skipped_idempotent`）。operation id 只绑定一次（`oca-id-<哈希>`）。
3. 获取按目标的闸门（`oca-gate-<哈希>`，覆盖命名空间/kind/workload）。若该目标上一操作还没有持久的终态回执，返回 `OPERATION_PENDING`。
4. 读取一次目标并核对 UID（`TARGET_UID_MISMATCH`），构造补丁（业务变更加 `opencitadel.io/operation-id`、`opencitadel.io/payload-digest` 注解，以原 UID 和 `resourceVersion` 为前提条件），拒绝敏感字面量（`OPERATION_JOURNAL_SENSITIVE`：机密样式字符串，或非空的 `value`、`command`、`args`、类似 password/token 的键；因此带字面环境变量值或命令的回滚模板会被保守拒绝），并持久化为 `prepared`。
5. 以 compare-and-swap 进入 `sending`，应用唯一一次补丁，写入回执（`applied`；发送前被拒则为 `not_applied`）。
6. 若补丁调用失败或并发竞争者已抢先，就根据日志和目标注解判定结果，而不是重试；冲突时绝不基于更新的 `resourceVersion` 重新打补丁。

Envelope（`ActuatorEnvelope`，`schema_version` 2）：`operation_id`、`state`（`pending`、`applied`、`not_applied`、`unknown`）、`action_outcome`（`applied`、`skipped_idempotent`、`failed`、`pending`、`unknown`）、`receipt_revision`、`payload_digest`、`key_digest`、`target`（`cluster`、命名空间、workload、kind、uid）、`receipt`、`before`、`after`、证据和错误。回执包含 `schema_version` 1、各身份字段、`caller_authority`、`provider_namespace`、状态、`revision`、`before`、`after`、`error_code`、`recorded_at`；其证据引用为 `actuator://operations/{operation_id}/receipts/{revision}`，带回执的 SHA-256，90 天过期。没有持久回执的失败一律报告 `state=unknown`；只有回执才能声称 `not_applied`。响应超过 `MAX_OUTPUT_BYTES` 时先去掉重复快照，身份字段绝不截断。

日志没有 TTL，也没有删除路径：终态回执同时充当永久幂等墓碑。单个 ConfigMap 上限 512 KiB，其中 16 KiB 预留给回执（`OPERATION_JOURNAL_TOO_LARGE`）。日志读写失败即 `OPERATION_JOURNAL_UNAVAILABLE`，在新补丁发出前失败关闭。其他 Kubernetes 写入方仍可能抹掉恢复证据（注解），所以这不是分布式恰好一次保证；这类情况保持 `unknown`。

### 错误码

`NAMESPACE_DENIED`、`TARGET_DENIED`、`TARGET_NOT_FOUND`、`KIND_MISMATCH`、`REPLICAS_OUT_OF_BOUNDS`、`IDEMPOTENCY_KEY_MISSING`、`NO_ROLLBACK_REVISION`、`K8S_ERROR`、`TIMEOUT`、`OUTPUT_TOO_LARGE`、`INTERNAL`、`OPERATION_CONFLICT`、`OPERATION_NOT_FOUND`、`OPERATION_UNKNOWN`、`OPERATION_PENDING`、`OPERATION_JOURNAL_UNAVAILABLE`、`OPERATION_JOURNAL_TOO_LARGE`、`OPERATION_JOURNAL_SENSITIVE`、`PAYLOAD_DIGEST_MISMATCH`、`TARGET_UID_MISMATCH`。从不返回原始 Kubernetes 异常文本。

## 配置

只通过环境变量配置，前缀 `OPS_ACTUATOR_`（`config.py`）。

| 变量 | 默认 / 范围 | 用途 |
| --- | --- | --- |
| `OPS_ACTUATOR_TARGET_REF` | `opencitadel-local` | 集群身份；必须等于 Pack 的 `target_ref` |
| `OPS_ACTUATOR_CALLER_AUTHORITY` | `opencitadel-platform` | bearer token 代表的主体；参与日志命名 |
| `OPS_ACTUATOR_PROVIDER_NAMESPACE` | `opencitadel-ops-actuator` | 稳定的提供方身份；参与日志命名 |
| `OPS_ACTUATOR_JOURNAL_NAMESPACE` | `opencitadel`（清单中取 Pod 命名空间） | 日志 ConfigMap 所在命名空间 |
| `OPS_ACTUATOR_ALLOWED_NAMESPACES` | `["opencitadel"]` | 非空命名空间白名单 |
| `OPS_ACTUATOR_ALLOWED_WORKLOADS` | `{}` | `{namespace: {workload: {kind, min_replicas（0）, max_replicas}}}`；未列出的一律拒绝 |
| `OPS_ACTUATOR_TOKEN` | `""` | Bearer token；HTTP 传输下不足 32 字符拒绝启动 |
| `OPS_ACTUATOR_TRANSPORT` / `_ALLOW_STDIO` | `streamable-http` / `false` | stdio 仅供开发 |
| `OPS_ACTUATOR_HOST` / `OPS_ACTUATOR_PORT` | `0.0.0.0` / `8091` | 监听地址；MCP 路径 `/mcp` |
| `OPS_ACTUATOR_CONCURRENCY` | `4`（1–8） | 并发 Kubernetes 调用数 |
| `OPS_ACTUATOR_MAX_OUTPUT_BYTES`、`_MAX_ROWS`、`_MAX_ARRAY_ITEMS`、`_MAX_STRING_CHARS` | 65536、200、200、32768 | 输出上限 |
| `PATROL_DEMO_CONTEXT` | — | 集群外运行时必填；不会回退到当前 kubectl context |

已有日志的部署不要修改 `TARGET_REF`、`CALLER_AUTHORITY`、`PROVIDER_NAMESPACE`：它们参与日志名哈希，改了之后已有操作将找不到。

```yaml
opsActuator:
  enabled: true
  targetRef: cluster-a
  allowedNamespaces: [opencitadel]
  allowedWorkloads:
    opencitadel:
      opencitadel-api:
        kind: deployment
        min_replicas: 2
        max_replicas: 10
```

## 部署与权限

- Helm：`opsActuator.enabled=true` 渲染 Deployment、Service（8091）、自动生成的 token Secret、RBAC 和 NetworkPolicy。Kustomize：`deploy/kustomize/ops-actuator`（token Secret 为空，必须先填）。
- RBAC：每个允许的命名空间一个 Role，授予 `deployments`、`statefulsets` 的 `get/list/watch/patch` 和 `replicasets` 的 `get/list`；Actuator 自身命名空间内一个 Role，授予 `configmaps` 的 `get/create/update`。不授予 Secret、exec/attach、create/delete，也不授予 ConfigMap 的 list/watch/delete。
- NetworkPolicy：入站只允许 `api` 和 `execution-kernel` Pod 访问 8091；出站只有 DNS 和 TCP 443/6443。Helm 的执行内核 NetworkPolicy 需要补一条到 8091 的出站规则（见[运维手册](../docs/operations/ops-patrol.zh-CN.md#rbac-与网络边界)）。
- 在平台上注册为名字恰为 `ops-actuator` 的 **global** MCP 服务器，带 `Authorization: Bearer` 头。不要把它的工具挂到任何 Skill 上。
- Compose（`docker compose --profile actuator up -d opencitadel-ops-actuator`）不传 workload 登记、不挂载 kubeconfig：只能验证传输和认证。

容器加固与 Collector 相同：UID/GID 10001，只读根文件系统，丢弃全部 capability，`RuntimeDefault` seccomp，`/tmp` 32 MiB。

## 测试

```bash
cd ops-actuator
uv sync --frozen
uv run pytest -q
```

CI 的 "Ops Actuator tests" job 执行这条命令。`make test-actuator` 会连同 API 侧的修复、Activity worker 和 RBAC 测试一起运行。`tests/test_rbac_baseline.py` 校验随仓库发布的 Kustomize 和夹具 RBAC 以及出站端口。真实恢复测试需要一次性 `kind-opencitadel-patrol-*` context，仅限本地：

```bash
ACTUATOR_K8S_INTEGRATION=1 \
ACTUATOR_EVIDENCE_DIR=/absolute/path/to/evidence \
PATROL_DEMO_CONTEXT=kind-opencitadel-patrol-... KUBECONFIG=/path/to/disposable/kubeconfig \
uv run pytest -q tests/integration/test_operation_recovery.py
```

它会启动多个独立 MCP 进程，在一次 PATCH 成功后杀掉进程并扣下响应，检查并发调用、冲突键、回执保留、恢复证据缺失和日志权限丢失。`PATROL_RUN_REMEDIATION_FIXTURE=true ./scripts/run-patrol-fixtures.sh` 会创建集群，并与夹具 21 一起运行它（见 [demo/patrol](../demo/patrol/README.zh-CN.md)）。

## 相关文档

- [Ops Patrol 架构](../docs/architecture/ops-patrol.zh-CN.md)
- [Ops Patrol 运维手册](../docs/operations/ops-patrol.zh-CN.md)
- [教程 06](../docs/tutorials/06-ops-patrol.zh-CN.md)
- [治理](../docs/architecture/governance.zh-CN.md)
