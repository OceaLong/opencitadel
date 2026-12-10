# 评测控制面

[English](evaluation-control-plane.md)

评测将不可变 Dataset、Configuration、Rubric、Suite 与 Recorded/Isolated 来源组合成
持久化 Batch。每个 Subject 与 Judge Run 都使用[执行内核](execution-kernel.zh-CN.md)。
Batch 编排、评分、人工复核、环境 Lease 与预算账务分别有持久化状态来源，均不能替代
Run Event Log。

![评测准入、执行与评分](../assets/diagrams/evaluation-control-plane.png)

## 准入与内核归属

API 校验原始 Principal 与 OwnerScope，验证不可变版本成员关系及 Resource Pin，捕获
当前策略/配置证明，保存 Command 与 Batch 状态，不调用 Provider 或执行 Case。
Kernel 持有四条关键 `EvaluationRuntime` Lane：

| Lane                    | 职责                                                                        |
| ----------------------- | --------------------------------------------------------------------------- |
| `evaluation-scheduler`  | 认领并隔离 Batch、准入 Subject Run、对账 Result、提交取消与符合条件的重试。 |
| `evaluation-reconciler` | 对账 Judge Intent 和迟到的物理事实，消费持久化人工复核 Command。            |
| `evaluation-scoring`    | 发现 Batch、重新鉴权、计算 Rule Score、调度受限 Judge Run。                 |
| `evaluation-cleanup`    | 处理 Recording/Environment 工作、清理对象存储、维护 Summary Inventory。     |

Inventory 只负责发现，不代表授权。每次 Mutation 都重新校验原始请求人、当前成员关系、
所选版本和取消状态。权限撤销在对应 Owner 内处理；关键 Lane 的非预期失败撤销 Kernel
就绪状态并请求关闭，不能让已停止的评测服务继续标记为 Ready。

Case × Configuration × Repetition 的确定性矩阵产生持久化 Slot 与 Attempt。Source
预绑定、预算绑定、Execution Slot 准备、`CreateRun` 提交与 Attempt 绑定共享准入 UoW；
出错时整笔事务回滚。幂等 Admission Key 与 Claim Fencing 防止重复调度。Subject 复用
配置指定的 `agent` 或 `ask` Family，Source Type 为 `evaluation_recorded_case` 或
`evaluation_isolated_case`。Judge 使用 `ask`，Source Type 为 `evaluation_judge`，
`parent_run_id` 绑定 Subject，不增加 Run Family。

取消提交普通 Run Command 并等待正式结果。自动重试只允许已失败的基础设施 Attempt、
尚有重试额度且不存在未知副作用的情况。重试创建独立且有关联的 Attempt，不改写原 Run
或证据。Batch View 分别保留执行、评分、人工复核和清理状态。

## Recorded 与 Isolated 来源

Recorded 准入在 Run Admission 前绑定可信不可变 Recording 与所选 Tool Contract。
专用 Replay Adapter 消费 Recording；绑定缺失、不匹配、撤销或不可用时 Fail-Closed，
不能静默回退到真实外部写操作。Coverage 区分已消费、未使用与不匹配的调用。

Isolated 准入绑定已批准的 Environment Version、精确 Case Slot、请求人、Lease
Generation、Configuration Fingerprint 与 Policy Digest。`EnvironmentRuntime`
构建所选测试 Catalog，不使用普通 Session Catalog。调用前重新检查 Lease 状态/过期
时间/代次、当前工具策略、目标 Contract、凭据及所需审批。外部测试目标使用绑定 Lease
的注册 Executor；Sandbox 调用使用隔离 Adapter。Broker 部署参见
[评测环境](../evaluation-environments.md)。

Lease 状态持久化为 `allocated → preparing → ready → leased → cleaning →
verified_clean`；结果不确定或验证失败进入 `quarantine`。只有 `verified_clean` 可复用。
隔离中的 Lease 必须获得明确管理员修复授权才能重新清理；取消或进程退出不能证明清理
成功。

## 轨迹、Cassette 与完整回放

Trajectory 是一次 Subject Run 的有序事实序列（模型调用、带结果 digest 的工具
Invocation、审批决定、子 Run、压缩），由正式事件构建并存为内容寻址对象。步骤使用与
Run 无关的逻辑键（例如轮次与调用序号），不使用 Run 作用域的 id，所以同一 Case 的两次
Run 得到相同的轨迹 digest。它只含 digest 与计数，不含 Prompt、参数或结果原文。
Cassette 记录被录制 Run 的每一次物理模型调用：原生 Payload digest、脱敏响应或确定的原生
拒绝，按逻辑身份、attempt 与 Fallback 序号索引。响应体未被捕获（超过 1 MiB、被拒绝或
从未结算）的调用是缺口，该 Cassette 对它不可回放。轨迹与 Cassette 遵循对象保留与
OwnerScope，其他团队读取会被行级安全拒绝。录制详情返回轨迹与 Cassette 摘要。

`SuiteVersion.mode=replay_full` 与 `recorded`、`isolated` 并列，并进入 Suite
fingerprint。它要求录制版本，禁止绑定环境。该模式下仍由真实 Provider Adapter 构造原生
Payload 并经过 Dispatch Guard，`ReplayTransport` 只替换网络发送，按逻辑身份、attempt
与 Fallback 序号选取 Cassette 条目。拒绝条目按 HTTP 状态错误回放，因此 Fallback 路径也
被覆盖。Payload 不一致时抛出 `ReplayMismatch` 并指出首个分歧字段，不发真实请求，也不
回退到真实调用。`replay_full` Run 中任何其他物理发送（例如未录制的压缩）都以
`replay_send_not_replayable` 失败闭合。回放的调用写入 `replayed=true` 的
Dispatch/Settlement 行，费用为 0，带录制的 usage，不占用
`evaluation_budget_reservations`，也不进入生产账本。

轨迹规则扩展了规则引擎：`trajectory_contains`、`trajectory_order`、
`trajectory_max_calls`、`trajectory_no_effect_without_approval`、
`trajectory_policy_consistent`、`trajectory_delegation_depth`、
`trajectory_compactions_max`、`trajectory_tokens_max`。轨迹缺失或过大时评为
`not_evaluable`。否定约束用 `n: 0` 的 `trajectory_max_calls` 表达，没有单独的「文本不
包含」规则类型。`trajectory_policy_consistent` 需要第四阶段的 `policy_decision` 事实，
在此之前不可评。Rubric 维度可声明 `evidence=trajectory`，Judge 此时收到脱敏轨迹摘要
（工具名、参数 digest、结果摘要、决定），不会收到参数原文。默认 Rubric 新增
`process_efficiency` 与 `tool_appropriateness`。每条规则评分都会发出
`gen_ai.evaluation.result` 事件（规则类型作为 `gen_ai.evaluation.name`，附带分数与来源）。

`judge_mode=pairwise` 的 Rubric 让 Judge 比较同一 Case 的两个 Subject。每个配置与 Suite
的第一个配置（基线）配对；为消除位置偏差会交换答案顺序，交换标记与 id 不会进入 Judge
材料。偏好以规范方向单独存储（`evaluation_pairwise_results`），与逐点评分分开。
`GET /evaluation/batches/{batch_id}/pairwise` 返回偏好与 Bootstrap 胜率区间（平局按半场
胜利计），不返回 Judge 的理由。

### Suite Bundle

Suite 版本可导出为 zip Bundle（`bundle.json` 加内容寻址的 `objects/<sha256>`），接口为
`GET /evaluation/suite/versions/{version_id}/bundle`，导入为
`POST /evaluation/suite/bundles/import`，也可用
`python -m app.evaluation_bundle export --suite-version <uuid> --out <dir> --user <uuid> [--team <uuid>]`
与
`python -m app.evaluation_bundle import --path <dir> --user <uuid> [--team <uuid>]`
（导入时 `--request-id` 可选）。导入把
Bundle 当作不可信输入：重算每个 digest，校验 Suite `fingerprint` 与数据集
`membership_digest`，把身份重新绑定到导入者，在导入者作用域内重新解析 model id，
Cassette 按 digest 而不是版本 id 绑定。体积、条目数、压缩比与并发都有上限。Bundle 拒绝
带 Resource、Attachment、Knowledge 绑定的 Case，带 Resource 选择的 Configuration，以及
Isolated Suite。轨迹不随 Bundle 携带：导入后的录制没有轨迹。导入以 `evaluation.suite.publish` 记审计。

### 评测门禁（`make eval-gate`）

在待合入的第三阶段修复落地之前，门禁目前退出码为 2；见[当前限制](#当前限制)。

`ENV=test make eval-gate`（Makefile 不会设置 `ENV`）以 `replay_full` 回放 Bundle，零真实 Provider 调用，并套用版本化阈值
文件（顶层 `required_rules` 与 `rule_pass_rate_min`；可选的 `judge:` 块含
`dimension_min_mean` 与 `max_regression`，其中 `max_regression` 需要
`judge.baseline_path`）。它在 `tmp/eval-gate/` 下写出 JUnit 与 Markdown 摘要，
只含规则 id、分数、计数与原因码。退出码：0 通过，1 阈值未达，2 回放不匹配、出现真实
发送、输入无效或基础设施失败。必需规则为 `not_evaluable`、出错或缺失都算失败；阈值在
运行前固定。

Judge 阈值作用于录制的评判结果，门禁从不运行或接纳 Judge。门禁为每个回放的 Subject
结果按在线 Judge 的方式重建 Judge 材料，用其中 Subject 输出的 digest 选中 Bundle 携带的
Judge Cassette，并按当前 Rubric 重新校验 Cassette 的最终回答。随后各维度均值与
`dimension_min_mean` 比较，配置了 `max_regression` 时再与基线比较。某维度为
`not_evaluable`、出错或缺失（例如 Subject 失败）时该阈值不通过（退出 1）。回放结果没有
可用录制（没有对应其 Subject 输出的 Cassette，或 Cassette 的维度、证据已与 Rubric 不符）
视为过期：原因 `judge_recording_missing`，退出 2，需要重录。没有 `judge:` 块时门禁不读取
任何 Judge 录制。Judge Cassette 来自已打分的 Batch（Bundle 导出会携带），或来自
`python -m app.eval_gate record --judge`；pairwise Rubric 不回放（退出 2）。

前置条件：`ENV=test`（门禁会导入 Bundle 并向数据库写入门禁用户与模型，因此拒绝其他环境）；
已迁移（`app.migrate`）的专用数据库；内核数据库角色（门禁直接驱动内核 Lane）；以及按
部署上限设置的 `PHYSICAL_GLOBAL_CONCURRENCY`、`PHYSICAL_USER_CONCURRENCY`、
`PHYSICAL_PROVIDER_CONCURRENCY`（未设置则退出 2）。阈值文件默认
`EVAL_GATE_THRESHOLDS=api/evaluation_gate/eval-gate.yaml`，Bundle 默认
`EVAL_GATE_BUNDLE=api/evaluation_gate/bundle`。

### Cassette 重录

`POST /evaluation/recordings/{job_id}/rerecord`（请求体 `{"request_id": ...}`，返回 202）
重新生成过期的录制，例如 Subject 的请求构造变化后，回放报 `cassette_payload_mismatch`。
录制的源 Run 必须是某个 `recorded` Suite Batch 中的用例。重录会向该 Batch 提交一个只含
一个槽位的 `retry_failed` 子 Batch，用例、Configuration 与重复序号都与源 Run 相同。调度器
像普通 Batch 一样运行它：真实模型调用、预算预留与计费，子 Batch 也会被 Judge 打分。新的
录制任务沿用原来的选择项，绑定到子 Batch 的 Run 上等待；Run 成功后，任务在一个事务里发布
新的录制版本（含 Cassette 与轨迹）。原录制版本不可变，保持原样；要回放新录制，需要发布
引用它的新 Suite 版本。

血缘：子 Batch 的 `parent_batch` 是源 Batch，其命令载荷记下源录制任务与新录制任务，审计
`evaluation.recording.rerecord` 与 `evaluation.batch.retry_failed` 使用同一个 request id。
拒绝时返回 409：源 Run 不是 Batch 用例（`rerecord_source_not_batch`），源 Suite 不是
`recorded`（`rerecord_requires_recorded_suite`），或任务仍在排队或运行（`recording_busy`）。
Run 失败时新任务以 `rerecord_source_failed` 失败；子 Batch 结束仍没有该 Run，或调度器换了
新的 Run id 重试该用例时，以 `rerecord_source_unavailable` 失败。录制页面提供这个操作，
执行前需要确认「会产生真实模型调用并计费」。内置门禁 Bundle 改用
`python -m app.eval_gate record` 重新生成（见 `api/evaluation_gate/README.md`）。

### 当前限制

- `replay_full` 的端到端匹配与 `make eval-gate` 目前会失败（退出码 2）。模型可见的
  来源引用仍内嵌 Run 专属标识，在另一个 Run 中回放会得到不同的 Payload digest。需要
  待合入的第三阶段修复先让它们与 Run 无关。因此内置门禁 Bundle、阈值文件与 CI
  `eval-gate` Job 尚未交付。
- 内置门禁 Bundle 尚未携带 Judge 录制（确定性 fixture Provider 不回答门禁用例的 Judge
  请求），因此其阈值文件没有 `judge:` 块；要加上，需要用 `record --judge` 对能评判的
  Provider 重录。
- 重录只能跟随源 Run 来自 `recorded` Suite Batch 的录制。其他 Run 生成的录制，或工具
  契约已与当前内置工具不一致的录制，需要从新的 Run 重新录制。
- `trajectory_policy_consistent` 与 `opencitadel.approval.tier` /
  `opencitadel.policy.decision` 属性依赖第四阶段策略面；门禁中的委派深度与工具并行顺序
  用例依赖第三阶段。

## 物理模型调用与预算

Budget Namespace 固定 Suite、原始请求人、所选 Candidate、策略版本、来源身份以及
Batch Token/Money 限额。独立 Execution Slot 限制 Subject/Judge/Global/User 的 Run
并发。物理模型调用在共享 Dispatch 边界完成容量与预算预留，覆盖 Provider Attempt
及 Fallback Candidate；统计逻辑 Case 完成次数不足以核算物理调用用量。

发送前，持久化 Reservation 与 `execution_model_dispatches` 将物理 Call Identity、
Configuration、Price Snapshot、Lineage 和准入证明绑定。可信 Usage 及原始完成证据
产生正式结算和 Usage 记录。Token 或价格证据缺失时保留 Unknown，不能把缺失值记为零。
外部结果不确定时保留预算占用，并在未解决前阻止不安全的重试、评分和归档。关闭 Namespace
阻止新准入，不删除已有账务义务。迟到的原始证据可由 Kernel Authority 结算原调用，
不能伪造新的用户操作或物理调用。

## 评分与稳定完成切面

Rule、Model、Human Score 分别追加不可变来源版本，显式绑定 Result、Subject Run、
Rubric 与 Evaluation Revision。缺失或不可评维度保留 Null。Required Rule 通过率以
有效完成的 Case 为分母，同时报告 Missing/Excluded 数量；可选 Rule 不扩大覆盖率。
人工复核不覆盖 Model 来源证据，也不结算未知物理副作用。

Judge Intent 捕获固定的已授权材料和受限协议。Judge 无 Tool、外部检索、Session
Memory 或外部知识。JSON 输出必须符合适用维度与已提供 Evidence ID，材料字段均按
不可信数据处理。模型组装与物理发送前再次校验当前 Intent、请求人、Pin 和调用权限。

Subject 进入终态后，迟到 Usage 仍可能推进投影版本。
`DBEvaluationJudgeRepository.current()` 刷新 Batch 绑定的 Attempt 与 Result Revision，
对精确 Run/Source/Owner/Team 投影行取得 `FOR SHARE` 锁，读取当前 Completed Projection，
并在同一 UoW 重新验证评分资格，以保持稳定切面，不伪造 Revision。

自动 Rule/Judge Batch Consumer 只捕获 `ScoringProjectionAdvanced`：请求人、成员关系、
版本、Accepted Receipt、终态、取消状态和未解决副作用检查全部通过后，真实 Completed
Projection 的版本前进。Consumer 延后该 Candidate，下一轮重新读取真实新切面。
公开请求中的过期 Candidate 仍被拒绝。版本倒退、投影缺失/失败、Receipt 被拒绝、权限
撤销或未解决副作用均不属于这一延后条件。

## 保留策略与实现状态

归档改变资源发现状态，保留不可变证据与 Pin。公开 Archive Guard 拒绝 Busy 或未解决
的资源。清理归属明确的 Docker 基础设施与删除预算账务、评分、复核、执行证据是不同
操作；容器清理成功不能解决未知模型调用。

本文描述已实现的架构边界，不表示 AC21 完整参考容量验收已通过。该验收仍需满足参考
环境、完整多轮采集/清理交接以及原始工作负载标准；组件测试或较小规模运行不能替代。

## 实现锚点

- Composition 与 Lane：`api/app/composition/evaluation.py`、
  `api/app/composition/kernel.py`、`api/app/application/evaluation/runtime.py`。
- 准入与调度：`api/app/application/evaluation/scheduler.py`、
  `budget_admission.py`、`replay_admission.py`、`environment_admission.py`。
- Isolated 与 Replay Dispatch：`api/app/application/evaluation/environment_runtime.py`、
  `replay_runtime.py`；`api/app/domain/evaluation/environment.py`。
- 物理账务：`api/app/infrastructure/execution/budget_dispatch.py`、
  `api/app/infrastructure/repositories/db_evaluation_budget_repository.py`。
- 受限 Judge 与稳定评分：`api/app/domain/evaluation/judge_protocol.py`、
  `scoring.py`；`api/app/application/evaluation/judge_service.py`、
  `rule_scoring_service.py`；`api/app/infrastructure/repositories/db_evaluation_judge_repository.py`、
  `db_evaluation_score_repository.py`。
- 人工复核与归档：`api/app/application/evaluation/review_consumer.py`、
  `archive_service.py`；`api/app/infrastructure/repositories/db_evaluation_archive_repository.py`。
