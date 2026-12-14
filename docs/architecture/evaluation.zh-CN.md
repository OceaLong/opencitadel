# 评测

[English](evaluation.md)

评测把一组固定用例跑在一个或多个 Agent 配置上，再用确定性规则、受限的模型 Judge
和人工复核给结果打分。每一次被测（subject）调用和 Judge 调用都是
[执行内核](execution-kernel.md) 里的普通 Run：评测没有新增 Run 家族，也没有绕开内核
直连模型或工具的旁路。API 只负责持久化版本化定义和命令；准入、打分和清理都由内核的
四条评测 lane 完成。CI 评测门禁（`make eval-gate`）复用同一套机制，以零模型调用的方式
回放一份录制好的 suite。

![评测控制面](../assets/diagrams/evaluation-control-plane.png)

## 基本对象

| 对象 | 说明 | 代码 |
| --- | --- | --- |
| Dataset | 草稿用例（`case_key`、输入消息、可选参考答案、规则），发布为带 `membership_digest` 的不可变 `DatasetVersion`。用例可以导入（validate → apply），也可以从已有 Run 抓取（`from-run`）。 | `api/app/domain/evaluation/dataset.py`、`api/app/application/evaluation/dataset_service.py` |
| Configuration | 被测选择：`mode` 为 `agent` 或 `ask`，模型、提示词、工具，`knowledge_policy: fixed_only`，用途 `evaluation_subject` 或 `evaluation_judge`。发布版本带指纹和预算证明。 | `api/app/domain/evaluation/configuration.py` |
| Rubric | Judge 维度，每个维度 0–4 锚点，`evidence: output | trajectory`，`reference_policy`，`judge_mode: pointwise | pairwise`。默认 rubric 包含 `process_efficiency` 和 `tool_appropriateness`。 | `api/app/domain/evaluation/rubric.py` |
| Suite | `SuiteDefinition`：一个数据集版本、1–5 个配置版本、一个 rubric 版本、`mode`（`recorded`、`isolated`、`replay_full`）、录制版本或环境版本，以及设置项（预算、重复次数、超时、并发）。 | `api/app/domain/evaluation/configuration.py` |
| Batch | suite 版本的一次执行，展开为 用例 × 配置 × 重复次数 的槽位和尝试。 | `api/app/domain/evaluation/batch.py`、`api/app/application/evaluation/batch_service.py` |
| Recording | 某个源 Run 的冻结副本：工具结果槽（含录制时的策略结论）、模型 cassette 和轨迹（trajectory）。 | `api/app/domain/evaluation/recording.py`、`cassette.py`、`trajectory.py` |
| Environment | 登记过的隔离测试环境版本（沙箱镜像、夹具、目标），按用例租用。 | `api/app/domain/evaluation/environment.py` |

Suite 模式约束（`SuiteDefinition.bindings`）：`isolated` 必须指定环境；`recorded` 禁止
指定环境；`replay_full` 至少要一个录制版本且禁止环境。mode 参与 suite 指纹计算。

## Batch 生命周期

1. **预检**（`POST /api/evaluation/batches/preflight`）：校验版本成员关系、资源 pin、当前
   策略、预算清单证明和环境可用性，不写 batch。
2. **创建**（`POST /api/evaluation/batches`，202）：在调用方 OwnerScope 下持久化 batch 和
   命令。API 从不调用模型，也不执行用例。
3. **调度**（内核 lane `evaluation-scheduler`，`api/app/application/evaluation/scheduler.py`）：
   认领并 fence batch，然后对每个槽位在同一个内核 UoW 里完成：来源预绑定（录制或环境
   租约）、预算绑定、重试的 lineage 关联、`evaluation_execution.prepare`（执行槽位）和
   `CreateRun` 命令。被测 Run 使用配置里的家族（`agent` 或 `ask`），来源类型为
   `evaluation_recorded_case`（`recorded`、`replay_full` 模式）或 `evaluation_isolated_case`。
4. **打分**（lane `evaluation-scoring`）：先给已完成的结果算规则分，再生成 Judge 意图。
   Judge Run 是 `ask` Run，来源类型 `evaluation_judge`，`parent_run_id` 指向被测 Run，
   用途 `evaluation_judge`。
5. **对账**（lane `evaluation-reconciler`）：处理 Judge 意图（包括迟到的物理调用事实）和
   持久化的复核命令。
6. **清理**（lane `evaluation-cleanup`）：录制任务、环境操作、对象清理和汇总清单。

Batch 状态（`BatchStatus`）：`created`、`validating`、`queued`、`running`、`waiting`、
`cancelling`，以及终态 `rejected`、`completed`、`completed_with_errors`、`failed`、
`cancelled`。复核状态（`not_required | pending | complete`）和清理状态单独记录。Suite
设置项还包括 `token_budget`、可选 `money_budget`、`repeat`（1–5）、`seed`、`max_results`；
超时和并发不得超过部署上限。

取消（`POST .../{batch_id}/commands/cancel`）提交的是普通的 Run 取消命令，并等待正式结果。
`POST .../{batch_id}/commands/retry-failed` 创建一个子 batch，新的尝试与前一次尝试关联
（`evaluation_lineage.link_replacement`）；前一次存在未知副作用时不能重试。任何 lane 意外
失败都会撤回内核 readiness，而不是让一个已经死掉的消费者继续显示健康
（`api/app/composition/kernel.py`）。

## 来源：recorded、replay_full、isolated

**Recorded**（`ReplayRuntime`，`api/app/application/evaluation/replay_runtime.py`）。被测模型
真实调用，但每次工具调用都从录制的槽位里取结果。工具目录按录制的契约重建；绑定缺失、
变更或被撤销时抛 `ReplayMismatch`（例如 `contract_changed`、`slot_unmatched`、
`recording_authority_revoked`），Run 直接失败，不会退化成真实工具调用。每次工具调用都按
**当前**策略重新评估，并与录制时的结论比较；outcome 或 tier 不一致即 `policy_drift`。

**Replay_full**（`ReplayTransport`，`api/app/application/evaluation/replay_transport.py`）。
工具按上面方式回放，模型调用也回放。真实的 provider adapter 仍然构造原生 payload 并执行
dispatch guard，被替换的只有网络发送这一步。条目按逻辑身份、attempt 和 fallback 序号选取，
并且必须与原生 payload digest 一致；录制下来的拒绝会以 provider 自己的 HTTP 状态错误重放，
所以重试和 fallback 路径与录制时一致。任何偏差都报 `cassette_payload_mismatch`，并给出第一个
不一致的 JSON 字段；Run 里任何其他发送报 `replay_send_not_replayable`。回放调用记为
`replayed=true`，费用为 0，用量取录制值，不占预算预留。

**Isolated**（`EnvironmentRuntime`，`api/app/application/evaluation/environment_runtime.py`）。
调度器为具体用例槽位分配环境租约；Run 使用绑定到该租约的测试工具目录，而不是普通会话
沙箱。租约状态：`allocated → preparing → ready → leased → cleaning → verified_clean`，任何
不确定或失败的步骤进入 `quarantine`。只有 `verified_clean` 才释放槽位；隔离中的租约需要
管理员调用 `POST /api/evaluation/environments/leases/{lease_id}/repair`。目前唯一的适配器是
`docker-http-cell-v1`，经沙箱 broker 执行（`/v1/evaluation/lifecycle|case|check`，
`api/app/infrastructure/external/sandbox/broker.py`），并且只有在
`EVALUATION_LOCAL_DOCKER_ENABLED=true`、配置了 `EVALUATION_TEST_INVENTORY_PATH` 文件、`ENV` 不是
`production` 时才启用（`api/app/infrastructure/evaluation/environment_inventory.py`）。详见
[环境容量](../../deploy/evaluation/environment-capacity.md)。

### 录制、轨迹与 cassette

`POST /api/evaluation/recordings`（202）为某个源 Run 发起录制任务
（`GET /api/evaluation/recordings/sources/{run_id}` 列出候选）。内核侧 `RecordingWorker`
发布的录制版本包含：

- **工具槽**：脱敏后的结果；schema v2 还带原调用的 `PolicyEvaluated` 结论（tier、策略
  revision）。
- **轨迹**（`evaluation_trajectories`）：有序步骤（`model_call`、`tool_call`、`approval`、
  `child_run`、`compaction`），用与 Run 无关的逻辑身份做键，只存 digest 和计数，从不存
  提示词、参数或结果原文。
- **模型 cassette**（`evaluation_model_cassettes`）：每次物理发送一条，含原生 payload digest
  和脱敏后的响应或确定的拒绝。正文没有捕获到的发送（超过 1 MiB、捕获被拒、或一直没有
  结算）记为 `gap`，不可回放。

轨迹和 cassette 受 OwnerScope 行级安全约束。

**重录。** `POST /api/evaluation/recordings/{job_id}/rerecord`（body `{request_id}`）重新生成
过期的录制。源 Run 必须是某个 `recorded` suite batch 的用例；服务会提交一个单槽位的
`retry_failed` 子 batch（真实、计费的调用），并把新的录制任务绑定到它的 Run。旧录制版本
保持不变，要用新录制需发布新的 suite 版本。拒绝（409）：`rerecord_source_not_batch`、
`rerecord_requires_recorded_suite`、`recording_busy`。新任务失败原因：`rerecord_source_failed`
或 `rerecord_source_unavailable`。审计动作 `evaluation.recording.rerecord` 与
`evaluation.batch.retry_failed` 共用同一个 request id。

## 打分

**规则**（`api/app/domain/evaluation/rule_engine.py`，校验在 `rule_validation.py`）：

| Kind | 字段 |
| --- | --- |
| `text_exact`、`text_normalized` | `expected` |
| `json_schema` | `schema` |
| `jsonpath` | `path`、`op`、`expected` |
| `required_fields` | `fields` |
| `citations` | `sources` |
| `artifact` | `artifact_kind`（`doc`/`web`）、`schema` |
| `trajectory_contains` | `tool`、`args_match` |
| `trajectory_order` | `tools` |
| `trajectory_max_calls` | `tool`、`n`（`n: 0` 即否定约束） |
| `trajectory_no_effect_without_approval`、`trajectory_policy_consistent` | — |
| `trajectory_delegation_depth`、`trajectory_compactions_max`、`trajectory_tokens_max` | `n` |

轨迹缺失或超过 5000 步时记 `not_evaluable`；某次工具调用没有录制的策略结论时，
`trajectory_policy_consistent` 记 `not_evaluable`。每个规则分数还会发出一条
`gen_ai.evaluation.result` 日志事件（`api/app/infrastructure/observability/genai_events.py`）。

**Judge**（`api/app/application/evaluation/judge_service.py`，协议见
`api/app/domain/evaluation/judge_protocol.py`）：Judge 只能看到固定材料——没有工具、检索、
记忆或外部知识——必须输出与 rubric 维度匹配的 JSON；`evidence: trajectory` 的维度会拿到
脱敏后的轨迹摘要。输出不合法时，同一个 Judge Run 内最多再修复两轮。打分前
`DBEvaluationJudgeRepository.current()` 对被测 Run 当前已完成的投影加 `FOR SHARE` 锁，使分数
绑定在一个稳定切面上；遇到更新的投影（`ScoringProjectionAdvanced`）则推迟到下一轮。

**Pairwise**：`judge_mode: pairwise` 时，每个配置按用例和重复次数与 suite 的第一个配置
（基线）比较；呈现顺序会对调以消除位置偏差，对调信息不会进入 Judge 材料。结果存于
`evaluation_pairwise_results`；`GET /api/evaluation/batches/{batch_id}/pairwise` 返回偏好结果和
确定性的 95% bootstrap 胜率区间（平局算半胜）。

**人工复核**：`POST /api/evaluation/results/{result_id}/scores` 追加人工分数；
`.../commands/rescore` 和 `.../commands/cancel-judge` 是持久化命令。规则、模型和人工分数是
各自独立的不可变修订（`evaluation_scores`、`evaluation_score_heads`）；缺失维度保持 null，
不会变成 0。必需规则通过率（`required-rule-cases-v1`）以有效的已完成用例为分母。

## 预算与容量

三套相互独立的容量体系，各自有不可变、带 revision 的策略；内核启动时引导 revision 1，
之后只能通过运维 CLI 变更：

| 层 | 默认值 | 配置项 | 参考 |
| --- | --- | --- | --- |
| Run 执行槽位 | 每个工作区 5 个被测、2 个 Judge；全局/用户不限 | `EVALUATION_SUBJECT_CONCURRENCY`、`EVALUATION_JUDGE_CONCURRENCY`、`EVALUATION_EXECUTION_*` | [execution-policy.md](../../deploy/evaluation/execution-policy.md) |
| 物理模型发送 | 只计数不设上限；硬预算评测要求三项上限都配置 | `PHYSICAL_GLOBAL/USER/PROVIDER_CONCURRENCY`、`PHYSICAL_BUDGET_POLICY_REVISION` | [physical-policy.md](../../deploy/evaluation/physical-policy.md) |
| 隔离环境 | 每个工作区 2 个 | `EVALUATION_ENVIRONMENT_*` | [environment-capacity.md](../../deploy/evaluation/environment-capacity.md) |

Token 和金额上限来自 batch 的预算命名空间。每次物理发送（被测或 Judge，包括重试和
fallback）在 I/O 之前按预算清单里经代码评审的上限做预留（`evaluation_budget_reservations`，
见 [budget-inventory.md](../../deploy/evaluation/budget-inventory.md)）。未知用量保持未知并
继续占着预留；结果不确定时禁止不安全的重试、打分和归档。
被测 Run 委派出的子 Run 也向同一个 batch 预留，其发送计入该结果的被测用量
（迁移 `0070delegated_usage_summary`）。

## Suite bundle

Suite 版本可以导出为可移植的 bundle：`bundle.json` 加上按内容寻址的 `objects/<sha256>`
（数据集用例、录制、模型 cassette 和 Judge cassette）。

- HTTP：`GET /api/evaluation/suite/versions/{version_id}/bundle`（zip），
  `POST /api/evaluation/suite/bundles/import`。
- CLI（`api/app/evaluation_bundle.py`）：
  `python -m app.evaluation_bundle export --suite-version <uuid> --out <dir> --user <id> [--team <id>]`，
  `python -m app.evaluation_bundle import --path <dir> --user <id> [--team <id>] [--request-id <id>]`。

导入时把 bundle 当作不可信输入（`api/app/application/evaluation/bundle_service.py`）：重新
计算每个对象 digest、suite 指纹和数据集 membership digest；身份重新绑定到导入方，模型在
导入方的作用域里重新解析。限制：解压后 256 MiB、20 000 个对象、压缩比 1000、每进程最多
两个并发 bundle 操作（429 `bundle_busy`）。拒绝 isolated suite，以及带资源、附件或知识库
绑定的用例；轨迹不随 bundle 携带。导入记审计 `evaluation.suite.publish`。

## CI 评测门禁

![评测门禁流水线](../assets/diagrams/evaluation-gate-pipeline.png)

`python -m app.eval_gate`（`api/app/eval_gate.py`）把 bundle 导入一个 `ENV=test` 数据库，
在进程内驱动一个 `replay_full` batch（不启动 supervisor 和沙箱池，
`api/app/composition/eval_gate.py`），再套用阈值文件。运行时外面包了一层
`CapturingReplayRuntime`：任何不在回放状态的 Run、任何没有 cassette transport 的模型调用，
都会在触达 provider、工具或记忆之前以 `gate_unreplayed_send` 失败。对象存储是进程内的
（`InMemoryObjectStorage`），所以一个数据库只能跑一次门禁。

```bash
make eval-gate                                                        # 内置 bundle，预期 0
make eval-gate EVAL_GATE_THRESHOLDS=api/evaluation_gate/eval-gate.demo-fail.yaml   # 预期 1
```

阈值文件（`EvalGateThresholds`，`api/app/domain/evaluation/gate.py`；出现未知键直接拒绝）：

| 键 | 含义 |
| --- | --- |
| `required_rules` | 每个结果上都必须通过的规则 id；`not_evaluable`、出错或缺失都算失败。 |
| `rule_pass_rate_min` | 全部规则分数的通过率下限，0–1。 |
| `judge.dimension_min_mean` | 可选，每个维度的均值下限（0–4）。 |
| `judge.max_regression` | 可选，相对 `judge.baseline_path` 允许的下降幅度（必须同时给 baseline）。 |

Judge 阈值使用 bundle 里录制的评判结果，门禁从不运行 Judge。某个回放结果找不到匹配的
Judge cassette 时报 `judge_recording_missing`。

| 退出码 | 原因 |
| --- | --- |
| 0 | 全部阈值达标。 |
| 1 | 阈值不达标。 |
| 2 | 回放不一致（包括 `policy_drift`、`cassette_payload_mismatch`，报告里写 "cassette out of date — re-record required"）、任何真实 provider 发送、`judge_recording_missing`、输入非法、bundle 被篡改、缺少 `ENV=test` / 物理上限 / `POSTGRES_KERNEL_USER`+`POSTGRES_KERNEL_PASSWORD`，或基础设施故障。 |

报告（`tmp/eval-gate/summary.md`、`tmp/eval-gate/junit.xml`）只包含规则 id、维度名、分数、
计数和原因码。CI 的 "Evaluation gate" job 直接调用 CLI（make 会把所有失败统一成自己的
退出码 2），先跑默认阈值，再在第二个数据库上跑 `eval-gate.demo-fail.yaml` 并要求退出码为 1。
内置 bundle 用
`ENV=test python -m app.eval_gate record --provider http://127.0.0.1:18080 --out <dir> [--judge]`
重建（`api/app/eval_gate_record.py`）：只对确定性的验收 provider（回环地址）录制，`--judge`
还会为每个被测输出录一份 Judge cassette。bundle 的用例和重录步骤见
[`api/evaluation_gate/README.md`](../../api/evaluation_gate/README.md)。

## 参考

### 接口（均在 `/api/evaluation` 下）

| 范围 | 路由 | 文件 |
| --- | --- | --- |
| 数据集 | `GET/POST /datasets`、`GET /datasets/{id}`、`PATCH /datasets/{id}/cases/{case_key}`、`POST /datasets/{id}/imports/validate`、`POST /datasets/{id}/imports/{import_id}/apply`、`POST /datasets/{id}/from-run[/preview]`、`POST /datasets/{id}/publish`、`GET /datasets/{id}/versions`、`GET /dataset-versions/{id}`、`POST /dataset-versions/{id}/analysis-certification` | `evaluation_dataset_routes.py` |
| 配置、rubric、suite | `GET/POST /{configs|rubrics|suites}`、`GET/PATCH/DELETE /{collection}/{id}`、`POST /{collection}/{id}/publish`、`GET /{collection}/versions[/{id}]`、`GET /config-options/tools`、`POST /batches/preflight`、bundle 导出/导入 | `evaluation_configuration_routes.py` |
| Batch | `POST /batches`、`GET /batches`、`GET /batches/{id}`、`/results`、`/environments`、`/summary`、`/pairwise`、`/events/stream`（SSE）、`POST /batches/{id}/commands/{cancel|retry-failed}` | `evaluation_batch_routes.py`、`evaluation_summary_routes.py` |
| 录制 | `GET/POST /recordings`、`GET /recordings/sources/{run_id}`、`GET /recordings/{job_id}[/result]`、`POST /recordings/{job_id}/rerecord` | `evaluation_recording_routes.py` |
| 复核 | `GET /reviews`、`GET /results/{id}/review-context`、`GET/POST /results/{id}/scores`、`POST /results/{id}/commands/{rescore|cancel-judge}`、`GET /reviews/commands/{id}` | `evaluation_review_routes.py` |
| 环境 | `GET /environments`、`GET /environments/inventory`、`POST /environments/inventory/{kind}/{identity}/register`、`POST /environments/registry`、`GET /environments/{version_id}`、`POST /environments/leases/{lease_id}/repair` | `evaluation_environment_routes.py` |
| 归档 | `POST /archives`、`GET /archives/pins` | `evaluation_archive_routes.py` |

路由文件在 `api/app/interfaces/endpoints/`。环境登记、清单和修复需要工作区管理员。

### 部署配置（`api/core/config.py`，`DeploymentSettings`）

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `EVALUATION_POLL_INTERVAL_SECONDS` | `1.0` | lane 轮询间隔。 |
| `EVALUATION_CASE_TIMEOUT_SECONDS` / `EVALUATION_BATCH_TIMEOUT_SECONDS` | `1800` / `86400` | suite 设置的上限。 |
| `EVALUATION_SUBJECT_CONCURRENCY` / `EVALUATION_JUDGE_CONCURRENCY` | `5` / `2` | 执行槽位池。 |
| `EVALUATION_BUDGET_INVENTORY_PATH` | 空 | 预算清单 JSON；为空则不能做硬预算评测。 |
| `EVALUATION_TEST_INVENTORY_PATH`、`EVALUATION_LOCAL_DOCKER_ENABLED` | 空、`false` | 隔离环境清单和本地 Docker 适配器。 |
| `EVALUATION_ACCEPTANCE_ENABLED` | `false` | 允许 `acceptance-chat-v1` profile（仅 `ENV=test`）。 |
| `EVALUATION_BROKER_JOURNAL_PATH` | `/var/lib/opencitadel-evaluation/operations.sqlite` | broker 操作日志。 |
| `PHYSICAL_*`、`EVALUATION_EXECUTION_*`、`EVALUATION_ENVIRONMENT_*` | 见上表 | 容量策略。 |

### 前端

`ui/src/app/evaluations/`：总览、`datasets`、`configs`、`rubrics`、`suites`、`batches/[id]`、
`recordings`（重录按钮前有"会产生真实计费调用"的确认）、`reviews`、`environments`。组件在
`ui/src/components/evaluation/`。

### 数据表

迁移 `api/alembic/versions/0005`–`0015`、`0030`、`0049`、`0050`（模型发送与结算上的回放
标记）、`0052` 和 `0070`（汇总计入委派子 Run 用量）。主要分组：
数据集（`evaluation_datasets`、`evaluation_case_revisions`、`evaluation_dataset_versions`），
定义（`evaluation_config_versions`、`evaluation_rubric_versions`、`evaluation_suite_versions`），
batch（`evaluation_batches`、`evaluation_batch_results`、`evaluation_batch_attempts`、
`evaluation_batch_commands`），录制（`evaluation_recording_versions`、
`evaluation_recording_slots`、`evaluation_model_cassettes`、`evaluation_trajectories`），
环境（`evaluation_environment_registry`、`evaluation_environment_leases`、
`evaluation_environment_operations`），预算与容量（`evaluation_budget_namespaces`、
`evaluation_budget_reservations`、`evaluation_execution_pools`、
`evaluation_physical_policy_versions`），打分（`evaluation_scores`、`evaluation_score_heads`、
`evaluation_judge_intents`、`evaluation_judge_invalidations`、`evaluation_pairwise_results`、
`evaluation_review_*`），以及
`evaluation_summary_snapshots`、`evaluation_resource_archives`。

## 运维说明

- 归档（`POST /api/evaluation/archives`）让资源不再出现在列表里，但保留不可变证据和 pin；
  忙碌或未结清的资源会被拒绝。
- 容器清理不会结清未知的模型调用；计费和分数都保留。
- 预算清单一旦变化，旧的证明对新的硬预算准入失效：需要发布新的配置版本。
- 执行分析把评测分数作为一个分析来源，见 [执行分析](execution-analysis.md)。
