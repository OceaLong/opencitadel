# OpenCitadel Ops Collector

[English](README.md)

Ops Collector 是 Ops Patrol 背后的只读 MCP 服务。它与平台分开部署，持有唯一能读取集群和登记端点的凭据，对外只暴露 9 个固定工具，这些工具只接受登记标识，不接受原始 PromQL、URL、路径或命令。平台从执行内核（`patrol.validate`、`patrol.execute`）调用它，并自行评估每个结果；见 [Ops Patrol 架构](../docs/architecture/ops-patrol.zh-CN.md)。

![Ops Patrol 读路径](../docs/assets/diagrams/patrol-read-funnel.png)

## 工具

所有工具都标注为 `readOnlyHint=true`、`destructiveHint=false`、`idempotentHint=true`、`openWorldHint=false`（`src/opencitadel_ops_collector/server.py`）。

| 工具 | 参数（范围，默认） | 上游 | `data` 字段 | 证据类型 |
| --- | --- | --- | --- | --- |
| `get_capabilities` | — | 无 | 能力清单（直接返回，不套 envelope） | — |
| `k8s_workload_summary` | `namespace`、`workload_ids`（≤ 100）、`window_seconds`（60–3600，3600）、`pvc_query_id` | Kubernetes 只读 API（设置 `pvc_query_id` 时再查登记的 Prometheus 查询） | `unavailable_replicas`、`not_ready_workloads`、`workloads`、`restart_count_1h`、`pending_pods`、`failed_jobs`、`stale_cronjobs`、`node_pressures`、`max_pvc_utilization_percent` | `summary`、`resource_refs`（+ `metric_sample`） |
| `k8s_recent_events` | `namespace`、`since_seconds`（60–86400，3600）、`limit`（1–200，100） | Kubernetes 事件 | `warning_events`、`high_risk_count`（`FailedMount`、`FailedScheduling`、`FailedAttachVolume`、`BackOff`） | `summary`、`resource_refs` |
| `k8s_pod_logs` | `namespace`、`pod`、`container`、`tail_lines`（1–200，100）、`since_seconds`（1–3600，600） | Pod 日志（最多读 32 KiB） | `pod`、`container`、`log_excerpt` | `log_excerpt` |
| `prom_query` | `query_id`、`window_seconds`（60–3600，300） | 登记的 Prometheus `/api/v1/query` | `query_id`、`value`（第一个样本）、`samples`、`window_seconds` | `metric_sample` |
| `http_probe` | `probe_id` | 登记 URL，`GET`，拒绝重定向 | `probe_id`、`status_code`、`latency_ms`、`healthy`、`body_fingerprint` | `summary` |
| `certificate_status` | `probe_id` | 对登记的 `https` URL 做 TLS 握手 | `probe_id`、`subject`、`issuer`、`not_after`、`days_remaining` | `tls_chain` |
| `backup_status` | `backup_id` | 登记的状态 URL（JSON，含 `last_success_at`、`state`） | `backup_id`、`last_success_at`、`age_hours`、`state` | `backup_metadata` |
| `dependency_status` | `dependency_id` | 对每个登记的 host:port 建立 TCP 连接 | `dependency_id`、`healthy`、`dependencies[]`（`kind`、`healthy`、`latency_ms`、`error`） | `summary` |

`data` 中的工作负载和 Pod 引用格式为 `kind/name`（例如 `deployment/opencitadel-api`）。`workload_ids` 把汇总限定到这些引用；为空时汇总命名空间内全部工作负载。

### Envelope

每个探针都返回 `CollectorEnvelope`（`contracts.py`）：`schema_version` 1、`request_id`、`target_ref`、`collected_at`、`duration_ms`、`status`（`ok`、`error`、`unavailable`、`denied`）、`data`、`evidence`、`warnings`（截断标记），失败时带 `error_code` / `error_message`。

| 错误码 | 状态 | 原因 |
| --- | --- | --- |
| `NAMESPACE_DENIED`、`PROBE_DENIED` | `denied` | 命名空间或 workload 不在白名单、id 未登记、跨主机或私网重定向 |
| `AUTH_FAILED`、`TARGET_NOT_FOUND`、`RATE_LIMITED`、`UPSTREAM_UNAVAILABLE` | `unavailable` | 上游 HTTP 401/403、404、429、≥ 500 或网络错误 |
| `UPSTREAM_TIMEOUT` | `unavailable` | 超时 |
| `OUTPUT_TOO_LARGE`、`SCHEMA_MISMATCH` | `error` | 序列化输出超过 `MAX_OUTPUT_BYTES`；其他取值错误 |
| `INTERNAL_ERROR` | `error` | 操作系统/运行时故障（消息已脱敏） |

被限流或上游不可用的调用会重试一次。每个证据项为 `{type, ref: collector://evidence/<uuid>/<type>, sha256, target_ref, expires_at}`；`sha256` 是 `data` 规范化（排序、紧凑）JSON 的摘要，`expires_at` 为七天后。平台信任证据前会自己重算该摘要。

### 能力清单

`get_capabilities` 返回 `schema_version` 1、`collector_version`、`target_ref`、`enabled_tools`、`input_schema_hashes`、`output_schema_hashes`，以及对其余内容求 SHA-256 的 `overall_capability_hash`。所有探针共用同一个输出 schema 哈希（envelope 的 JSON schema）。Pack 检查在 `output_schema_hash` 中固定它，Run 固定 `overall_capability_hash`；因此 Collector 版本或工具 schema 变化后需要重新验证 Pack。

## 配置

只通过环境变量配置，前缀 `OPS_COLLECTOR_`，结构化值用 JSON（`config.py`）。

| 变量 | 默认 / 范围 | 用途 |
| --- | --- | --- |
| `OPS_COLLECTOR_TARGET_REF` | `opencitadel-local` | 打在每个 envelope 上的身份；必须等于 Pack 的 `target_ref` |
| `OPS_COLLECTOR_ALLOWED_NAMESPACES` | `["opencitadel"]` | 非空、不重复的命名空间白名单 |
| `OPS_COLLECTOR_ALLOWED_WORKLOADS` | `{}` | `{namespace: ["deployment/name", ...]}`；某命名空间一旦配置，请求中的每个 `workload_ids` 都必须在列表中 |
| `OPS_COLLECTOR_PROMETHEUS_QUERIES` | `{}` | `{id: {base_url, promql, timeout_seconds≤120}}` |
| `OPS_COLLECTOR_HTTP_PROBES` | `{}` | `{id: {url, expected_statuses（默认 200–299）, timeout_seconds≤120}}` |
| `OPS_COLLECTOR_CERTIFICATE_PROBES` | `{}` | 同上；URL 必须是 `https` |
| `OPS_COLLECTOR_BACKUPS` | `{}` | `{id: {status_url, timeout_seconds≤120}}` |
| `OPS_COLLECTOR_DEPENDENCIES` | `{}` | `{id: 目标或[目标]}`，目标为 `{kind: postgres|redis|minio|tcp, host, port, timeout_seconds≤30}` |
| `OPS_COLLECTOR_TOKEN` | `""` | Bearer token；HTTP 传输下不足 32 字符拒绝启动 |
| `OPS_COLLECTOR_TRANSPORT` | `streamable-http` | 或 `stdio`（开发用） |
| `OPS_COLLECTOR_ALLOW_STDIO` | `false` | 为 `true` 时 stdio 才能启动 |
| `OPS_COLLECTOR_HOST` / `OPS_COLLECTOR_PORT` | `0.0.0.0` / `8090` | 监听地址；MCP 路径 `/mcp` |
| `OPS_COLLECTOR_CONCURRENCY` | `4`（1–8） | 并发探针数 |
| `OPS_COLLECTOR_MAX_OUTPUT_BYTES` | `65536`（1 KiB–1 MiB） | 序列化后 `data` 上限 |
| `OPS_COLLECTOR_MAX_ROWS` / `_MAX_ARRAY_ITEMS` | `200`（≤ 1000） | 对象键数和数组长度上限 |
| `OPS_COLLECTOR_MAX_STRING_CHARS` | `32768`（256–131072） | 单字符串上限 |
| `PATROL_DEMO_CONTEXT` | — | 集群外运行时使用的 kubeconfig context（不设则用当前 context） |

Helm 取值（`opsCollector.*`）会渲染成上述变量：

```yaml
opsCollector:
  enabled: true
  targetRef: cluster-a
  allowedNamespaces: [opencitadel]
  registeredPrometheusQueries:
    app-5xx-ratio:
      base_url: http://prometheus.monitoring.svc:9090
      promql: sum(rate(http_requests_total{status=~"5.."}[5m])) / sum(rate(http_requests_total[5m]))
    pvc-utilization:
      base_url: http://prometheus.monitoring.svc:9090
      promql: max(kubelet_volume_stats_used_bytes / kubelet_volume_stats_capacity_bytes) * 100
  registeredHttpProbes:
    primary-endpoint: {url: "http://opencitadel-api:8000/api/status", expected_statuses: [200]}
  registeredCertificateProbes:
    primary-tls: {url: "https://opencitadel.example.com"}
  registeredBackups:
    primary-database: {status_url: "http://backup-status.internal/latest"}
  registeredDependencies:
    primary-dependencies:
      - {kind: postgres, host: opencitadel-postgres, port: 5432}
      - {kind: redis, host: opencitadel-redis, port: 6379}
```

这些 id 正是内置模板 `kubernetes-baseline-v1` 引用的 id。登记探针不发送任何凭据：请指向内部、最小化的状态端点，不要把机密写进 URL。

## 安全属性

- Kubernetes 访问使用 Pod 的 ServiceAccount（集群内配置）；读取器从不请求 Secret、exec 或 attach（`k8s_client.py`）。
- 先脱敏再限界：文本中的 bearer/authorization 值、`password|token|secret|api_key=` 键值对、数据库连接 URL、cookie、JWT 样式字符串；键名含 `password`、`secret`、`token`、`authorization`、`cookie`、`dsn` 的字段整体替换（`redaction.py`）。
- HTTP 探针不跟随重定向；遇到重定向即 `PROBE_DENIED`。
- HTTP 传输要求 `Authorization: Bearer <token>`，以常量时间比较（`http_auth.py`）；token 缺失或太弱时直接中止启动。
- 容器：UID/GID 10001，只读根文件系统，丢弃全部 capability，Kubernetes 下 `RuntimeDefault` seccomp，`/tmp` 32 MiB。

## 运行

```bash
docker compose --profile patrol up -d --build opencitadel-ops-collector
```

Compose 服务只传 target ref、命名空间、token、HTTP 探针和依赖，不挂载 kubeconfig，因此其中的 Kubernetes 工具会返回错误。默认登记了探针 `primary-endpoint`、`demo-console` 和依赖 `primary-dependencies`、`demo-console-tcp`，正好是内置模板 `compose-services-baseline-v1` 检查的对象。HTTP 进程需要 `OPS_COLLECTOR_TOKEN`（至少 32 个字符）；`make configure` / `make quickstart` 新建 `.env` 时会自动生成。真实集群请用 Helm（`opsCollector.enabled=true`）或 `deploy/kustomize/ops-collector`（token Secret 为空，必须填写）。部署、RBAC 和 NetworkPolicy 详见 [Ops Patrol 运维手册](../docs/operations/ops-patrol.zh-CN.md)。

通过 stdio 开发：

```bash
cd ops-collector
uv sync --frozen
OPS_COLLECTOR_ALLOW_STDIO=true uv run opencitadel-ops-collector --transport stdio
```

## 测试

```bash
cd ops-collector
uv run pytest -q
```

CI 的 "Ops Collector tests" job 执行这条命令；`make test-patrol` 会再加上 API 侧的 Pack、断言引擎和 Patrol Run 测试。`tests/integration/test_golden_fixtures.py` 在 CI 中只校验夹具结构；它的实时用例只在本地 kind 实验室中运行（`make test-patrol-fixtures`，见 [demo/patrol](../demo/patrol/README.zh-CN.md)）。

## 相关文档

- [Ops Patrol 架构](../docs/architecture/ops-patrol.zh-CN.md)
- [Ops Patrol 运维手册](../docs/operations/ops-patrol.zh-CN.md)
- [教程 06](../docs/tutorials/06-ops-patrol.zh-CN.md)
- [Ops Actuator](../ops-actuator/README.zh-CN.md)
