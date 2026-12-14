# Ops Patrol 架构

[English](ops-patrol.md)

Ops Patrol 是 OpenCitadel 以证据为先的基础设施巡检。**Patrol Pack** 声明探测什么、阈值是多少；独立部署的只读 **Ops Collector** 负责采集观测值；服务端以确定性方式计算全部断言，并持久化检查结果、Finding、报告和签名证据包。可选的 **Ops Actuator** 只提供三个已登记的写动作（重启、扩缩容、回滚），且只能在经过策略评估、按风险等级需要人工审批的正式 `remediation` Run 中执行，执行后自动复检。

通过与否不由模型判定，模型也拿不到任何 Collector 或 Actuator 工具。Pack 验证、巡检执行、定时触发、修复和复检全部是通用[执行内核](execution-kernel.md)上的 Run，没有巡检专用队列。

| 关注点 | 代码 |
| --- | --- |
| 领域契约（Pack、Run、Check、Finding、Remediation） | `api/app/domain/models/patrol.py` |
| 确定性断言引擎 | `api/app/domain/services/patrol_assertion_engine.py` |
| Pack 生命周期与验证 | `api/app/application/services/patrol_pack_service.py` |
| Run 准入、定稿、复检结算 | `api/app/application/services/patrol_run_service.py` |
| Collector 客户端（能力、dry run、采集） | `api/app/application/services/patrol_collector_validator.py` |
| 内核 Activity `patrol.execute` / `patrol.validate` | `api/app/application/execution/activities/patrol.py` |
| `patrol` / `remediation` 族的工作流计划 | `api/app/application/execution/decisions/patrol.py` |
| 修复生命周期 | `api/app/application/services/patrol_remediation_service.py` |
| 修复 Activity `remediation.execute` | `api/app/application/execution/activities/remediation.py` |
| 报告 / 证据 ZIP / 保留期 | 同目录下 `patrol_report_service.py`、`patrol_evidence_service.py`、`patrol_retention_service.py` |
| 内置模板 | `api/app/application/patrol_templates/` |
| HTTP 路由 | `api/app/interfaces/endpoints/patrol_routes.py` |
| Collector 服务 | `ops-collector/src/opencitadel_ops_collector/` |
| Actuator 服务 | `ops-actuator/src/opencitadel_ops_actuator/` |

## 读路径

![Ops Patrol 读路径](../assets/diagrams/patrol-read-funnel.png)

每一层都收窄能流到下一层的内容：

1. **原始信号。** Collector 的 ServiceAccount 只能在允许的命名空间内对工作负载、Pod、日志、事件、Service、PVC、Job、CronJob 执行 `get/list/watch`，外加 Node（`deploy/kustomize/ops-collector/rbac.yaml`）。HTTP、TLS、Prometheus、备份和 TCP 目标只有管理员在 Collector 环境变量里登记后才存在。
2. **Collector 白名单。** 9 个固定 MCP 工具（`get_capabilities` 加 8 个探针）。探针只接受登记 id（`query_id`、`probe_id`、`backup_id`、`dependency_id`）或白名单命名空间，绝不接受原始 URL、PromQL、路径或命令。输出先脱敏（`redaction.py`）、再限界（`limits.py`：默认 64 KiB、200 行/项、单字符串 32 768 字符），封装进 `CollectorEnvelope`：状态为 `ok | error | unavailable | denied`，带稳定的 `CollectorErrorCode`，证据项的 `sha256` 是规范化 `data` JSON 的摘要（`contracts.py: evidence_for`）。
3. **平台闸门。** `MCPPatrolCollectorValidator.collect` 只调用每个启用检查指定的探针工具，参数取 Pack 冻结值，超时取 `defaults.timeout_seconds`。随后 `PatrolRunService.finalize_run` 拒绝未知或重复的检查 id、超过 `max_evidence_items` 的证据引用、`target_ref` 与 Pack 不一致的证据；只有当证据的 `sha256` 等于服务端自己对观测值算出的哈希且 `ref` 以 `collector://evidence/` 开头时，才标记为 `verified`。该标记从不接受外部输入。
4. **断言引擎。** `PatrolAssertionEngine.evaluate` 通过安全的 `$.a.b` 路径子集取字段，套用 14 种运算符之一。数值比较要求两边类型一致（布尔不算数值）；字段缺失即断言失败。
5. **Finding。** 每个 `warn`、`fail` 或 `error` 检查结果都会新建或刷新一个按指纹去重的 Finding。
6. **产出。** Markdown 报告产物、Prometheus 指标、站内通知及可选外部通道、可下载的签名证据 ZIP；Kubernetes 类检查还可以发起修复提案。

## Patrol Pack

Pack（`patrol_packs`）归属个人或团队工作区，引用一条 MCP 服务器记录（`mcp_server_id`，即 Collector），并持有带版本的 `PatrolPackConfig`：

| 字段 | 约束 |
| --- | --- |
| `schema_version` | `1` |
| `target_ref` | 必须等于 Collector 的 `OPS_COLLECTOR_TARGET_REF`；`target_ref` 不同的证据会被拒绝 |
| `timezone` | IANA 时区名 |
| `schedule` | `cron` 只支持每日 `minute hour * * *`；`enabled` 默认 `false` |
| `scope` | `cluster`、1–50 个不重复的 `namespaces`、`environment` 取 `dev`/`staging`/`production` |
| `defaults` | `timeout_seconds` 1–120（30）、`run_timeout_seconds` 1–1800（900）、`max_evidence_items` 1–50（10） |
| `checks` | 1–100 个检查，id 为不重复的 kebab-case，至少启用一个 |
| `notify_channels` | 最多 10 个通道，复用定时任务的通道模型（MCP、webhook、email）；为空即仅站内通知 |

每个检查指定一个探针（`tool`、`args`、`output_schema_hash`）、一个或多个断言、`severity_on_fail`（`warning`/`critical`）、`required_evidence`（取自 `summary`、`resource_refs`、`raw_probe_response`、`log_excerpt`、`metric_sample`、`tls_chain`、`backup_metadata`、`collector_result`）以及可选的 `runbook_ref`。

断言运算符：`eq`、`ne`、`gt`、`gte`、`lt`、`lte`、`in`、`not_in`、`contains`、`regex`、`empty`、`not_empty`、`age_lt_seconds`、`age_lte_seconds`。`regex` 不超过 256 字符，禁止环视和反向引用。每个断言失败时记为 `warn` 或 `fail`（`status_on_failure`）。

两个内置模板由 `load_patrol_template`（`api/app/application/patrol_templates/__init__.py`）加载；请求里的 `config` 键覆盖模板顶层键，凡带 `namespace` 参数的探针都会被改写为 scope 的第一个命名空间：

| 模板 id | 检查项 |
| --- | --- |
| `kubernetes-baseline-v1`（默认） | 10 项：工作负载可用性、重启突增、Pending/失败/过期工作负载、告警事件、节点/PVC 压力（`pvc-utilization` 查询）、5xx 比例（`app-5xx-ratio`）、TLS 到期（`primary-tls`）、备份新鲜度（`primary-database`）、依赖健康（`primary-dependencies`）、端点健康（`primary-endpoint`） |
| `compose-services-baseline-v1` | 对 `primary-endpoint` 和 `demo-console` 做 `http_probe` 健康/状态码/时延/响应指纹检查，并对 `primary-dependencies`、`demo-console-tcp` 做 `dependency_status` |

### Pack 生命周期

| 状态 | 进入方式 | 说明 |
| --- | --- | --- |
| `draft` | 创建、任何编辑、或验证通过 | 编辑必须带当前 `version`，版本号加一，清空验证结果并停用关联的定时任务 |
| `validating` | 静态检查通过后的 `POST .../validate` | 准入一个 `patrol` Run（`operation=validate`） |
| `invalid` | 静态或在线验证失败，或验证 Run 未出结果就结束 | `validation_summary.errors` 列出原因（内核 Run 失败或取消时为 `Validation Run terminated: <code>`） |
| `active` | `POST .../activate` | 仅当 `last_validated_version == version` 且 summary 为 `ok` 时允许；若 `schedule.enabled` 则启用定时任务 |
| `paused` | `POST .../pause` | 停用定时任务 |

删除为软删除，仅允许在 `draft`、`invalid`、`paused` 状态下进行。

**静态验证**（`_validate_static`）在以下情况失败：MCP 服务器已停用；`get_capabilities` 或任一启用探针工具缺少恰好为 `capability=integration_read`、`effect=read_only`、`idempotency=safe`、`approval=never` 的工具策略；探针 `namespace` 不在 `scope.namespaces` 内；探针参数含 `url`、`promql`、`query`、`command` 或 `script`。

**在线验证**在内核中执行（`PatrolValidationActivityHandler`）：先调用 `get_capabilities`，再做只读 dry run，每个不同的 `(tool, args)` 组合只调用一次。只有 dry run 全部 `ok`、所有启用探针都在 `enabled_tools` 中、且每个检查的 `output_schema_hash` 等于 Collector 公布的哈希时，Pack 才算有效。`overall_capability_hash` 和 `enabled_tools` 写入 `validation_summary`；过期结果（版本或验证 Run 已变）会被丢弃。

## Patrol Run

| 状态 | 含义 |
| --- | --- |
| `running` | 已准入；触发时直接写成 `running`（枚举里的 `queued` 同样按活跃处理） |
| `completed` | 全部启用检查通过 |
| `completed_with_findings` | 至少一个 `warn`、`fail` 或 `error` |
| `failed` | 内核 Run 在定稿前结束（`RunFailed`）；由正式投影器写入状态和 `summary.error_code`（内核失败码），不补写检查结果或 Finding |
| `cancelled` | `POST /api/patrol-runs/{id}/cancel`（同时提交 `CancelRun` 命令），或投影器收到 `RunCancelled` |

触发类型：`manual`（必须带 `Idempotency-Key` 头，重复键返回已有 Run）、`schedule`（定时任务准入一个 `automation` Run，其子 Run 为 `patrol` Run）、`replay`（仅当部署设置了 `PATROL_FIXTURE_REPLAY_ENABLED` 且 `ENV` 不是 `production`）、`remediation`（复检）。以下情况准入失败：Operations Policy 为 `patrol.admission=paused`；Pack 不是 `active`；Pack 已有 `queued`/`running` 的 Run（部分唯一索引 `uq_patrol_runs_active_pack` 兜底）；没有已验证的能力哈希；会话配额耗尽。

准入时把 Pack 复制成不可变的 `pack_snapshot`（配置、MCP 服务器 id、能力哈希、启用工具、属主/团队）。`PatrolExecutionActivityHandler` 读取快照、采集，然后调用 `finalize_run`：

- 能力哈希与快照不一致时拒绝（`collectorCapabilityMismatch`）；
- 评估每个配置的检查（启用检查缺结果为 `error`/`RESULT_MISSING`；探针非 `ok` 为 `error` 并带 Collector 错误码，无错误码时为 `PROBE_FAILED`，MCP 调用本身失败时为 `COLLECTOR_CALL_FAILED`；必需证据缺失或未通过校验为 `error`/`EVIDENCE_INCOMPLETE`）；这些 error 的严重度固定为 `warning`，断言失败时 `warn`→`warning`、`fail`→`severity_on_fail`；停用检查记为 `skipped`；
- 在同一事务内写入 `patrol_check_results`、更新 Finding、若为复检则结算关联修复、计算计数与 `evidence_completeness`（非 skipped 检查中证据完整的占比）、完成会话并排入终态通知；
- 事务提交后把报告渲染成名为 `patrol-{run_id}.md` 的 `doc` 产物（标题为中文）并记录指标。产出失败写入 `summary.output_error`，不改变结论。

该 Activity 声明为幂等：定稿以 `submission_idempotency_key` 为键，重放时原样返回已完成的 Run。

## Finding

Finding 指纹是 `[pack_id, check_id, target_ref, "", 第一个断言 id 或错误码]` 的 `sha256`（`patrol_fingerprint`）。若已有相同指纹的 `open` Finding，则把它挂到新 Run、`occurrence_count` 加一并刷新 `last_seen_at`、严重度和摘要；否则新开一个。操作员可将 Finding 置为 `acknowledged`、`resolved` 或 `false_positive`（必须填原因）。非审计员打开 Run 详情会写入 `first_reviewed_at`；`GET /api/patrol-packs/{id}/metrics` 给出 30 天样本数、定时成功率、Finding 与误报数、复核时长中位数（分钟）。

## 证据包

`GET /api/patrol-runs/{id}/evidence`（`PatrolEvidenceService.build_package`）以 Run 会话的证据包为底，去掉其 manifest 和签名，再加入 `patrol/run.json`、`patrol/pack-snapshot.json`、`patrol/check-results.json`、`patrol/findings.json`、`patrol/report.md`、`patrol/evidence-index.json`。`manifest.json` 包含 `schema_version`、Run 与会话 id、`generated_at`、每个成员（含 `signing-keys.json`）的 SHA-256 以及 `signing_key_id`。`signatures.json` 带活跃 `evidence_signing_keys` 密钥的 Ed25519 签名（未预置时 API 首次启动自动生成），另外总有一个以 `AUDIT_SIGNING_KEY` 为密钥、对 manifest 原始字节计算的 HMAC-SHA256；`chain-signature.txt` 重复该 HMAC。每次下载都写入带 manifest 摘要的 `patrol_evidence_downloaded` 审计记录。签名密钥环见[安全](security.md)。

## 修复

![审批修复时序](../assets/diagrams/patrol-remediation-sequence.png)

### 提案

`POST /api/patrol-findings/{finding_id}/remediations`（请求体 `{action, params, workload?}`）调用 `PatrolRemediationService.propose`，要求：

- Finding 为 `open` 或 `acknowledged`，且没有未终结的修复（部分唯一索引 `uq_patrol_remediations_active_finding` 兜底）；
- 检查的探针工具以 `k8s_` 开头；其他探针没有任何动作；
- `params` 在白名单内：`restart_workload`、`rollback_workload` 不接受参数，`scale_workload` 需要正整数 `replicas`；
- 探针参数里有 `namespace`，workload 来自请求覆盖值或探针的 `workload` 参数（kind 取探针 `kind` 参数，默认 `Deployment`）；
- 存在一个名字恰为 `ops-actuator`、可见性为 global 且已启用的 MCP 服务器（用不带工作区 scope 的 `get_by_name` 查找），返回非空 `overall_capability_hash`，其能力清单 `schema_version` 为 2、`target_ref` 等于 Pack 的值、`effect_contract`（`version` 2、`execute`、`resolve=get_operation`、`target_identity=get_target`），且 `enabled_tools` 含所请求的动作和 `get_operation`/`get_target`；
- `get_target` 返回的命名空间、workload、kind、`target_ref` 与提案一致，并给出当前 UID。

随后冻结操作身份：`idempotency_key = rem:{id}`、`actuator_operation_id = id`、Actuator 能力哈希、目标 UID，以及 `actuator_payload_digest`（对 `action, target_ref, namespace, workload, kind, target_uid, parameters` 求 SHA-256）。Operations Policy 为 `patrol.remediation=disabled` 时拒绝提案。修复以提案用户、提案工作区的身份交给策略引擎评估（见[治理](governance.md)），`deny` 即拒绝。只读的 `plan_operation` 生成计划（`before_snapshot`、`planned_patch`、`impact_summary`，以及覆盖动作、目标、能力哈希、基线 `uid/generation/replicas/template_sha256` 和补丁的 `plan_digest`）；计划不可用且等级为 T2、治理要求 `require_preview` 时，以 `PREVIEW_REQUIRED` 拒绝。最后准入一个会话和一个 `remediation` Run（父 Run 与关联 id 都是巡检执行 Run），冻结的裁决和计划写进其摘要绑定的输入。

### 审批路由

`patrol_plan`（`decisions/patrol.py`）按记录的等级路由唯一的 `remediation.execute` 步骤：T0 无需审批；T1/T2 发起审批并附计划卡片（计划摘要，加不超过 2048 字符、经清洗和凭据脱敏的说明）；T3 不发审批，由 Activity 直接拒绝；裁决无法读取时按 `POLICY_UNAVAILABLE` 失败关闭。被拒绝或过期的审批永远到不了 Activity，Actuator 调用次数保持为零。

### 执行

该 Activity 不是幂等的：操作一旦被占用或其 effect 日志离开 `prepared` 状态，重跑直接进入恢复。首次发送前，`RemediationActivityHandler` 依次检查：`patrol.remediation` 为 `enabled`（`propose_only` 只允许提案，不允许执行）；kill switch 没有命中修复 Run 或巡检执行 Run；第二次策略评估与记录的裁决一致（否则 `POLICY_DRIFT`）；重算已批准的计划且未变化（变化时抛 `TOOL_PREVIEW_CHANGED` 并带新卡片供重新审批，次数受预览变更上限约束；重算本身失败为可重试的 `TOOL_PREPARATION_FAILED`，不算漂移）；写参数中不含凭据样式内容（`CREDENTIAL_LEAK_BLOCKED`）。随后 `PatrolRemediationService.execute` 重算参数哈希（`PARAMS_TAMPERED`），要求实时 Actuator 能力哈希等于基线（`CAPABILITY_DRIFT`），在行锁下把提案从 `proposed` 推进到 `executing`，并经内核 effect store（`provider_identity=ops-actuator`）只发送一次写操作。

Actuator 的响应只有作为绑定回执才被接受：envelope 和 receipt 都必须复述 operation id、payload digest、key digest、目标和动作，且引用的 `actuator://operations/{id}/receipts/{rev}` 证据哈希必须与回执一致、未过期。结果：

| 修复状态 | 含义 |
| --- | --- |
| `proposed` | 等待审批 |
| `executing` | 已占用发送权 |
| `executed` | 回执 `applied` 且带执行后观测；待复检 |
| `unknown` | 结果未被证明（响应丢失 `ACTUATOR_OUTCOME_UNKNOWN`、`ACTUATOR_RECEIPT_INVALID`、`ACTUATOR_RESOLVE_UNAVAILABLE`、已应用但缺执行后观测 `ACTUATOR_RESULT_MATERIAL_MISSING`、证据矛盾 `ACTUATOR_EVIDENCE_CONFLICT`）；只能由内核 effect reconciler（lane `execution-effects`）用 `get_operation` 查清，绝不二次写 |
| `verified` | 复检通过；原 Finding 由 `system:remediation` 置为 `resolved` |
| `failed` | 回执 `not_applied`、发送前被拒（`PARAMS_TAMPERED`、`CAPABILITY_DRIFT`、`CREDENTIAL_LEAK_BLOCKED` 等）、修复 Run 在 `executing` 时终止，或复检失败/中止 |
| `cancelled` | 修复 Run 在仍为 `proposed` 时结束（审批被拒或过期、Run 被取消），由投影器写入；审批被拒时记为 `not_sent` |

### 复检

进入 `executed` 后，`_ensure_recheck` 准入一个 `trigger_type=remediation`、幂等键 `recheck:{remediation_id}` 的巡检 Run，使用原 Run 的 `pack_snapshot` 和能力哈希（之后的 Pack 编辑改变不了要验证的问题）。派发最多重试 5 次，退避 `30 × 2^(n-1)` 秒（派发失败记 `recheck_dispatch_failed`）；内核 lane `patrol-recheck`（`reconcile_rechecks`）补派遗漏的复检，并结算被投影器结束的复检 Run，`POST /api/patrol-remediations/{id}/retry-recheck` 会清零计数并强制派发一次。结算只看被修复的那个检查：`pass` → `verified`；否则 `failed`，错误码为 `recheck_failed`、`recheck_definition_mismatch`、`recheck_result_missing`，或复检 Run 失败/取消时的 `recheck_aborted`。

## Ops Actuator 契约

Actuator（`ops-actuator/`）提供 `get_capabilities`、`get_target`、`get_operation`、`plan_operation`（均只读）和写工具 `restart_workload`、`scale_workload`、`rollback_workload`。每个写工具都要求 `idempotency_key`、`operation_id`、`payload_digest`、`target_uid`；命名空间不在白名单、workload 未登记或 kind 不符（回滚只支持 Deployment）、`replicas` 超出登记上下限、摘要重算不一致，都会被拒绝。`OPS_ACTUATOR_JOURNAL_NAMESPACE` 中的 ConfigMap 日志在发送前保存绑定和预备补丁；按目标的闸门串行化操作；补丁带 `opencitadel.io/operation-id`、`opencitadel.io/payload-digest` 注解，并以原 UID 和 `resourceVersion` 为前提条件。回执永不删除。详见 [ops-actuator/README.zh-CN.md](../../ops-actuator/README.zh-CN.md)。

## 租户隔离

- `patrol_packs` 是 PostgreSQL 行级安全下的私有根表；`patrol_runs`、`patrol_check_results`、`patrol_findings`、`patrol_remediations` 通过父表继承可见性（`api/app/infrastructure/security/tenant_rls.py`）。
- 仓储层再按 owner scope 过滤：团队工作区看到本团队的 Pack，个人工作区只看到该用户名下无团队的 Pack（`db_patrol_repository.py`）。
- 创建和编辑 Pack 时用调用者的 scope 解析 Collector；工作区看不到的服务器返回 `targetScopeDenied`。
- 所有写路由都依赖 `require_non_auditor`；审计员可以读 Run、下载证据，其读取不写入 `first_reviewed_at`。
- 每套 Collector/Actuator 部署对应一个 `target_ref`；Pack 只能消费带自己 `target_ref` 的证据。

## 保留期

`PatrolRetentionService.cleanup` 由执行内核的调度循环在 `PATROL_RETENTION_LEASE_KEY` 租约下执行，读取活跃 Operations Policy 的 `patrol_retention`：

| 键 | 默认 | 范围 | 作用 |
| --- | --- | --- | --- |
| `run_days` | 30 | 1–90 | 删除早于此的已结束 Run |
| `finding_days` | 30 | 1–90 | 删除最后出现早于此且非 `open`/`acknowledged` 的 Finding |
| `collector_evidence_days` | 7 | 1–90 | 清空较早检查结果的 `evidence_refs` |
| `cleanup_batch_size` | 100 | 1–1000 | 每轮每类最多处理的行数 |

被 open/acknowledged Finding 或未终结修复引用的行永远不动。审计记录不在巡检保留期范围内。

## Operations Policy 开关

| 键 | 取值 | 默认 |
| --- | --- | --- |
| `patrol.admission` | `accepting`、`paused` | `accepting` |
| `patrol.remediation` | `disabled`、`propose_only`、`enabled` | `disabled` |

两者都在使用时刻（准入、提案、发送）以 `require_fresh=True` 读取，新修订版无需重启即生效。

## HTTP API

所有路由都在 `/api` 下，需要已认证的工作区上下文；写路由拒绝审计员。

| 方法与路径 | 用途 |
| --- | --- |
| `GET/POST /patrol-packs` | 列表 / 创建（`template_id` 或完整 `config`） |
| `GET/PATCH/DELETE /patrol-packs/{id}` | 读取 / 带 `version` 编辑 / 软删除 |
| `POST /patrol-packs/{id}/validate`、`/activate`、`/pause` | 生命周期 |
| `POST /patrol-packs/{id}/trigger` | 手动 Run；必须带 `Idempotency-Key` 头 |
| `GET /patrol-packs/{id}/metrics` | 30 天产品指标 |
| `GET /patrol-runs`、`GET /patrol-runs/{id}` | 列表（过滤 `pack_id`、`status`、`created_from`、`created_to`）/ 详情，含检查结果和 Finding（`allowed_actions`） |
| `GET /patrol-runs/{id}/evidence` | 签名 ZIP |
| `POST /patrol-runs/{id}/cancel`、`/replay` | 取消 / 夹具重放 |
| `POST /patrol-findings/{id}/acknowledge`、`/resolve`、`/false-positive` | Finding 处置（`reason`） |
| `POST /patrol-findings/{id}/remediations` | 提案 |
| `GET /patrol-runs/{id}/remediations`、`GET /patrol-remediations/{id}` | 读取修复 |
| `POST /patrol-remediations/{id}/retry-recheck` | 强制派发复检 |

## 可观测性

| 指标 | 标签 |
| --- | --- |
| `opencitadel_patrol_runs_total` | `status`、`trigger_type` |
| `opencitadel_patrol_run_duration_seconds` | — |
| `opencitadel_patrol_check_results_total` | `check_id`、`status` |
| `opencitadel_patrol_findings_total` | `severity`、`status` |
| `opencitadel_patrol_evidence_completeness_ratio` | — |
| `opencitadel_patrol_collector_errors_total` | `code` |
| `governance_remediation_transitions_total` | `to_status` |

`opencitadel_patrol_*` 指标在 Run 定稿时记录；被投影器置为 `failed` 或 `cancelled` 的 Run 不计入。

审计动作包括 `patrol_pack_*`、`patrol_run_triggered`、`patrol_result_submitted`、`patrol_run_finalized`、`patrol_run_cancelled`、`patrol_run_review_started`、`patrol_finding_decided`、`patrol_evidence_downloaded`、`patrol_remediation_proposed`、`patrol_remediation_policy_denied`、`patrol_remediation_executing`、`patrol_remediation_operation_observed`、`patrol_remediation_rejected_before_send` 和 `patrol_remediation_recheck_*`。见[可观测性](../operations/observability.zh-CN.md)。

## 相关文档

- 部署与运维手册：[operations/ops-patrol.zh-CN.md](../operations/ops-patrol.zh-CN.md)
- 上手教程：[tutorials/06-ops-patrol.zh-CN.md](../tutorials/06-ops-patrol.zh-CN.md)
- 服务：[ops-collector](../../ops-collector/README.zh-CN.md)、[ops-actuator](../../ops-actuator/README.zh-CN.md)、夹具实验室 [demo/patrol](../../demo/patrol/README.zh-CN.md)
