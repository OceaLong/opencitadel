# 安全模型

[English](security-model.md)

OpenCitadel 将模型输出、上传内容、检索文本、远程 Integration 与 Sandbox Workload 全部视为
不可信。安全由强类型 Command Admission、能力收窄、持久审批、数据库隔离、沙箱边界和可验证
证据共同执行。

## 信任边界

![security boundaries](../assets/diagrams/security-boundaries.png)

- 只有 Reverse Proxy 对公网开放。API、Kernel Metrics、PostgreSQL、Redis、对象存储、
  Broker、Sandbox、Collector 与 Actuator 均在内网。
- API 接收身份与 Command，但不执行工作流步骤。
- 执行内核使用独立数据库角色调用 Provider。
- Agent 代码、Shell、文件与 Chromium 在沙箱隔离内执行。
- Compose 中只有 Broker 能访问 Docker Socket。

## 身份、授权与租户隔离

Session JWT 与 Service API Key 解析为 `Principal`。Workspace 选择形成不可变
`AuthorizationContext` 与 `OwnerScope`。个人与团队资源是互斥 Scope。应用仓储按 Scope
过滤，事务级 PostgreSQL Setting 通过 FORCE RLS 提供第二道边界。

运行时数据库用户不是 Superuser，不能 Bypass RLS。Owner Scope 表同时启用
`ENABLE ROW LEVEL SECURITY` 与 `FORCE ROW LEVEL SECURITY`；覆盖
`inference_bindings`、执行表和产品资源表。FORCE RLS 现在还覆盖身份、租户与审计表，
即使应用角色绕过 ORM 过滤也无法跨租户读取：`users`、`teams`、`team_members`、
`invitations`、`oauth_identities`、`refresh_tokens` 与 `audit_logs`。身份所属行
（`refresh_tokens`、`oauth_identities`）只对其 `owner_user_id` 可见；`users`/`teams`
要求调用方为该行或已接受的成员。`audit_logs` 仅对 system/admin/auditor 上下文授予
`SELECT`，且不允许 `UPDATE`/`DELETE`，因此追加式约束由数据库本身而非仅应用代码强制。
Migration Role 负责 Schema；API 与执行内核只有所需 DML。Owner Scope 执行行创建时冻结
Personal/Team 所有权。Event Store 还会把每次 Append Context 与现有 Stream 比较，即使系统
授权的内核工作 Scope 不匹配也会拒绝。

Run 授权（P4-05）在该元组旁增加一个独立签名的声明：内核在发送路径上绑定
`app.run_grant_envelope` / `app.run_grant_signature`（HMAC 域 `opencitadel:p4:run-grant:v1:`，绑定该事务的
`app.auth_signature`、`app.run_id` 与 `app.grant_digest`），并在物理发送返回前以 `FOR SHARE` 持有授权行、
以 `FOR KEY SHARE` 持有请求者的 `users` 与 `team_members` 行，因此撤销、移出团队、删除团队或删除用户要么在
发送检查前提交，要么等待发送结束（重置密码、修改成员角色等非键更新不受阻；经整行锁保存用户记录会等待该用户
在途的发送，管理员删除用户在任何策略下都先锁用户行）。请求者状态每次发送检查读取一次，因此其他路径在发送
中途提交的状态变化拦下的是下一次发送，而非在途这次。这些写者最多等待 5 秒，之后以 409 失败：重叠的发送可能
推迟某用户的撤销（重试即可），而停止或取消 Run 总能进行。信封把事务绑定到一个 Run 的授权，而不是把每条写入
行绑定到该 Run。执行根表写策略拒绝信封存在但无效的事务（伪造、改绑、过期、授权已撤销，或请求者已不活跃、已
不在 Run 所属团队——因此停用请求者也会停止其定时与评测 Run 的发送）。空信封对合法的非发送写者（API、准入、
投影器、对账器、维护任务）保持普通 Owner 谓词；由于持有应用连接的任何代码都能清空它，信封是防应用缺陷的完整
性检查，而非针对被攻破应用角色的边界，且只有 run-grant 模块可以设置它（由测试强制）。

授权子句只在执行根表上。其他执行表按设计不带 run-grant 子句：`execution_scope_head`、
`execution_poisoned_runs`、`execution_poisoned_scopes`、`execution_recovery_requests` 与
`execution_policy_revisions` 存放调度、恢复与策略状态，物理发送路径从不写入；发送的保护来自跨预检与发送
持有授权行与请求者行，而非这些表的谓词。

`AUDITOR` 全局角色只读。Admin 可管理全局资源，但全局权限不会让 Personal/Team Event Stream 失去 Owner。

认证 Cookie 在未配置 Cookie `Domain` 时使用 `__Host-` 前缀（Secure、`Path=/`、无
`Domain`），子域无法设置或覆盖。OAuth 登录只接受 Provider 已验证的主邮箱，且不会把已验证
Provider 身份静默关联到已存在的密码账号。认证端点拥有独立于通用限流的 Rate-Limit Bucket，
连续失败会锁定账号一段冷却期；生产环境限流 Fail Closed。

## 执行完整性

每个已接受 Command 都有唯一 ID 与持久结果。每个执行 Event 都有单调 Stream Version、
Previous Hash 与 Current Hash。回放验证完整 Hash Chain，或验证 Snapshot 后再验证 Tail。
无效 Snapshot 会被删除并重新回放；Event Tamper 会停止执行。

Provider 调用前，Activity Request 先持久化 Input Reference/Digest、Policy、Timeout、
Claim Generation 与 call-start。过期 Claim Generation 不能报告完成。非幂等外部写若调用后
结果不确定，会进入显式 Unknown-Outcome 处理，不自动重复。

正式投影可重建，不能追加事实。SSE 读取脱敏公开投影；私有输入、Provider 原始 Body、Secret
与内部 Event Metadata 不进入浏览器 Stream。

执行分析、比较 Capture 与导出不会把历史访问权变成永久能力。数据库权限检查通过短期签名
操作绑定实际 Principal 与事务 Scope，在读取和 Worker I/O 边界重新验证当前成员身份与资源
访问权。捕获的来源 Revision 保持固定，权限撤销则关闭失败。评测表与已捕获分析/导出事实
同样使用 FORCE RLS。未知模型调用效果在 Sandbox 清理或 Admission 关闭后仍保留预算 Hold；
清理不能断言 Provider 结果。

## 工具与审批 Policy

工具暴露取以下条件交集：

1. 平台注册能力；
2. 认证角色与 OwnerScope；
3. Run Mode 与 Operator Domain；
4. 已选 Skill Allowlist 与 Integration Reference；
5. `ToolExecutionPolicy` 的 Effect、Idempotency、Approval Mode。

外部调用 Intent 与 Policy Snapshot 先持久化再判断。需要审批的调用创建持久 Approval Batch
并等待。审批只通过专用 Endpoint 与 Command；Prompt、聊天消息与模型输出不能批准 Invocation。
一次批准只授权冻结的 Invocation 集合与参数。

Ops Collector 只暴露固定注册读取。Ops Actuator 只提供闭合集合、Namespace/Workload Scope
变更，并使用独立 RBAC 与 NetworkPolicy。两个 MCP Server 的 streamable-http 端点都要求
Bearer Token（`OPS_COLLECTOR_TOKEN` / `OPS_ACTUATOR_TOKEN`）；缺少强 Token 时拒绝启动，
调用方未携带 `Authorization: Bearer <token>` 一律拒绝，连只读侦察也被拦截。其 Kubernetes
RBAC 是按允许 Namespace 渲染的 Namespaced `Role`/`RoleBinding`，而非集群级 `ClusterRole`。
模型不能构造任意 Kubernetes Request。

## 沙箱与出站访问

Docker/Kubernetes 沙箱在支持时使用 Non-Root、Drop Capability、资源/PID 上限、受控可写 Mount
与策略化 Egress。Attachment 与固定资源版本在 Mount 前完成 Admission。Path 规范化后不能逃逸
Session Workspace。

沙箱数据面 Bearer Token 无状态派生为 `HMAC(SANDBOX_TOKEN_SEED, sandbox_id)`。API 与执行
内核用同一部署级 Seed 计算相同值，任何副本重新附着到运行中的沙箱都无需共享 Token 状态；
Seed 本身绝不注入不可信沙箱容器。沙箱侧以恒定时间比较 Token，缺 Seed 时拒绝启动。Egress
被限制到 Squid 正向代理（Compose 服务与 Helm `egress-proxy` Deployment）：先拒绝私网/元数据目的地
与不安全端口（解析到这些地址段的域名同样拒绝），其余由部署全局 Operations Policy `egress_proxy.mode`
决定：`denylist`（默认）放行其他目的地；`allowlist` 只放行 `source_access.url_allowlist` 中的域名及其
子域。API 把该模式渲染为严格校验的 Squid include（仅 LDH 主机名、punycode、拒绝 IP 字面量、原子写），
经 Compose 共享卷或 ConfigMap 交给代理，代理仅在新配置可解析时 reconfigure。允许清单是部署全局而非按
工作区。Kubernetes NetworkPolicy 只允许沙箱出站到该代理。

更强隔离按需开启（第四阶段）：Docker 驱动可用其他运行时运行沙箱（`SANDBOX_RUNTIME`，如 `runsc`），
Kubernetes 驱动按 Operations Policy 设置 Pod `runtimeClassName`（`sandbox.runtime_class_name`，如 gVisor
或 Kata）；集群缺少该 RuntimeClass 时创建沙箱失败并给出诊断，不会回退到 runc。Chromium 在 runc 下保留
`--no-sandbox`；`sandbox.chromium_sandbox=auto` 只在运维声明运行时提供用户命名空间时去掉该标志
（`sandbox_chromium_sandbox_fallback_total` 统计回退）。stdio MCP 服务不再在执行内核内运行：每个集成有独立的
`mcp-runner` 容器或 Pod（非 root、只读根文件系统、无 shell、出站只经沙箱代理），内核经认证 HTTP 连接；进程内
启动只是开发开关（`MCP_STDIO_IN_PROCESS`）。在 Kubernetes 上，解析后的 stdio 凭据与 runner bearer token 经
每个 runner 独立的 Secret 传入（属主为 runner Pod，随其删除）；除非配置了静态加密，Kubernetes 把 Secret 以明文
存于 etcd，因此运行 stdio 集成的集群应开启静态加密。Docker 下这些值只存在于 runner 容器的环境变量中。

出站 HTTP 校验 Scheme、Hostname、DNS/IP、Private Network 与 Port；DNS 解析使用异步
`getaddrinfo`，不阻塞事件循环，Private Network 守卫还会拦截 NAT64 映射段
（`64:ff9b::/96`），防止用 IPv6 地址夹带私网 IPv4 目标。Private Host 必须精确 Allowlist；
Redirect 重新校验。MCP/A2A Server 是 Owner Scope 资源，Skill 只能引用可访问且 Enabled 的
Server。

## Secret

- 部署 Secret 存在环境变量/Secret Manager，不进入 Runtime Policy Revision 或 UI Event Payload。
- 推理 Endpoint 凭据使用 `API_KEY_SECRET` 加密为版本化 `v2.<key-id>...` 信封。
- 集成凭据（MCP url/headers/env）存于 `integration_secrets`，以 `SECRETS_KEK`（≥32 字节随机数，启动时
  校验强度）加密，记录只保留 `secret://` 引用；每个 KEK id 存有 key check value，已知 id 下的错误密钥在
  启动、写入与轮换时失败关闭。只有执行内核的 CredentialProxy（以及 mcp-runner 启动）在发送时解析明文；
  参数命中凭据模式的发送以 `CREDENTIAL_LEAK_BLOCKED` 拒绝。
- 证据包 Ed25519 签名私钥以 `SECRETS_KEK` 加密入库或经仅 API 可见的 `EVIDENCE_SIGNING_*` 预置，只有 API
  进程持有；内核与其他进程不构建签名密钥环。
- `API_KEY_PREVIOUS_SECRETS` 支持版本化信封的计划轮换。
- Audit Signature 使用独立的 `AUDIT_SIGNING_KEY` Active/Previous Signing-Key Ring。
- Session JWT 使用 `JWT_SECRET` 签名；`JWT_PREVIOUS_SECRETS` 在轮换窗口内保留已退役
  密钥用于验证，不使在途 Token 失效。
- 数据库授权 HMAC（RLS 策略校验的 `app.auth_signature` GUC）可通过
  `DATABASE_AUTHORIZATION_SIGNING_SECRET` 与 Starlette Session Cookie 信任域拆分；未设置
  时回退 `SESSION_SECRET`（现有部署不变），独立配置时必须强且互不相同。
- API Response 屏蔽存量 Secret；Blank/Masked Update 不会误覆盖凭据。
- Log、Metric、Audit Metadata、Public Event 与 Evidence Package 均脱敏凭据。
- 工具结果进入模型上下文前做秘密扫描脱敏（`safety.secret_scan`，正式结果不变），并以不可信横幅包裹；
  Metric 标签只含类别（surface/kind/tier），从不含标识符或匹配到的文本。

## 审计与证据

Audit Row 形成签名 Hash Chain。Chain 按租户（Team/Owner Scope）分片：每个分片在各自的
Advisory Lock 与序列下推进，不同租户的并发写者不会在单个全局锁上串行化，也不会交织进同一条
链。合规验证独立遍历每个分片。治理投影报告 Run 状态、Approval Request/Decision、Activity
Failure、Policy Denial、Resource Binding 与 Chain Verification。Evidence Package 包含脱敏、
有 Manifest 与 Digest 的文件。运行时角色只能追加 Audit 与执行 Event；`audit_logs`、
`execution_events` 与类型化 Policy Revision 表的 `UPDATE`/`DELETE` 由数据库不可变触发器拒绝，
而不仅靠角色授权。

## 网络暴露

| Surface                         | 所需暴露                         |
| ------------------------------- | -------------------------------- |
| Reverse Proxy                   | 公网 HTTP/HTTPS                  |
| API/UI                          | Proxy 后内网                     |
| PostgreSQL/Redis/Object Storage | 仅内网                           |
| Execution-Kernel Metrics        | 仅内网抓取                       |
| Sandbox Broker/Sandbox          | 仅 API/Kernel 私网               |
| Ops Collector/Actuator          | 仅 API/Kernel；Actuator 默认关闭 |
| 远程 LLM/MCP/A2A                | 显式 Outbound Policy 与 TLS      |

Reverse Proxy 在每个响应上设置加固响应头（HTTPS 上 `Strict-Transport-Security`、
`X-Content-Type-Options: nosniff`、`Referrer-Policy: strict-origin-when-cross-origin`，
以及带 `frame-ancestors 'none'` 与 `object-src 'none'` 的 `Content-Security-Policy`），并以
`server_tokens off` 运行。分享 Artifact HTML 重建为静态 `srcDoc` 文档，位于空权限 Sandbox
iframe 的 Opaque Origin 中，并使用自身的 `default-src 'none'` CSP。

生产必须启用 NetworkPolicy、强 Redis 认证、Secure Cookie、精确 Trusted Proxy CIDR 与独立
数据库凭据。生产环境 `TRUSTED_PROXY_CIDRS` 在启动时校验，拒绝与沙箱/Pod 网络重叠的宽私网
段——信任它们会让被攻陷的沙箱伪造 `X-Forwarded-For`。Hash、RLS、OwnerScope、Signature 或
Secret 解密错误一律关闭失败。

认证中间件只允许受控 CORS 预检 `OPTIONS`、生命周期探针 `/api/health/live` 与
`/api/health/ready`，以及依赖诊断 `/api/status` 无用户会话访问。
`METRICS_TOKEN` 为空时 `/api/metrics` 关闭，配置后必须携带对应 Bearer Token；执行内核
Metrics 只使用内网抓取端口。
