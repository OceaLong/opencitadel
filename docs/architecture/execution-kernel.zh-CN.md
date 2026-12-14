# 执行内核

[English](execution-kernel.md)

执行内核是唯一能改变 Run 状态的组件。所有 Run 家族（`agent`、`ask`、
`kb_ingest`、`automation`、`patrol`、`remediation`；
`api/app/domain/execution/family.py`）都是同一个事件溯源聚合
（`RunAggregate`，`api/app/domain/execution/run.py`）：由持久化命令驱动，
通过带租约栅栏的 Activity 执行外部工作，再通过从事件流重建的投影读取。
API 进程只负责写入命令和读取投影（`api/app/application/execution/command_ingress.py`），
从不执行 `decide()`，也不追加事件。

为什么这样设计：一个 Run 可能持续数小时、等待人工、跨越进程重启，还会调用
不能盲目重试的外部系统。单一的确定性状态机、哈希链事件日志，加上显式的
"结果未知"处理，使每一步都可重放、可审计，崩溃后也能安全恢复。

相关文档：[概览](overview.zh-CN.md)、[Agent 能力](agent-capabilities.zh-CN.md)
（工具、技能、MCP、沙箱）、[治理](governance.zh-CN.md)（策略分级、审批、授权）、
[推理](inference.zh-CN.md)（模型调度）、[执行分析](execution-analysis.zh-CN.md)
（读模型）、[可观测性](../operations/observability.zh-CN.md)。

## 进程模型

`api/execution-kernel.sh` 执行 `python -m app.execution_kernel_main`。
`open_kernel_runtime()`（`api/app/composition/kernel.py`）构建完整对象图；
`build_execution_kernel_runtime()`（`api/app/composition/kernel_runtime.py`）
把各个持久化 worker 装配进 `ExecutionKernelRuntime`（`api/app/execution_kernel.py`）。

`ExecutionKernelProcess.run()` 并发运行两个平面：

| 平面 | 每轮工作 | 代码 |
|------|----------|------|
| 控制面 | `projectors` -> `inbox` -> `decisions` -> `timers` -> `outbox`，各通道相互隔离（某通道异常只记日志、按 0 工作量计），并逐通道计时（`lane.run_once` span + 通道直方图） | `execution_kernel_main.py` |
| Activity 面 | `ActivityWorker.serve()`：最多 `EXECUTION_ACTIVITY_MAX_CONCURRENCY` 个并发 claim | `application/execution/activity_worker.py` |

控制面一轮没有任何工作时，进程在 Redis stream `execution:wakeup` 上阻塞
`EXECUTION_IDLE_POLL_SECONDS`；Redis 不可用时按同样节奏轮询 PostgreSQL。
Redis 只是提示，PostgreSQL 才是事实来源。

同一个 supervisor 还运行若干关键维护循环（`api/app/composition/kernel.py`）：
`execution-definition-capabilities`、`scheduler`（leader tick，顺带清理队列）、
`evaluation-scheduler` / `-reconciler` / `-scoring` / `-cleanup`、
`execution-definitions`、`execution-export(-cleanup)`、
`comparison-artifact-diff`、`notification-delivery`、`patrol-recheck`、
`execution-recovery`、`execution-effects`、`artifact-provenance`、
`execution-usage`、`execution-object-retention`、`execution-view-cache`，以及
（未配置固定 `SANDBOX_ADDRESS` 时）`sandbox-pool` 和 `sandbox-maintenance`。
关键任务持续失败会让整个进程退出。Redis 可用时还运行辅助任务
`runtime-policy-hints`，它失败不会让进程退出。

启动时会断言：每个 Run 家族都有规划器、每个规划器声明的 Activity 类型都有
handler（`validate_decision_registry`），每个已发布的执行定义都能解析到本地代码
（`definitions.validate_handlers`）。关停是排水式的：两个平面停止 claim，
在途 handler 有 `0.8 x OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` 的时间完成，
之后才取消；忽略取消的 handler 会让进程以状态码 70 退出。

健康检查：心跳通道每 5 秒重写 `EXECUTION_KERNEL_HEALTH_FILE`（默认
`/tmp/opencitadel-execution-kernel.health`）并刷新执行类 gauge。
`python -m app.execution_kernel_health liveness` 在标记文件超过
`EXECUTION_KERNEL_HEALTH_MAX_AGE_SECONDS`（30）秒未更新时失败；`readiness`
另外检查运行时策略标记、数据库角色、执行 schema 已迁移，以及该角色对
`execution_events` 只能追加。指标在
`EXECUTION_KERNEL_METRICS_PORT`（9108）暴露：配置了 `METRICS_TOKEN` 时要求
Bearer，未配置时只绑定回环地址。

## Run 生命周期

![Run 生命周期](../assets/diagrams/kernel-run-lifecycle.png)

`RunStatus` 取值 `new`、`queued`、`running`、`waiting`、`completed`、
`failed`、`cancelled`。`decide(state, command)` 校验状态转移并返回
`Decision`（事件、Activity 请求、定时命令）；`evolve(state, event)` 是改变
状态的唯一途径。`waiting` 状态的 Run 带有 `wait_reason`：`approval`、`retry`、
`activity_retry`、`external_outcome_unknown`、`result_material_missing`、
`contract_changed`、`authorization_changed` 或 `tool_intent_refresh_failed`。
`run.py` 中的主要规则：

| 转移 | 规则 |
|------|------|
| `CreateRun` -> `RunCreated` | 只能从 `new` 发生，进入 `queued`；载荷包含家族、定义 pin 与 manifest、策略快照、`semantic_payload`（输入引用与摘要） |
| `StartRun` -> `RunStarted` | 只能从 `queued` 发生 |
| `WaitRun` -> `RunWaiting` | 只能从 `running` 发生；`approval` 原因要求存在未决审批 |
| `ApprovalRequested` | 仅在没有在途 Activity 时把 Run 停在 `waiting(approval)` |
| `ResumeRun` -> `RunResumed` | `retry`、`external_outcome_unknown`、`result_material_missing` 三种等待不允许 |
| `RefreshToolIntent` -> `ToolIntentRefreshRequested` + `RunResumed` | 仅 agent；从 `waiting(contract_changed / authorization_changed / tool_intent_refresh_failed)` 续期一个确定未发送的调用意图 |
| `FailRun` -> `RunFailed` | 不可重试时，可从 `running` 或 `waiting` 发生 |
| `FailRun(retryable)` -> `RunAttemptFailed` | 进入 `waiting(retry)`，并登记一个 `min(5 s x 2^retry_generation, 300 s)` 后触发的 `RetryRun` 定时器；外部副作用未知时拒绝 |
| `RetryRun` -> `RunRetried` | 只能从 `waiting(retry)` 且无活跃 Activity 时发生；回到 `queued`，`retry_generation + 1`，轮次与尝试计数清零 |
| `RetryActivity` -> `ActivityAttemptScheduled` | 进入 `waiting(activity_retry)`，并登记 `ResumeRun` 定时器；generation 不变 |
| `CompleteRun` -> `RunCompleted` | 只能在 `running` 且没有活跃 Activity 时发生 |
| `CancelRun` -> `RunCancelled` | 任何已创建的非终态都可以（对已取消的 Run 重复取消为空操作）；同时取消活跃 Activity |

终态 Run 只把对应的终态命令、迟到的 `ExpireApproval` / `EscalateApproval` 和
`RevokeGrant` 当作空操作吸收；`RecordModelUsage` 与
`RecordArtifactVersionProduced` 仍会被接受。存在完整性冲突的副作用操作会阻止所有
推进类命令（启动、恢复、重试、完成、新 Activity 或审批）。

终态事件会在同一事务里把该 Run 未完成的 `execution_activity_tasks` 行置为
`cancelled`（`RUN_CANCELLED` / `RUN_FAILED` / `RUN_COMPLETED`），并取消匹配的
定时器。

## 命令与命令入口

`CommandEnvelope`（`api/app/domain/execution/commands.py`）指向一个事件流
（`stream_type`、`stream_id`），携带 `command_id`、schema 版本、可选的
`expected_stream_version`、归属范围（`owner_user_id` 与 `team_id` 二选一）、
`correlation_id`、`causation_id`、`issued_at`、载荷；worker 结果还带
`ActivityLeaseProof`（`activity_id`、请求与 claim 代次、`worker_id`）。

Run 命令（`_COMMAND_PAYLOADS` 加 `EFFECT_COMMAND_MODELS`）：
`CreateRun`、`StartRun`、`WaitRun`、`ResumeRun`、`RetryRun`、`CompleteRun`、
`FailRun`、`CancelRun`、`RequestActivity`、`MarkActivityCallStarted`、
`CompleteActivity`、`FailActivity`、`MarkActivityOutcomeUnknown`、
`RequestApproval`、`DecideApproval`、`ExpireApproval`、`EscalateApproval`、
`DeclareRoundBatch`、`DecideApprovalBatch`、`RetryActivity`、
`RecordToolExposure`、`RecordPlanVersion`、`RevokeGrant`、`RefreshToolIntent`、
`RecordModelUsage`、`RecordArtifactVersionProduced`、`PrepareEffectOperation`、
`StartEffectDispatch`、`RecordEffectObservation`、`ResolveActivityOutcome`、
`SupplyActivityResult`、`AbandonEffectResolution`。

Run 事件（`_EVENT_SPECS` 加 `EFFECT_EVENT_TYPES`）：

- Run：`RunCreated`、`RunStarted`、`RunWaiting`、`RunResumed`、
  `RunAttemptFailed`、`RunRetried`、`RunCompleted`、`RunFailed`、`RunCancelled`。
- Activity：`ActivityRequested`、`ActivityCallStarted`、`ActivityCompleted`、
  `ActivityFailed`、`ActivityOutcomeUnknown`、`ActivityCancelled`、
  `ActivityAttemptScheduled`。
- 审批：`ApprovalRequested`、`ApprovalDecided`、`ApprovalExpired`、
  `ApprovalBatchRequested`、`ApprovalBatchExpired`、`ApprovalSuperseded`、
  `ApprovalQuorumProgress`、`ApprovalEscalated`、`ApprovalExtended`、
  `ApprovalTimerDeferred`、`PolicyEvaluated`、`PreviewProduced`。
- 轮次、工具与计划：`RoundBatchDeclared`、`ToolIntentRefreshRequested`、
  `ToolExposureChanged`、`PlanVersionProduced`、`GrantRevoked`。
- 委派：`DelegationStarted`、`DelegationCompleted`、`DelegationFailed`。
- 用量与产物：`ModelUsageRecorded`、`RunUsageAccrued`、`ArtifactVersionProduced`。
- 副作用：`EffectOperationPrepared`、`EffectDispatchStarted`、
  `EffectReceiptRecorded`、`EffectOutcomeObserved`、
  `EffectManualResolutionAccepted`、`EffectResultAttached`、
  `EffectResolutionAbandoned`、`EffectIntegrityConflict`。

无论来源，每条命令都经过 `execution_command_inbox`：

- API 通过 `CommandIngress.submit()` 写入；定时器与委派级联直接插入行；内核
  worker 在进程内调用编排器（`RunService.submit`），但编排器仍先 claim 这条
  inbox 行（`handle_in_session`）。这一行就是幂等记录：重复的 `command_id`
  返回已存结果，同一 id 不同载荷视为信封冲突。
- 当 `EXECUTION_MAX_ACTIVE_RUNS_PER_SCOPE`（默认 200）大于 0 时，`CreateRun`
  会取按范围的 advisory 锁，统计已预留的根 Run（含待处理的 `CreateRun` 行），
  超限抛 `AdmissionLimitExceededError`（HTTP 429，
  `errors.quota.maxConcurrentTasks`）。父子 Run 共用这份容量。
- 被 claim 超过 `EXECUTION_INBOX_MAX_CLAIM_ATTEMPTS`（10）次的行转为
  `dead_lettered`，拒绝码 `COMMAND_DEAD_LETTERED`。

拒绝是结果而不是异常：`INVALID_TRANSITION`、`UNKNOWN_COMMAND`、
`INVALID_COMMAND_SCHEMA`、`EXPECTED_VERSION_CONFLICT`、`CONCURRENCY_CONFLICT`、
`PAYLOAD_TOO_LARGE`（`api/app/domain/execution/errors.py`）。发现别的 worker
正持有 claim、或评测容量耗尽的命令返回 `deferred`，稍后重试。

## 命令 -> 事件 -> Activity -> 投影

![命令流水线](../assets/diagrams/kernel-command-pipeline.png)

`SqlAlchemyExecutionOrchestrator._process()`
（`api/app/infrastructure/execution/sqlalchemy_orchestrator.py`）在一个
PostgreSQL 事务里处理一条命令：

1. 把载荷升级（upcast）到最新注册的 schema 版本。
2. worker 结果与副作用命令先取范围 advisory 锁并校验租约栅栏
   （`postgres_activity_fence.py`），再加载状态。
3. 加载经过校验的状态（`VerifiedAggregateLoader`）：最新快照、锚点事件哈希
   校验、尾部重放并校验哈希。
4. 调用 `RunAggregate.decide()`，把领域错误映射为拒绝码。
5. 追加事件（乐观 `expected_version`；冲突时最多尝试 3 次，退避
   10/30 ms）。
6. 同一事务内：绑定内容事件、投影副作用事件、结算 Activity 运行行（状态，以及
   不进事件流的 `decision_payload`）、每个事件写一行 `execution_outbox`、插入新的
   `execution_activity_tasks` 与 `execution_scheduled_commands`、取消取消事件
   已出现的定时器；每 50 个流版本或遇到终态事件保存一次快照。

外部工作只能由已持久化的事件引发：带 Activity 请求或定时器却没有事件的
`Decision` 会直接报错。

## 事件存储与快照

`PostgresEventStore`（`api/app/infrastructure/execution/postgres_event_store.py`）：

- `execution_events` 只追加。每个事件按流保存 `prev_hash` 与 `event_hash`；
  读取时校验哈希链，失败记 `event_hash_mismatch`。
- 追加在整个事务期间持有按归属范围的 advisory 锁，因此同一范围内全局
  `position` 按提交顺序无间隙，范围投影器不会跳过尚不可见的位置。不同范围
  并行追加。
- `execution_stream_owners` 把每个流固定到一个归属范围；不一致时抛
  `StreamOwnerScopeMismatchError`。
- 事件载荷上限 64 KiB（`PAYLOAD_TOO_LARGE`）。大输入、结果和决策载荷放在
  对象存储或 Activity 行上，通过摘要绑定。
- 事件分公开与内部两半，只有公开部分进入公开投影。
- `execution_snapshots` 可随时丢弃（`PostgresSnapshotStore`）；序列化版本
  （当前为 12）或锚点哈希不匹配的快照会被忽略，改为重放事件流。

Schema 演进遵循 `api/app/domain/execution/EVOLUTION.md`：已持久化的版本不能
以不同形状重新注册，任何字段变化都要新增版本并提供 upcaster，
`test_schema_guards.py` 固定各版本字段集。

## 决策

`DecisionWorker`（`api/app/application/execution/decision_worker.py`）加载
`execution_run_projection.decision_due_at` 已到期的 Run
（`PostgresRunDecisionSource`），补齐已结算 Activity 的决策载荷（经摘要校验），
再调用 `next_command()`（`api/app/application/execution/decisions/__init__.py`）。
有定义 pin 时使用被 pin 的规划器；旧的 `DECISION_PLANNERS` 表只在未配置定义
注册表时服务未 pin 的 Run。得到的命令经 `RunService` 提交。规划器抛异常时分别在
5 秒、10 秒后重试；第三次失败把 Run 停放到 `execution_poisoned_runs`（不再做决策），
并通知其归属用户（`execution_blocked`）。无法解码的投影行同样隔离到这里，不影响
整批。`RequestApproval` 与 `DeclareRoundBatch` 会注入当前 Operations Policy 的
审批 TTL，且 TTL 参与命令 id 计算。

`lifecycle_command()`（`decisions/base.py`）处理通用状态：`queued` 提交
`StartRun`；`waiting` 视为空闲（由定时器或人工命令唤醒）；终态 Run 空闲。

各家族规划器：Agent `agent.v1`/`agent.v2`（`decisions/agent.py`）与
`agent.v3`-`agent.v5`（`decisions/agent_v3.py`）；Ask（`decisions/ask.py`）；
`kb_ingest`、`automation`、`patrol`、`remediation` 通过 `next_plan_command()`
执行声明式 `WorkflowPlan`。带上下文协议的定义在每轮模型调用前设置
`context.prepare` -> `context.compact` -> `context.prepare`
（-> `safety.classify`）闸门（`decisions/context.py`）。

### 并行工具调用与审批集

从 `agent.v3` 起，一轮模型输出的工具调用通过 `DeclareRoundBatch` ->
`RoundBatchDeclared`（轮次序号、调用顺序、批次摘要）一起声明。
`round_scheduler.dispatchable()` 决定哪些调用可以开始：

- 在途调用最多 `parallel_tool_calls` 个（Agent 策略，默认 4，最大 8）；
  `max_tool_calls_per_round` 限制每轮调用数（16）；
- `filesystem`、`shell`、`browser`、`plan` 并发组串行执行；
- `external_write` 或 `interactive` 调用是屏障：前面声明的调用全部终结后才
  单独启动；
- 需要审批的调用等待审批通过。

同一轮里需审批的调用组成一个审批批次（`ApprovalBatchRequested`，确定性
`batch_id`）。审批人可以逐项决定（`DecideApproval`），也可以整批决定
（`DecideApprovalBatch`）；T2 调用需要冻结的 `governance.quorum` 个不同审批人
同意。过期处理遵循冻结的 `governance.on_expire`；审批暂不可决时被推迟的定时器
15 分钟后重新触发，按倍数递增，上限 4 小时。`agent.v4` 及以上在审批前先跑只读的
`tool.preview`；被批准的主体绑定预览摘要，发送时预览变化会使审批失效
（`ApprovalSuperseded`）。接口与审批人规则见[治理](governance.zh-CN.md)。

## Activity

Activity 是由事件请求、由注册 handler 执行的一个外部工作单元
（`api/app/application/execution/activity_types.py`）：

| 类型 | Handler | 使用方 |
|------|---------|--------|
| `model.call` | `activities/model_call.py` | agent、ask |
| `retrieval.search` | `activities/retrieval.py` | agent、ask |
| `context.prepare`、`context.compact` | `activities/context_prepare.py`、`activities/context_compact.py` | 带上下文协议的 agent/ask 定义 |
| `safety.classify` | `activities/safety_classify.py` | `agent.v5` |
| `tool.call` | `activities/tool_call.py` | agent |
| `tool.preview` | `activities/tool_preview.py` | `agent.v4` 及以上 |
| `tool.intent_refresh` | `activities/tool_intent_refresh.py` | agent |
| `child_run.start` | `activities/child_run.py` | agent（`agent_delegate`）、automation |
| `knowledge.build` | `activities/resource_build.py` | kb_ingest |
| `patrol.execute`、`patrol.validate` | `activities/patrol.py` | patrol |
| `remediation.execute` | `activities/remediation.py` | remediation |

### 租约、栅栏与心跳

`ActivityWorker` 通过 `PostgresActivityStore` 从 `execution_activity_tasks`
claim 任务，使用独立连接池（`execution_activity_max_concurrency + 1` 个连接），
保证 claim 与心跳不会排在 handler 事务后面。

- claim TTL 30 秒；worker 每 10 秒续约一次（`claim_ttl / 3`），每次续约限时
  `claim_ttl / 6`。续约被拒或超时即在本地失去租约，迟到的响应也无法恢复。
- 执行 handler 前，worker 先根据 Run 的定义 pin 解析精确的 handler 版本（与行上
  `definition_digest` / `handler_version` 不一致抛 `DefinitionIntegrityError`；
  本地缺少代码则推迟 claim），再标记调用开始（`mark_call_started` +
  `MarkActivityCallStarted`），之后才启动 handler。
- 每个结果都带 `ActivityLeaseProof`。编排器在结算事务里拿它与已加锁的任务行
  比对（`authorize_activity_command`、`ensure_activity_lease_current`），失去
  租约的 worker 无法结算。
- 公开数据与结果摘要在提交前做凭据脱敏（`credential_redactions_total`）。

### 超时、重试与未知结果

- `ActivityRequested` 会登记一个定时器，在 `timeout_at` 投递
  `FailActivity(ACTIVITY_TIMEOUT)`，worker 也会在该时刻停止 handler。对于已开始
  的非幂等 Activity，`PostgresActivityTimeoutGuard` 拒绝这次超时，改走未知结果
  协议。
- handler 抛出基础设施错误（`SQLAlchemyError`、`OSError`、`TimeoutError`）且
  自身幂等或可安全恢复时，按 `min(5 s x claim_generation, 60 s)` 退避推迟；
  其他异常结算为 `ACTIVITY_HANDLER_ERROR`，非幂等 handler 则结算为
  `NON_IDEMPOTENT_OUTCOME_UNKNOWN`。调用尚未开始、却被 claim 超过
  `EXECUTION_ACTIVITY_MAX_CLAIM_ATTEMPTS`（5）次的行转为 `dead_lettered`，
  同一事务向 inbox 写入 `FailActivity(ACTIVITY_DEAD_LETTERED)`，下一轮即收敛
  Run（超时定时器仍作兜底）。调用已开始的行不会因计数被转为死信。
- 非幂等 handler 在 `call_started` 之后被重新 claim 时，直接结算为
  `ActivityOutcomeUnknown`，绝不重复执行。
- Activity 级重试（`RetryActivity`）对 `MODEL_PROVIDER_UNAVAILABLE`、
  `MODEL_CALL_TIMEOUT`、`ACTIVITY_TIMEOUT`、`ACTIVITY_DEFERRED_LIMIT`、
  `CONTEXT_PREPARATION_TRANSIENT` 以新的尝试身份重跑同一个逻辑 Activity，退避
  `min(5 s x 2^attempt, 300 s)`，次数受 Agent 策略 `max_attempts`（默认 3）限制。
  `tool.call` 只有在冻结的调用契约可安全恢复时才重试；其他失败直接让 Run 失败，
  不做 Run 级重试。

## Outbox、Inbox worker 与定时器

- `InboxWorker` 把待处理 inbox 行交给编排器。
- `TimerDispatcher` claim 到期的 `execution_scheduled_commands` 行（claim TTL
  30 秒），把其中的命令信封写入 inbox。定时器是确定性的（`uuid5` id），由列出的
  事件类型（以及可选的 Activity id）取消。
- `OutboxDispatcher` claim `execution_outbox` 行并按目的地投递：
  `execution.events`（Redis 唤醒提示）、`approval.notice`（站内审批通知）、
  `approval.escalation`（站内通知加 SSRF 安全的升级 webhook，单次 10 秒）、
  `run.delegation_cascade`（取消子 Run / 撤销授权）。审批决定还会写
  `execution_approval_audit_outbox` 行，一次性投递进签名审计链。

## 准入、授权与预算

`RunAdmissionService.admit()`（`api/app/application/execution/admission.py`）
是创建任何 Run 的唯一入口，在一个准入事务内完成：

1. Run id 由幂等键（`uuid5`）派生，否则随机；命令 id 同理。
2. 解析定义：家族当前 head；委派子 Run 用父 Run 的精确 pin。
3. 冻结策略快照：基于当前 Execution Policy（要求 head 新鲜）执行
   `derive_run_policy_snapshot()`；委派子 Run 用父 Run 的精确策略版本。
4. 构造私有输入：剔除内核专用键；被 pin 的规划器不加载技能时丢弃
   `skill_bindings`；带上下文协议的定义会解析上下文资源并冻结对话集合；附加
   用量标记（`production`、`evaluation_subject`、`evaluation_judge`）与配置 id。
5. 保存输入对象（`put_input`），按摘要绑定。
6. 签发 Run principal 与委托授权（`run_grants.issue_run_grant`）：工具与集成
   来自请求者的主技能（无技能则为 `*`），知识库版本，以及来自冻结策略的预算。
   委派子 Run 深度为 `parent + 1`，授权收窄到父 Run 的授权之内。
7. 提交 `CreateRun` v3（带准入上限）。

模型物理并发是另一套预算：`PHYSICAL_GLOBAL_CONCURRENCY`、
`PHYSICAL_USER_CONCURRENCY`、`PHYSICAL_PROVIDER_CONCURRENCY`（为空表示不限，
但仍统计占用）与 `PHYSICAL_BUDGET_POLICY_REVISION`
（`api/app/composition/physical_budget.py`）。内核负责初始化该策略，API 只做
校验。模型发送在调用方事务内预留并结算占用
（`infrastructure/execution/budget_dispatch.py`、`ordinary_budget_dispatch.py`；
不属于 Run 的直接请求走 `direct_physical_dispatch.py`）。详见[推理](inference.zh-CN.md)。

Run token 上限（`api/app/domain/execution/run_budget.py`）：`RunUsageAccrued`
是 `usage_total` 的唯一来源。用量超过有效上限（`run_token_cap`，默认
2,000,000，或委派子 Run 冻结的上限）后，v3 规划器不再请求模型调用，因此最多
超出一轮。供应商未报告用量的模型调用按保守估算计费。

## 外部副作用

外部副作用（MCP 写操作、修复动作）记在 Run 事件流内部，而不是另起一套生命
周期（`api/app/domain/execution/effect.py`、
`api/app/application/execution/effect_service.py`）：

1. `PrepareEffectOperation` 记录 `EffectOperationSpec`（operation 与
   invocation id、供应方身份与已注册的定位符、契约/参数/目标摘要、幂等键、
   能力、截止时间）。
2. `StartEffectDispatch` 把发送绑定到当前租约证明。
3. 记录发送结果（`RecordEffectObservation`）：`applied`、`not_applied`、
   `pending`（MCP Task 仍在运行）或 `unknown`。

副作用状态：`prepared`、`sending`、`pending`、`unknown`、`applied`、
`not_applied`。能力（`native_safe`、`dedupe_resolve`、`dedupe_only`、
`resolve_only`、`manual_only`）决定恢复时允许做什么。结果未知期间 Run 停在
`external_outcome_unknown`（已应用但结果缺失时为 `result_material_missing`），
且不能整体重试。重试的 Activity 先读自己的日志（`recover`），绝不重复发送。

`EffectReconciler`（`effect_reconciler.py`，维护循环 `execution-effects`）处理
`execution_effect_requests`：供应方查询、有证据支撑的人工裁定
（`ResolveActivityOutcome`、`SupplyActivityResult`）以及
`AbandonEffectResolution`。读取证据前会重新校验发起人的权限。没有未决操作后
Run 自动恢复。接口：`GET /api/execution-runs/{run_id}/effects`、
`GET .../effects/{operation_id}`、`POST .../effects/{operation_id}/queries`、
`.../resolutions`、`.../abandon`、
`GET .../effects/{operation_id}/requests/{request_id}`。

## Run 计划

`plan_write` / `plan_update` 生成按内容寻址的 `RunPlan` 版本
（`api/app/domain/execution/run_plan.py`；最多 64 项，状态 `pending`、
`in_progress`、`done`、`blocked`、`skipped`）。工具返回前先把版本写入
`execution_run_plans`（按摘要为键，不可变）；随后规划器提交
`RecordPlanVersion` -> `PlanVersionProduced`，设置 `RunState.plan_head`。
Agent 策略开启 `plan_required` 且允许的轮数超过 `plan_threshold_rounds`（6）
时，尚未记录计划的轮次只暴露 `plan_write` 和只读工具（若工具清单里没有
`plan_write`，闸门自动关闭并在公开信息中注明）。
`GET /api/execution-runs/{run_id}/plan` 读取当前计划。

## 委派

`agent_delegate`（策略 `DELEGATION_INTERACTIVE`，Activity `child_run.start`）
启动子 Agent Run（`activities/child_run.py`）：

- 子 Run 以父 Run 的精确定义 pin 和策略快照准入，沿用父 Run 的请求者，深度
  `parent + 1`（受 `delegation.max_depth` 限制，默认 1，最大 2），授权收窄到
  父 Run 之内。`max_fanout`（默认 4，最大 16）限制父 Run 的活跃子 Run 数，
  在子 Run 准入时检查。
- 子 Run 只能看到任务简述、显式的上下文来源句柄和父 Run 绑定的子集；其结果
  作为委派调用的工具结果返回。
- 预算：子 Run 的 token 上限是父 Run 剩余 token 的 `budget_fraction`（默认
  `default_budget_fraction` 0.25）；一个 Run 已承诺的比例之和不超过 1
  （`DELEGATION_BUDGET_INVALID`）。子 Run 的 `usage_total` 计入父 Run。
- 事实：`DelegationStarted`、`DelegationCompleted`、`DelegationFailed`；
  投影到 `execution_delegations`
  （`GET /api/execution-runs/{run_id}/delegations`）。
- 级联（`delegation_cascade.py`）：父 Run 被取消时，先撤销委派状态为
  `started` 或 `unknown` 的子 Run 授权，再取消它们（`CancelRun(parent_cancelled)`）；
  父 Run 授权被撤销时，子 Run 授权一并撤销。投影器在自身事务里把级联写入
  outbox，dispatcher 以确定性命令 id 至少投递一次。

Automation Run 用同一个 Activity 启动由输入描述的关联子 Run。

## 流式输出

进度是仅用于展示的遥测，从不进入事件流
（`api/app/application/execution/progress.py`）。handler 调用
`context.report_progress`；`PostgresActivityProgressSink` 以确定性 id 把脱敏后
的行写入 `execution_public_events`。类型：`step`、`message`、`text_delta`、
`stream_reset`、`tool_calls_started`。

`model.call` 始终流式。文本按每片不超过 4,096 字符的 `text_delta` 发布，
带每个 Activity 内递增的 `seq`；工具调用增量从不发布。首个分片之后发生传输
重试时发出 `stream_reset`，`seq` 从 0 重新开始。推理文本只有在 Agent 策略开启
`stream_reasoning_summary` 时才发布（阶段 `reasoning_summary`）。正式结果以结算
的 `CompleteActivity` 为准；已推送的增量与之不一致时以结果为准，并计入
`opencitadel.model_call.stream_result_mismatch`。单次流上限 1 MiB。

## 上下文编译、压缩与检查点

对带上下文协议的定义（manifest 中含 `context.prepare`），模型输入由
`api/app/application/execution/context_compiler.py` 在定义所证明的
`ContextPolicy` 下确定性编译（`api/app/domain/runtime_policy/context.py`：
`max_input_tokens` 32,768、`main_output_tokens` 4,096、
`summary_output_tokens` 1,024、`selected_sources` 128、`recent_units` 4、
`read_bytes` 64 KiB、`prepare_bytes` 8 MiB、`compactions_per_round` 2（v2 及以上
agent/ask 为 4）、`compactions_per_run` 128）。

- 各轮之间只追加：平台指令（及延迟工具目录）、Run 计划与已加载技能、更早的
  对话、任务证据、当前任务、本 Run 的各轮。只有顶部由内核持有的文本（计划、
  目录、已加载技能）可以原位替换，从而保持供应商前缀缓存稳定。
- 不可信原文（工具与子 Run 结果、检索、记忆、附件）会被围栏包裹；引用了其中
  任何一项的摘要同样被包裹。
- 选择结果放不下时由 `context.compact` 对分块做摘要，摘要携带精确的原文闭包。
  模型可用 `context_read_source` 通过与 Run 无关的句柄分页读回原文。
- 完成的摘要只从正式的压缩完成事件发布为上下文检查点
  （`execution_context_checkpoints`、`execution_context_checkpoint_heads`）；
  过期写入方不能替换 head。

## 投影与公开事件

`PostgresFormalProjector` 只从 `execution_events` 按归属范围推导所有正式读模型，
进度记录在 `execution_projector_checkpoints` 与 `execution_scope_head`：
`execution_run_projection`（状态、决策到期时间）、
`execution_activity_projection`、`execution_approval_projection`、
`execution_resource_build_projection`、`execution_public_events`、
`execution_tool_exposure`、`execution_delegations`。它还写审批通知、升级与级联
的 outbox 行，并在开启 OpenTelemetry 时导出 GenAI span。

某个范围的投影连续失败 3 次会被隔离到 `execution_poisoned_scopes`，本轮继续处理
其他范围。

公开事件用 HMAC 签名的不透明游标读取（`PublicEventCursor`；
`PUBLIC_CURSOR_SECRET`，未配置时回退为由 `API_KEY_SECRET` 派生的值）：

- `GET /api/execution-runs/{run_id}/events?after=<cursor>`
- `GET /api/execution-runs/{run_id}/events/stream`（SSE；用 `Last-Event-ID` 或
  `after` 续传；事件名 `execution`；视图过期、正在重建或权限被撤销时发送带代码的
  `refresh` 事件并结束）。

更完整的执行视图（`/api/execution-runs`、`/view`、`/steps`、`/timeline`、
`/tools`、内容与引用读取）见[执行分析](execution-analysis.zh-CN.md)。

## 恢复

- 管理员通过 `POST /api/admin/execution/recover`（`scope_key` 为 `user:<id>`
  或 `team:<id>`，附原因；会审计）请求重建某个范围，通过
  `GET /api/admin/execution/projection-status` 查看状态。
- `PostgresRecoveryWorker`（循环 `execution-recovery`）执行
  `rebuild_verified_scope()`：标记范围重建中、从事件重建投影、校验决策输入
  （`recover_scope`）、清除标记，并审计结果。范围重建期间，该范围的 Activity
  claim 被推迟（`RunContextUnavailableError`），不会失败。
- 运维也可以用内核的数据库凭据离线重建单个范围：
  `python -m app.rebuild_execution_projection --scope user:<id>`（或
  `team:<id>`；`--reexport-spans` 重新发送 GenAI span）。
- 被隔离的 Run 和范围在恢复前一直被排除。

## 保留与垃圾回收

| 对象 | 配置（默认值） | 机制 |
|------|----------------|------|
| 已结算 inbox 行 | `EXECUTION_INBOX_RETENTION_DAYS`（7） | 调度器 leader tick，`ExecutionQueueRetentionService` |
| dead-lettered inbox 行 | `EXECUTION_INBOX_DEAD_LETTER_RETENTION_DAYS`（30） | 同上 |
| outbox 行 | `EXECUTION_OUTBOX_RETENTION_DAYS`（7） | 同上 |
| 定时器 | `EXECUTION_TIMER_RETENTION_DAYS`（30） | 同上 |
| 终态 Activity 行 | `EXECUTION_ACTIVITY_RETENTION_DAYS`（30），仅在 Run 终态后 | 同上 |
| 批大小 | `EXECUTION_QUEUE_PURGE_BATCH_SIZE`（500） | 天数为 0 关闭该队列清理 |
| 私有对象（`execution/inputs`、`results`、`context_documents`、`context_sources`） | `EXECUTION_OBJECT_RETENTION_DAYS`（30）、`EXECUTION_OBJECT_ORPHAN_HOURS`（24）、`EXECUTION_OBJECT_GC_BATCH_SIZE`（100） | `ExecutionObjectGC`；保留的会话、pin 和未决副作用优先于时间 |

这些任务从不删除事件。执行视图缓存由 `execution-view-cache` 循环清理。

## 执行定义

`DefinitionManifest`（`api/app/domain/execution/definition.py`）是 Run 在代码层面
的语义：家族、`definition_version`、规划器与上下文编译器版本、上下文协议版本、
允许请求的精确 handler 版本、支持的命令/事件 schema 范围、构建产物摘要；带上下文
协议的定义还包含经证明的 `ContextPolicy`。其摘要构成 Run 的 `DefinitionPin`，
冻结在 `RunCreated` 中；每个 `RequestActivity` 都携带定义摘要与 handler 版本。

代码内置定义（`api/app/composition/execution_definitions.py`）：

| 家族 | 版本 |
|------|------|
| agent | v1（旧轮次语义）、v2（+ `context.prepare`/`context.compact`）、v3（轮次批次、委派、`context.v3`）、v4（+ `tool.preview`）、v5（+ `safety.classify`） |
| ask | v1、v2（带上下文协议）、v3（`context.v3`） |
| kb_ingest、automation、patrol、remediation | v1 |

迁移依靠 pin 而不是改写：运行中的 Run 保持精确 pin 直到结束，只有新准入的 Run
使用家族 head。初始 head 为本地最高版本；部署不会移动已存在的 head。每个内核发布
自身能力（`execution_worker_capabilities`），决策、inbox 与 Activity 来源只提供
本进程支持其定义、schema 与 handler 的工作；其余工作等待
（`DefinitionUnavailable`）而不是失败。管理员通过请求移动 head 或退役版本，由
`execution-definitions` 循环处理（仅管理员，审计记录在
`execution_definition_changes`）：

- `GET /api/admin/execution-definitions`、`GET /api/admin/execution-workers`
- `POST /api/admin/execution-definitions/{family}/head`
- `POST /api/admin/execution-definitions/{family}/{version}/retire`
- `GET /api/admin/execution-definition-requests/{request_id}`
- `GET /api/execution-runs/{run_id}/definition-availability`

## 关键表

| 表 | 作用 |
|----|------|
| `execution_events` | 只追加的哈希链事件 |
| `execution_stream_owners` | 流 -> 归属范围 |
| `execution_snapshots` | 可丢弃的重放快照 |
| `execution_command_inbox` | 命令幂等、准入预留、死信 |
| `execution_outbox` | 按事件与目的地的投递 |
| `execution_scheduled_commands` | 持久化定时器 |
| `execution_activity_tasks` | Activity 请求、租约、`decision_payload` |
| `execution_run_projection`、`execution_activity_projection`、`execution_approval_projection`、`execution_resource_build_projection` | 正式投影 |
| `execution_public_events` | 脱敏后的公开事件流（正式事件 + 进度） |
| `execution_projector_checkpoints`、`execution_scope_head` | 投影器位置 |
| `execution_poisoned_runs`、`execution_poisoned_scopes`、`execution_recovery_requests` | 隔离与恢复 |
| `execution_approval_audit_outbox` | 审批决定写入签名审计链 |
| `execution_run_principals`、`execution_delegated_grants` | Run 身份与授权 |
| `execution_delegations`、`execution_run_plans`、`execution_tool_exposure` | 委派、计划与暴露记录 |
| `execution_mcp_input_requests` | MCP elicitation 请求 |
| `execution_effect_operations`、`execution_effect_receipts`、`execution_effect_requests` | 副作用日志与对账 |
| `execution_context_cuts`、`execution_context_checkpoints`、`execution_context_checkpoint_heads`、`execution_context_summary_proposals` | 上下文来源切面与检查点 |
| `execution_objects`、`execution_object_runs` | 私有对象登记与 GC 栅栏 |
| `execution_definitions`、`execution_definition_heads`、`execution_worker_capabilities`、`execution_definition_requests`、`execution_definition_changes`、`execution_definition_admissions` | 执行定义 |

这些表由 `api/alembic/versions/` 创建，并受租户 RLS 保护。

## 配置

| 配置 | 默认值 | 含义 |
|------|--------|------|
| `EXECUTION_ACTIVITY_BATCH_SIZE` | 100 | 每条控制面通道的批大小 |
| `EXECUTION_ACTIVITY_MAX_CONCURRENCY` | 8 | 每进程并发 Activity claim 数；超过 `POSTGRES_POOL_SIZE + POSTGRES_MAX_OVERFLOW` 时内核拒绝启动 |
| `EXECUTION_IDLE_POLL_SECONDS` | 1.0 | 空闲等待 / Redis 阻塞时长 |
| `EXECUTION_ACTIVITY_MAX_CLAIM_ATTEMPTS` | 5 | Activity 死信阈值 |
| `EXECUTION_INBOX_MAX_CLAIM_ATTEMPTS` | 10 | inbox 死信阈值 |
| `EXECUTION_MAX_ACTIVE_RUNS_PER_SCOPE` | 200 | 每个归属范围的活跃根 Run 数（0 = 不限） |
| `EXECUTION_KERNEL_METRICS_PORT` | 9108 | 指标端口（0 = 关闭） |
| `EXECUTION_KERNEL_HEALTH_FILE` | `/tmp/opencitadel-execution-kernel.health` | 存活标记文件 |
| `EXECUTION_KERNEL_HEALTH_MAX_AGE_SECONDS` | 30 | 标记文件超过此时长即判定存活失败 |
| `OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` | 90 | 关停排水窗口 |
| 保留相关配置 | 见上文 | 队列与对象回收 |

单个 Run 的行为（轮数、重试、并行度、超时、token 上限、委派、审批法定人数与
过期）来自冻结的 Execution Policy 快照，而非部署配置，见[治理](governance.zh-CN.md)。

## 运维说明

- 需要吞吐时可运行多个内核副本；正确性依赖 PostgreSQL 锁、租约和幂等命令，
  不依赖单一 leader（调度器的 leader tick 使用租约）。
- 部署移除了仍被活跃 Run pin 住的定义版本时，这些 Run 会一直等待；应在其 Run
  结束后再退役版本。
- Run 卡住通常是 `waiting` 在审批、未决副作用（`/effects`）或重试定时器上；
  取消前先查看公开事件和副作用操作。
- 不得手工修改 `execution_events`：哈希链校验会让该范围被隔离。
