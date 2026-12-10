# 事件溯源执行内核

[English](execution-kernel.md)

OpenCitadel 使用一套执行运行时承载 Agent、Ask、知识库摄取、自动化、
Patrol、Remediation 以及评测 Subject/Judge Run。PostgreSQL 执行事件是唯一生命周期事实来源；产品表只保存
内容与查询投影，Redis 只承担可丢失的唤醒通知。

## 运行拓扑

![执行内核与有界读模型](../assets/diagrams/execution-read-model.png)

图中区分生命周期事实、流外进度与查询视图。评测编排器通过同一 Admission 边界提交
Command，不引入第二套执行引擎。

API 只校验身份与 OwnerScope、持久化 Command、返回或流式读取投影，不直接执行工作流。
Execution Kernel 进程认领数据库工作，调用注册的 Activity Handler，再通过新 Command
报告结果。Redis 通知丢失后，由 PostgreSQL 待处理行轮询恢复。

## 权威记录

- `execution_events` 是追加式事实日志；每条 Stream 都有 OwnerScope、单调版本与可验证哈希链。
- `execution_command_inbox` 保证 Command 幂等，并保存稳定的接受或拒绝结果。
- `execution_activity_tasks` 保存请求代次、认领 fencing、call-start、心跳、结果与未知结果状态。
- `execution_scheduled_commands` 保存 Timer 及其取消状态。
- `execution_outbox` 保存提交后的唤醒；允许重复投递，但不得重复产生业务事实。
- Snapshot 只用于加速；读取时校验完整性，失效时回退到已验证的事件重放。

`execution_run_projection`、`execution_resource_build_projection`、审批与 Activity 投影以及
`execution_public_events` 都可重建。它们可以短暂落后，但不能产生事实或决定终态。

## 租约、工具意图与外部效果恢复

Worker 在认领前预留 slot。Claim 与心跳携带数据库时间、绝对租约期限与 claim generation；
续租不延长 Activity 的业务期限。监督器覆盖 handler、内容写入和正式结算；旧 handler 晚返回也不能
越过失效租约发布正式内容或结算结果。

工具恢复按每个 Invocation 的冻结 `RecordedContract` 和精确 `ToolApprovalSubject` 执行，
绑定参数、目标、scope 与授权 epoch。所选 schema、binding 或权限漂移在发送前停止。
`ActivityFailed` v3 保留明确的未发送漂移证据；旧事件 upcast 不改存储哈希。
刷新意图在同一 Run 中创建新的 Invocation 与审批，不能复用旧审批。

外部效果事实仍在 Run 事件中；operation/receipt 表是可重建索引，核验请求是持久化工作。
未知写入等待原 key 的 provider 查询或有证据的人工结算。`applied` 缺完整结果时等待补材料；
`not_applied` 结算原 Invocation，不重发。Run 取消后的晚到事实不复活 Run，
业务恢复不清除物理用量或预算 hold。[部署恢复说明](../operations/deployment.zh-CN.md)
提供指标和操作指引。

排队的人工核验在读取、复制证据之前重新检查操作者权限，提交结果时再次检查。
查询重领仍消耗原 operation 的查询预算，包括响应丢失的尝试。
矛盾结论或业务结果会隔离仍在运行的 Run；后续回执仅保留为证据，不能恢复执行或覆盖原结果。
操作者仍可取消 Run，计费 hold 的结算权威保持独立。

KB 与 memory 向量保存 `EmbeddingSpaceDescriptor`；维度或 model ID 相同不能证明空间兼容。
缓存复用前重新校验访问权限与冻结空间。Provider 无法证明不可变 revision 时，不能满足严格 revision 策略。

## 水平扩展与单一写者投影

多个执行内核副本可安全地对同一数据库运行：

- **Inbox `SKIP LOCKED`。** Command Inbox 认领使用 `FOR UPDATE SKIP LOCKED`，副本认领互不
  相交的行，而非争抢同一批。
- **安全水位投影。** 投影器只推进到稳定快照水位（`pg_snapshot_xmin`）以下的 Position，因此
  在途事务后乱序提交的事件绝不会被跳过。按 Owner Scope 的 `execution_scope_head` 表记录各
  Scope 的 Head Position；待处理 Scope 发现退化为 `head > checkpoint` 索引查询而非扫描。
- **产品状态单一写者。** 产品表上的执行权威列（Session/Patrol 状态、
  `active_execution_run_id` 等）只由投影器写入，应用服务读投影。每个此类投影行带
  `last_event_position` 列，投影器的 `UPDATE` 由 `WHERE last_event_position IS NULL OR <
:position` 守卫，慢或重复的投影绝不会覆盖更新的状态。
- **毒行隔离。** 无法处理的 Decision 行按 `run_id` 隔离到 `execution_poisoned_runs` 并计数
  （`execution_poisoned_runs_total`），而不作废整批；OwnerScope 授权撤销在对应 Scope
  内处理。关键运行任务的非预期失败仍会撤销就绪状态并请求关闭进程；毒行隔离不会吞掉
  持久化存储或控制面的故障。

## Run 与 Activity 协议

所有生产行为都属于六类 Run：`agent`、`ask`、`kb_ingest`、
`automation`、`patrol`、`remediation`。Run 通过纯 Decision Handler 接受类型化 Command、
产生类型化 Event，并且只能接受一个终态事件。

评测 Subject 复用配置指定的 `agent` 或 `ask` Family；受限 Judge 是 Source Type 为
`evaluation_judge` 的 `ask` 子 Run。Batch、评分与人工复核状态属于
[评测控制面](evaluation-control-plane.zh-CN.md)，不增加 Run Family。

所有非确定性工作都建模为 Activity。外部调用前先提交请求与 Invocation 身份；同一
Invocation 的重复投递复用持久化结果，新 Invocation 即使参数相同也必须重新执行。
Claim generation 隔离过期 Worker。超时、重试、审批、取消和未知结果都是显式状态，
不能从进程死亡或传输元数据推断。

外部写操作必须在 call-start 前持久化策略快照并获得正式审批。审批通过专用 Command
端点和投影处理，聊天文本不能绕过门控。

## 资源候选版本

知识库重建只有一个制品状态来源：不可变候选版本。候选版本保存 `build_id`、
请求幂等键、制品状态、能力结果、指标与发布时间；构建生命周期和进度只来自源 Run 投影。

每个资源最多存在一个 `building` 候选。发布前验证完整闭包，并对 `active_version_id`
执行 CAS。失败或取消只标记候选版本，不影响当前已发布版本。Session Resource Binding
固定到一个具体的已发布版本。

## 公开事件与恢复

实时流与 Replay 读取脱敏数据库投影。正式事件保留其原始 Event Position。
Activity Progress 是流外遥测，不是生命周期事实，不能完成、失败或取消 Run。
Activity 私有输入和 Provider 原始载荷不得进入公开投影。

## 执行可视化读模型

Formal Projector 与 `PostgresActivityProgressSink` 共同写入按 Run 组织的
`execution_view_observations` Journal。每条 Observation 保存来源身份及来源类别
（`formal` 或 `progress`）；插入、去重、排序与视图更新在同一事务内完成，并按 Run
串行化。正式来源重放复用原有 Observation Cut。进度遥测写入失败不会导致 Activity
失败，因此视图必须披露缺失覆盖范围，不能把遥测当成完整历史。

类型化查询服务在同一 `PlaybackBoundary` 下重建 Run、Step、Timeline、Approval、
Artifact 和 Message 视图。Boundary 固定 `run_id`、`formal_position`、
`progress_position`、`observed_order`、Projection Revision、Projector Version 与
Observation 时间。签名 Cursor 还绑定 OwnerScope 与 Query Digest，因此只保存 Event
Position 无法标识执行视图切面。列表/Cohort Capture、Shadow Generation 和 Read Cache
加速有界查询，不产生执行事实。切面不可用或已过期时明确返回错误；历史不完整时保留
Completeness 与 Missing Interval 元数据。

分析、对比与导出消费这些读模型上的 Capture 和 Pin。指标及保存视图不能覆盖正式 Run
状态；保留的查询产物仍受当前访问权限与脱敏规则约束。

恢复始终从 PostgreSQL 开始：校验事件链、读取有效 Snapshot、重放后续事件、重新认领
过期数据库工作。Redis 丢失、进程重启和重复投递都属于正常故障模型。完整性或 OwnerScope
校验失败时必须 fail-closed，并产生运维证据。

## 版本固定与长任务执行

准入在已接受 Run 中固定不可变 Definition Pin，明确 Planner、Activity Handler、
Context Compiler 与支持的 Schema。切换发布 Head 只影响后续准入。Worker 发布带过期时间
的能力，并在领取前过滤工作。缺少兼容 Worker 时派生版本不可用提示，不改变 Run 生命周期
或重试次数。退休检查涵盖待批准事项和未结算外部操作，包括已取消 Run 上仍存在的义务。

Command 恢复与普通物理发送共用可信 Run Loader：验证 Snapshot 身份、Serializer、
Definition Pin 及正式 Anchor，再验证和折叠 Event Tail。坏 Snapshot 可以丢弃，坏正式事件链
不能降级。事件先按存储原貌验证 Hash，再做 Schema Upcast。即使 Tail 很小，加载 Snapshot
State 仍有成本。

Agent 与 Ask 的上下文来自固定来源边界内已接受的私有输入和正式结果。持久化
`context.prepare` 针对所有冻结模型候选确定性生成有界 Manifest；`context.compact`
使用独立准入和结算的摘要调用，并持久化 Proposal 与回执以支持恢复。主模型与摘要发送
均复验原生 Wire Payload 与准备证据是否一致，包括 Provider Fallback。摘要不会变成
System 指令、可执行工具调用、原始证据或发送授权。

Session Checkpoint 在完整来源集合可用后通过 CAS 发布。原文保留有界索引以支持精确读取；
每次读取和物理发送再次检查当前 Scope 与来源权限。Agent 可通过只读工具请求原文片段，
Ask 使用内核原文检索，不因此获得执行工具。来源撤权或缺失会使派生内容不可用。v2 Agent
定义允许配置数量的工具轮次，再执行一次禁用工具的收尾回答；收尾仍有独立 Prepare 与
预算准入。

私有对象上传前，通过独立有界连接池持久登记所有权。发布与回收共用 Scope Append Lock。
回收保留活跃任务、审批、未决外部操作、保留的 Session（包括回收站）、父子依赖、录制、
Pin 与评测证据；无法验证的依赖闭包继续保留。可回收集合先写不可逆墓碑，再执行外部删除，
通过有界重试与后续重扫处理失败和迟到上传。回收器不删除正式事件。默认保留期限与开发期
重建数据库要求见 `api/README.md`。

## 受治理的 Agent 能力层（第三阶段）

Agent v3 定义（以及在其上增加第四阶段 `tool.preview` 步骤的 v4、再增加 `safety.classify` 的 v5）由
`decisions/agent_v3.py` 规划。固定在 v1/v2 的 Run 保持已发布的串行行为：没有轮批次、
没有暴露分层、没有计划门控，也没有 token cap。下文标注：**已实现**指 v3–v5 定义中可用；
**待 SDK** 指 2026-07-28 MCP 协议面，需等 SDK 支持后追加。

### 轮批次（已实现）

一轮由一次 `model.call` 及其要求的全部调用组成。planner 以单个原子命令
`DeclareRoundBatch` 提交整轮，聚合在同一事务内追加
`RoundBatchDeclared{round_index, call_order, batch_digest}`、全部 `ActivityRequested`
以及该轮的 `ApprovalBatchRequested`。批次 id 为
`uuid5(run_id, retry_generation, round_index)`。轮调度器（`round_scheduler.py`）按以下规则放行：

- 同时 active 的调用不超过 `policy.agent.parallel_tool_calls`（默认 4，范围 1..8），
  每轮至多 `max_tool_calls_per_round` 个调用（默认 16）；
- 同一 `concurrency_group` 内串行，每个 `workspace_write` 工具都有串行组；
- `external_write` 与 `interactive` 调用是屏障：在它进入终态之前，声明在其后的调用不会放行；
  终态指 receipt 已落地，unknown 不算终态。

结果按 `call_order` 回填模型，与完成顺序无关。被拒绝的调用以 `TOOL_DECLINED` 占位并携带
审批人反馈。下一份上下文 manifest 记录 `round_batch_digest`。同一 Run state 总是产出同一
命令集，两个 worker 同时运行 planner 得到完全相同的命令。每个调用仍是独立 Invocation，有自己的
`ToolApprovalSubject` 与第一阶段 operation/receipt；并行只改变调度。

### 审批批次（已实现，等待模型 A）

一轮中需审批的调用组成一张 `ApprovalBatch`（`ApprovalBatchRequested`）。可以通过
`DecideApprovalBatch`（1..16 项；任一项 subject digest 不符则整个命令被拒）逐 Invocation 决定，
也可以用 `DecideApproval` 单独决定（v3 引入 `declined_with_feedback`，当前 v4 增加第四阶段的
`revoked_approvers`），`decision` 为 `approved | rejected |
declined_with_feedback`。按等待模型 A，本轮无需审批的调用执行期间 Run 保持 RUNNING；只有在
没有其他 active 调用时，才经 `WaitRun(approval)` 进入 `WAITING(approval)`（要求存在未决审批），
任一决定即恢复。批准后发生契约漂移时，只有漂移的调用以 `TOOL_CONTRACT_CHANGED` 失败；刷新意图会
请求新审批，旧批准永不复用。批次过期（`ApprovalBatchExpired`）按冻结的 `governance.on_expire`
处理（第四阶段），已全部决定的批次过期为空操作。到期或升级定时器触发时若审批暂不可决定（Run 因其他
原因等待，如外部结果未知），定时器不会被消耗：记录 `ApprovalTimerDeferred` 并按指数退避重新排期（15 分钟起
逐次翻倍，上限 4 小时，次数随命令的 `deferrals` 携带），
Run 能再决定该审批时 `on_expire` 与升级照常生效。审批收件箱可按根 Run 聚合
（`group_by=root_run`），并附委派简报与 lineage。

### 活动级重试（已实现）

瞬时失败的 Activity 作为同一逻辑 Activity 的新 attempt 重试，使用 `RetryActivity`、
`ActivityAttemptScheduled`、持久退避定时器与 `WAITING(activity_retry)`。`retry_generation`
不递增，已完成的轮次永不重跑。`max_attempts`（默认 3）是总尝试次数。只有 `native_safe` 工具调用、
`model.call` 的 provider 故障（5xx、超时、熔断打开）和瞬时 `context.prepare` 失败会重试。
v3 的 Activity 失败永不导致 `RunRetried`，后者只留给控制面故障。携带 subject digest 的工具调用重试，
该 digest 必须至少被批准过一次、或此前未经门控执行过；从未出现过的 digest 被拒绝。v3 planner 重试工具
调用时总会带上 digest。已知残留：聚合尚未强制 `tool.call` 重试必须带 digest，不带 digest 的重试请求
只按 Activity 身份校验（每次 attempt 的身份都是新的）。

### 流式与推理（已实现）

Agent 模型调用把有序、脱敏的 `text_delta` 进度事件发到公开进度流；provider 中途重置时下发
`stream_reset`，首 chunk 之后不再切换候选。正式结果仍是权威；已下发的增量与之不符时计
`opencitadel.model_call.stream_result_mismatch`。评测、Judge 与回放调用不流式。开启 thinking
（聊天模型的 `thinking_mode` 设为 `adaptive` 或 `budget`）时，推理块只在本轮内回传，且只回传给
声明了 `reasoning_passthrough` 的候选；推理块不进入摘要、checkpoint、请求快照或公开投影。
Anthropic 拒绝绑定在已重建前缀上的签名时，去掉 thinking 块并重试一次
（`opencitadel.model_call.reasoning_dropped`）。

thinking 配置不会再导致 provider 报错。Anthropic adapter 按模型家族表
（`app/domain/models/thinking_compat.py`）把配置的模式换成模型能接受的形状：Fable、Mythos、
Opus 4.7 及以上、Sonnet 5 及以上、Haiku 5.5 只接受自适应，`budget` 会改发
`{"type": "adaptive"}`（去掉预算，`max_tokens` 和 provider 默认 effort 不变）；Opus 4.6、
Sonnet 4.6 两种都接受；更早的模型（Haiku 4.5、Sonnet/Opus 4.5 及更早、Claude 3.7）只接受预算，
`adaptive` 会改发默认预算 `min(2048, max_tokens - 1)`（放不下 1024 时按配置发送）；3.7 以外的
Claude 3.x 不支持扩展思考，不发送 thinking。版本解析不确定的模型名按配置发送（`claude-opus-4.7`
和 `anthropic/` 这类网关前缀可以识别）。provider 仍返回 thinking 形状的 400（“not supported”或
type 标签不匹配；预算取值之类的值错误不算）时，adapter 换另一种形状重发一次，并按端点 + 模型在
本进程内记住这次拒绝；记住的拒绝优先于模型表，所以表写错也能恢复。第二次被拒即为最终结果（不再
做 prompt-cache 重发，不循环），同样会被记住；只有两种形状都被拒过才关闭思考。
每次调整都计入 `opencitadel.model_call.thinking_adjusted`，日志每进程只打一次。模型设置 API 返回
`thinking_compatibility`（配置模式、实际模式与预算、原因），设置页对 Anthropic 端点显示为警告（按已保存的模型计算，编辑中改了相关设置就隐藏）。
dispatch 记录的是实际发送的请求（原生 payload digest 和含 `thinking` 的请求快照），所以回放发送
的就是录制时的形状：回放忽略本进程学到的拒绝，按 cassette 记录的回退或被拒的首次尝试发送，
也不会反过来影响线上进程。

### 委派与子 Run（已实现）

`agent_delegate`（spec 中的 `agent.delegate`）是需审批的 interactive 工具，由
`child_run.start` 执行。子 Run 在父 Run 的精确定义 pin 与冻结的策略 revision 下准入，并有自己的
准入 receipt；它继承父 Run 的请求者，授权收窄到委派 allow-list（depth + 1）。子 Run 只看到简报与
显式的 `context_source_ids`。委派时每个 handle 都按发起委派那一轮的 manifest 解析（不在闭包内返回
`CONTEXT_SOURCE_NOT_IN_CLOSURE`；平台、计划、技能、推理、摘要或台账来源返回
`DELEGATION_SOURCE_UNSUPPORTED`），并冻结进子 Run 的可信输入：父来源 ref、父 manifest 的边界，以及原文
的有界摘录（所有来源共享 16 KiB，且不超过 `read_bytes` 的四分之一）。子 Run 准备上下文时把每条加为受
保护来源 `delegated:<n>`（与 Run 无关），保留原始 kind；工具、知识、记忆、附件文本以及父 Run 的模型回答
都按不可信内容包裹，摘录被截断时会注明。序列化后的子 Run 输入若超过其有界读取上限，摘录按确定性方式逐次
减半直到放得下（仍放不下则返回 `DELEGATION_INPUT_TOO_LARGE`，不接纳子 Run）。来源校验从子 Run 输入重算该来源，并在父边界下复核记录的父来源 ref，原来源被
撤权或变化时子 Run 同样失败。`context_read_source` 不分页委派来源。工具集为父 Run 工具与 allow-list 的
交集；内核工具（`plan_*`、`context_read_source`、`tool_search`、`skill_load`）不受 allow-list 限制。限制来自
`policy.agent.delegation`（`max_depth` 1..2、`max_fanout`、`default_budget_fraction`），越界时返回
类型化结果（`DELEGATION_DEPTH_EXCEEDED`、`DELEGATION_FANOUT_EXCEEDED`、
`DELEGATION_BUDGET_INVALID`）。`delegation_id` 与子 Run id 由 Invocation 与 retry generation
派生，重复轮询不会接纳第二个子 Run。子 Run 的摘要作为委派调用的工具结果回填，并按不可信内容包裹。
`DelegationStarted`、`DelegationCompleted`、`DelegationFailed` 记录 lineage，
`execution_delegations` 为其索引。

级联：父 Run 被取消时，正式投影器经 outbox 为每个 started 或 unknown 的子 Run 排入
`CancelRun(reason="parent_cancelled")`，并先撤销子 Run 授权。父 Run 授权撤销以同样方式级联，
kill switch 按整条祖先链检查。子 Run 的 unknown 外部效果作为子 Run 的事实保留，父 Run 进入
`WAITING(effect)`。

评测 Subject。回放中的父 Run（recorded 或 `replay_full`）从不接纳子 Run：委派调用由录制提供，录制的
`agent_delegate` 槽位保留完整委派结果（不可信包裹的摘要、artifact 引用、`child_run_id`）。isolated 评测
Subject 的目录按实时目录相同的 pin 与深度规则提供 `agent_delegate`（子 Run 只有在 allow-list 列出它时才保留），
其契约绑定到环境租约。发送门禁走 isolated 路径（kill switch、冻结契约与环境授权；接纳事务内加锁复核租约），
且拒绝任何不是 isolated 评测 Subject 的父 Run，因此不存在接纳非 isolated 子 Run 的路径。子 Run 在其接纳事务内
完成绑定：在父 Run 预算命名空间内写一条来源类型为 `delegation` 的预算
绑定（case、配置、候选证明、策略与发起人与父 Run 相同），在父工作单元、父 lineage 根下写一条 lineage，
在父 Run 的环境租约上写一条环境绑定，并写一条不占任何池的 prepared 执行租约。子 Run 只在父 Run 持有槽位
时启动（或恢复），因此 subject 上限为 1 也不会死锁。子 Run 的环境绑定把父 Run 的 isolated 工具收窄到委派
allow-list，目录与每次发送都留在该环境内。子 Run 只在父 Run 持有的槽位内运行：其进入持有状态的转换与每个 Activity
都要求父 Run 槽位处于持有状态，父 Run 等待时（例如并行调用待审批）子 Run 的 Activity 延后执行，因此 subject 上限
既不会死锁也不会被超出。环境清理要等绑定在该租约上的所有 Run（含子 Run）都结束。子 Run 的每次发送只按自身的逻辑模型轮次在父 Run 的 batch 桶预占一次，
结果汇总的 `subject_usage` 与父 Run 一并只计一次（迁移 0070）。拒绝（父 Run 未持有槽位、无环境、父 Run 在回放）是带原因码的类型化工具结果
`DELEGATION_ADMISSION_REFUSED`；未装配绑定器的内核返回 `DELEGATION_EVALUATION_BUDGET_UNAVAILABLE`。

### Token cap 与用量单一来源（已实现）

`RunUsageAccrued` 是 `RunState.usage_total` 的唯一来源。它在以下 Activity 的 `ActivityCompleted`
之后追加：`model.call`（provider 上报总数，或标记为 `estimated` 的保守估算）、`context.compact` 的
摘要调用，以及 `child_run.start`（子 Run 的 `usage_total`，含其后代）。`ModelUsageRecorded` 只用于
计量。用量达到 `policy.agent.run_token_cap`（默认 2,000,000）后，v3 planner 在下一次模型调用之前以
`RUN_TOKEN_CAP_EXCEEDED` 结束 Run，因此超出至多为在途的一轮。子 Run 的 cap 为父 Run 剩余 token 乘
其预算比例；被拒的委派释放其比例，unknown 的委派保持预留。子 Run 触顶时向父 Run 返回
`BUDGET_EXHAUSTED`。token 数不进入公开内容。Judge 调用由评测预算治理，不计入。

### RunPlan 与 `plan_required`（已实现）

`plan_write` 与 `plan_update` 把内容寻址的计划版本写入 `execution_run_plans`。每次调用都在 planner
传入的 `plan_base` 上构建，否则返回 `PLAN_BASE_MISMATCH`。planner 在轮与轮之间以
`RecordPlanVersion` / `PlanVersionProduced` 记录每个新版本，`plan_head` 指向当前版本。计划是受保护的
上下文来源（`plan`，渲染在平台文本之后）：压缩永不改写它，模型也看不到 plan id 或 digest。开启
`policy.agent.plan_required` 且轮数上限超过 `plan_threshold_rounds` 时，在记录计划之前，各轮只暴露
`plan_write` 与只读工具；门控轮跳过计划时以 `MODEL_PLAN_REQUIRED` 失败。计划工具属于内核工具：primary
技能的 allow-list 与委派的 `tool_allowlist` 都不会移除它们（授权与发送时的技能校验同样豁免）。兜底：若该
轮工具名单里仍没有 `plan_write`（要求无法满足），该轮不受限制，记录日志，并在该轮公开 exposure 块中标注
`plan_gate: "unavailable"`。Run 视图展示计划时间线。

### 工具暴露分层与 `tool_search`（已实现）

每个工具都有 `exposure_tier`。平台工具的层级在 `PLATFORM_EXPOSURE_TIERS` 中声明，MCP 与 A2A 工具
缺省为 `deferred`。deferred 工具数达到 `tool_search_threshold`（`>=`），或整个目录 schema 的估算
（字节数 / 4）超过 `tool_schema_budget_tokens` 时，该轮只暴露 core 工具与 `tool_search`（词法检索）。搜索命中的
deferred 工具从下一轮起暴露（`RecordToolExposure` / `ToolExposureChanged`）。暴露永不授予权限。分层的
轮次增加一条由编译器渲染的未暴露工具目录（第二条 system 消息），manifest 的 `exposure_set` 记录原因；
未分层的 digest 不变。调用未暴露的 deferred 工具会得到失败的工具结果（「call tool_search first」），
Run 继续。只有记录暴露的 planner（v3–v5）才分层，v1/v2 Run 保持完整目录。整表指纹变化不会让已批准的
Invocation 判为漂移。

### `code_execute` 与回调桥（已实现）

`code_execute`（core 层，仅 v3–v5）在沙箱中运行脚本，脚本调用的每个工具都经每次执行独立的回调 spool
回到内核。内核在父 Invocation 冻结的 scope 与授权下逐个复核回调：凭据扫描、契约 digest、权限、kill
switch 与策略。只有授权范围内同时为只读且 `native_safe` 的工具可调用，其他返回
`TOOL_NOT_CALLABLE_FROM_CODE`。回调至多 `code_tool_callbacks_max` 次（默认 50）。每个回调都有期限；
脚本运行中撤销授权会停止回调，并杀掉脚本的整个进程组。回调记录为 `sub_invocations` digest；回放按
`(code_invocation_id, ordinal)` 对齐，不产生真实回调。结局分类：可证明的启动前拒绝为未生效，启动后的
其他情况记为已生效或 unknown，永不盲目重跑。

### MCP 客户端价值项（基于 SDK 2025-11-25 已实现）

- **Elicitation。** 服务端的 `elicitation/create` 落为持久输入请求
  （`execution_mcp_input_requests`），并发出复用澄清卡的公开 `ask` 事件，永不自动应答。只支持
  form 模式。凭据类字段经归一化筛查后直接 decline（`MCP_INPUT_NOT_ALLOWED`）。每个 Invocation
  至多 3 次请求；超时以 `MCP_ELICITATION_TIMEOUT` 结束，不重发。发往支持 elicitation 的服务端的调用
  按 owner scope 串行（到期仍排队则返回 `MCP_SESSION_BUSY`，从未发送）。
- **Tasks。** experimental Task 的 id 一经得知即作为 pending receipt 写入日志。Activity 以 `deferred`
  轮询，租约丢失后从日志恢复，每次恢复轮询前先过只读权限门。只有 Run 进入终态时才发送 `tasks/cancel`。
- **`_meta`。** `_meta.traceparent` 携带 Run 的确定性 trace 身份；嵌套 `_meta` 在结果到达模型前被剥离。
- **协商。** 协商到的协议版本、能力摘要与顺序无关的 `tools_digest` 写入
  `integration_mcp_negotiation`；`listChanged` 把列表标记为过期，下次构建目录时重新列出。
- **待 SDK。** 2026-07-28 协议面（无状态模式、`server/discover`、MRTR、`Mcp-Method`、CIMD、
  `ttlMs`/`cacheScope`）等 SDK 支持后追加，接口经 `McpInputRequestPort` / `McpTaskPort` 预留。

### 技能：多绑定与 `skill_load`（已实现）

一个 Session 可绑定多个技能（`sessions.skill_bindings`），其中一个为 primary。primary 的全文照旧进入
上下文，其余只以冻结元数据出现在目录中。`skill_load` 加载目录中的技能：其正文成为受保护来源
`skill:<n>`，上限 262,144 个字符（渲染后文本；全部已加载技能合计也受同一上限，
`SKILL_BUDGET_EXCEEDED`），工具结果只是一条确认。加载只能收窄工具集；内核工具（`plan_*`、
`context_read_source`、`tool_search`、`skill_load`）不受收窄，也不受 primary 技能 allow-list 限制。已加载技能按内容 digest 复核，未加载条目按元数据复核。
见[技能](skills.zh-CN.md)。

### 上下文来源与 Run 无关的 handle

模型通过与 Run 无关的 handle 指称来源，永不使用内部 id：`task`、`plan`、`retrieval:N`、`model:N`、
`tool:R.P`（第 R 轮第 P 个）、`effects:N`、`history:N`、`attachment:N`、`skill:<n>`，以及会话中较早
轮次的 `turn:N/...`。`context_read_source` 只通过当前 manifest 解析 handle。相同输入因此在不同 Run、
不同数据库上产生逐字节相同的请求，这是回放的前提。编译器按时间顺序排列消息：先是平台文本（若有，
随后是 deferred 目录以及受保护的计划与技能来源），再是历史、当前任务和本 Run 的工具轮次，每轮结果
合为一条 user 消息。当前 Run 的效果账本以追加 note 的方式出现，从不改写。prepare 读取量随轮数线性
增长：200 轮时每次 prepare 约读 0.6 MB，`prepare_bytes` 上限为 8 MiB。

### 第三阶段指标

| 指标 | 含义 |
| --- | --- |
| `opencitadel.model_call.stream_result_mismatch` / `execution_stream_result_mismatch_total` | 流式增量与正式结果不一致 |
| `opencitadel.model_call.usage_estimated`、`opencitadel.context_compact.usage_estimated` | 调用缺 provider 用量，按估算计费 |
| `opencitadel.model_call.reasoning_dropped` | 签名被拒后去掉了 thinking 块 |
| `opencitadel.model_call.thinking_adjusted` | thinking 以不同于配置的形状发送（`from`、`to`、`reason`、`source`） |
| `execution_round_parallelism` | 每轮请求的工具调用数 |
| `opencitadel.round_batch.parallel_active`、`opencitadel.approval_batch.pending` | 已规划，尚未发出；当前用 `execution_activity_rows{status}` 与投影的 `pending_approval_count` |

## GenAI Span 派生与确定性身份

OpenTelemetry GenAI Span 是派生观测，不是权威来源。它们由正式投影器在消费正式事件时
派生（不在 Worker 内打点），所以 Worker 被杀或重试既不会丢也不会重复 Span，Span 与已
提交事件一一对应。导出失败只计数，不会抛入投影器事务。导出配置见
[可观测性运维手册](../operations/observability.zh-CN.md)。

| Span | 来源事实 | 身份 |
| --- | --- | --- |
| `invoke_agent {family}` | Run 生命周期（根或子 Run） | `run` 身份 |
| `chat {model}` | 每次物理模型调用，Fallback 候选各一个 Span | 由调用身份（attempt 与序号）得到的 `dispatch` 身份，而不是 Activity |
| `execute_tool {tool}` | 每个工具 Invocation | `invocation` 身份；`gen_ai.tool.call.id` 即 invocation id |
| `compact` | 每个上下文压缩分片 | `compaction` 身份 |
| `approval.wait` | 审批等待区间 | `approval` 身份（批次 id） |

身份是确定性的：`trace_id` 是根 Run id 的哈希，每个 `span_id` 是 Span 类型与内核身份的
哈希。根 Run 通过 `parent_run_id` 向上解析（最多 16 层），子 Run 因此进入根 Run 的
Trace。存在委派记录时，子 `invoke_agent` 的父 Span 是发起委派的 `execute_tool`。
Worker 用同一函数计算 ID，在投影器看到事件之前就写入 MCP `_meta.traceparent` 与 A2A
Trace 头；评测事件也以同样方式派生 Subject Run 的 Span ID。三个内核内部 Span
（`run.decision`、`activity.execute`、`lane.run_once`）不进入 GenAI 树，只用 Span Link
指向对应的 GenAI Span。

属性只含 digest、计数、模型与工具名、原因码。`OTEL_CAPTURE_CONTENT=redacted_preview`
会在 `execute_tool` Span 上附加不超过 1 KB 的脱敏预览。资源属性是 Workspace 哈希，不含
Workspace id。`opencitadel.run.purpose` 按来源实体类型推断（`production`、
`evaluation_subject`、`evaluation_judge`）。策略属性（`opencitadel.approval.tier`、
`opencitadel.policy.decision`）只在正式 Payload 带有时才复制，第四阶段策略面发出该事实
之前保持缺失。投影重建默认不重新导出 Span，除非设置 `OTEL_REEXPORT_ON_REBUILD` 或使用
`--reexport-spans`。

Run 视图新增 `usage.tokens {input, output, cache_read, cache_write}`（`null` 表示未上报，
不是零）、逐次调用的阶段延迟（`queue_wait_ms`、`ttft_ms`、`stream_ms`、`total_ms`），以及
`trace_id` 与可选的 `trace_url`。`queue_wait_ms` 为对应 attempt 的
`ActivityCallStarted - ActivityRequested`，无法匹配 attempt 时为 `null`。

## 受治理执行（第四阶段）

策略面在 Run/Activity 协议内强制执行（serializer 12）：

- **Run 主体与委托授权。** `CreateRun` 在同一事务写入 Run 主体 `agent:{run_id}` 与绑定请求者的委托授权
  （Run 可用的工具、知识库版本与集成；默认有效期 30 天）。委派子 Run 继承请求者，深度加一，授权为父 Run
  授权的子集。每次调用都对照授权检查（授权外的工具、KB 版本或集成 → 拒绝、不发送）。发送前 activity
  worker 在自己的连接池上、跨预检与发送持有授权行以及请求者的用户/团队成员行（`FOR KEY SHARE`），因此
  并发的撤销、移出团队或停用要么等待（有上限，之后返回类型化 409），要么先生效，调用以
  `TOOL_AUTHORIZATION_CHANGED` 结束且不发送。签名的 run-grant 信封（Alembic 0063）在 RLS 下保护授权行。
- **新事件（v1）。** `PolicyEvaluated`（每个 Invocation 冻结的 tier 与策略 digest）、
  `ApprovalQuorumProgress`（T2 计票）、`ApprovalEscalated`、`ApprovalExtended`、`PreviewProduced`
  （preview digest；正文只在对象存储）、`GrantRevoked`。新命令：`EscalateApproval`、`RevokeGrant`。
  追加版本并带 upcaster：`RequestApproval`/`ApprovalRequested` v3、`DeclareRoundBatch` v2、
  `ApprovalBatchRequested` v2、`DecideApproval` v4、`DecideApprovalBatch` v2、`ExpireApproval` v3。
  `RunState` 新增 `approval_activities`、`approval_quorum`、`previews`、`revoked_grants`。完整台账见
  `api/app/domain/execution/EVOLUTION.md`。
- **第二道防线。** 冻结决定为 `require_approval` 却没有匹配已批准主题的 `tool.call` Activity 会被聚合
  拒绝；绑定 preview 的审批若其 digest 没有对应的 `PreviewProduced` 也被拒绝。T3 调用仍以携带
  `policy_decision.outcome="deny"` 的 Activity 请求，handler 不构造发送，直接回填 `POLICY_DENIED`。
- **发送时检查**（任一失败都不发送）：kill switch（`KILL_SWITCH`）、授权与身份
  （`TOOL_AUTHORIZATION_CHANGED`）、策略再评估（`POLICY_DRIFT`）、预览重算（`TOOL_PREVIEW_CHANGED`：`ApprovalSuperseded`、重新预览，并以下一个
  预览周期的身份为同一 invocation 重新审批；连续 3 次后 `TOOL_PREVIEW_UNSTABLE`；效果日志已 prepared 的
  Activity 无法移交其 invocation，仍按原样使 Run 失败）、
  凭据扫描（`CREDENTIAL_LEAK_BLOCKED`）。效果可能已生效的修复在任何发送时拒绝之前先查效果日志。
- **审批审计 outbox。** 决定在决定事务内写审计行（`execution_approval_audit_outbox`），内核 outbox
  轮次带退避地投递到审计链，10 次失败后搁置。`ApprovalSuperseded` 不写 outbox 行，留在 Run 事件流中；
  重新审批的决定审计行带 `preview_changed: true`。
- **Agent v4 与 v5。** Agent v4 是 v3 加 `tool.preview` handler；v5 是 v4 加只读 `safety.classify`
  handler（P4-07）。冻结策略为 `safety.injection_detector=external` 时，v5 的上下文门在 `context.prepare`
  就绪且不可信文本有变化时请求 `safety.classify`（Activity 键 `context:safety:{文本摘要}`，文本未变则复用
  已结算结果），并把结果交给 `model.call` 冻结本轮工具调用。新安装默认使用 v5，既有头保持固定版本
  （v1–v4 的 Run 不做分类）。

## 运行时所有权与关闭

`app.composition.kernel` 构建一个不可变 `KernelRuntime`，不会与 API 共享资源。
`TaskSupervisor` 持有执行循环、Heartbeat、Scheduler、Policy Listener、Sandbox Pool 与
Maintenance Loop，以及调度、对账、评分、清理四条关键评测 Lane。关键任务失败会请求进程关闭；辅助监听器只按声明的有界策略重启。

健康 Marker 由归属明确的 Heartbeat 原子写入，并在其 `finally` 中删除。Readiness 同时要求
Marker、Runtime Policy、执行 Schema 与专用数据库角色就绪；Liveness 只检查进程身份和
Marker 新鲜度。收到 SIGTERM 后，Supervisor 先撤销就绪状态，再在
`OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` 内取消并等待全部归属任务。

每个执行 Mutation 与 API 遵守相同事务规则：Repository 只 flush、永不 commit，Application
调用 `uow.commit()`；Context 未提交即退出时 rollback。Outbox 投递与 Redis 唤醒均为
post-commit Effect。

## 进程与权限边界

- API Role：提交 Command、读取 OwnerScope 投影。
- Execution Role：追加事件、认领 Activity/Timer/Outbox、更新正式投影。
- Migration Role：只负责 schema ownership 与 DDL。
- PostgreSQL Bootstrap Role：创建最小权限角色；应用进程不拥有执行表。

所有 OwnerScope 执行表都启用并强制 RLS。即使调用方拥有 system authorization，Event Store
也会拒绝与既有 Stream OwnerScope 不一致的追加。

## 实现锚点

- 运行时归属：`api/app/composition/kernel.py`、
  `api/app/composition/kernel_runtime.py`。
- 正式事实与投影：`api/app/infrastructure/execution/postgres_event_store.py`、
  `api/app/infrastructure/execution/postgres_formal_projector.py`。
- 进度与 Observation Journal：`api/app/infrastructure/execution/postgres_progress_sink.py`、
  `api/app/infrastructure/execution/postgres_view_observations.py`。
- 有界视图与 Cursor：`api/app/application/services/execution_view_service.py`、
  `api/app/application/execution/view_cursor.py`、
  `api/app/infrastructure/execution/postgres_execution_view.py`。
- Definition 生命周期与可信恢复：
  `api/app/infrastructure/execution/postgres_definition_store.py`、
  `api/app/infrastructure/execution/verified_run_loader.py`。
- 上下文准备与 Checkpoint：
  `api/app/infrastructure/execution/context_preparation.py`、
  `api/app/infrastructure/execution/context_wire_payload.py`、
  `api/app/infrastructure/execution/postgres_context_checkpoint.py`。
- 私有对象保留：`api/app/infrastructure/execution/execution_object_lifecycle.py`、
  `api/app/infrastructure/execution/execution_object_roots.py`。
- 第三阶段 Agent 能力：`api/app/application/execution/decisions/agent_v3.py`、
  `api/app/application/execution/round_scheduler.py`、
  `api/app/application/execution/tool_exposure.py`、
  `api/app/application/execution/activities/child_run.py`、
  `api/app/application/execution/delegation_cascade.py`、
  `api/app/application/execution/code_callbacks.py`、
  `api/app/application/execution/context_handles.py`、
  `api/app/domain/execution/run_plan.py`。
