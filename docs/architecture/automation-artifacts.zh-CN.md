# 自动化与交付物

[English](automation-artifacts.md)

本章介绍无人值守时发生的事情：定时与 Webhook 触发的任务、通过 leader 选举运行（同时负责
保留期清理和垃圾回收）的维护 tick、对外通知，以及 Run 产出的交付物（报告与 HTML 页面），
包括其来源证明和公开分享链接。

定时任务是一条产品记录。每次触发都会生成一个正式的 **Automation Run**，并关联一个子 Run
（普通任务为 Agent，巡检包任务为 Patrol）；生命周期由执行内核负责，而不是调度器。交付物是
对象存储中的版本化对象，每个版本都有已提交的来源回执。

![自动化与交付物流程](../assets/diagrams/automation-artifacts-flow.png)

## 定时任务

`ScheduledJob`（`api/app/domain/models/scheduled_job.py`，表 `scheduled_jobs`）：

| 字段 | 含义 |
| --- | --- |
| `trigger_type` | `cron`、`interval` 或 `webhook`。 |
| `trigger_spec` | `interval`：整数秒（实际最小间隔 60 秒）。`cron`：仅支持每日计划，`HH:MM` 或 `minute hour * * *`；其他 cron 写法会被拒绝（`validate_trigger_spec`）。 |
| `timezone` | cron 墙钟时间所用的 IANA 时区；遇到夏令时空洞顺延到下一个有效日。 |
| `prompt_template` | Agent 提示词；`{{payload.<key>}}` 会被 Webhook JSON 请求体中的值替换。 |
| `model_id`、`skill_id`、`knowledge_base_id` | 可选资源，在创建、修改和每次触发时按归属作用域校验。 |
| `operator_scope`、`operator_domains` | 可选的 Web Operator 范围（`owned` / `third_party_saas`）与允许域名。 |
| `notify_channels` | `mcp`、`webhook`、`email` 通知渠道列表。 |
| `source_type`、`source_id` | `generic`，或 `patrol_pack` 加巡检包 id。 |
| `next_run_at`、`last_run_*`、`last_execution_run_id` | 调度游标与最近一次触发的查询摘要。 |
| `webhook_token`、`webhook_secret_hash` | Webhook 路由令牌与加密后的 HMAC 密钥。 |

调度辅助函数在 `api/app/domain/utils/schedule_utils.py`；调度器刻意不依赖任何 cron 库。

### 触发

`ScheduledJobService.trigger_job`（`api/app/application/services/scheduled_job_service.py`）：

1. Operations Policy 中 `scheduler.enabled` 为 false 时直接返回（准入前会再检查一次）。
2. 巡检任务委托给 `PatrolRunService.trigger_pack`，幂等键为 `schedule:<job>:<firing>`；
   它准入 Automation Run（`scheduled:<job>:<firing>`），子 Run 为 Patrol Run
   （见[运维巡检](ops-patrol.zh-CN.md)）。
3. 普通任务对任务行加锁（`FOR UPDATE`）。同一 `fired_at` 已有会话时直接返回该会话；已禁用
   的任务跳过；摘要仍为 `running` 的任务本次跳过（返回其当前会话）。
4. 在同一事务内检查会话配额；若绑定了知识库，由 `ResourceGuardService` 校验，并把当前已发布
   版本绑定到新会话（见[知识库](knowledge-base.zh-CN.md)）。
5. 创建标题为 `[定时] <name>` 的 Agent 会话，推进 `next_run_at`，并以幂等键
   `scheduled:<job>:<firing>` 准入 `AUTOMATION` Run，私有输入中指明子 Agent Run。
6. 同一次提交中写入 `job_started` 通知并排队渠道投递。

触发 id 是确定性的：cron 与 interval 为 `schedule:<job>:<next_run_at>`，Webhook 为
`webhook:<sha256(body)>:<时间桶>`，手动触发为随机 id。若在 Run 创建之前准入就抛错，
`record_trigger_failure` 写入 `last_run_status=failed`，在下一个计划时间（或 60 秒后）重试，
并排队 `job_failed` 通知。

### Webhook 触发

`POST /api/webhooks/{job_token}` 无需登录，但必须签名：

- 调用方发送 `X-Webhook-Signature: hex(HMAC-SHA256(secret, raw_body))`。
- 密钥由 `secrets.token_urlsafe(32)` 生成，只在创建和
  `POST /api/scheduled-jobs/{id}/rotate-secret` 时返回一次；存储时用 `API_KEY_SECRET` 加密器
  加密（`v2.<key_id>.<token>`，尽管列名叫 `webhook_secret_hash`）。
- 在 `scheduler.webhook_idempotency_ttl_seconds`（默认 600 秒）的时间窗内按请求体去重：同一
  窗口内相同请求体返回之前的会话，并带 `duplicate: true`。
- 响应：签名缺失或错误返回 `401`，任务不存在或已禁用（或没有准入会话，例如
  `scheduler.enabled=false`）返回 `404`，否则返回 `{"session_id", "duplicate"}`。

### 状态对账

`last_run_*` 只是摘要；`last_execution_run_id` 指向权威的 Run 投影。每个 leader tick 调用
`reconcile_running_runs`，读取仍标记为 `running` 的任务对应的 Run 状态；进入终态时写入
`completed`/`failed`/`cancelled`，并排队 `job_complete`、`job_failed` 或 `job_cancelled` 通知。
进程崩溃不会凭空产生终态。`GET /api/scheduled-jobs/{id}/runs` 从 Run 投影列出完整的触发历史。

## 调度循环与 leader tick

`run_scheduler_loop`（`api/app/infrastructure/external/scheduler/job_scheduler.py`）在每个
执行内核副本中作为关键受监管任务运行（`api/app/composition/kernel.py`）。每轮：

1. 以 `require_fresh=True` 读取 Operations Policy；遇到完整性、过期或不可用错误时记录日志并
   等待。
2. 释放过期的 MCP 与 A2A 池化连接（每个副本都做，无需 leader）。
3. 获取或续租 Redis 租约 `scheduler:leader`（`RedisLeaseManager`，TTL 为
   `scheduler.leader_lease_seconds`，默认 30）。非 leader 休眠 `poll_interval_seconds`
   （默认 10）。
4. leader 在 `run_under_renewed_lease` 下执行一次 tick：整个 tick 期间每 TTL/3 续租一次，租约
   丢失则取消本次 tick。

leader tick 的各步骤各自独立处理异常：

| 步骤 | 条件 | 服务 |
| --- | --- | --- |
| 对账运行中的任务 | 每 tick 最多 `max_concurrent_jobs` 个 | `ScheduledJobService.reconcile_running_runs` |
| 知识库版本 GC | `resource_gc.knowledge_base.enabled`，独立租约 `scheduler:knowledge-version-gc` | `ResourceVersionGCService` |
| 巡检数据保留 | 独立租约 `scheduler:patrol-retention` | `PatrolRetentionService` |
| 回收站清除 | `RECYCLE_BIN_RETENTION_DAYS` > 0 | `RecycleBinRetentionService` |
| 执行队列保留 | 由配置开启 | `ExecutionQueueRetentionService` |
| 到期任务 | `scheduler.enabled` | `list_due(now, limit=max_concurrent_jobs)` 后调用 `trigger_job`（跳过 Webhook 任务） |

租约只用来减少重复轮询。正确性来自任务行锁、确定性触发 id、Run 准入幂等以及 `running`
摘要守卫。Redis 不可用时没有副本能成为 leader，调度暂停直到 Redis 恢复。

**回收站。** 软删除的会话和知识库在 `deleted_at` 超过 `RECYCLE_BIN_RETENTION_DAYS`（默认 30；
`0` 关闭自动清除）后，按 `RECYCLE_BIN_PURGE_BATCH_SIZE`（默认 100）分批物理清除。每次清除写入
`recycle_bin.auto_purge` 审计记录。

其他维护任务运行在独立的受监管通道中（`run_maintenance_loop`，每 5 秒一次），慢通道不会
拖慢调度：`notification-delivery`、`artifact-provenance`、`execution-usage`、
`execution-export` 及其清理、`execution-recovery`、`execution-effects`、
`execution-definitions`、`comparison-artifact-diff`、`patrol-recheck`、
`execution-object-retention` 和 `execution-view-cache`。

## 通知

`NotificationService`（`api/app/application/services/notification_service.py`）有两类输出：

- **站内信**：写入 `notifications`（`NotificationType`：`job_started`、`job_complete`、
  `job_failed`、`job_cancelled`、`execution_blocked`、`approval_waiting`、
  `approval_expired`、`approval_expired_declined`、`approval_expired_extended`、
  `approval_escalated`、`clarification_waiting`、`clarification_expired`、
  `artifact_final`、`patrol_complete`），通过
  `GET /api/notifications` 和 SSE 流 `GET /api/notifications/stream` 读取。
- **投递**：写入 `notification_deliveries`，每个渠道一条，id 由属主、幂等键和渠道序号派生，
  同一事件重复入队也不会产生重复投递。

`notification-delivery` 通道每次认领一条投递（90 秒租约，60 秒发送超时）：

| 渠道 | 传输方式 |
| --- | --- |
| `webhook` | 经 SSRF 安全客户端（15 秒超时）HTTP(S) POST `{message, user_id, delivery_id}`；带 `Idempotency-Key` 头；渠道配置了 secret 时带 `X-OpenCitadel-Signature: sha256=<hmac>`。URL 必须是 HTTP(S) 且不含凭证。 |
| `email` | 通过 `SMTP_HOST` 等配置走 SMTP；`SMTP_HOST` 为空时不可用。 |
| `mcp` | 调用某个 MCP 集成上配置的工具（`server_id`、`tool_name`、`message_arg`、可选 `idempotency_arg`）。 |

失败后状态变为 `retrying`，按指数退避（上限 1 小时）重试，达到 `max_attempts`（5）后为
`failed`。存储的错误信息是通用文本（只含异常类型名），渠道密钥和消息正文不会写进
`last_error`。命中凭证特征的消息直接以 `CREDENTIAL_LEAK_BLOCKED` 失败，不再重试。

渠道定义（包括 webhook 渠道的 `secret`）以明文 JSON 存放在 `scheduled_jobs.notify_channels`
和 `notification_deliveries.channel` 中；与触发密钥不同，它们没有加密。请使用专用的低权限签名
密钥。

## 交付物

`Artifact`（`api/app/domain/models/artifact.py`，表 `artifacts`）归属于会话：`kind` 为 `doc`
（Markdown）或 `web`（HTML），`status` 依次为 `draft` → `updated` → `final`，`version_refs`
为每个版本一个不可变对象键，另有可选的分享令牌。Agent 通过 `artifact_write` 和
`artifact_finalize` 工具写入；巡检报告也走同一路径。

### 写入路径与来源证明

`ArtifactService.write_content`（`api/app/application/services/artifact_service.py`）：

1. 锁定交付物。带生产者（`ArtifactProducer`：Run、Activity、generation、claim generation）
   时操作 id 是确定的，Activity 重放会返回已提交的版本而不会重复写入；同一操作 id 写入不同内容
   会被拒绝。
2. 登记持久化的上传意图，通过对象存储适配器（COS 或 MinIO，由 `STORAGE_PROVIDER` 决定）上传到
   `artifacts/{session_id}/{artifact_id}/uploads/{upload_id}`，再回读校验。
3. 把键追加到 `version_refs`，并写入一条 `ArtifactVersionProvenance`
   （`artifact_version_provenance`），带 `sha256:` 内容摘要。有生产者的写入为
   `evidence_kind=direct`、`binding_status=pending`；没有生产者的写入记为 `unknown` /
   `unavailable`，不会编造 Run 绑定。

`ArtifactProvenanceMaintenance`
（`api/app/infrastructure/execution/postgres_artifact_provenance.py`，通道
`artifact-provenance`）把待处理的 `artifact_production_receipts` 转成
`RecordArtifactVersionProduced` Run 命令，使版本绑定到精确的 Run 事件边界，或将其结算为不可用。
同一通道还会删除超过一小时仍未提交的上传意图对应的对象，以及已退役对象
（`artifact_upload_intents`、`artifact_retired_objects`）。

### 读取

- `GET /api/sessions/{session_id}/artifacts` 与 `GET /api/artifacts/{id}` 要求会话在当前工作区
  作用域内可见。
- `GET /api/artifacts/{id}/content` 读取某个版本（`version`，默认最新），支持 `cursor` 与
  `limit_bytes`（4–65536）分页，返回 `truncated` 与 `next_cursor`。用 `run_id`、`step_id` 或
  `at` 做历史选择时必须显式指定 `version`，且只返回在该事件边界或之前已绑定的版本。
- 存储对象丢失时，服务会尝试从匹配的会话文件或沙箱中恢复内容并重新写入。

### 分享链接

| 操作 | API |
| --- | --- |
| 创建或轮换 | `POST /api/artifacts/{id}/share` → `share_token`、`share_url`（`/share/artifact/{token}`）、`share_expires_at` |
| 撤销 | `DELETE /api/artifacts/{id}/share` |
| 公开读取 | `GET /api/share/artifact/{token}`（无需登录） |

令牌为 `secrets.token_urlsafe(24)`，有效期 168 小时；再次创建会替换令牌和过期时间。创建与撤销
在同一事务中写入 `artifact.share.create` / `artifact.share.revoke` 审计记录（只记录令牌末 4 位）。
过期或不存在的令牌返回 404（`apiErrors.artifact.shareInvalid`）。公开路由返回最新存储的版本，
不是历史回放。

### HTML 安全

服务端 `sanitize_html_for_preview` 去掉 `<script>` 元素和内联事件处理器。UI 所有 HTML 交付物
都经由 `SafeArtifactPreview`（`ui/src/components/session/safe-artifact-preview.tsx`）渲染：
按白名单重建文档，放入 `sandbox=""` 的 iframe，`referrerPolicy="no-referrer"`，CSP 为
`default-src 'none'`。会话工作台、执行详情和公开分享页（`ui/src/app/share/artifact/[token]`）
使用同一组件。

## 文件

`FileService`（`api/app/application/services/file_service.py`）承载会话和知识库使用的上传文件：
`POST /api/files`（先检查存储配额）、`GET /api/files/{id}`、`GET /api/files/{id}/download`、
`DELETE /api/files/{id}`。上传内容先落临时文件并计算哈希（`immutable_upload.py`），每个文件都有
`content_digest` 与 `object_identity`；`read_fixed` 在固定引用读取时重新校验二者。删除会留下可
重试的墓碑；存在有效保留钉时，除非强制删除，否则拒绝。

## API 参考

| 方法与路径 | 用途 |
| --- | --- |
| `GET /api/scheduled-jobs`、`POST /api/scheduled-jobs` | 列表；创建（Webhook 任务只在此时返回一次密钥）。 |
| `PATCH /api/scheduled-jobs/{id}`、`DELETE /api/scheduled-jobs/{id}` | 修改（重新校验计划与资源）；删除。 |
| `POST /api/scheduled-jobs/{id}/trigger` | 手动触发（任务须已启用）。 |
| `POST /api/scheduled-jobs/{id}/rotate-secret` | 生成新 Webhook 密钥，缺少令牌时一并生成。 |
| `GET /api/scheduled-jobs/{id}/runs` | 来自 Run 投影的触发历史。 |
| `POST /api/webhooks/{job_token}` | 签名 Webhook 触发。 |
| `GET /api/notifications`、`POST /api/notifications/{id}/read`、`GET /api/notifications/stream` | 站内信与 SSE。 |
| `POST /api/notifications/channels/validate`、`POST /api/notifications/channels/test` | 校验渠道；排队一次测试投递。 |
| `GET /api/notifications/deliveries`、`GET .../deliveries/{id}`、`POST .../deliveries/{id}/retry` | 投递状态与手动重试。 |

任务管理 UI 位于 `/automation`（`ui/src/app/automation`）。

## 配置

Operations Policy 的 `scheduler` 段（`api/app/domain/runtime_policy/operations.py`）：

| 字段 | 默认值 |
| --- | --- |
| `enabled` | `true` |
| `poll_interval_seconds` | 10 |
| `max_concurrent_jobs` | 5 |
| `leader_lease_seconds` | 30 |
| `webhook_idempotency_ttl_seconds` | 600 |

部署配置：`RECYCLE_BIN_RETENTION_DAYS`、`RECYCLE_BIN_PURGE_BATCH_SIZE`、`SMTP_HOST` 及其他
`SMTP_*`、`STORAGE_PROVIDER` 及对应的 `COS_*` 或 `MINIO_*`、`API_KEY_SECRET`（Webhook 密钥）。
见[部署](../operations/deployment.zh-CN.md)。
