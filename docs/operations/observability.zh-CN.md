# 可观测性

[English](observability.md)

OpenCitadel 输出四类遥测：从执行内核事件日志派生的 OpenTelemetry GenAI trace、
API 与内核暴露的 Prometheus 指标、带请求关联字段的结构化日志，以及健康检查端点。
它们都只是“观测”：collector 宕机、导出队列满或没有抓取方，都不会改变 Run 状态，
也不会让请求失败。

![遥测管道](../assets/diagrams/observability-telemetry-pipeline.png)

## GenAI trace

### span 从哪里来

span 不由请求处理器产生。执行内核的 formal projector
（`api/app/infrastructure/execution/postgres_formal_projector.py`）把每条已提交事件
连同演进后的 `RunState` 交给 `GenAISpanDeriver`
（`api/app/infrastructure/observability/genai_spans.py`）。只有少数事件类型会“关闭”一个 span：

| 事件 | span 名称 | 主要属性 |
| --- | --- | --- |
| `RunCompleted` / `RunFailed` / `RunCancelled` | `invoke_agent <family>` | `gen_ai.operation.name=invoke_agent`、`gen_ai.agent.id`（manifest 摘要）、`gen_ai.agent.name`、`gen_ai.conversation.id`、`opencitadel.run.id`、`opencitadel.run.parent_id`、`opencitadel.run.purpose` |
| `ActivityCompleted` / `ActivityFailed` / `ActivityOutcomeUnknown` / `ActivityCancelled`（工具与子 Run 类 Activity） | `execute_tool <tool>` | `gen_ai.tool.name`、`gen_ai.tool.call.id`、`gen_ai.tool.type`（`mcp`、`a2a`、`code.execute` 为 `code`，其余为 native）、`opencitadel.effect`、`opencitadel.effect.state` |
| `phase=settlement` 的 `ModelUsageRecorded` | `chat <model>`；上下文压缩为 `compact` | `gen_ai.provider.name`、`gen_ai.request.model`、`gen_ai.response.model`、`gen_ai.response.finish_reasons`、`gen_ai.usage.input_tokens` / `output_tokens` / `cache_read_input_tokens`、`opencitadel.stream.ttft_ms`、`opencitadel.context.manifest_digest`、`opencitadel.budget.reserved`；`compact` 另带 `opencitadel.compaction.ordinal` |
| `ApprovalDecided` / `ApprovalExpired` | `approval.wait` | `opencitadel.approval.batch_id`、`opencitadel.approval.decision`、`opencitadel.approval.wait_ms`、`opencitadel.approval.tier`、`opencitadel.policy.decision` |

派生规则：

- **确定性标识。** `trace_id = sha256("opencitadel:trace:" + root_run_id)[:32]`，
  `span_id = sha256("opencitadel:span:<kind>:<identity>")[:16]`
  （`api/app/domain/execution/trace_identity.py`）。projector 重放或重复执行得到同样的 ID；
  MCP 客户端也能在 projector 看到事件之前，就把 W3C `traceparent` 写进出站 `_meta`
  （`api/app/infrastructure/external/tools/mcp_client.py`）。
- **不带正文。** 属性只含标识、摘要、计数、模型/工具名和原因码，prompt、参数、
  结果文本一律不进属性。`OTEL_CAPTURE_CONTENT=redacted_preview` 时，`execute_tool`
  span 额外带 `opencitadel.content.preview`，即不超过 1 KiB 的脱敏预览。
- **未知就缺省。** provider 没报的 token 数、未知的审批发起时间或 TTFT 直接不写，
  不会写成 0。
- 每个 span 的 resource 带 `service.name` 和 `opencitadel.workspace.hash`
  （owner scope 的 SHA-256 前 16 位十六进制，明文 scope 不出进程）。

### 导出路径

`setup_observability`（`api/core/otel.py`，由 `api/app/observability/otel.py` 再导出）
同时在 API lifespan（`api/app/main.py`）和内核入口（`api/app/execution_kernel_main.py`）
里运行。`OTEL_ENABLED=true` 时，它安装带 `BatchSpanProcessor` + OTLP/gRPC span
exporter 的 tracer provider、OTLP log exporter、OTLP metric reader；API 进程还会挂上
FastAPI 自动埋点。

内核里，`build_genai_span_projection`（`api/app/composition/kernel_runtime.py`）把这个
tracer provider 包进 `GenAISpanExporter`
（`api/app/infrastructure/observability/genai_exporter.py`）：

1. `export()` 丢掉 `span_id` 已入队过的 span（10 万条 LRU），其余按显式 ID 重建为
   `ReadableSpan`，交给 `BatchSpanProcessor`（队列 8192、批量 512）。它既不阻塞也不抛错。
2. 每轮 projector 结束后在事件循环之外调用 `flush()`；单次 flush 在辅助线程上最多等
   250 ms，上一次 flush 还没结束时不会再叠加新线程。
3. 导出失败、队列满、派生出错都计入 `execution_otel_export_errors_total` 并记录
   `last_error`；成功交付的 span 计入 `execution_otel_spans_exported_total`。

API 进程不构造 `GenAISpanExporter`，它的 OTLP 流量只有 FastAPI 请求 span。

### 评测结果事件

写入评测分数时，`api/app/infrastructure/repositories/db_evaluation_score_repository.py`
会通过已安装的 log provider 发出一条 `gen_ai.evaluation.result` OTel 日志记录
（`api/app/infrastructure/observability/genai_events.py`）。它挂在根 Run 的 trace、
被测 Run 的 span 上，携带 `gen_ai.evaluation.name`、`gen_ai.evaluation.score.value` /
`.label`、`opencitadel.evaluation.source`（`rule` / `model` / `human`）、
`opencitadel.evaluation.batch_id` 和 `opencitadel.evaluation.rubric_dimension`。
不发送评分细则文本、被测输出或裁判理由。发送失败只记一条 `evaluation_event_emit_failed`
日志。详见 [评测](../architecture/evaluation.zh-CN.md)。

### UI 中的 trace 链接

设置了 `OTEL_TRACE_URL_TEMPLATE`（包含 `{trace_id}` 的 URL）后，Run 视图
（`GET /api/execution-runs/{run_id}/view`）会在 `trace_id` 旁返回 `trace_url`；
Run 页面（`ui/src/app/runs/[id]/run-page-client.tsx`）显示 trace ID 并链接到查看器。
未设置时 `trace_url` 为 `null`。

### 投影重建后的重新导出

重建默认不导出 span，因为首次投影时它们已经送到 collector。只有后端丢数据或要给
新后端补数时才重新导出：

```bash
python -m app.rebuild_execution_projection --scope user:<user_id> --reexport-spans
```

`--no-reexport-spans` 强制默认行为；两者都不带时取 `OTEL_REEXPORT_ON_REBUILD`。
重新导出要求 `OTEL_ENABLED=true`，带 `--view-only` 时跳过。CLI 需用执行内核的数据库
凭据运行（`api/app/rebuild_execution_projection.py`）。

## 配置

| 键 | 默认值 | 含义 |
| --- | --- | --- |
| `OTEL_ENABLED` | `false` | 安装 OTel provider；关闭时任何进程都不发 span、日志或 OTLP 指标。 |
| `OTEL_SERVICE_NAME` | `opencitadel-api` | `service.name` resource 属性（内核默认取同一个值）。 |
| `OTEL_EXPORTER_ENDPOINT` | 空 | OTLP/gRPC 端点，如 `http://opencitadel-otel-collector:4317`。为空时不挂 span/log exporter，OTLP 指标 reader 退回 SDK 默认端点。 |
| `OTEL_CAPTURE_CONTENT` | `none` | `none` 或 `redacted_preview`（见上）。 |
| `OTEL_REEXPORT_ON_REBUILD` | `false` | 重建 CLI `--reexport-spans` 的默认值。 |
| `OTEL_TRACE_URL_TEMPLATE` | 空 | 含 `{trace_id}` 的 trace 查看器 URL。 |
| `METRICS_TOKEN` | 空 | `/api/metrics` 与内核指标端口的 Bearer token。为空则 `/api/metrics` 关闭。 |
| `EXECUTION_KERNEL_METRICS_PORT` | `9108` | 内核 Prometheus 端口；`0` 表示关闭。 |
| `LOG_LEVEL` | `INFO` | 根 logger 与 uvicorn 日志级别。 |
| `LOG_FORMAT` | `text` | `text` 或 `json`。 |

配置定义在 `api/core/config.py`。`docker-compose.yml` 的 `x-runtime-environment` 锚点
传入前五个 `OTEL_*` 键；`OTEL_TRACE_URL_TEMPLATE`、`LOG_FORMAT` 等其余键通过
`env_file`（`.env`）进入容器。Helm 把 `observability.otel.{enabled, serviceName,
exporterEndpoint, captureContent, reexportOnRebuild, traceUrlTemplate}` 映射为六个
`OTEL_*` 变量（`deploy/helm/opencitadel/templates/_helpers.tpl`）；显式的
`env.OTEL_*` 仍然优先。

## 本地 collector（Compose profile）

```bash
mkdir -p tmp/otel && chmod 777 tmp/otel   # collector 的 uid 需要写权限
OTEL_ENABLED=true OTEL_EXPORTER_ENDPOINT=http://opencitadel-otel-collector:4317 \
  docker compose --profile observability up -d
```

`observability` profile 启动 `opencitadel-otel-collector`
（`otel/opentelemetry-collector-contrib:0.123.0`，发布在 `127.0.0.1:4317`）。
`deploy/config/otel-collector.yaml` 只定义了 `traces` 管道（OTLP receiver ->
`debug` + `file` exporter），span 追加写到 `./tmp/otel/traces.jsonl`。它只是验证用的
落地点，不是生产后端。由于没有 `logs` / `metrics` 管道，发给它的评测事件和 OTLP
指标会被拒收；需要这两类数据时，把 `OTEL_EXPORTER_ENDPOINT` 指向完整的 collector。

## Prometheus 指标

### 端点

| 进程 | 端点 | 鉴权 |
| --- | --- | --- |
| API | `GET /api/metrics`（`api/app/interfaces/endpoints/metrics_routes.py`） | 未设 `METRICS_TOKEN` -> 404；`Authorization: Bearer` 缺失或错误 -> 401；正确 -> Prometheus 文本。不豁免限流。 |
| 执行内核 | `:EXECUTION_KERNEL_METRICS_PORT/`（`api/app/execution_kernel_main.py` 的 `start_kernel_metrics_server`） | 设了 `METRICS_TOKEN` 时监听 `0.0.0.0` 并要求同一个 Bearer token；未设时只绑 `127.0.0.1` 并打印告警。 |

执行、治理、LLM 相关序列大多在内核里记录，所以 Prometheus 两边都要抓。Compose 中
内核在内部网络 `expose` 了 `9108`。Helm 中 `<release>-execution-kernel-metrics`
Service 暴露 `executionKernel.metricsPort`（默认 `9108`），内核 NetworkPolicy 放行该端口
入站。chart 自带的 ServiceMonitor（`monitoring.serviceMonitor.enabled`）只抓 API Service
的 `/api/metrics`，token 取应用 Secret 的 `METRICS_TOKEN` 键（启用 ServiceMonitor 时首次
安装自动生成）；内核 Service 需要另配抓取任务。

### 指标清单

| 类别 | 定义位置 | 示例 |
| --- | --- | --- |
| HTTP | `api/app/interfaces/observability/http_metrics.py` | `http_requests_total{method,route,status}`、`http_request_duration_seconds{method,route}`；`route` 是路由模板或 `<unmatched>`，从不用原始路径。 |
| 认证 / 安全 | `api/app/interfaces/observability/security_metrics.py` | `auth_login_failures_total`、`auth_token_rejected_total`、`csrf_failures_total`、`rate_limit_rejected_total`、`service_key_auth_failures_total` |
| 内核健康 | `api/app/infrastructure/observability/execution_metrics.py` | `execution_inbox_rows`、`execution_inbox_oldest_age_seconds`、`execution_activity_oldest_age_seconds`、`execution_outbox_lag_seconds`、`execution_outbox_redelivery_rows`、`execution_timer_lag_seconds`、`execution_activity_rows`、`execution_effect_*`、`execution_projector_cursor_lag`、`execution_activity_lease_events_total`、`execution_replay_failures_total`、`execution_poisoned_runs_total`、`execution_poisoned_scopes_total`、`execution_optimistic_conflicts_total`、`execution_projection_credential_redactions_total`、`execution_lane_duration_seconds`、`execution_approval_audit_parked_rows` |
| 模型时延 | 同上 | `execution_model_ttft_seconds{provider}`、`execution_stream_result_mismatch_total{provider}`、`execution_round_parallelism`、`execution_policy_decisions_total{decision,tier}` |
| Token | `api/app/infrastructure/observability/llm_metrics.py` | `llm_tokens_total{model,type}`，`type` 取 `input`、`output`、`cache_read`、`cache_write`；`model` 是配置的模型名，不用 provider 返回的版本号。 |
| OTel 导出 | `api/app/infrastructure/observability/genai_exporter.py` | `execution_otel_spans_exported_total`、`execution_otel_export_errors_total` |
| 治理 | `api/app/infrastructure/observability/governance_metrics.py` | 见下文 |
| 沙箱 | `api/app/infrastructure/observability/admission_metrics.py` | `sandbox_quota_inuse`、`sandbox_admission_rejected_total`、`task_lease_conflicts_total`、`sandbox_reclaimed_total`、`sandbox_chromium_sandbox_fallback_total` |
| 浏览器 | `api/app/infrastructure/observability/browser_metrics.py` | `browser_vision_fallback_total`、`browser_vision_fallback_seconds` |
| 运维巡检 | `api/app/infrastructure/observability/patrol_metrics.py` | `opencitadel_patrol_runs_total`、`opencitadel_patrol_run_duration_seconds`、`opencitadel_patrol_check_results_total`、`opencitadel_patrol_findings_total`、`opencitadel_patrol_collector_errors_total` |

TTFT 与 token 指标在模型调用结算时记录（`api/app/infrastructure/execution/postgres_execution_usage.py`
的 `_record_settlement_metrics`）。`execution_policy_decisions_total` 的 `tier` 取自
`ApprovalDecided`；事件没带 tier 时记为 `unknown`。

### 治理计数器

标签值来自封闭集合，集合外的值一律记为 `other`，调用方无法按标识或匹配文本生成新序列。
`credential_leak_blocked_total` 与 `evidence_anchor_unavailable_total` 的每个标签组合在
启动时预建为 0，保证第一次事件就能被 `increase()` 看到。

| 指标 | 标签与取值 |
| --- | --- |
| `policy_decisions_total` | `tier`（`T0`–`T3`、`unknown`），`outcome` 由 tier 推出（T0 `allow`，T1/T2 `require_approval`，T3 `deny`）；每个 `PolicyEvaluated` 记一次 |
| `policy_drift_total` | 无；`failure_code=POLICY_DRIFT` 的 `ActivityFailed` |
| `approval_escalations_total` | `level`（`approver_group`、`team_owner`、`webhook`） |
| `credential_leak_blocked_total` | `surface`（`tool_arguments`、`model_tool_call`、`remediation_arguments`、`mcp_send`），`kind`（密钥模式种类） |
| `secret_redactions_total` | `source_kind`、`kind` |
| `credential_redactions_total` | `surface`（`activity_public_data`、`activity_result_summary`、`activity_progress`），`kind` |
| `injection_classifier_fallbacks_total` | `reason`（`classifier_unconfigured`、`external_timeout`、`external_refused`、`external_unavailable`、`external_invalid`） |
| `evidence_anchor_unavailable_total` | `kind`（`rfc3161`、`transparency_log`、`none`） |

较早的 `governance_*` 序列（`governance_approval_decision_seconds`、
`governance_policy_denials_total`、`governance_tool_executions_total`、
`governance_tool_execution_seconds`、`governance_remediation_transitions_total`、
`governance_audit_chain_verifications_total`）也定义在同一模块。

### 面板与告警

`deploy/helm/opencitadel/files/grafana/` 下有三份 Grafana 面板：`kernel-health.json`、
`model-usage-cost.json`、`governance.json`。设 `monitoring.grafanaDashboards.enabled=true`
后，chart 把它们渲染进一个带 `grafana_dashboard: "1"` 标签的 ConfigMap
`<release>-grafana-dashboards`，供 Grafana sidecar 加载（额外标签用
`monitoring.grafanaDashboards.labels`）。不用 Helm 时直接在 Grafana 里导入 JSON。

`monitoring.prometheusRule.enabled` 渲染 `deploy/helm/opencitadel/templates/prometheusrule.yaml`，
告警项：审批决策超时率、审计链校验失败、策略漂移、拦截到凭据外泄、证据锚定不可用、
审批审计行积压、外部写结果未知超过 15 分钟、副作用完整性冲突、副作用核验不可用、
Activity 租约失败、outbox 滞后、outbox 重投积压、沙箱准入拒绝率、HTTP 5xx 比例、
限流拒绝率。其中大多数依赖内核序列，内核没被抓取时它们不会触发。

## 日志

`setup_logging`（`api/app/infrastructure/logging/logging.py`）把根 handler 换成一个写
stderr、级别为 `LOG_LEVEL` 的 handler，再装上 `CorrelationContextFilter`
（`api/app/infrastructure/observability/logging_context.py`）。每条记录都从上下文变量
带出 `session_id`、`task_id`、`worker_id`、`request_id`（未设置时为 `-`）。
`LOG_FORMAT=json` 时每行一个 JSON 对象（`timestamp`、`level`、`logger`、`message`、
四个 ID、`exception`）；默认文本格式把它们放在 `[session=… task=… worker=… request=…]`
前缀里。

`RequestLoggingMiddleware`（`api/app/interfaces/middleware/request_logging.py`）是 API
最外层中间件：沿用或生成 `X-Request-ID` 并绑定到本次请求，写一条访问日志（方法、
路由模板、状态码、耗时、用户、工作区、客户端 IP），更新 HTTP 指标，并在响应头
`x-request-id` 中返回该 ID。被限流或 CSRF 拦下的请求同样会记日志。

## 健康与状态

| 端点 | 用途 |
| --- | --- |
| `GET /api/health/live` | 进程存活；固定返回 `{"status":"live"}`。 |
| `GET /api/health/ready` | lifespan 管理的运行时就绪时返回 200，否则 503。Helm 的 API 探针使用它。 |
| `GET /api/status` | 组件检查（PostgreSQL、Redis 和运行时策略就绪）；任一项为 `error` 时返回 503。管理后台首页的系统健康卡片（`ui/src/components/admin/system-health-card.tsx`）展示它。 |
| `GET /healthz`（UI） | Next.js 存活路由（`ui/src/app/healthz/route.ts`）。 |
| `python -m app.execution_kernel_health liveness\|readiness` | 内核探针：liveness 检查心跳文件（`EXECUTION_KERNEL_HEALTH_FILE`，最大陈旧时间 `EXECUTION_KERNEL_HEALTH_MAX_AGE_SECONDS`，默认 30 s）；readiness 另外检查运行时策略和数据库访问（`api/app/execution_kernel_health.py`）。 |

## 用户与管理员能看到什么

- **管理端可观测性页面**（`/admin/observability`，`ui/src/app/admin/observability/page.tsx`，
  后端是仅管理员可用的 `GET /api/admin/observability`，见
  `api/app/interfaces/endpoints/observability_admin_routes.py`）：OTel 是否开启、
  exporter 端点（只显示 `host:port`，不含凭据、路径和查询串）、`capture_content`、
  `/api/metrics` 是否开启，以及 exporter 计数。API 进程不持有 span exporter，所以
  `exporter.in_process` 为 `false`、计数为 0——含义是“本进程不知道”，不是“健康”；
  页面此时显示“不在本进程”。实时导出数要看内核的 `execution_otel_*` 指标。
- **Run 用量与时延**：Run 视图的 `usage` 块（`api/app/application/dto/execution_view.py`）
  按用途（`production`、`evaluation_subject`、`evaluation_judge`）和类别汇总模型调用，
  包含 token 分类（`input`、`output`、`cache_read`、`cache_write`）和分段时延
  （`queue_wait_ms`、`ttft_ms`、`stream_ms`、`total_ms`）。`null` 表示“未上报”，
  不等于 0。UI 在 `ui/src/components/execution/usage-summary.tsx` 展示汇总，单次调用
  明细在 `ui/src/components/execution/invocation-detail.tsx`。TTFT 与流式时长由调度器测量
  （`api/app/infrastructure/external/llm/dispatch.py` 的 `with_latency`）；`queue_wait_ms`
  是本次调用自身那次尝试的 `ActivityCallStarted − ActivityRequested`，否则为未知。
- **会话 token 用量**：`GET /api/sessions/{session_id}/token-usage`，显示在会话头部。
- **管理端用量报表**：`GET /api/admin/usage`、`/usage/summary`、`/usage/timeseries`、
  `/usage/breakdown`（审计员或管理员）。

## 运维要点

- 内核退出时不会关闭 tracer provider，停机前最后一轮 projector 入队的 span 可能丢失。
- 去重发生在入队时：已入队但后来投递失败的 span 不会自动重试，需要用带
  `--reexport-spans` 的重建来补。
- SDK 只保存 `export_timeout_millis=5000` 而不执行，所以卡住的 collector 只受每轮
  250 ms flush 预算约束，单次导出本身没有超时。
- 开启 `networkPolicy.enabled` 时，内核出站只放行 DNS、PostgreSQL、Redis、MinIO、
  ops-collector、mcp-runner 和公网 80/443。集群内 4317 端口的 OTLP collector
  需要额外的出站规则。
- 这些信号与架构的对应关系见 [执行内核](../architecture/execution-kernel.zh-CN.md)
  和 [治理](../architecture/governance.zh-CN.md)；部署参数见 [部署](deployment.zh-CN.md)。
