# 治理平面

[English](governance-plane.md)

治理是 Run/Activity 协议的一部分。模型可以提出 Tool Call，但不能自行暴露、批准或执行能力。

## 端到端路径

![governance sequence](../assets/diagrams/governance-sequence.png)

## 能力收窄

一个可调用工具必须通过全部边界：

1. 平台注册与明确 `ToolExecutionPolicy`；
2. 认证 Role、OwnerScope 与 Operator Domain；
3. Run Family/Mode；
4. 已选 Skill `allowed_tools` 与 MCP/A2A Server Ref；
5. Model 调用前的 Exposure Filter；
6. Activity 执行时再次 Lookup 与 Policy Validation。

缺失 Policy 默认采用 `capability=unknown`、`effect=interactive`、
`idempotency=unknown`、`approval=always`。Skill 只能收窄已有权限。

## Effect 与审批契约

Policy 声明 Capability、Effect（`read_only`、`workspace_write`、`external_write`、
`interactive`）、Idempotency、Approval Mode 与 Concurrency Group。Model-call Activity 把
服务端得出的 `requires_approval` 与 Risk Summary 写入持久 Model Result；纯 Agent Decision
验证这些字段后才能请求 Tool Activity。

Approval 是带稳定 Run/Approval/Subject Activity 身份的正式 Event 与 Projection。Decision
Endpoint 记录 Actor、Status、Time 与 Feedback。Reject、Expiry、Cancellation、重复 Decision、
错误 Owner 的 Decision 都不会调用 Provider。

审批是闭环，而非无限等待：

- **收件箱。** `GET /api/approvals?status=pending` 列出调用方的待审批（也可选
  `approved`/`rejected`/`cancelled`/`expired`），范围限定于当前个人/团队工作区。省略 `status`
  返回全部状态；分页使用 `limit`（默认 50、最大 200）与 `offset`。专用决策入口是
  `POST /api/approval-batches/{approval_id}/commands/decide`。
- **通知。** Run 触发 `ApprovalRequested` 时，正式投影器发送持久通知，审阅者无需轮询即被提醒。
- **超时。** 请求审批时会调度一个持久的自取消超时命令。触发后审批进入终态 `expired`
  （`ApprovalExpired` Event），Run 离开等待状态，且绝不调用 Provider。窗口由 Operations
  Policy 的 `approval.ttl_minutes` 字段（默认一天）控制，而非环境变量。到期以
  `approval_expired` 原因取消 Run。

## Invocation 安全

每个 Tool Request 都有唯一 Activity/Invocation Identity。两次有意的同参调用不会合并为一个
Invocation。Claim Generation 隔离过期 Worker。外部 Effect 不确定的调用在 Crash 后不会盲目
重试，而进入显式 Unknown-Outcome Resolution。物理容量的 Unknown Outcome Hold 在
Reconciliation 确认结算前持续保留；UI 超时不能释放它。

Argument 与大 Result 使用 Object Reference/Digest。Public Event 只包含有界脱敏 Summary。
Workspace Write 位于 Session Sandbox；External Write 在 Provider 支持时仍使用其 Idempotency Key。

## 第三阶段 Agent 能力的治理触点

第三阶段改变的是「提议什么、如何决定」，不改变「谁可以审批」（层级、法定人数、升级链与 Cedar
策略属于第四阶段）：

- **审批批次。** 同一轮需审批的调用共用一张 `ApprovalBatch`，但仍逐 Invocation 决定，各自绑定自己的
  `ToolApprovalSubject` digest；批量决定中任一 digest 过期则整体拒绝。`declined_with_feedback` 把审批人
  的文字作为 `TOOL_DECLINED` 结果回填模型，Run 继续。批次未决期间，本轮无需审批的调用继续执行。
- **暴露不等于授权。** `tool_search` 命中的 deferred 工具只是对模型可见；每次调用在执行时仍要通过查找、
  授权与策略检查。调用未暴露的工具得到失败结果，永不发送。
- **委派只收窄。** 子 Run 的工具集为父 Run 工具与委派 allow-list 的交集，授权是父 Run 授权的子集。子 Run
  的审批在收件箱中按根 Run 聚合（`group_by=root_run`），附简报与 lineage。取消或撤销父 Run 会级联到子 Run。
- **程序化调用。** `code_execute` 的回调在父 Invocation 冻结的 scope 与授权下逐个复核；代码中只能调用只读
  或 `native_safe` 工具（否则 `TOOL_NOT_CALLABLE_FROM_CODE`），脚本无法触达需要审批的写操作。
- **MCP 输入请求。** 服务端 elicitation 以澄清卡呈现给请求者，永不自动应答，也不是审批；凭据类字段直接
  decline。
- **技能。** 通过 `skill_load` 加载技能只能收窄工具集。

## 策略面（第四阶段）

第四阶段用逐 Invocation 评估的 Cedar 策略集决定「谁可以审批什么」。

- **风险层级。** 每次评估得到一个 `RiskTier`：`T0` 免审批执行，`T1` 需一人审批，`T2` 需不同审批人
  达到法定人数（`governance.quorum`，默认 2，上限 5），`T3` 直接以 `POLICY_DENIED` 拒绝、不产生审批。
  Cedar 只有 Allow/Deny，因此策略集分四个 stage（`invoke`、`auto`、`single_approval`、
  `self_approval`）评估，结果映射为层级与自批标志。工具事实（effect、capability、暴露层级、集成）在
  `context.tool`；工具标注 `x-policy-visible` 的参数只能经类型化的 `context.args_view` 槽位（`amount`、
  `currency`、`recipient_domain`、`namespace`、`target_host`、`path_prefix`）进入 Cedar。
- **基线与模板。** `governance.tiers=baseline`（默认）与第四阶段之前的 `requires_approval()` 行为等价：
  原来需要审批的调用一律 T1，其余 T0，不产生 T2/T3。`governance.tiers=template` 选用推荐模板：只读与
  `native_safe` 工具 T0，其余写入 T1，`manual_only` 外部写与一切 `irreversible` 效果（含修复 rollback）
  T2。工作区 Cedar 文本追加在内置策略集之后，永远不能去掉内置 `forbid`，其 `@id` 不得与内置 id 冲突。
  管理员在 `/api/admin/runtime-policy/cedar` 下编辑、校验、模拟与发布（`GET`、`POST /validate`、
  `POST /simulate`、`POST /revisions`）。模拟使用与运行时相同的组合策略集，返回决定与命中策略 id，
  不发任何外部请求、不写事件。
- **按 Invocation 冻结。** 决定在轮次声明时冻结（`PolicyEvaluated`：tier、策略修订 digest、策略输入
  digest、命中 id），之后发布的新修订只影响新 Run。发送时再评估一次，tier 或 digest 不一致则以
  `POLICY_DRIFT` 停靠、不发送。Cedar 修订缺失或不可读时失败关闭（`POLICY_UNAVAILABLE`）。
- **Kill switch。** Operations Policy 的 `kill_switch`（`tool_names`、`integration_ids`、`run_ids`）在冻结
  与发送时都实时读取，已批准的调用同样会被拦下（`KILL_SWITCH`，不发送）。它只能拒绝。`run_ids` 条目会停止该
  Run 及其委派出的全部 Run。修复动作只按 `run_ids` 匹配（`tool_names`、`integration_ids` 不会拦下修复）；
  `patrol.remediation=disabled` 停止全部修复。生效延迟受策略
  刷新间隔（5 秒）约束，读取超过 30 秒未刷新则失败关闭。
- **谁能审批。** T2 永不自批；个人空间无法满足法定人数（评估时 `QUORUM_UNSATISFIABLE`）。`baseline`
  下团队任一成员都可决定，请求者可自批 T1，除非 `governance.self_approval=deny`。`template` 下只有团队
  OWNER/ADMIN 或团队审批组（`/api/teams/{team_id}/approver-groups`）成员有资格，T1 请求者自批得到
  `SELF_APPROVAL_FORBIDDEN`，策略显式允许时放行。资格判定覆盖单个、批次与修复审批，并对法定人数的每一票
  复核：已离开团队、被停用或成为审计员的用户的票被丢弃；同一审批人再投被拒（`QUORUM_DUPLICATE_APPROVER`）。
- **服务密钥审批（仅 T1）。** 持 `approvals:decide` 的密钥（`POST /api/service/approval-batches/{approval_id}/commands/decide`）
  以自身身份 `service_key:<id>` 决定——命令 actor、`ApprovalDecided` actor 与审计 `actor_user_id` 均为它，
  审计 `metadata.approver` 记录密钥 id 与其所有者。只能决定只需一人审批的 T0/T1；T2/T3、法定人数审批、
  没有冻结 tier 的审批以及澄清请求一律返回 `APPROVER_NOT_ELIGIBLE`，`data.reason` 给出类型化原因
  （`SERVICE_KEY_TIER_NOT_ALLOWED`、`SERVICE_KEY_QUORUM_NOT_ALLOWED`、`SERVICE_KEY_KIND_NOT_ALLOWED`）。
  密钥须绑定该审批所在团队，或是个人空间所有者的未绑定密钥（否则 `SERVICE_KEY_SCOPE_MISMATCH`）。它按上述规则
  以所有者的资格判定（同一审批人锁下读取；所有者无资格时 `SERVICE_KEY_OWNER_NOT_ELIGIBLE`），由 Run 请求者
  创建的密钥视同请求者：禁止自批时返回 `SELF_APPROVAL_FORBIDDEN`。密钥与其所有者至多算一名审批人。
  scope 必须显式声明：`legacy_full` 密钥没有审批权（`SERVICE_KEY_SCOPE_MISSING`）。决定事务内会以共享锁重读密钥，
  先提交的撤销或过期使决定被拒（`SERVICE_KEY_REVOKED`），之后的撤销会等待该决定提交。
- **升级与过期。** 未决审批沿 `governance.escalation.chain`（`approver_group` → `team_owner` → `webhook`）
  升级，第一级在 TTL 的 `at_fraction`（默认 75%）处触发（`ApprovalEscalated`）。webhook URL 在发送时按
  出站 SSRF 策略校验，载荷只含标识与 tier，至少一次投递且有总时限。`governance.on_expire` 取值
  `cancel_run`（默认，行为不变）、`decline_with_feedback`（模型收到 `TOOL_DECLINED`，Run 继续）或
  `extend_once`（`ApprovalExtended`，再到期则 decline）。
- **审计与决定同事务。** 每个决定（单个、批次、计票、被聚合拒绝的决定）在同一事务写入审批审计行，审计
  写失败则决定回滚。内核带退避地把审计行投递到审计链，失败 10 次后搁置该行
  （`execution_approval_audit_parked_rows`）。预览变化导致的审批作废是内核事实（Run 哈希链事件流中的
  `ApprovalSuperseded`），不写 outbox 行；被作废的审批保留自己的决定审计行，重新审批的决定审计行带
  `preview_changed: true`。
- **Preview。** 支持预览的工具（`file.write` diff、MCP `x-preview` 配套工具 dry run、修复的 Actuator
  计划）产出 `PreviewProduced`；preview digest 属于审批主题。发送时预览不同则不发送、回到审批：发送以
  `TOOL_PREVIEW_CHANGED` 结算，`ApprovalSuperseded` 作废旧审批（之后不再授权任何发送），重新预览（修复
  直接带上重算的计划），并为同一 invocation 发起绑定新 preview digest 的单个新审批。审批卡标注「预览自
  上次审批后已变化」（`preview_changed`），法定人数与审批人资格重新判定，决定照常写审计。新审批通过后才
  发送，发送时再次重算。连续变化 3 次则以 `TOOL_PREVIEW_UNSTABLE` 失败；重算本身出错仍是可重试的
  `TOOL_PREPARATION_FAILED`。`governance.require_preview=true` 时无可用预览的 T2 调用以
  `PREVIEW_REQUIRED` 拒绝。预览绝不泄露 Run 读取策略会拒绝的内容。
- **Run 主体与授权。** 每个 Run 以 `agent:{run_id}` 身份、在绑定请求者的委托授权（默认有效期 30 天）下
  行动；子 Run 的授权是父 Run 授权的子集。每次发送都在持有授权行的同时复核授权与请求者身份：撤销
  （`POST /api/execution-runs/{id}/grant/revoke`）、取消 Run、移出团队或停用账号都会拦下未发送的调用
  （`TOOL_AUTHORIZATION_CHANGED`，不发送）。
- **不可信内容。** 工具、知识库与记忆文本以不可信横幅包裹后进入模型上下文；`safety.secret_scan` 在模型
  看到前脱敏秘密片段（正式结果不变），`safety.injection_detector=heuristic` 把可疑度记入上下文
  manifest。`external`（Agent 定义 v5）还会由只读 Activity `safety.classify` 把每一批新的不可信文本
  脱敏后发给 `safety.external_endpoint`（SSRF 防护、10 秒总时限；按文本摘要去重，未变化的文本不重复
  发送）。分数 ≥ 0.75 时该轮工具调用层级最多提升一级，永不直接拒绝；分数与提升记录在冻结的决定上，
  发送时复算一致。`governance.tiers=baseline` 下提升止于 T1（基线不产生 T2：任一成员可审批，人数少于
  法定人数的团队永远批不了被提升的 T2）；`template` 下团队 T1 可升为 T2，个人工作区永不。分类器任何
  失败都回退到启发式分数（`injection_classifier_fallbacks_total{reason}`）；评测回放使用录制的分类
  结果，不对外调用。旧定义（Agent v1–v4、Ask）上的 Run 仍用启发式分数，准入时打警告。
- **凭据。** 集成凭据存于 `integration_secrets`，只有内核 CredentialProxy 在发送时解析；参数命中凭据模式
  的调用在发送前被拒（`CREDENTIAL_LEAK_BLOCKED`）。见[集成](integrations-a2a-service-keys.zh-CN.md)。

Prometheus 端点上的治理计数器（标签只取有界的类别值，从不含标识符）：
`policy_decisions_total{tier,outcome}`、`policy_drift_total`、`approval_escalations_total{level}`、
`credential_leak_blocked_total{surface,kind}`、`secret_redactions_total{source_kind,kind}`、
`credential_redactions_total{surface,kind}`、`injection_classifier_fallbacks_total{reason}`、
`evidence_anchor_unavailable_total{kind}` 与
`sandbox_chromium_sandbox_fallback_total{reason}`（`outcome` 由 `tier` 推出；多数计数器在内核记录，需抓取
内核指标端口）。Chart 的可选 PrometheusRule
（`monitoring.prometheusRule.enabled`）对策略漂移、凭据外泄拦截、证据锚定失败与审批审计搁置告警。

## 证据

正式 Run、Approval 与 Activity Projection 构成 Governance Profile。独立 Audit Hash Chain
记录 User/Admin Action 与 Policy Denial。Evidence Export 确定、脱敏、有 Manifest 且签名（Ed25519 加
兼容 HMAC，可选 RFC 3161 或透明日志锚定，见[管理员与合规](admin-auditor-compliance.zh-CN.md)）。
Pending 或 Rejected Approval 不会显示成成功 Tool Execution。

参见[执行内核](execution-kernel.zh-CN.md)、[安全模型](security-model.zh-CN.md)、
[管理员与合规](admin-auditor-compliance.zh-CN.md)和[Ops Patrol](ops-patrol.zh-CN.md)。
