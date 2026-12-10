# Runtime Policy 控制面

[English](runtime-policy-control-plane.md)

Runtime Policy 是类型化实时领域 Policy 设置的权威；Deployment Settings 仍持有
[配置来源](config-source-governance.zh-CN.md)所述的进程安全与维护限制。PostgreSQL 保存不可变、类型化 Revision 与一个原子
Head；Redis 只传递 Refresh Hint，永远不是事实来源。

![runtime policy](../assets/diagrams/runtime-policy.png)

## Policy Family

Execution Policy 使用 Snapshot Semantics。准入会把 Revision ID 与完整、已校验 Policy Snapshot
写入每个 Run，其中 Snapshot 只包含 Common 与该 Family 所需字段。Agent Limit、
Model Resilience、Activity Timeout、Memory 与 Knowledge
行为在 Retry、Approval、Restart、Replay 期间都不会漂移。

`governance.require_preview`（默认关闭）开启后，T2 工具调用在审批前必须有可用的工具预览，
否则直接以 `PREVIEW_REQUIRED` 拒绝、不请求审批也不发送。只有 Agent 定义 v4 与 v5 会实际执行预览；
仍固定在 v1–v3 的 Run 不跑预览，其审批卡对可预览工具显示 `preview_unavailable`，开启该项时
它们的 T2 调用一律被拒。
MCP 工具仅在服务端提供 `x-preview` 配套工具时才有预览，且需管理员把该配套工具归类为 Run
无需审批即可调用的读操作才会展示；否则审批卡显示 `preview_unavailable`（`read_not_permitted`）。
修复重启计划包含期望副本数，若审批后、发送前 HPA 调整了副本数，重启会停下（`TOOL_PREVIEW_CHANGED`，不发送）并按重算后的计划重新请求审批；能力基线变化或 Actuator 已拒绝该计划时提案仍会失败，需要重新发起。

第三阶段 Agent 字段（Execution Policy，按 Run 冻结；由 v3–v5 定义执行，固定在 v1/v2 的 Run
保持已发布行为）：

| 字段 | 默认值 | 作用 |
| --- | --- | --- |
| `agent.parallel_tool_calls` | 4（1..8） | 一轮内同时 active 的工具调用数 |
| `agent.max_tool_calls_per_round` | 16 | 一次模型回合可声明的调用数 |
| `agent.retrieval_mode` | `on_demand` | `always` 保留自动的 `retrieval:0` 前置检索；`on_demand` 与 `off` 跳过它（有 `kb_search` 工具时由模型按需检索） |
| `memory.recall_mode` | `always` | 首轮前召回记忆、按需召回或关闭 |
| `agent.plan_required`、`agent.plan_threshold_rounds` | 关、6 | 轮数上限超过阈值的 Run 在记录计划前各轮受计划门控 |
| `agent.tool_schema_budget_tokens`、`agent.tool_search_threshold` | 8192、12 | 何时把 deferred 工具收到 `tool_search` 之后 |
| `agent.code_tool_callbacks_max` | 50 | 单次 `code_execute` 可发起的工具回调数 |
| `agent.run_token_cap` | 2,000,000 | Run 级 token 上限（`RUN_TOKEN_CAP_EXCEEDED`） |
| `agent.max_attempts` | 3 | 可重试 Activity 的总尝试次数 |
| `agent.stream_reasoning_summary` | 关 | 把 provider 推理摘要发到进度流 |
| `agent.delegation.{max_depth, max_fanout, default_budget_fraction}` | 1、4、0.25 | 委派限制 |

这些字段只在取非默认值时进入规范化策略字节，因此第三阶段之前计算 hash 的 Revision 与 Run 快照仍能
校验通过。Operations Policy 新增实时设置 `delegation.auto_approve_read_only`（默认关闭）：开启后，
显式 `tool_allowlist` 只列只读工具的 `agent_delegate` 调用无需审批人即放行。只降低普通 T1 审批；
拒绝、T2 以及因安全评分上调的层级不变，Operations Policy 不可读时保留审批。

Operations Policy 使用 Live Semantics。Traffic Admission、Scheduler Action、Patrol
Admission/Remediation、Sandbox Allocation、Source Access、GC 或 Retention 开始前都必须读取新鲜、
已验证的 Head。策略收紧在下一个边界检查生效；已提交的领域历史仍保持可见。

### 第四阶段治理字段

Execution Policy（按 Run 冻结；与第三阶段字段相同，只在取非默认值时进入规范化字节，旧修订仍可校验）：

| 字段 | 默认 | 作用 |
| --- | --- | --- |
| `governance.tiers` | `baseline` | `baseline` 与第四阶段之前的审批规则等价（只有 T0/T1）；`template` 选用推荐模板（`manual_only` 外部写与 `irreversible` 效果为 T2） |
| `governance.cedar_revision_digest` | 无 | 已发布的工作区 Cedar 文本，追加在内置策略集之后；修订缺失或不可读时失败关闭（`POLICY_UNAVAILABLE`） |
| `governance.self_approval` | `policy` | `deny` 时即使策略允许也禁止请求者自批 |
| `governance.quorum` | 2（2..5） | T2 调用需要的不同审批人数 |
| `governance.on_expire` | `cancel_run` | 或 `decline_with_feedback` / `extend_once` |
| `governance.escalation.{at_fraction, chain, webhook_url}` | 0.75、`approver_group → team_owner → webhook`、无 | 未决审批的升级链；webhook 在发送时做 SSRF 校验 |
| `governance.require_preview` | 关 | 无可用预览的 T2 以 `PREVIEW_REQUIRED` 拒绝 |
| `safety.secret_scan` | 开 | 工具结果进入模型上下文前脱敏秘密片段 |
| `safety.injection_detector`、`safety.external_endpoint` | `heuristic`、无 | 可疑度写入上下文 manifest；`external`（Agent 定义 v5）还会把新的不可信文本交给端点分类（`safety.classify`）：分数 ≥ 0.75 时该轮工具层级提升一级，`tiers=baseline` 下不升到 T2，永不拒绝；分类器任何失败都回退到启发式分数 |

发布 Cedar 文本（`POST /api/admin/runtime-policy/cedar/revisions`）在同一事务内写入
`runtime_policy_cedar_revisions` 并新建引用其 digest 的 Execution 修订，因此 Run 随快照一起冻结 Cedar
修订。文本上限 256 KiB；发布时编译组合后的策略集，并拒绝与内置策略 `@id` 冲突的文本。

Operations Policy（实时，每个边界检查时读取）：

| 字段 | 默认 | 作用 |
| --- | --- | --- |
| `kill_switch.{tool_names, integration_ids, run_ids}` | 空 | 只拒绝的紧急名单，冻结与发送时都检查（`KILL_SWITCH`）；`run_ids` 匹配正在评估的 Run 及其委派来源的所有 Run，因此一个条目会停止该 Run 及其全部后代；修复动作只按 `run_ids` 匹配（`tool_names`/`integration_ids` 不会拦下修复；要停止全部修复用 `patrol.remediation=disabled`） |
| `egress_proxy.mode` | `denylist` | `allowlist` 时沙箱出站代理只放行 `source_access.url_allowlist` 中的主机（空表即无出站）；两种模式下私网与元数据地址始终拒绝 |
| `sandbox.runtime_class_name` | 空 | Kubernetes 沙箱 Pod 的 `runtimeClassName`（gVisor、Kata）；集群缺少该 RuntimeClass 时创建沙箱失败（`RUNTIME_CLASS_MISSING`；无法查询 API Server 时为 `RUNTIME_CLASS_PREFLIGHT_UNAVAILABLE`） |
| `sandbox.runtime_class_user_namespaces` | false | 运维声明（不做探测）：该运行时为 Chromium 提供可用的用户命名空间 |
| `sandbox.chromium_sandbox` | `auto` | `auto` 仅在上述声明为 true 时去掉 `--no-sandbox`；`enabled` 从不传；`disabled` 总是传 |

`SANDBOX_RUNTIME_CLASS_NAME`、`SANDBOX_RUNTIME_CLASS_USER_NAMESPACES`、`SANDBOX_CHROMIUM_SANDBOX` 只作为
首个 Operations 头的种子值；见[部署](../operations/deployment.zh-CN.md#治理平面配置第四阶段)。

## 完整性与一致性

每个 Revision 包含 Sequence、Schema Version、Canonical Digest、Author、Note 与 Timestamp。
Head 精确指向一个 Execution 与一个 Operations Revision，并携带单调递增 Version。Reader 验证：

1. 两个 Revision 均存在且 Family 正确；
2. Schema Version 受支持，Canonical Digest 一致；
3. Revision Pair 属于当前原子 Head；
4. 最近一次验证读取未超过 Staleness Window。

完整性异常与过度陈旧在 Fresh 行为边界 Fail Closed。初始化前存储不可用会阻止工作；
已验证读取后发生临时存储故障时，可在最大 Staleness Window 内继续使用缓存 Pair，
但 Readiness 仍报告 `runtimePolicy.unavailable`。持久 Policy/Integrity Error 立即拒绝。
Readiness 用稳定 Reason Key 区分这些情况。

## 变更模型

只有 Admin 可通过 `/api/runtime-policies/{execution|operations}/revisions` 创建并激活
Revision；成功 Create 会原子激活新 Revision，History/Restore 位于相同 Family Path。
写入携带 Expected Head Version，并使用 Compare-and-swap。
冲突返回当前 Head，且不丢弃调用方 Draft。Restore 是 Append-only：复制历史 Policy 形成新
Revision，再原子激活。

Admin UI 显式渲染每个有界类型字段，展示语义 Diff 与 History，Restore 前要求确认；Head
Conflict 时保留编辑，直到操作者显式 Reload。

## 进程生命周期

空库会得到显式初始 Execution Policy：知识库向量检索、重排、GraphRAG 与 OCR 默认关闭，
文本提取和关键词检索无需增强模型。管理员配置推理后可按需开启。这份初始策略独立于
Schema Version 1 的反序列化默认值，保留历史 Payload 与 Digest 兼容性。Bootstrap 不会
替换已有 Head 或重写 Revision。

API 与执行内核从 PostgreSQL 初始化 Reader；Migration Bootstrap 校验或 Seed 类型化
Revision/Head Pair。本地短 Refresh Interval
保证即使 Redis 故障也有传播上界。Fresh Execution Policy Read 在每次 Admission 尝试
PostgreSQL；Operations Read 在到期时刷新，并约束已验证缓存年龄。Refresh Hint 只降低
延迟，不包含 Policy Data。初始化与校验
成功前，进程拒绝依赖 Policy 的工作。

## Sandbox 边界

Deployment Settings 选择 Sandbox Driver、Image、Network、Proxy、Namespace 与 Broker Endpoint。
每个认证 Sandbox Create Request 携带活动 Operations Revision ID，以及封闭的
`SandboxContainerPolicy`（TTL、Memory、CPU、PID Limit）。Broker 用 Revision ID 标记资源，
不会从环境变量重建行为。

## 运维检查

- 监控每个进程的 Runtime Policy Readiness 与 Integrity Metric。
- Reader 接近最大 Staleness Window 时告警。
- 审计每次 Revision Create、Activation、Conflict 与 Restore。
- Head Conflict 表示并发管理，禁止盲重试覆盖。
- Revision Table 与 Head Table 必须一起备份和恢复。
