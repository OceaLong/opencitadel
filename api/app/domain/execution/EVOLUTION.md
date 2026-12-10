# 执行内核事件/命令 Schema 演进守则

本文件是规范，不是文档摆设：`api/tests/app/domain/execution/test_schema_guards.py`
以此为基准做 CI 强制（golden hash、字段集快照、注册表自检）。

## 三条铁律

1. **禁止重定基线。** 一个事件/命令类型一旦在任何环境持久化过，它的 baseline
   注册（v1）永远不变。升级只能追加新版本 + upcaster，绝不允许把新形状直接
   注册成 v1（RunCreated 曾经这么干过，第一次真实升版就会炸掉重放）。
2. **同版本禁止改形状。** 任何字段增删改（包括默认值语义变化）都必须升版本。
   所有 payload 模型 `extra="forbid"`，这是有意的 fail-closed 策略：滚动发布
   时必须先发含 upcaster 的读端，再发写新版本的写端。
3. **加字段必升版本 + upcaster。** 事件的 upcaster 同时接收 public 与 internal
   两半 payload（`EventPayloads`），internal 结构（policy_snapshot、
   input_payload、decision_digest）与 public 走同一条演进管道，没有旁路。

当前 `RunAggregate.snapshot_serializer_version=12`，对应
`test_schema_guards.py` 的追加式 `RUN_STATE_FIELDS_BY_SERIALIZER_VERSION` 快照。
2026-09 的 greenfield 重置形成当前 v1 基线；后续已持久化的版本不得再次重定基线。
第三、四阶段的逐项演进记录分别见下方「Phase-3 事件/命令清单」「Phase-4 事件/命令清单」。

2026-12-01 serializer 12（第四阶段策略评估）：新增事件 `PolicyEvaluated` v1
（`invocation_id`、`tier`、`policy_revision_digest`、`policy_input_digest`、
`matched_policy_ids`），由 `_decide_RequestActivity`（`input_payload.policy_decision`）、
`_decide_RequestApproval` 与 `_decide_DeclareRoundBatch`（审批项带 `tier` 且有 subject）
在 ActivityRequested/ApprovalRequested/ApprovalBatchRequested 之前产出；同一 invocation 只产出
一次，之后不同的 tier/revision 被拒绝。`RunState` 新增
`policy_evaluations: tuple[(invocation_id, tier, policy_revision_digest)]` 与
`approval_activities: tuple[(approval_id, subject_activity_id)]`（ApprovalRequested /
ApprovalBatchRequested 写入），serializer 11→12
（不提供 v11→v12 快照 upcaster，按既有逻辑回退事件重放）。版本升级：`RequestApproval` 命令 v3
与 `ApprovalRequested` 事件 v3 新增 `tier`、`policy_revision_digest`、`policy_input_digest`、
`preview_digest`、`matched_policy_ids`，upcaster 补 `None`/`None`/`None`/`None`/`[]`；
`DeclareRoundBatch` 命令 v2 的 `approvals` 项为 RequestApproval v3 形状，upcaster 对每项补同样
默认值；`ApprovalBatchRequested` 事件 v2 的 `subjects` 项同样新增这些字段，upcaster 对每项补默认。
`policy_decision.outcome == require_approval` 的 RequestActivity 必须有已批准的同一 subject
（digest 绑定、或卡片指向本 Activity、或同 digest 已被接受过的重试），否则拒绝。
`tier == T3` 的审批请求一律拒绝（T3 不请求审批，由 tool.call 直接回填 `POLICY_DENIED`）。

执行定义 pin 与 payload schema 独立演进。CreateRun/RunCreated v2 添加 pin，
v3 添加不可变 manifest；RequestActivity/ActivityRequested v4 添加精确 handler
版本和 definition digest。旧 payload 仅 upcast 为缺少 pin/manifest，不推断 latest。
启用定义路由后，这些旧 Run 保留读取和稳定取消能力，执行需要明确的已固定定义。

## Phase-3 事件/命令清单

第三阶段（Agent 能力层，P3-01..P3-12）的全部 schema 演进集中在本节：先是总览，再按日期列出每次
变更，最后是摘要（digest）变化与需要重录的 cassette。后续任务新增名称时追加到总览与
`test_schema_guards.py` 的 `P3_*` 常量。

### 总览

- 命令新增 v1：`DeclareRoundBatch`、`DecideApprovalBatch`、`RetryActivity`、`RecordToolExposure`、
  `RecordPlanVersion`。
- 事件新增 v1：`RoundBatchDeclared`、`ApprovalBatchRequested`、`ApprovalBatchExpired`、
  `ActivityAttemptScheduled`、`ToolExposureChanged`、`DelegationStarted`、`DelegationCompleted`、
  `DelegationFailed`、`RunUsageAccrued`、`PlanVersionProduced`、`ApprovalTimerDeferred`。
- 版本升级（追加 + upcaster）：`RequestActivity` v5、`DecideApproval` v3、
  `ExpireApproval` v2（终审后 v4）、`EscalateApproval` v2、`ActivityRequested` v5、`ApprovalDecided` v3、`MarkActivityOutcomeUnknown` v3、
  `ActivityOutcomeUnknown` v3。
- serializer 在第三阶段为 11；第四阶段升为 12（见下节）。
- 不新增命令/事件、只改行为或载荷的第三阶段变更：MCP 输入请求（off-stream `ask` 事件）、流式
  `text_delta`/`stream_reset`（进度流，非正式事件）、技能多绑定与 `skill_load`（`kernel_state`
  钩子，不改 RunState）、MCP Tasks（effect 日志中的 pending receipt）。

### 按日期的演进记录

- 2026-11-02 serializer 11：单槽审批字段 `pending_approval_id`、
  `pending_approval_activity_id`、`pending_approval_subject_digest` 移除，由
  `pending_approvals: tuple[PendingApproval, ...]` 唯一承载未决审批；新增 `rounds`、
  `activity_attempts`、`plan_head`、`exposed_deferred_tools`、`delegations`、
  `usage_total`。不提供 v10→v11 快照 upcaster：版本不匹配的快照按既有逻辑视为
  无效并回退到事件重放。
- 2026-11-03 轮次批次：RequestActivity/ActivityRequested v5 新增 `attempt`、
  `round_index`、`concurrency_group`，upcaster 补 `attempt=0`、`round_index=None`、
  `concurrency_group=None`（attempt=0 与旧 Activity 身份语义相同）。ExpireApproval
  命令 v2 新增 `batch_id`，upcaster 补 `batch_id=None`；ApprovalExpired 事件仍为 v1，
  只写 `approval_id`。新增命令 `DeclareRoundBatch` v1，新增事件 `RoundBatchDeclared`
  v1（公开 payload 即 `RoundBatchRecord`）与 `ApprovalBatchRequested` v1（internal
  为 `ApprovalBatchInternal`，按等待模型 A 不改变 Run 状态）。`RunRetried` 将 `rounds` 重置为
  空（新 generation 从第 0 轮重新开始；字段集不变，不升 serializer）。
- 2026-11-04 审批批次（方案 A）：DecideApproval 命令与 ApprovalDecided 事件 v3
  （`DecideApprovalPayloadV3`）`decision` 扩为 `approved|rejected|declined_with_feedback`
  并新增 `batch_id`，upcaster 补 `batch_id=None`（旧 decision 取值是新集合的子集）。
  新增命令 `DecideApprovalBatch` v1（1..16 项，任一项 subject digest 不符整批拒绝），
  新增事件 `ApprovalBatchExpired` v1（`batch_id`、`approval_ids`，evolve 不改状态）。
  ApprovalRequested 仍为 v2：evolve 仅在无活跃 Activity 时进入 WAITING(approval)
  ——历史上该事件只在空闲 Run 上产生，故对已持久化流语义不变；有活跃 Activity 时
  Run 保持 RUNNING，由 WaitRun(approval) 停靠（WaitRun(approval) 要求
  `pending_approvals` 非空）。字段集不变，不升 serializer。
- 2026-11-05 活动级重试：新增命令 `RetryActivity` v1（`activity_key`、`failed_activity_id`、
  `attempt>=1`、`backoff_seconds` 0..300），新增事件 `ActivityAttemptScheduled` v1
  （`activity_key`、`attempt`、`failed_activity_id`、`due_at`，evolve 写
  `activity_attempts[key]=attempt`），随后 `RunWaiting(reason="activity_retry")`；持久 timer
  在退避到期时投递 `ResumeRun`，`RunResumed`/终态事件取消。`RunRetried` 额外把
  `activity_attempts` 重置为空（新 generation 的逻辑 Activity 从 attempt 0 开始；历史流中
  `RunRetried` 前不存在该事件，语义不变）。字段集不变，不升 serializer。
- 2026-12-02 工具暴露分层（P3-06）：新增命令 `RecordToolExposure` v1（`round_index>=0`、
  `tool_names` 1..128 项、每项 1..255 字符），新增事件 `ToolExposureChanged` v1（`round_index`、
  本次新增的 `tool_names`（排序）、`exposed_total`），evolve 把新增名称并入
  `exposed_deferred_tools`（去重排序）；仅 RUNNING 可发，全部名称已暴露时为空操作（不产事件）。
  `exposed_deferred_tools` 字段在 serializer 11 已存在，字段集不变，不升 serializer。
  同批策略上下文改为报告有效暴露层级（`effective_exposure_tier`：显式声明，否则平台缺省，
  MCP/A2A 缺省 deferred），deferred 层工具的 `PolicyAction.exposure_tier` 由 `core` 变为
  `deferred`，`policy_input_digest` 随之变化：升级前已冻结（含已批准）但尚未发送的此类
  invocation，发送时二次评估与冻结结论不符，按 `POLICY_DRIFT` 停靠（不发送），需重新发起。
  core 层工具不受影响。
- 2026-12-02 委派（P3-07）：新增事件 `DelegationStarted` v1（`delegation_id`、`invocation_id`、
  `activity_id`、`child_run_id`、`budget_fraction`∈(0,1]）、`DelegationCompleted` v1
  （`delegation_id`、`child_run_id`）、`DelegationFailed` v1（另加 `failure_code`）。无新命令：
  `RequestActivity` 的 `activity_type=child_run.start` 且 `input_payload.delegation` 存在时随
  `ActivityRequested` 追加 `DelegationStarted`；聚合重新推导身份而不信任 planner：
  `delegation_id = uuid5(NAMESPACE_URL, "opencitadel:{run_id}:delegation:{retry_generation}:{invocation}")`、
  `child_run_id = run_id_for_idempotency_key("child:{run_id}:{delegation_id}")`（按委派即按重试代
  派生：重试后的 Run 启动新的子 Run，旧代结果不被改记；无冻结 invocation 时 invocation 以
  activity_id 代之，但 child_run.start 拒绝无冻结 invocation 的委派，不会接纳子 Run），不符即拒绝。该 Activity 的 `CompleteActivity`/`FailActivity` 追加
  `DelegationCompleted`/`DelegationFailed`；同一 invocation 的后续 attempt 以新 activity_id 重新
  `DelegationStarted`（evolve 按 `delegation_id` 覆盖）。`delegations` 字段在 serializer 11 已存在，
  字段集不变，不升 serializer。
- 2026-12-03 Run 级 token cap 与子 Run 预算（P3-07）：新增事件 `RunUsageAccrued` v1（public
  `{activity_id}`；internal `RunUsageAccruedInternal{usage_tokens>=0, source ∈ {model_call,
  child_run}, estimated}`，token 数不进 public）。由 `_decide_CompleteActivity` 在 `ActivityCompleted`
  之后产出：该 Activity 的已请求类型为 `model.call` 或 `child_run.start` 且 digest 绑定的
  `decision_data.usage_tokens` 为非负整数时才产出。`model.call` 报 provider 上报的结算总数
  （prompt 含缓存读写 + completion 含推理；normalized 与原生总数取大），provider 未报用量时报保守估算
  （manifest 估算输入 + 最大输出，未编排调用按消息估算 + 可见输出）并 `usage_estimated=true`、计指标；
  `context.compact` 的摘要调用同样报 provider 结算总数，否则报保守估算（chunk 规划输入上界 = wire 字节 +
  候选 allowance，加摘要最大输出；崩溃后复用已持久化摘要、或 replay 摘要时无 provider 用量，按估算计）；
  `child_run.start` 报子 Run 的 `usage_total`（其自身与全部后代）；`tool.call` 一律不计。evolve：`usage_total += usage_tokens`，
  这是 `usage_total` 的唯一来源；`ModelUsageRecorded` 仍为 v1，只用于计量，evolve 不改 `usage_total`
  （不重复计数）。因此 cap 不依赖异步用量发布：超出至多为在途的一轮；子 Run 进入终态时其
  `usage_total` 已完整，父 Run 汇总精确；`RunRetried` 不重置 `usage_total`/`delegations`（重试不重置预算）。
  委派：`child_run.start` 的 `input_payload.delegation` 新增 `run_token_cap`（父剩余 token × fraction）、
  `parent_run_token_cap`、`parent_max_rounds`（父 Run 有效值：冻结的 semantic 值，否则策略值），
  聚合在 `DelegationStarted` 前校验后两者等于本 Run 有效值且 `1 <= run_token_cap <= parent_run_token_cap`，
  不符拒绝；fraction 无效（不在 (0,1]，或与 started/completed/unknown 委派之和 > 1）时该块为
  `budget_fraction: null` + `budget_error: "DELEGATION_BUDGET_INVALID"`，不产出 `DelegationStarted`。
  未接纳子 Run 的拒绝（`decision_data.admitted=false`）以 `DelegationFailed(DELEGATION_REFUSED)` 结算，
  释放其 fraction。`ActivityOutcomeUnknown` 把该 Activity 的 started 委派置为 `unknown`
  （`DelegationRecord.status` 取值新增 `unknown`）：未知结局的 `child_run.start` 保持 `unknown`——fraction
  继续保留、计为活跃子 Run，子 Run 用量不计入父 Run（`MarkActivityOutcomeUnknown` 不携带用量）；仅当该
  Activity 之后被结算时才从 `unknown` 产出 Completed/Failed。评测 judge 调用（`judge_protocol` 受限调用）
  不计入 `usage_total`，其用量由评测预算分发（namespace 预留）治理。模型/摘要调用的计费不低于可见输出
  估算（报告总数偏小时取估算并标 `estimated`）；未编排调用缺用量时输出按 max(请求 max_tokens, 可见输出)
  估算。`RunState` 字段集不变（`usage_total`、`delegations` 在
  serializer 11 已存在），不升 serializer。已接受的边界：cap 仅由 v3 planner 执行（v1/v2 定义保持已发布
  行为）；失败（未完成，即未产出 CompleteActivity）的模型/摘要调用不计费；未知结局的委派在结算前不计子 Run 用量。
- 2026-12-03 委派级联与审批 lineage（P3-07）：未知结局携带公开数据——新增命令
  `MarkActivityOutcomeUnknown` v3 与事件 `ActivityOutcomeUnknown` v3（同 `FailActivity` v3 /
  `ActivityFailed` v3 的 `ActivityFailurePayloadV3`，追加 `public_data`，upcaster 补 `{}`）。委派的
  `child_run.start` 在子 Run WAITING(external_outcome_unknown) 时以 `CHILD_RUN_OUTCOME_UNKNOWN` 结算为
  unknown，`public_data.child_run_id` 指向持有该未知效果事实的子 Run；父 Run 随之 WAITING(effect)。
  worker 的 unknown 结局改发 v3（同时携带 handler 的 public_data，经同样的凭证脱敏）。级联本身不产生新
  事件：父 `RunCancelled` 时，形式投影器对状态为 `started`/`unknown` 的委派按
  `uuid5(NAMESPACE_URL, "opencitadel:cascade-cancel:{event_id}:{child_run_id}")` 产出子 Run 的
  `CancelRun(reason="parent_cancelled")`，父 `GrantRevoked` 时产出子 Run 授权撤销，二者写入 outbox
  （重建只补写旧检查点之后的事件，按 dedupe_key 幂等），由 outbox dispatcher 投递（先撤销子 Run 授权并记
  `RevokeGrant`；撤销失败时取消照常立即发出，该行随后失败由 outbox 重试撤销）；任何 `RunCancelled` 另撤销该
  Run 自身的授权（`run_cancelled`），委派接纳守卫在接纳事务内持该作用域追加锁确认父 Run 未终止、无待处理
  `CancelRun`。子 Run 被取消后其自身委派同样级联。不改 `RunState` 字段集，不升 serializer。
- 2026-12-03 RunPlan（P3-08）：新增命令 `RecordPlanVersion` v1 与事件 `PlanVersionProduced` v1（同一载荷
  `RecordPlanVersionPayload`：`plan_id`、`version>=1`、`digest`（64 位小写 hex，sha256）、
  `created_from_round>=0`、`activity_id`；全部 public，无 internal）。仅 RUNNING 可发；聚合重新推导
  `plan_id = uuid5(NAMESPACE_URL, "opencitadel:{run_id}:plan")` 不符即拒绝；`activity_id` 须为本 Run 当前
  `retry_generation` 已成功结算的 Activity；`version` 必须等于 `plan_head.version + 1`（无 head 时为 1），与当前 head 相同
  （同 version 同 digest）的重复记录为空操作。evolve 把 `plan_head` 置为该版本（`PlanHead` 移至
  `run_plan.py`，字段不变）。v3 planner 在本轮终态后、`RecordToolExposure` 之前，按轮内位置从
  `plan_write`/`plan_update` 结果的可信 `kernel_state.plan_head` 逐个发出（每次只发紧接 head 的版本，
  接不上的版本跳过）。plan 组调用的 `RequestActivity.input_payload` 新增 `plan_base`
  （`{version, digest}` 或 null：已记录 head 加本轮更早成功的 plan 调用版本），工具只在该基线上构建，
  不符拒绝（`PLAN_BASE_MISMATCH`），缺失则 `TOOL_PREPARATION_FAILED`。版本正文内容寻址存于
  `execution_run_plans`（0065run_plans，含首个写入的 `activity_id`），事件只记 digest。
  `plan_head` 字段在 serializer 11 已存在，字段集不变，不升 serializer（仍 12）。
- 2026-12-04 MCP 输入请求（P3-10）：不新增命令/事件，RunState 不变（不升 serializer）。服务端
  elicitation 落 `execution_mcp_input_requests`（0066mcp_input_requests），并写 off-stream 公开
  `ask` 事件（`position` 为空、`stream_version=0`，`event_id = uuid5(request_id, "ask:{status}")`）：
  pending 载荷在澄清卡字段上追加 `source="mcp_input"`、`server`、`requested_schema`、`expires_at`；
  resolved 只带 `action`（`choice` 恒为空串，应答内容不进公开流）；expired 无额外字段。
- 2026-12-09 审批定时器顺延（第三阶段终审 I3）：新增事件 `ApprovalTimerDeferred` v1（`approval_id`、
  `batch_id`、`command_type ∈ {ExpireApproval, EscalateApproval}`、`due_at`；全部 public，无 internal）。
  审批到期/升级定时器在审批不可决定时（Run 因其他原因 WAITING，如 `external_outcome_unknown`、Run 级
  `retry`）触发：仍待决则发该事件并把同一命令在 `issued_at + 15 分钟` 重新排期（定时器须由已持久化事件
  引起；键含载荷与新到期时间，确定性链），不再被静默消费；审批已结算则保持惰性。evolve 只推进流版本，
  RunState 字段集不变，不升 serializer（仍 12）。后续：重排改为指数退避（首次 15 分钟、逐次翻倍、上限
  4 小时），次数随命令携带：`ExpireApproval` v4（v3 + `deferrals`，0..1000，upcaster 补 0）与
  `EscalateApproval` v2（v1 + `deferrals`，upcaster 补 0）；重排的定时器以最新版本发出。

### 摘要变化与需重录的 cassette

开发期按「允许重建数据」口径接受以下变化，不提供兼容层。升级到第三阶段后：

- **数据库/投影需重建。** serializer 10→11 后旧 `execution_run_projection` 行无法解析（RunState
  禁止多余字段，投影读取不校验 serializer）：启动新内核前运行投影重建 CLI 或重置数据库。0048
  对 `pending_approval_count` 的回填只在升级时执行，已应用旧 0048 的库需重建投影。
- **定义 manifest digest。** 写侧 `RequestActivity` 升为 v5（Task 5）及新增委派/用量/计划事件
  改变了 v2/v3/v4 定义 manifest 的 `event_schemas`：已播种定义的开发库启动时报
  `DefinitionIntegrityError`，需新库或重建。
- **上下文 digest（HF1）。** 编译器改为按时间顺序排列、每轮工具结果合为一条 user 消息、Anthropic
  线上合并同角色消息、摘要 chunk 以收尾 user 指令结束、效果账本改为追加 note：v2 上下文 Run 的
  `messages_digest`、manifest digest 与 native payload digest 全部改变。**此前录制的评测 cassette
  需重录。**
- **Run 无关 handle（HF2）。** 模型可见来源名改为 handle（`task`、`tool:R.P`、`retrieval:N` 等），
  摘要按 handle 渲染且去掉 `chunk_digest`：context digest、压缩 chunk digest 与 native payload digest
  再次改变；不带 handle 表的旧 manifest/chunk 被拒绝。**cassette 需重录**（之后同一输入跨 Run、
  跨库逐字节一致）。
- **工具契约（Task 17）。** `activity_type`/`exposure_tier` 取默认值时不进契约线格式，既有契约、
  审批 subject 与录制 digest 不变；Task 17 首版曾总是写出这两个字段，期间录制的内置 gate bundle
  （`api/evaluation_gate/bundle/bundle.json`）需重录。
- **工具暴露分层（Task 18/19）。** `tool_search` pack 进入每个 Agent 目录，目录指纹
  （`catalog_fingerprint`、usage guard 的 `tool_fingerprint`）对所有 Agent 目录改变；deferred 工具的
  `policy_input_digest` 改变（已冻结未发送的调用发送时 `POLICY_DRIFT`）；分层轮次新增目录 system
  消息与 `exposure_set`，其 manifest digest 改变，未分层轮次 digest 不变。
- **新增核心工具（Task 20/23/26/29）。** `agent_delegate`、`plan_write`/`plan_update`、`code_execute`、
  `skill_load` 加入 v3/v4 目录，目录指纹与契约集合改变：**单独录制的 v3/v4 bundle 需重录**；v1/v2
  目录不变。技能 `skill_content_digest` 只在 `metadata`/`license` 非默认时纳入，既有技能 digest 不变。
- **推理块（Task 16）。** 请求快照与公开投影中的推理块改为 digest 引用；开启 thinking 的 Anthropic
  请求增加 thinking 参数，相关录制需重录。
- **策略字节。** 第三阶段新增的策略字段取默认值时不进规范化字节（`POST_BASELINE_FIELDS`），既有
  Revision 与 Run 快照 digest 不变。
- **暂不可回放（第五阶段后续）。** 分层录制（回放不重建暴露集与目录消息）、记录了计划的录制
  （回放不恢复 `plan_head` 与计划来源）、加载了技能的录制、委派子 Run 的工具调用录制：在第五阶段补齐
  前回放会与录制不符。评测 Subject 父 Run 目前拒绝委派。

## Phase-4 事件/命令清单

- 事件新增 v1：`PolicyEvaluated`、`ApprovalQuorumProgress`、`ApprovalEscalated`、`ApprovalExtended`、
  `PreviewProduced`、`GrantRevoked`、`ApprovalSuperseded`。
- 命令新增 v1：`EscalateApproval`、`RevokeGrant`。
- 版本升级（追加 + upcaster）：`RequestApproval` v3、`ApprovalRequested` v3、
  `DeclareRoundBatch` v2、`ApprovalBatchRequested` v2、`DecideApproval` v4、
  `DecideApprovalBatch` v2、`ExpireApproval` v3。serializer 12。
- 2026-12-01（P4 Task 9）：上述 v3/v2 的策略字段组追加可选字段
  `self_approval_permitted: bool | None = None`（冻结的
  `PolicyDecision.self_approval_permitted`，供审批人资格判定）。未升版本号：这些版本
  均在第四阶段内新增、尚未发布，新字段可选且默认 `None`，已存的 v3/v2 载荷原样校验；
  旧版本 upcaster 的默认值集合 `POLICY_APPROVAL_DEFAULTS` 同步补上该键。`None` 表示
  请求发出时尚未记录该事实，判定按基线规则（仅个人空间或澄清可自批，T2 恒不可自批）。
- 2026-12-01（P4 Task 10，T2 法定人数）：新增事件 `ApprovalQuorumProgress` v1
  （`approval_id`、`approvals`、`required`、`actor_user_id`、`approvers`、`dropped_approvers`、
  `batch_id`；evolve 把该审批已计票的审批人整体替换为 `approvers`）。命令升级（追加 + upcaster）：
  `DecideApproval` v4（`DecideApprovalPayloadV4` 新增 `revoked_approvers`，upcaster 补 `[]`）、
  `DecideApprovalBatch` v2（每项新增 `revoked_approvers`，upcaster 对每项补 `[]`）；
  `ApprovalDecided` 仍为 v3（不写 `revoked_approvers`）。语义：tier 为 T2 且非 clarification 卡片
  的审批需要 Run 冻结的 `governance.quorum`（默认 2）个不同审批人 `approved`；未达数的
  `approved` 只产出 `ApprovalQuorumProgress`（审批保持未决、不产出 `RunResumed`），达数的那一票
  产出 `ApprovalDecided`；同一审批人再次 `approved` 被拒（`duplicate approver`）；任何
  `rejected`/`declined_with_feedback` 立即结算该审批；已记录票中列在本次 `revoked_approvers` 里的（决定事务按事件流与命令
  收件箱逐一复核、审批人资格已失效）被丢弃、不计数，复核未见到的票保留。批次中 T2 项各自计票，其它项照常结算。
  `RunState` 新增 `approval_quorum: tuple[(approval_id, approver_user_id)]`，`PendingApproval`
  新增 `required_approvals: int = 1`（ApprovalRequested / ApprovalBatchRequested 按 tier 与冻结的
  `governance.quorum` 写入）。未升
  serializer：12 在第四阶段内新增、尚未发布（同 `approval_activities` 先例）；本变更前写下的 v12
  快照仍可解析，但其 state_hash 与新形态不符，快照存储按既有逻辑丢弃并回退事件重放（重放会
  重建计票与 required_approvals）；v11 快照因版本不符直接回退重放。
- 2026-12-01（P4 Task 11，过期升级链与 `on_expire`）：新增命令 `EscalateApproval` v1
  （`approval_id`、`level ∈ {approver_group, team_owner, webhook}`、`batch_id`；批次定时器
  `approval_id == batch_id`）与事件 `ApprovalEscalated` v1（`approval_id`、`level`、`batch_id`、
  `tier`；只含标识、tier 与级别，不含主题/参数/webhook URL）、`ApprovalExtended` v1
  （`approval_id`、`new_expires_at`、`batch_id`）；两个事件 evolve 只推进版本，不改状态。
  命令升级（追加 + upcaster）：`ExpireApproval` v3（`ExpireApprovalPayloadV3` 新增
  `ttl_minutes`、`extended`，upcaster 补 `None`/`False`——v3 之前排下的定时器视为首次过期，
  `extend_once` 延长按默认 TTL）。语义：`RequestApproval`（非 clarification）与轮次审批批次
  额外按 Run 冻结的 `governance.escalation` 排 `EscalateApproval` 定时器——链首级是请求本身
  已通知的对象，其后每级依次触发，第一级在 `issued_at + ttl * at_fraction`，其余在剩余 TTL
  内均分；`webhook` 级仅在配置了 URL 时排；无冻结策略的 Run 不升级。过期按
  `governance.on_expire`：`cancel_run`（默认，与改造前一致）；`decline_with_feedback` →
  每项 `ApprovalExpired`（批次另有 `ApprovalBatchExpired`）+ `ApprovalDecided{declined_with_feedback,
  actor_user_id: "system:approval-expiry", feedback: "approval expired"}` + 停在审批上时
  `RunResumed`（清掉该审批已收集的 T2 票）；`extend_once` → 每项 `ApprovalExtended` 并排一次
  `extended=true` 的新过期定时器，其到期按 `decline_with_feedback`。只有 agent 家族的
  非 clarification 审批可被过期拒绝，其余仍取消 Run。所有审批定时器（过期、延长、升级）身份按
  审批/批次 + 用途区分，只随 Run 终止取消，互不取消；审批决定后触发为空操作，Run 终止后触发被吸收。
  `PendingApproval` 新增 `approval_kind`、`tier`（默认 `None`，未升 serializer：12 尚未发布，
  同 Task 10 先例；本变更前写下的含未决审批的 v12 快照 state_hash 不符，回退事件重放重建）。
- 2026-12-01（P4 Task 12，审批卡数据）：上述 v3/v2 的策略字段组追加可选字段
  `credential_scopes: tuple[ApprovalCredentialScope, ...] = ()`（`{integration_name, scope}`，
  `extra="forbid"`，只记集成名与 scope 字符串，凭据值无处可放；至多 32 项），供审批卡展示，
  由凭据代理落地后填入。未升版本号：同 Task 9 先例（第四阶段内新增、未发布，字段可选，已存
  载荷原样校验）；`POLICY_APPROVAL_DEFAULTS` 同步补 `credential_scopes: []`。批次主题从
  `RequestApproval` 原样复制该字段。

- 2026-12-02（P4 Task 13，preview 与主题绑定）：新增事件 `PreviewProduced` v1
  （`invocation_id`、`preview_digest`、`kind ∈ {dry_run, diff, plan}`、`summary` ≤ 2048 字符；
  body 只在对象存储，不进事件）。由 `_decide_CompleteActivity` 在 `ActivityCompleted` 之后产出：
  `public_data` 带 `invocation_id`/`preview_digest` 且 Activity id 恰为
  `uuid5(invocation_id, "preview")` 时才产出（按身份识别 `tool.preview`，领域层不出现类型字面量）；
  evolve 追加 `RunState.previews: tuple[(invocation_id, preview_digest)]`。上述 v3/v2 策略字段组
  追加可选字段 `preview_status ∈ {ready, preview_unavailable, none}`（默认 `none`）与
  `preview_summary`（≤ 2048，仅 `ready` 时可有）；`ready` 与 `preview_digest` 必须成对。未升版本号与
  serializer：同 Task 9/10 先例（第四阶段内新增、未发布，字段可选，已存载荷原样校验；含
  `previews` 前写下的 v12 快照 state_hash 不符，回退事件重放）；`POLICY_APPROVAL_DEFAULTS` 同步补
  `preview_status: "none"`、`preview_summary: None`，批次主题原样复制。语义：带 `preview_digest`
  的审批请求（单个或批次项）的 subject 必须是 `ToolApprovalSubject` v2 且其 `preview_digest`
  相同、并已由该 invocation 的 `PreviewProduced` 记录，否则拒绝；`RequestActivity` 的
  `input_payload.preview_denied`（`PREVIEW_REQUIRED` 不发送拒绝）只在 tier 为 T2 的
  `require_approval` 且 Run 冻结 `governance.require_preview=true` 时被接受，此时不要求已批准的
  subject。

- 2026-12-02（P4 Task 14，修复计划预览）：无新事件、无新字段、不改 serializer（仍 12，`RunState`
  不变）。放宽 Task 13 的绑定规则一处：无 subject 的审批请求可带 `preview_status=ready` 与
  `preview_digest`，当且仅当 Run 族为 `remediation` 且该 digest 等于 Run 准入时冻结在
  `semantic_payload.plan_preview`（`status=ready`）中的 `plan_digest`（同一计划亦在摘要绑定的
  Run 输入中）；其余无 subject 的 ready preview 一律拒绝。`semantic_payload.plan_preview` 为
  `{status, plan_digest, summary}`（summary 脱敏、去凭据、≤ 2048），由 workflow 规划器
  （`decisions/patrol.py`，经 `ActivityStep.preview_*`）复制到步骤审批请求。
- 2026-12-02（P4 Task 14 修复轮 2，MCP dry_run 预览可达）：`execution_contract()` 不再把所有远端工具的
  `preview_capability` 固定为 `none`：MCP 工具在目录构建时找到可用的 `x-preview` 配套工具（服务端
  `readOnlyHint=true` 且非 destructive、管理员有效策略 `effect=read_only`）时冻结为契约 v3、
  `preview_capability="dry_run"`；其余 MCP 工具与全部 A2A 工具仍为 v2/`none`，摘要不变。仅有可用配套
  工具的 MCP 工具契约摘要变化（开发期接受；内置 gate bundle 无 MCP 工具）。配套工具在冻结与发送之间
  失去资格 → 当前契约与冻结契约不一致 → `TOOL_CONTRACT_CHANGED` 不发送；dry run 结果变化 →
  `TOOL_PREVIEW_CHANGED` 不发送。

- 2026-12-02（P4 Task 15，Run 主体与委托授权）：新增命令 `RevokeGrant` v1 与事件 `GrantRevoked` v1
  （同一载荷 `RevokeGrantPayload`：`grant_id`、`epoch`（默认 1）、`reason`（小写代码，1..64），
  不含授权范围）。`RunState` 新增 `revoked_grants: tuple[UUID, ...]`（GrantRevoked 追加）。语义：
  NEW 拒绝；`grant_id` 必须等于本 Run 的 `grant_id_for(run_id, epoch)`，否则拒绝；同一
  `grant_id` 已撤销时为空操作；终态 Run 上被吸收（只更新授权行，流中不再记录）。授权本身在
  `execution_delegated_grants` 行上撤销（与命令同一事务写入），事件为流内审计事实。未升
  serializer：同 Task 10/13 先例（12 尚未发布；本变更前写下的 v12 快照 state_hash 不符，回退
  事件重放）。

- 2026-12-03（P4 Task 20，不可信内容全覆盖）：无事件/命令/RunState 变化，但模型可见文本与回放载荷变化：
  search/shell/file/KB/图片分析/子 Run 摘要/`context_read_source` 页/实时记忆召回的工具结果经 UNTRUSTED
  横幅包裹；引用 tool/knowledge/memory/attachment 原文的压缩摘要整体包裹；Ask 原文检索词法算法
  `original-lexical-v2` → `v3`（JSON 转义换行视为分隔符）。契约摘要、审批/预览摘要不变。**本变更之前录制、
  且包含「覆盖不可信来源的压缩」或「受词法算法变化影响的 Ask 原文检索」的 cassette 回放时会以
  `cassette_payload_mismatch` 失败，需要重录**；内置 gate bundle（无压缩、无 Ask 检索）不受影响。

- 2026-12-09（P4-07 用户决定 ⑭，外部注入检测器接线）：无事件/命令/RunState 变化，未升 serializer。
  新增执行定义 Agent v5（= v4 + `safety.classify` handler v1，planner `agent.v5` 仍绑定 v3 轮批次规划器，
  编译器/上下文协议同 v4）；新安装的初始头为 v5，既有头不移动，v1–v4 的 handler 闭包与行为不变。
  v5 且冻结策略 `safety.injection_detector=external` 时：`context.prepare` 的 decision data 追加
  `safety_texts_digest`（只在存在不可信文本时）；上下文门请求 `safety.classify`（键
  `context:safety:{safety_texts_digest}`，输入 `{context_ref, context_digest, texts_digest}`），其结果对象
  `{"kind": "safety_classification", "safety", "texts_digest"}` 进入公开内容捕获；`model.call` 输入载荷追加
  `safety`（分类结果），冻结的 `PolicyDecision` 记录 `suspicion_score`/`tier_bumped_by_safety`（字段 Task 21
  已有）。`safety_floor` 在 `governance.tiers=baseline` 下不再把 T1 提到 T2（基线不产生 T2）。评测录制
  新增内部槽位工具 `__safety_classify__`（按文本摘要匹配，结果只含分数/来源/回退原因，不含文本）；
  回放只用录制结果，不对外调用；录制中没有该工具时回放回退到启发式分数。heuristic/off 或 v1–v4 的 Run
  载荷、摘要不变；既有 cassette 无需重录。

- 2026-12-09（P4 用户裁决 ⑪，预览变化回到审批）：新增事件 `ApprovalSuperseded` v1（`approval_id`、
  `subject_activity_id`、`subject_digest`、`changes ∈ 1..3`、`reason="preview_changed"`、`preview_digest`、
  `preview_summary`；后两项仅工作流步骤（修复）携带重算的计划，摘要已脱敏、≤ 2048）。由
  `_decide_FailActivity` 在 `ActivityFailed(TOOL_PREVIEW_CHANGED)` 之后产出：该 Activity 须由一个仍有效的
  已批准审批授权（先按 subject digest，再按审批指向的 Activity），且没有效果日志条目（已 prepared 的条目
  绑定该 invocation 的唯一操作，不产出、Run 按原样以 `TOOL_PREVIEW_CHANGED` 失败）；`changes` 为该意图
  的连续变化次数。`RunState` 新增 `approval_supersessions: tuple[ApprovalSupersession, ...]`
  （记录 = 事件载荷 + `superseded_by`，由带 `supersedes_approval_id` 的 `ApprovalRequested` 回填）。
  上述 v3/v2 策略字段组：`preview_status` 增加取值 `changed`（与 `preview_digest` 成对，可带摘要），
  新增可选字段 `supersedes_approval_id`（与 `changed` 成对）；`POLICY_APPROVAL_DEFAULTS` 补
  `supersedes_approval_id: None`。未升版本号与 serializer：同 Task 9/10/13/15 先例（第四阶段内新增、未
  发布，字段可选，已存载荷原样校验；本变更前的 v12 快照 state_hash 不符，回退事件重放）。语义：
  带 `supersedes_approval_id` 的 `RequestApproval` 只接受单个请求（批次拒绝），被替代记录须存在、
  尚无重新审批、`changes < 3`，新请求指向全新 Activity、不是澄清卡；工具调用的新 subject 必须是被替代
  subject 仅替换 preview digest（以该 invocation 先前的 preview digest 重建须得到被替代 digest），工作流
  步骤须绑定记录里的计划 digest。被替代的审批及其 subject digest 不再满足任何 `require_approval`
  授权（含重试 attempt）。`PreviewProduced` 的身份识别扩展为 `preview_activity_id(invocation_id, cycle)`
  （cycle 0 为原身份，`n` 为 `uuid5(invocation_id, "preview:n")`）。修复步骤请求的
  `input_payload.approved_plan` 须等于某个仍有效、指向该 Activity 的重新审批所绑定的计划 digest。
  失败码新增 `TOOL_PREVIEW_UNSTABLE`（连续 3 次变化）。

## 配套机制（改动时同步检查）

- upcast 统一发生在 `PostgresEventStore` 读取边界（hash 校验之后），
  orchestrator 与全部 projector 消费同一结果；不要在任何消费方重新实现。
- `event_hash` 永远覆盖**存储原始形态**，upcast 不重算 hash。
- `RunState` 字段集变更必须 bump `RunAggregate.snapshot_serializer_version`
  （CI 有字段集快照测试守着）。
- 新增事件：同时更新 `_EVENT_SPECS`、`_EVOLVED_EVENT_TYPES`、evolve if 链，
  三者不一致会在聚合构造时（`_assert_registry_coverage`）直接抛错。
- 新增命令：注册 + `_decide_<Name>` 方法，缺一构造时抛错。
- 事件发射一律走 `RunAggregate._new_event`（写侧按 registry 校验），
  不要手写 `NewEvent(...)`。
