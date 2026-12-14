# 安全

[English](security.md)

OpenCitadel 把模型输出、上传文件、检索到的文本、远程集成和沙箱负载都当作不可信。安全
是分层的：只有一个公网入口；认证后的主体绑定到唯一工作区；数据库声明带签名、由强制行级
安全（RLS）校验；沙箱隔离且出站受策略控制；凭据只在发送瞬间解密；再加上带签名的审计链和
可离线验证的证据包。工具级权限（风险等级、审批、Run 授权）见[治理](governance.zh-CN.md)。

## 信任边界

![信任边界](../assets/diagrams/security-trust-boundaries.png)

| 组件 | 暴露范围 |
| --- | --- |
| 反向代理（`deploy/nginx`） | 唯一的公网 HTTP/HTTPS 端口 |
| API、UI | 内网，位于代理之后 |
| 执行内核 | 内网；指标走私有抓取端口 |
| PostgreSQL、Redis、对象存储 | 仅内网 |
| 沙箱 broker | 内网；只有 API/内核持有其 bearer token |
| 沙箱 | 纯内部的沙箱网络，只与 API、内核和出站代理共享 |
| mcp-runner | 独立的内部网络，只与内核和出站代理共享 |
| Ops Collector / Actuator | 专用 ops 网络，只有 API 和内核加入，需 bearer token；Actuator 默认关闭（Compose profile `actuator`） |
| LLM、远程 MCP/A2A、公网 | 只出不进，经 SSRF 防护或出站代理 |

- API 只接收身份和命令，不执行工作流步骤；Activity 由执行内核以独立数据库角色执行。
- Agent 的 shell、文件、代码和 Chromium 都在沙箱里跑；Compose 下只有沙箱 broker 拿到
  Docker socket。
- 代理统一加 `X-Content-Type-Options: nosniff`、
  `Referrer-Policy: strict-origin-when-cross-origin`，以及含 `frame-ancestors 'none'`、
  `object-src 'none'` 的 `Content-Security-Policy`（`deploy/nginx/templates/`，HTTPS 模板
  另加 `Strict-Transport-Security`），并关闭 `server_tokens`（`deploy/nginx/nginx.conf`）。
- 无会话可访问的只有：CORS 预检、`/api/health/live`、`/api/health/ready`、
  `/api/status`、`/api/auth/*`、公开的邀请预览/注册、入站 webhook、共享产物链接、
  `/.well-known/agent-card.json`、服务 Key 路由（`/api/a2a`、`/api/service/...`），以及
  `/api/metrics`（`METRICS_TOKEN` 为空时返回 404，否则要 bearer token）
  （`api/app/interfaces/endpoints/routes.py`、`api/app/main.py`）。

## 认证

### 会话

| 项 | 行为 | 代码 |
| --- | --- | --- |
| 令牌 | HS256 JWT，issuer `opencitadel`，`typ` 为 `access`/`refresh`，`ver` = 用户 `token_version` | `api/app/infrastructure/security/jwt_service.py` |
| 有效期 | access `ACCESS_TOKEN_TTL_SECONDS`（900），refresh `REFRESH_TOKEN_TTL_SECONDS`（30 天） | `api/core/config.py` |
| 密钥轮换 | `JWT_SECRET` 签发；`JWT_PREVIOUS_SECRETS` 仍可验证 | `jwt_service.py` |
| Cookie | `access_token`、`refresh_token`（HttpOnly）和 `csrf_token`，`SameSite=Lax`；未设置 `COOKIE_DOMAIN` 且为安全 Cookie 时名字带 `__Host-` 前缀，`Secure`、`Path=/`、无 `Domain` | `api/app/infrastructure/security/cookie.py` |
| CSRF | 双提交：带认证 Cookie 的非安全方法必须带与 Cookie 相同的 `X-CSRF-Token` 头（常量时间比较）；豁免 `/api/auth/login`、`/register`、`/refresh`、`/api/a2a` | `api/app/interfaces/middleware/csrf.py` |
| 刷新 | 消费掉已存的 refresh token 再签新的一对；`ver` 与用户不一致即拒绝 | `api/app/application/services/auth_service.py` |
| 主体 | 每个请求重新读用户（必须 `active`，`ver` 必须一致）及其团队角色 | `api/app/interfaces/middleware/auth_context.py` |

`COOKIE_SECURE` 默认跟随前端 URL 的协议，生产环境必须为 true。

**密码。** 8–128 个字符，不能全是空白。`POST /api/auth/password`（需当前密码）和管理员
重置 `POST /api/admin/users/{user_id}/password` 都会递增 `token_version`、吊销全部
refresh token 并写审计（`auth.password.change` / `admin.user.password.reset`）。没有
自助的邮件找回流程。

**锁定与限流。** 登录失败按规范化后的登录输入计数（不存在的账号表现一致）：15 分钟内
失败 5 次锁 5 分钟，此后每多失败一次时长翻倍，上限 1 小时。计数在 Redis 里，Redis 不可用
时放行。限流中间件（`api/app/interfaces/middleware/rate_limit.py`）按 IP 和凭据分别计桶；
`/api/auth/*` 用 Operations 的 `traffic.auth_requests_per_minute`（10），其他接口用
`traffic.requests_per_minute`（120）。生产环境 Redis 不可用时拒绝请求。

**OAuth。** Google（OIDC）和 GitHub 只有在 client id 与 secret 都配置时才注册
（`api/app/infrastructure/security/oauth_clients.py`）。回调要求提供方已验证的邮箱
（GitHub 取 `/user/emails` 中 primary 且 verified 的地址）。已有身份直接登录；否则关联到
该已验证邮箱的现有账号；新建账号需要该邮箱的平台或团队邀请。`redirect` 只接受安全的相对
路径。

| 方法 | 路径 |
| --- | --- |
| POST | `/api/auth/register`、`/api/auth/login`、`/api/auth/refresh`、`/api/auth/logout`、`/api/auth/password` |
| GET | `/api/auth/me`、`/api/auth/oauth/providers`、`/api/auth/oauth/{provider}/login`、`/api/auth/oauth/{provider}/callback` |

### 角色

| 全局角色 | 含义 |
| --- | --- |
| `admin` | 管理用户、团队、集成、Runtime Policy、KEK 轮换 |
| `user` | 个人与团队工作区 |
| `auditor` | 全局只读：`enforce_auditor_read_only` 拒绝认证路由上所有非 GET/HEAD/OPTIONS 请求；RLS 永不允许审计员写；审计员不能审批、不能使用服务 Key |

## 团队与工作区

工作区要么是个人（`OwnerScope.personal(user_id)`），要么是团队
（`OwnerScope.team(user_id, team_id)`）；资源行带 `owner_user_id` 或 `team_id`。UI 发送
`X-Workspace-Id: <team_id>`；`get_workspace_context`
（`api/app/interfaces/auth_dependencies.py`）只有在主体在该团队有角色时才接受
（否则 `errors.workspaceAccessDenied`），不带该头则使用个人作用域。

| 团队角色 | 权限 |
| --- | --- |
| `owner` | 下列全部，外加修改成员角色、解散团队；最后一个 owner 不能退出也不能被移除 |
| `admin` | 创建邀请、移除成员、管理审批组 |
| `member` | 使用团队资源 |

邀请 7 天过期。平台邀请（`POST /api/admin/invitations`）只授予平台访问；团队邀请可以绑定
邮箱（新用户在邀请页注册即入队，已有用户邮箱必须一致），也可以不绑定（只有已有账号能
接受）。解散团队用 `transfer_to_owner`（默认，资源转到某个 owner 的个人空间）或
`cascade`，选择会写入审计。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST / GET | `/api/teams` | 创建（创建者为 owner）/ 列出我的团队 |
| GET / DELETE | `/api/teams/{team_id}` | 详情 / 解散（owner） |
| GET | `/api/teams/{team_id}/members` | |
| PATCH / DELETE | `/api/teams/{team_id}/members/{user_id}` | 改角色（owner）/ 移除 |
| POST | `/api/teams/{team_id}/leave`、`/api/teams/{team_id}/invitations` | |
| GET / POST | `/api/invitations/{token}`、`/api/invitations/{token}/register` | 公开 |
| POST | `/api/invitations/{token}/accept` | 需登录 |

管理员另有 `/api/admin/teams` 系列接口（`api/app/application/services/team_service.py`）。

## PostgreSQL 租户隔离

![租户与 RLS](../assets/diagrams/security-tenancy-rls.png)

应用层仓储按 `OwnerScope` 过滤；PostgreSQL 再用强制 RLS 执行同一规则，ORM 漏了过滤也
跨不了租户。

**签名声明。** 每个事务设置事务级变量 `app.auth_mode`、`app.user_id`、`app.team_id`、
`app.is_admin`、`app.is_auditor`、`app.request_id`、`app.system_actor`，以及对前七项做
HMAC-SHA256 得到的 `app.auth_signature`
（`api/app/infrastructure/security/db_authorization.py`）。密钥是
`DATABASE_AUTHORIZATION_SIGNING_SECRET`，未设置时回退到 `SESSION_SECRET`；生产环境若单独
配置，必须 ≥ 32 字符且与其他密钥不同。每条策略里都由 `opencitadel_authorization_valid()`
校验签名。

**数据库角色**（`deploy/helm/opencitadel/files/postgres/init-app-role.sh`，Compose 用同一
脚本）：

| 角色 | 属性 | 使用方 |
| --- | --- | --- |
| `postgres`（管理员） | superuser | 仅初始化 |
| `opencitadel_migration_runtime` | LOGIN、NOINHERIT、NOSUPERUSER、NOBYPASSRLS、schema 上有 CREATE | Alembic 迁移、RLS 矩阵 |
| `opencitadel_app` | LOGIN、INHERIT，属于 `opencitadel_execution_api` | API |
| `opencitadel_execution_kernel_runtime` | LOGIN、INHERIT，属于 `opencitadel_execution_kernel` | 执行内核 |

三个运行时角色名都可配置（`POSTGRES_MIGRATION_USER`、`POSTGRES_USER`、
`POSTGRES_KERNEL_USER`）；初始化脚本拒绝重名或重复密码。

**策略矩阵**（`api/app/infrastructure/security/tenant_rls.py` 的
`apply_row_level_security`）。每张表都 `ENABLE` + `FORCE ROW LEVEL SECURITY` 并建四条
策略；所有谓词都包成 `opencitadel_authorization_valid() AND …`，审计员处处可读、永远满足
不了写谓词。

| 类别 | 表（举例） | 谓词 |
| --- | --- | --- |
| 私有根表 | `sessions`、`memory_entries`、`knowledge_bases`、`files`、`scheduled_jobs`、`patrol_packs`、`integration_secrets` | system/admin，或 `app.team_id` 的团队行，或 `app.user_id` 的个人行 |
| 可见性根表 | `inference_models`、`inference_endpoints`、`skills`、`mcp_servers`、`a2a_servers` | 同上；`visibility='global'` 可读，只有管理员能写 |
| 团队根表 | `approver_groups` | 当前团队的行；写入限 system/admin |
| 子表 | `artifacts`、`knowledge_chunks`、`patrol_runs`、`service_api_key_scopes` 等 | 对父行做 `EXISTS` |
| 执行根表 | `execution_events`、`execution_outbox`、`execution_activity_tasks`、`execution_approval_projection`、`execution_delegated_grants` 等 | 所有者谓词，且若带 run grant 信封则信封必须有效 |
| 执行视图 | `execution_view_*`、`artifact_version_provenance`、`execution_usage_facts` | 所有者谓词 |
| 策略控制面 | 策略修订、Cedar 修订、`runtime_policy_heads`、`execution_recovery_requests` | system/admin |
| 本人数据 | `service_api_keys`、`oauth_identities`、`refresh_tokens`、`notifications`、`user_quotas` | 所有者列 = `app.user_id`，或 system/admin |
| 偏好 | `inference_bindings` | `global` 可读；`user`/`team` 行限所有者或当前团队 |
| 身份 | `users`、`team_members`（仅本人）；`teams`、`team_quotas`、团队 `invitations`（该团队成员） | 读取如前；写入限 system/admin（团队邀请：团队成员） |
| 审计 | `audit_logs` | 写入 system/admin；读取 admin/auditor |

`audit_logs`、`execution_events`、`execution_stream_owners` 和策略修订表另有不可变触发器
（`opencitadel_reject_audit_log_mutation`、`opencitadel_reject_execution_event_mutation`、
`opencitadel_reject_runtime_policy_revision_mutation`），无论什么角色都拒绝 `UPDATE` 和
`DELETE`。

### Run grant 信封

发送路径上，内核额外绑定 `app.run_id`、`app.grant_digest`、`app.run_grant_envelope` 和
`app.run_grant_signature`（HMAC，域前缀 `opencitadel:p4:run-grant:v1:`，并与事务的
`app.auth_signature` 绑定）。`opencitadel_run_grant_valid()` 先验 MAC，再确认授权是当前
的、未撤销、未过期，且请求人仍是活跃用户、仍在 Run 所属团队。执行根表的写策略会拒绝
“带了信封但信封无效”的事务；不带信封的非发送写入方仍按普通所有者谓词处理。信封把事务
绑定到某个 Run 的授权，而不是逐行校验；只有 run-grant 模块能设置它。与进行中发送冲突的
写入（撤销、移出或删除团队、删除用户）最多等 5 秒，之后以 409 失败
（`api/app/infrastructure/security/run_grant_authorization.py`）。

## 服务 API Key 与 A2A

服务 Key（`api/app/domain/models/service_api_key.py`）形如 `sk-…`，只显示一次，库里只存
SHA-256 哈希和 12 字符前缀，可吊销、可轮换。

| 范围 | 授予 |
| --- | --- |
| `a2a:invoke` | 发起 A2A 任务，继续/取消本 Key 发起的任务 |
| `runs:read` | 读取工作区内任意任务；与 `a2a:invoke` 一起可继续别的任务 |
| `approvals:decide` | 审批 T0/T1（必须显式声明，见[治理](governance.zh-CN.md#谁能审批approver_eligibilitypy)） |
| `kb:read:{id}` | 创建时可声明；目前没有路由使用它 |

新 Key 至少声明一个范围，可绑定到创建者所在的某个团队。范围出现前签发的 Key 标为
`legacy_full`（保留旧的完整行为，UI 有提示，没有审批权）。`require_service_api_key` 拒绝
已吊销或未知的 Key、不活跃的所有者和审计员所有的 Key；团队 Key 只能在绑定团队、且所有者
仍是成员时使用，未绑定的 Key 只能在所有者个人空间使用（`SERVICE_KEY_TEAM_MISMATCH`）。

| 方法 | 路径 |
| --- | --- |
| GET / POST | `/api/service-keys` |
| POST | `/api/service-keys/{key_id}/rotate` |
| DELETE | `/api/service-keys/{key_id}` |

**入站 A2A。** `POST /api/a2a`（JSON-RPC，头 `X-Api-Key`）支持 `message/send`、
`message/stream`（SSE）、`tasks/get`、`tasks/cancel`
（`api/app/interfaces/endpoints/a2a_routes.py`）；`/.well-known/agent-card.json` 公开。
任务就是 A2A 会话，以 Key 所有者身份、在 Key 的工作区里走正常的 Agent 执行。取消不是本
Key 发起的任务需要 `legacy_full` Key（`SERVICE_KEY_TASK_NOT_STARTED`）。

**出站 MCP/A2A。** MCP 与 A2A server 是按所有者作用域的数据行
（`/api/integrations/mcp-servers`、`/api/integrations/a2a-servers`）。全局记录和工具策略
仅管理员可配；stdio MCP 会启动进程，所以仅管理员可配。全局 Skill 只能引用全局集成。

## 凭据与密钥

**集成凭据。** MCP 的 `url`/`headers`/`env` 值存在 `integration_secrets`，用
`SECRETS_KEK` 做 Fernet 加密（`api/app/infrastructure/security/kek_cipher.py`）；记录里只
保留 `secret://<uuid>` 引用，读接口显示 `secret://****`，回传掩码表示保留原值。每个 KEK id
都存有一个 key check value（对固定标签做 HMAC，表 `integration_secret_keks`），同一 id
配错密钥会直接拒绝。

**CredentialProxy。** 只有 `api/app/application/services/credential_proxy.py`（以及
mcp-runner 启动）能解析引用；`api/pyproject.toml` 里的 import-linter 契约禁止其他模块
引用解析器。明文只存在于交给传输层的值里。工具参数、模型的工具调用参数和 MCP 发送都会扫描
凭据模式（`api/app/domain/services/tools/credential_patterns.py`），命中即在发送前以
`CREDENTIAL_LEAK_BLOCKED` 拒绝。工具结果进入模型上下文前也会脱敏（`safety.secret_scan`）。

**KEK 轮换。** 先在所有 API 和内核进程上配置新的 `SECRETS_KEK`/`SECRETS_KEK_ID`，把旧的
放进 `SECRETS_PREVIOUS_KEKS`，然后：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/admin/secrets/kek` | 各旧 kek id 下还剩多少行 |
| POST | `/api/admin/secrets/kek/rotate` | `confirm_kek_id` 必须等于本副本的 `SECRETS_KEK_ID`；全集群 advisory lock（409 `KEK_ROTATION_IN_PROGRESS`）；分批、可续跑（每次 `max_rows`，重复调用直到 `complete`）；重加密集成凭据和已存的证据签名私钥；审计动作 `admin.kek_rotation` |

用量清零后再删旧 KEK。

**其他部署密钥**（`api/core/config.py`）：

| 配置 | 用途 |
| --- | --- |
| `API_KEY_SECRET`、`API_KEY_SECRET_ID`、`API_KEY_PREVIOUS_SECRETS` | 推理端点凭据，格式 `v2.<key-id>.<fernet>` |
| `JWT_SECRET`、`JWT_PREVIOUS_SECRETS` | 会话令牌 |
| `SESSION_SECRET`、`DATABASE_AUTHORIZATION_SIGNING_SECRET` | Starlette 会话 Cookie；数据库声明 HMAC |
| `AUDIT_SIGNING_KEY`、`AUDIT_SIGNING_KEY_ID`、`AUDIT_PREVIOUS_SIGNING_KEYS` | 审计链 HMAC 和证据包兼容签名 |
| `SECRETS_KEK`、`SECRETS_KEK_ID`、`SECRETS_PREVIOUS_KEKS` | 集成凭据、证据签名私钥的静态加密 |
| `SANDBOX_TOKEN_SEED` | 每个沙箱的令牌 `HMAC-SHA256(seed, sandbox_id)` |
| `SANDBOX_BROKER_TOKEN`、`OPS_COLLECTOR_TOKEN` | broker 与 Ops MCP 的 bearer token |
| `EVIDENCE_SIGNING_PRIVATE_KEY_B64`、`EVIDENCE_SIGNING_KEY_ID` | 可选，预置 Ed25519 私钥（仅 API） |

生产环境启动时会拒绝占位值；要求 `API_KEY_SECRET`、`AUDIT_SIGNING_KEY`、`JWT_SECRET`、
`SESSION_SECRET` 各 ≥ 32 字符且互不相同，`API_KEY_SECRET_ID`、`AUDIT_SIGNING_KEY_ID`、
`SECRETS_KEK_ID` 必须设置，`SECRETS_KEK` 必须配置且与上述密钥不同；还要求 ≥ 32 字符的
`SANDBOX_TOKEN_SEED`（配置了 broker URL 时 `SANDBOX_BROKER_TOKEN` 同样要求）、≥ 16 字符的
PostgreSQL 与 Redis 密码、`STORAGE_PROVIDER=minio` 时不用默认 MinIO 凭据，以及
`COOKIE_SECURE=true`。密钥在 API 响应中掩码，绝不进入
日志、指标标签、公开事件、Runtime Policy 修订或证据包。

## 出站

**API 与内核的出站 HTTP**（`api/app/domain/utils/outbound_url.py`、
`api/app/infrastructure/security/outbound_http.py`）校验协议、主机、端口
（`OUTBOUND_ALLOWED_PORTS`，默认 `80,443,8080,8443,8090,8091,11434`）以及每个解析出的
地址。私网、链路本地、元数据和 NAT64/地址转换段一律拒绝，除非精确主机在
`OUTBOUND_PRIVATE_HOST_ALLOWLIST` 里。DNS 异步解析并在连接上固定，重定向会重新校验。

**沙箱出站**只能走 Squid 代理（`deploy/squid/squid.conf`）。基础配置先拒绝非安全端口、
SSL 端口以外的 CONNECT、本地与元数据域名以及私网/元数据地址段（按解析结果判断，DNS
rebinding 也会被拒），然后 include 已发布的模式文件：API 把它写到
`/etc/squid/opencitadel.d`，代理入口脚本（`deploy/squid/entrypoint.sh`）校验后安装成实际
被 include 的副本。剩下的由 Operations 的 `egress_proxy.mode` 决定：

- `denylist`（默认）：其余目的地放行。
- `allowlist`：只放行 `source_access.url_allowlist` 中的主机及其子域；列表为空即禁止一切
  出站。

`EgressPolicyPublisher`（`api/app/application/services/egress_policy_publisher.py`）用
校验过的 LDH 主机名渲染 include（`api/app/infrastructure/egress/squid_config.py`），原子
写入共享卷（Compose）或 ConfigMap（Kubernetes）。它不会覆盖由更新的策略 head 渲染出的
内容；代理只在文件变化且能解析时才重新加载。该模式是部署级的，不按工作区区分。Kubernetes
上 NetworkPolicy 把沙箱出站限制为只能到代理。

## 沙箱隔离

Docker 沙箱（`api/app/infrastructure/external/sandbox/sandbox_container_policy.py`）以
`1000:1000` 运行，根文件系统只读，`cap_drop: ALL`，`no-new-privileges`，`/tmp` 与 `/run`
为 `noexec` tmpfs，内存、CPU、PID、TTL 限额来自当前 Operations 修订（每次创建请求都带修订
id，容器也打上该标签）。Kubernetes Pod 使用 `RuntimeDefault` seccomp，可选
`sandbox.runtime_class_name`（gVisor、Kata）；RuntimeClass 不存在时创建失败，不会回退。
`SANDBOX_RUNTIME` 选择 Docker 运行时（`runsc`、`sysbox-runc`）。`sandbox.chromium_sandbox`
决定 Chromium 自身沙箱：`auto`（默认）只在 `sandbox.runtime_class_user_namespaces` 为 true
时去掉 `--no-sandbox`，`enabled` 从不加，`disabled` 总是加。

数据面 bearer token 为 `HMAC-SHA256(SANDBOX_TOKEN_SEED, sandbox_id)`（`token.py`）：任何
API/内核副本都能算出同一个值，种子从不进入沙箱，沙箱侧常量时间比较。stdio MCP server
跑在每个集成独立的 `mcp-runner` 容器或 Pod 里（uid 10001、只读根、出站走代理）；
`MCP_STDIO_IN_PROCESS=true` 仅限开发。见 [Agent 能力](agent-capabilities.zh-CN.md) 和
`sandbox/README.md`。

## 审计链、证据与合规

**审计链**（`api/app/domain/services/audit_chain.py`）。每行 `audit_logs` 存 `chain_seq`、
`prev_hash` 和 `entry_hash` = 对规范化条目和前一哈希做 HMAC-SHA256（`AUDIT_SIGNING_KEY`
密钥环）。链按分片组织：`team:<id>`、`user:<id>` 或 `system`，各自从创世哈希开始，在各自
的 `pg_advisory_xact_lock` 下追加，租户之间不会抢同一把锁。校验逐分片进行，第一条断裂的
行报告为 `first_broken_seq`。

**证据包**（`api/app/application/services/evidence_service.py`）是确定性的 ZIP（成员时间
戳固定为 1980-01-01，JSON 规范化），由服务端代码生成、不经过 LLM：含列出所有成员 sha256 的
`manifest.json`、治理档案、脱敏的审计材料、`execution/`（每个 Run 的事件结构、每个
invocation 的契约/等级/策略/审批/预览摘要、模型调用用量）、授权时的产物元数据/内容，以及
渲染器可用时的 PDF 摘要。`include_content=true` 会附上经过清洗和密钥扫描的正文，总量不超过
`EVIDENCE_MAX_CONTENT_BYTES`（默认 1 MiB，最大 64 MiB）。

签名：`signatures.json` 里有 Ed25519 签名（密钥环 `evidence_signing_keys`；私钥用
`SECRETS_KEK` 加密存储，或通过 `EVIDENCE_SIGNING_*` 预置；只有 API 持有）和兼容用 HMAC
（`chain-signature.txt`）。`anchor=true` 且 `EVIDENCE_ANCHOR=rfc3161` 或
`transparency_log`（`EVIDENCE_ANCHOR_URL`）时，对 `sha256(manifest.json)` 取回执，存到
`anchor/receipt.bin` 和 `anchor/receipt.json`；锚定失败则 manifest 标记
`anchor_unavailable`，导出照常完成。`scripts/verify_evidence_package.py` 用
`GET /api/compliance/signing-keys` 的公钥离线验证（退出码 0 通过、1 失败、2 用法错误、
3 未完全可信）。签名有效只说明字节没被改过，不代表链校验通过；链校验结果写在 manifest 里。

**合规报告。** `GET /api/admin/compliance/report` 把 `djbh2.0`（等保 2.0）和 `iso27001`
（ISO/IEC 27001:2022）的控制项映射到评估器
（`api/app/domain/services/compliance/control_mapping.py`）；过滤参数 `framework`、
`start`、`end`；`format=json|md|pdf`（PDF 不可用返回 501
`apiErrors.compliance.pdfUnavailable`）。

| 方法 | 路径 | 权限 |
| --- | --- | --- |
| GET | `/api/admin/audit`、`/api/admin/audit/logs/{log_id}`、`/api/admin/audit/summary`、`/api/admin/audit/export` | admin / auditor |
| GET | `/api/admin/audit/verify-chain`、`/api/admin/audit/verify-chain/sessions/{session_id}` | admin / auditor |
| GET | `/api/admin/evidence/sessions`、`/api/admin/evidence/sessions/{session_id}/package` | admin / auditor；每次导出尝试都先以 `evidence.package.export` 记审计再返回字节 |
| GET | `/api/admin/governance/overview`、`/api/admin/governance/sessions/{session_id}/profile` | admin / auditor |
| GET | `/api/admin/compliance/report` | admin / auditor |
| GET | `/api/compliance/signing-keys` | 已登录 |

## 运维要点

- 生产环境需要 NetworkPolicy、Redis 认证、安全 Cookie、收窄的 `TRUSTED_PROXY_CIDRS`
  （与 Pod/沙箱网段重叠的大网段会被拒绝，否则沙箱可以伪造 `X-Forwarded-For`），以及每个
  角色独立的数据库凭据。
- 恢复数据库时不要重新生成密钥；轮换用旧密钥环（`JWT_PREVIOUS_SECRETS`、
  `API_KEY_PREVIOUS_SECRETS`、`AUDIT_PREVIOUS_SIGNING_KEYS`、`SECRETS_PREVIOUS_KEKS`）。
- 跑 stdio 集成的集群要开启 etcd 静态加密：每个 runner 的 Secret 里是解析后的凭据。
- 归档 `GET /api/compliance/signing-keys` 的输出，它是离线验证证据包的信任锚。
- 任何哈希、RLS、签名或解密错误都会失败即拒绝；要排查原因，不要绕过。

相关：[治理](governance.zh-CN.md)、[执行内核](execution-kernel.zh-CN.md)、
[部署](../operations/deployment.zh-CN.md)、[可观测性](../operations/observability.zh-CN.md)。
