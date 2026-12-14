# 执行视图、分析、对比与导出

[English](execution-analysis.md)

执行读侧把内核日志变成可以查看的东西：Run 工作台、`/analysis` 分析面板、带 Step
对齐和产物差异的固定对比，以及 CSV/JSON 导出。这些模块都不判定 Run、调用或评测是否成功——
这一权威始终在 [执行内核](execution-kernel.md)。读侧只做两件事：同一个切面每次读出来的事实
都一样；用户一旦失去访问权限，就不再把这些事实给他看。

下面所有模块都遵守两条规则：

- **事实固定，权限不固定。** 回放边界、分析 watermark、对比 revision 或导出任务固定的是
  *读哪些*事实，而不是*有权读*。每个响应在事实组装完成后，都会再走一次新的 `READ COMMITTED`
  权限检查；成员关系、授权或覆盖范围一旦变化，请求按失败关闭处理
  （`analysis_coverage_changed`、`comparison_coverage_changed`、403/409），绝不会悄悄改用
  当前实时选择来回答。
- **捕获只能经由签名的数据库操作。** 分析、对比、导出相关的表都强制开启行级安全，并对 API
  和内核角色 REVOKE 全部权限。仓储通过 `SECURITY DEFINER` 函数
  （`opencitadel_analysis_capture`、`opencitadel_comparison_materialize`、
  `opencitadel_export_accept` 等）访问，载荷由 `DBCurrentAuthority` 用
  `DATABASE_AUTHORIZATION_SIGNING_SECRET` 签名。

![执行分析读侧](../assets/diagrams/analysis-read-flow.png)

## 执行视图（Run 工作台）

`PostgresExecutionView`（`api/app/infrastructure/execution/postgres_execution_view.py`）
读取迁移 `0002execution_view` 建立的投影表
（`api/app/infrastructure/migrations/execution_view_ddl.py`，模型在
`api/app/infrastructure/models/execution_view.py`）：`execution_view_runs`、
`execution_view_steps`、`execution_view_checkpoints`、`execution_view_observations`、
`artifact_version_provenance` 和 `execution_usage_facts`。迁移 `0002view_queries`
增加查询侧的表：read cut、cohort、shadow run/step、generation 以及当前生效 generation 的控制行。

每次读取都固定在一个 `PlaybackBoundary`（`api/app/domain/models/playback.py`）上：Run id、
`formal_position`、`progress_position`、`observed_order`、`projection_revision`、
`observed_at` 和 `projector_version`。正式事实（终态、计量）与脱敏后的进度观测在这个切面内
合并；观测永远不能覆盖正式事实。缺失的区间和字段在 `completeness` 中显式给出，
不做猜测。

`ExecutionViewService`（`api/app/application/services/execution_view_service.py`）把边界和
当前生效的投影 generation 编码成不透明的 `at` 令牌（对 scope、kind 和载荷做 HMAC-SHA256）。
Step 列表、上下文、Step 详情和内容读取都接受 `at`，因此一页 Step 和旁边展示的内容来自
同一个切面。若令牌签发后投影 generation 被重建并激活
（`rebuild_scope_shadow` / `activate_shadow`，或运行 `python -m app.rebuild_execution_projection`），
读取返回 `ViewRevisionExpired`（409 `revision_conflict`），客户端需要重新加载。read cut 和 Run 列表 cohort（最多
100,000 个 Run）存活 15 分钟，过期后由内核 lane `execution-view-cache` 清理。

内容读取（`ExecutionContentService`、`ExecutionEventService`，在
`api/app/composition/execution_content.py` 装配）使用从同一密钥派生的独立游标密钥，
所以 Step 分页游标、内容分页游标和 SSE 游标不能互换。内容经 `sanitize_content` 处理后按
UTF-8 字节分页返回（`limit_bytes` 4–65,536）。SSE 流在推送每个事件前都重新校验
scope；遇到撤权、重建或过期时发出带 code 的 `event: refresh` 并关闭。

| 端点 | 说明 |
|---|---|
| `GET /execution-runs` | 过滤 `source_entity_type`、`source_entity_id`、`family`、`state`、`mode`、`configuration`、`start`、`end`、`purpose`；`limit` 1–200（默认 50） |
| `GET /execution-runs/{run_id}/view` | 组合视图，可带 `at`；返回新的 `at`、`first_replayable_cursor`、`trace_id`/`trace_url` |
| `GET /execution-runs/{run_id}/steps`、`/steps/{step_id}` | `at`、`revision`、`cursor`、`limit` 1–500（默认 200） |
| `GET /execution-runs/{run_id}/contexts`、`/contexts/{step_id}` | 带上下文的 Step；某页没有匹配时游标仍会继续 |
| `GET /execution-runs/{run_id}/steps/{step_id}/content` | 必须带 `at`，`content_kind` 默认 `output`，按字节分页 |
| `GET /execution-runs/{run_id}/timeline` | 必须带 `start`、`end`；可选 `target_time`、`direction`（默认 `before`）、`anchor_at`；`bucket_count` 1–200（默认 100） |
| `GET /execution-runs/{run_id}/events`、`/events/stream` | 持久化公开事件（`after`/`before`/`latest`，`limit` 1–500，默认 200）；SSE 严格从 `Last-Event-ID`（或 `after`，二者不得冲突）之后续传 |
| `GET /execution-runs/{run_id}/tools`、`/delegations`、`/plan`、`/definition-availability` | 工具暴露、委派、计划历史、定义可用性 |
| `GET /execution-artifacts/{artifact_id}/content`、`GET /artifacts/{artifact_id}/provenance` | 按版本读取产物内容和来源（必须带 `version`） |
| `GET /execution-sources/{citation_id}/content`、`/download` | 引用文本分页；二进制下载带 `Cache-Control: no-store` |
| `POST /execution-runs/{run_id}/tool-intents/{activity_id}/refresh`（202，需 `Idempotency-Key` 头）、`GET .../refresh/{command_id}`、`POST /execution-runs/{run_id}/grant/revoke` | 同一路由上的命令；审计员不可调用其中的 POST |

`trace_url` 由 `OTEL_TRACE_URL_TEMPLATE` 生成（见 [可观测性](../operations/observability.md)）；
视图游标使用 `PUBLIC_CURSOR_SECRET`，未配置时回退到 `API_KEY_SECRET`。所有响应都带
`Cache-Control: no-store`。错误映射为 `invalid_argument`（400）、`permission_denied`（403）、
`not_found`（404）、`revision_conflict` 与 `resource_unavailable`（409）、`projection_rebuilding`（503）。

## 分析摘要

`GET /execution-analysis/summary` 接收 `filters`（JSON 对象，最多 8 KiB）、`grain`
（`hour` | `day`，默认 `day`）、`timezone`（默认 `UTC`）和可选的 `watermark`；出现其他查询参数直接拒绝。`AnalysisQuery.parse`
（`api/app/application/ports/execution_analysis.py`）只接受以下过滤键：
`family`、`session`、`model_revision`、`configuration_revision`、`mode`、`tool`、`status`、
`purpose`、`batch_id`、`accounting`、`comparison_config_version_ids`（最多 5 个 UUID）、`start`、
`end`。时间必须带时区；默认范围是最近 7 天，最长 90 天。`accounting` 取 `run`、
`selected_result` 或 `batch_total`（后者必须带 `batch_id`）。请求中的 IANA 时区总会被校验，
但工作区设置了时区偏好时以偏好为准。

捕获流程（`DBExecutionAnalysisRepository.capture`，`REPEATABLE READ`，遇到序列化失败或
死锁最多重试 5 次）：

1. `begin` 把 Run 成员、计量成员和 manifest 固定到 `analysis_captures`、
   `analysis_capture_members`（≤100,000）和 `analysis_capture_accounting`（≤1,000,000）。
2. 图表事实（`db_analysis_charts.py`）和保留的评测点（`db_analysis_points.py`）
   在同一快照内捕获。
3. 指标在 Python 中组装（`_metrics`，`api/app/domain/analysis/`），然后 `seal`。

封存后的捕获不可修改（触发器 `analysis_capture_immutable`），15 分钟后过期，每个调用者
最多同时持有 20 个。封存后 30 秒内的相同查询直接复用该捕获（迁移
`0024analysis_sealed_cache`）。带 `watermark` 会重新读取那份确切的捕获；若查询不同或
`METRIC_VERSION`（`execution-analysis-v2`）已变化，返回 `analysis_refresh_required`（409），
客户端必须重新捕获——旧捕获永远不会用当前数据重建。过期捕获由
`opencitadel_analysis_cleanup` 删除，调用方是评测运行时的 inventory 循环。

`ExecutionAnalysisService` 在进程内为每个调用者缓存最多 32 份捕获、每份 30 秒；
`AnalysisServiceFactory` 最多保留 32 个调用者服务实例。即使命中缓存也会调用
`repository.current()`——在新的 `READ COMMITTED` 事务中重新计算权限 revision 和 manifest
指纹。不一致时清除缓存条目并抛出 `analysis_coverage_changed`。

响应（`MetricEnvelope`）包含：

| 部分 | 内容 |
|---|---|
| `series` | 按 family/purpose/mode/configuration/bucket 分组：各状态 Run 数、`success_rate`（completed / (completed + failed)，其余记为 excluded）、`latency_p50`/`latency_p95` |
| `intervals` | 活动占用时长、工具工作时长、工具错误率，以及 unknown/deferred/cancelled/执行错误/业务错误次数 |
| `approvals` | 审批等待时长，重叠区间已合并 |
| `usage` | 按用途（被测对象与 Judge 分开）统计的物理用量，按请求的计量粒度 |
| `allocations`、`scores` | 成本分摊；带可比分层和配置配对对比的得分摘要 |
| `charts` | 固定边界的延迟直方图（`execution-latency-ms-v1`，0 ms…600 s 加溢出桶）及其他图表事实 |
| `evaluation_series` | 保留的评测点（评分来源、维度、rubric、成本口径） |
| `coverage`、`captured_at`、`limits`、`metric_version` | 捕获元数据 |

每个指标都保留单位、分子/分母、`sample_count`、`missing_count` 和 `excluded_count`。
配置对比只在可比键相同的行之间进行（`api/app/domain/analysis/comparability.py` 的
`comparable_key`：family、数据集版本、mode、环境版本、rubric、指标版本、评分来源、维度、
适用维度集合）。`paired_case_comparison` 使用配对的 case 均值；只有配对 case 不少于 20 个时
才给出固定种子（seed 0）、2,000 次重采样的 bootstrap 区间，并标注为 `paired_descriptive`。

`GET /execution-analysis/runs` 分页读取捕获中的 Run 成员（`limit` 1–200，默认 50）。
游标用 Fernet 加密，绑定 scope、调用者、watermark 和序号（`db_analysis_native.py`）；
读页前后都会重新检查权限。

`GET/PUT /execution-analysis/preferences` 保存可选的工作区时区，写入需带
`expected_revision` 和 `request_id`。团队工作区中只有 owner 和 admin 能修改，审计员一律不能。

## 固定对比

`POST /execution-comparisons` 根据 `ComparisonRequest`
（`api/app/application/ports/execution_comparison.py`）创建对比：`request_id`、`filters`、
`grain`、`timezone`、`mode`（`explicit` 需带 `run_ids`；`all_matching` 可带
`excluded_run_ids`）、最多 5 个 `detail_run_ids`，以及 `baseline_configuration`。请求指纹
（去掉 `request_id` 后意图的 SHA-256）保证重试幂等，并拒绝同一 `request_id` 用于不同意图。

`DBExecutionComparisonRepository.materialize` 在一个事务里获取资源 pin，捕获成员、计量、
用量、得分、分摊、保留的 Step 详情和产物引用，并发布不可变 revision（表来自
`0017execution_comparisons`，模型在 `api/app/infrastructure/models/execution_comparison.py`：
`comparison_sets`、`comparison_revisions`、`comparison_members`、`comparison_accounting`、
`comparison_usage`、`comparison_scores`、`comparison_resources`、`comparison_details`、
`comparison_artifacts`、`comparison_alignments`、`comparison_alignment_pairs`、
`comparison_diff_jobs`、`comparison_diff_pages`、`comparison_receipts` 等）。pin 让保留资源
在该 revision 生命周期内保持可用，但不授予任何访问权限。

| 端点 | 说明 |
|---|---|
| `POST /execution-comparisons` | 201，返回第一个 revision |
| `POST /execution-comparisons/{id}/refresh` | 请求体同创建，另加 `expected_revision`；生成新的不可变 revision |
| `GET /execution-comparisons/{id}?revision=` | 必须指定确切 revision；成员分页 `limit` 1–200（默认 50）、`cursor`，最多 5 个 `detail_run_ids` |
| `POST /execution-comparisons/{id}/alignments` | `revision`、`request_id`、`expected_revision`（对齐 revision），1–100 条 `confirm`/`unpair` 编辑 |
| `POST /execution-comparisons/{id}/artifact-diffs` | 202；`revision`、`request_id`，`left`/`right` 为 `{run_id, step_id, artifact_id, version}`，`format` 为 `text`（默认）\| `json` |
| `GET /execution-analysis/diff-jobs/{job_id}` | 差异结果分页，有独立游标 |
| `GET /execution-comparisons/{id}/body` | `revision`、`run_id`、`step_id`、`kind` 取 `input`/`output`（默认）/`artifact`（另带 `artifact_id`、`version`）；`limit_bytes` 4–65,536 |

每次读取时，`ExecutionComparisonService.get` 根据详情 Run 的保留 Step 身份生成对齐建议
（`api/app/domain/analysis/comparison.py` 的 `suggest_alignments`），依次尝试：
`direct_reference`（explicit）、`fixed_case_semantic`（唯一的固定 case 语义键且工具契约兼容）、
`serial_path_heuristic`（唯一的串行父路径和局部顺序，需要人工确认）。其余一律为
`unmatched / insufficient_evidence`。人工对齐覆盖在建议之上，不会改写已捕获的切面。
如果读取和权限检查之间权限发生变化，最多重试三次，之后返回 `comparison_coverage_changed`。

保留内容通过 `ComparisonBodyService` 读取，复用执行内容的分页与脱敏契约。预览上限或
二进制内容不可用会如实返回，绝不会回退到更新的产物版本或其他 Run。

审计员可以读取对比，但不能创建、刷新、对齐或发起差异计算
（`comparison_read_only_principal`）。所有对比和分析路由都要求 `execution.read` 授权。

## 产物差异与导出（异步）

![异步导出与产物差异](../assets/diagrams/analysis-async-jobs.png)

两类任务都运行在执行内核的维护 supervisor（`api/app/composition/kernel.py`）中，lane 名为
`comparison-artifact-diff`、`execution-export` 和 `execution-export-cleanup`。

**产物差异。** `ComparisonDiffWorker`
（`api/app/application/services/comparison_diff_worker.py`）每次领取一个带租约的任务，经
`ComparisonArtifactReader` 读取两侧确切的保留版本（每侧 ≤2 MiB），在 `IsolatedDiffCompute`
（`api/app/infrastructure/execution/comparison_diff_compute.py`）中计算：独立 spawn 进程、
CPU rlimit、5 秒墙钟、结果上限 1 MiB。文本使用 unified diff；JSON 做结构化比较（有歧义的
重复键直接拒绝）；任一侧是网页产物时，两侧脱敏后作为并排预览返回（每侧 ≤32 KiB）；
非 UTF-8 内容退化为只比摘要的 `metadata_only`。截断或超限分别标为 `input_limit`、
`output_limit`、`preview_limit` 或 `compute_limit`；无法解析或过于复杂的输入标为
`invalid_or_complex_input`。发布前仓储会重新校验固定选择
和租约，最多写入 16 页、每页 64 KiB。任务状态：`queued`、`running`、`complete`、`partial`、
`failed`。

**导出。** `POST /execution-analysis/exports`（202）接受三种来源
（`api/app/interfaces/schemas/execution_export.py`）：

| `source_kind` | 固定依据 |
|---|---|
| `filter` | `selection`：`mode`（默认 `all_matching`）、`run_ids`/`excluded_run_ids`、`filters`、`grain`、`timezone`——受理时捕获 |
| `comparison` | `comparison_id` + `revision` |
| `batch` | `batch_id`、`evaluation_revision`、`source`（`rule`/`human`/`model`）、`dimension`、`rubric_id`，可选 `snapshot_id`/`batch_revision`、`timezone` |

三者都需要 `request_id` 和 `format`（`csv` | `json`）。受理（`opencitadel_export_accept`）在
一个事务内检查当前权限、写入回执和指纹、冻结来源事实并执行配额：每个调用者最多 20 个
未过期导出，其中处于 `capturing`/`queued`/`running` 的最多 5 个。导出 24 小时后过期。
审计员不能创建导出。`EXECUTION_EXPORT_ACCEPT_TIMEOUT_SECONDS`（默认 30）限制受理耗时。

`ExecutionExportWorker`（`execution_export_worker.py`）每轮处理一个导出，预算 600 秒，
每 30 秒续租一次。每页读 200 行，用 `ExportEncoder`（`execution_export_encoding.py`；输出上限
128 MiB、单行 256 KiB、单个文本单元格 4 KiB、单个 JSON 单元格 128 KiB）编码，按 1 MiB 分块写出（最多 128 块）。每块先
提交持久化写入意图，再上传、回读并按大小和 SHA-256 校验。最多允许 5 个上传处于挂起状态；
SDK 结果未知的写入留在清理清单中。`publish` 之前 worker 会取一次新的权限证明，发布时
再与租约 fence 原子地重复一次。CSV 文本单元格若（去掉前导空白后）以 `=`、`+`、`-`、`@`
开头或以制表符/回车开头，会加上 `'` 前缀；有类型的数值列保持数值编码。

`GET /execution-analysis/exports/{id}` 返回状态（`queued`、`running`、`ready`、`failed`、
`invalidated`、`expired`）、`failure_code`、`row_count`。`GET .../content` 执行
`ExportDownloader.prepare`：`acquire_use`（每个导出最多 5 个并发下载 use，每个最长 10 分钟），
把每块的序号、大小和摘要校验后写入匿名临时 spool，`finish_use`（对象存储读取之后的新权限
证明），`release_use`，最后以 `Cache-Control: no-store`、`Content-Disposition: attachment`
流式返回 spool。不存在公开的对象存储 URL。导出错误映射为 400、403、404、409、410
（`export_expired`）、413（`export_capacity_exceeded`）、429（配额）和 503（`projection_rebuilding`）。

## 前端

| 路由 | 组件 |
|---|---|
| `/analysis` | `ui/src/components/analysis/analysis-page.tsx`：过滤栏、指标摘要、图表（Recharts）、Run 表、评测序列、导出面板 |
| `/analysis/comparisons/[id]?revision=` | `comparison-workspace.tsx`、`artifact-diff.tsx`；revision 必填 |
| `/runs/[id]` | `ui/src/app/runs/[id]/run-page-client.tsx`：工作台、回放控制、trace 视图、委派、副作用；Run 属于会话时重定向到 `/sessions/{id}` |

`AnalysisBoundary` 以 `execution.read` 授权作为页面门槛。`useAnalysisSource` 每 30 秒以及
窗口 focus/pageshow 时重新读取固定来源，公开事实变化即让视图失效。选择最多允许 5 个详情 Run。
图表形态遵循 `ui/src/lib/analysis-view/chart-contracts.ts`：观测桶少于 8 个时画离散点，
延迟样本少于 20 个时展示精确值，case 少于 5 个时用散点代替箱线图，完整 case 少于 12 个时
用表格代替散点图。API 客户端：`ui/src/lib/api/execution-analysis.ts`。

## 关键代码位置

| 领域 | 路径 |
|---|---|
| 路由 | `api/app/interfaces/endpoints/execution_{view,analysis,comparison,export}_routes.py` |
| Schema | `api/app/interfaces/schemas/execution_{view,analysis,comparison,export}.py` |
| 服务 | `api/app/application/services/execution_{view,analysis,comparison,export}_service.py`、`execution_export_{worker,download,encoding,rows}.py`、`comparison_{body_service,diff_worker,artifact_reader}.py` |
| 端口 | `api/app/application/ports/execution_{view,analysis,comparison,export}.py` |
| 仓储 | `api/app/infrastructure/repositories/db_execution_{analysis,comparison,export}_repository.py`、`db_analysis_{charts,native,points,preferences}.py`、`db_comparison_diff_jobs.py` |
| 领域 | `api/app/domain/analysis/` |
| 装配 | `api/app/composition/execution_{analysis,comparison,export,content}.py`、`api/app/composition/kernel.py` |
| 迁移 | `0002execution_view`、`0002view_queries`、`0002artifact_provenance`、`0016execution_analysis`、`0017execution_comparisons`、`0018analysis_preferences`、`0020execution_exports`，分析后续迁移 `0019`、`0021`–`0029`；`0047usage_fact_latency`（用量事实的缓存 token 与阶段延迟） |

相关文档：[安全](security.md)（数据库授权与 RLS）、[评测](evaluation.md)（为评测序列和
批次导出提供数据的批次与得分）、[前端](frontend.md)。
