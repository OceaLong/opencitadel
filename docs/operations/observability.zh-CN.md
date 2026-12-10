[English](observability.md)

# 可观测性与 OpenTelemetry 导出

执行内核可通过 OTLP/gRPC 把每个 Run 导出为 OpenTelemetry GenAI Trace。Span 由投影器
从正式事件派生，只是观测数据：导出失败不会改变 Run 状态。导出默认关闭。派生规则见
[执行内核](../architecture/execution-kernel.zh-CN.md#genai-span-派生与确定性身份)架构文档。

## 配置键

| 键 | 默认值 | 含义 |
| --- | --- | --- |
| `OTEL_ENABLED` | `false` | 开启 OTLP 导出。 |
| `OTEL_SERVICE_NAME` | `opencitadel-api` | 资源属性 `service.name`。 |
| `OTEL_EXPORTER_ENDPOINT` | 空 | OTLP/gRPC Collector 地址，例如 `http://opencitadel-otel-collector:4317`。 |
| `OTEL_CAPTURE_CONTENT` | `none` | `none` 只导出 digest、计数、名称与原因码；`redacted_preview` 在 `execute_tool` Span 上附加不超过 1 KB 的脱敏预览。Prompt、模型响应与参数原文从不导出。 |
| `OTEL_REEXPORT_ON_REBUILD` | `false` | 投影重建 CLI 的 `--reexport-spans` 默认值。 |

另有可选的第六个键 `OTEL_TRACE_URL_TEMPLATE`（默认空）：含 `{trace_id}` 的 Trace 查看器
URL；设置后 Run 视图返回 `trace_url`，否则为 `null`。

以上键同时存在于 `docker-compose.yml`（`x-runtime-environment` 带前五个，
`OTEL_TRACE_URL_TEMPLATE` 经 `env_file` 进入容器）和 Helm 的
`observability.otel.{enabled, serviceName, exporterEndpoint, captureContent,
reexportOnRebuild, traceUrlTemplate}`。Helm 中显式的 `env.OTEL_*` 仍然优先。

## 本地 Collector（Compose profile）

```bash
mkdir -p tmp/otel && chmod 777 tmp/otel   # Collector 的 uid 必须可写
OTEL_ENABLED=true OTEL_EXPORTER_ENDPOINT=http://opencitadel-otel-collector:4317 \
  docker compose --profile observability up -d
```

`observability` profile 启动 `opencitadel-otel-collector`
（`otel/opentelemetry-collector-contrib:0.123.0`，监听 `127.0.0.1:4317`）。配置为
`deploy/config/otel-collector.yaml`：OTLP 接收器加 `debug` 与 `file` 导出器，Trace
追加写入 `./tmp/otel/traces.jsonl`。它只是本地验证用的接收端，不是生产后端；生产环境把
`OTEL_EXPORTER_ENDPOINT` 指向自有 OTLP Collector。

## 导出内容与来源

Span 由执行内核进程（投影器）产生，而不是 API 进程。评分写入时发出
`gen_ai.evaluation.result` 事件。Trace 与 Span ID 是内核身份的确定性函数，投影器重启或
重复处理不会产生重复 Span，MCP 的 `_meta.traceparent` 与父 Span 一致。

需要知道的限制：

- 导出先入队，再由后台线程发送。内核停止时尚不会排空导出队列，最后一轮投影入队的
  Span 可能丢失。
- 去重发生在入队时：发送失败的 Span 不会自动重试，除非用重新导出重建。
- `queue_wait_ms` 按 `ActivityRequested` 到 `ActivityCallStarted` 计算（没有 claim
  时间戳）；Provider 未返回 cache token 时对应字段为 `null`。

## 管理页 `/admin/observability`

管理员可在 UI 中看到 `GET /admin/observability`：OTLP 是否开启、导出端点的主机（只含
host 与端口，不含凭据与路径）、`capture_content` 设置、指标端点是否开启，以及导出器
计数（已导出、已去重、错误数、最近错误）。

API 进程不持有 Span 导出器，所以该页在 API 进程中显示 `in_process = false` 与零计数。
零表示「API 进程中未知」，不代表健康。实时导出计数请读内核指标端点
（`EXECUTION_KERNEL_METRICS_PORT`，默认 `9108`），例如 `execution_otel_spans_exported_total` 与 `execution_otel_export_errors_total`。

## 投影重建后重新导出

重建某个 Scope 的执行投影默认不导出 Span，因为它们首次投影时已到达 Collector。仅在后端
丢失数据或需要为新后端回填时使用重新导出：

```bash
python -m app.rebuild_execution_projection --scope user:<user_id> --reexport-spans
```

`--no-reexport-spans` 强制使用默认行为；两个参数都不给时取 `OTEL_REEXPORT_ON_REBUILD`。
CLI 需使用执行内核的数据库凭据。OTLP 关闭时该参数不会导出任何内容，也没有警告。

## Grafana 面板

三个面板位于 `deploy/helm/opencitadel/files/grafana/`：`kernel-health.json`、
`model-usage-cost.json`、`governance.json`，读取 ServiceMonitor 抓取的 Prometheus 指标
（注意 ServiceMonitor 只抓 API，内核指标 Service 的 9108 端口需另行配置抓取）。

- Helm：设置 `monitoring.grafanaDashboards.enabled=true`（默认 `false`）。Chart 渲染一个
  ConfigMap `<release>-grafana-dashboards`，带 Grafana sidecar 使用的
  `grafana_dashboard: "1"` 标签；额外选择器标签用 `monitoring.grafanaDashboards.labels`
  添加。
- 不用 Helm：在 Grafana 的 **Dashboards -> Import** 中导入三个 JSON 文件。

面板依赖的新指标：`execution_model_ttft_seconds`、`execution_round_parallelism`、
`execution_policy_decisions_total{decision,tier}`、`execution_stream_result_mismatch_total`。
第四阶段策略面发出对应事实之前，`tier` 标签保持 `unknown`，策略相关面板为空；
`execution_round_parallelism` 只记录声明过 RoundBatch 的 Run。

## 治理计数器（第四阶段）

治理策略面的 Prometheus 计数器。标签取值来自封闭集合（其他值记为 `other`），从不含标识符或匹配到的
文本。被告警引用的序列在进程启动时预先以 0 创建，使第一次事件即可被 `increase()` 看到。

| 指标 | 标签 | 记录方 |
| --- | --- | --- |
| `policy_decisions_total` | `tier`（T0–T3）、`outcome` | 内核（投影器，每个 `PolicyEvaluated` 一次） |
| `policy_drift_total` | 无 | 内核（投影器，`failure_code=POLICY_DRIFT` 的 `ActivityFailed`） |
| `approval_escalations_total` | `level` | 内核（投影器，`ApprovalEscalated`） |
| `credential_leak_blocked_total` | `surface`、`kind` | 内核（工具与模型工具调用参数、MCP 发送）；API 与内核（修复参数） |
| `secret_redactions_total` | `source_kind`、`kind` | 内核（上下文组装） |
| `credential_redactions_total` | `surface`、`kind` | 内核（Activity 输出与进度） |
| `injection_classifier_fallbacks_total` | `reason`（`classifier_unconfigured`、`external_timeout`、`external_refused`、`external_unavailable`、`external_invalid`） | 内核（`safety.classify` 回退到启发式分数） |
| `evidence_anchor_unavailable_total` | `kind` | API（证据导出） |
| `sandbox_chromium_sandbox_fallback_total` | `reason` | 解析沙箱配置的进程（API、内核） |
| `execution_approval_audit_parked_rows`（仪表） | 无 | 内核（指标刷新） |

`outcome` 不携带 `tier` 之外的信息：它由 tier 推出（T0 `allow`，T1/T2 `require_approval`，T3 `deny`），
仅为查询可读。

上述指标多数在执行内核中记录，因此 Prometheus 除 `/api/metrics` 外还必须抓取内核指标端口
（`EXECUTION_KERNEL_METRICS_PORT`，默认 `9108`，Service `<release>-execution-kernel-metrics`）；Chart 的
ServiceMonitor 只覆盖 API。不抓内核时，策略漂移告警与多数外泄/脱敏序列为空。可选 PrometheusRule
（`monitoring.prometheusRule.enabled`）对策略漂移、凭据外泄拦截、证据锚定失败与审批审计搁置告警。
