# MCP、A2A 与 Service Key

[English](integrations-a2a-service-keys.md)

Integration 是 Owner Scope 资源。Activity 执行时，系统在 Run 冻结 OwnerScope 与已选 Skill
Reference 下解析它们。

## 出站 MCP 与 A2A

MCP Record 定义 Transport、Endpoint/Command、Header/Env、Enabled、Tool Policy、Visibility、
Owner/Team。A2A Record 定义 Endpoint、Enabled、Tool Policy、Visibility、Owner/Team。HTTP
Destination 通过 Outbound SSRF Validation。Stdio MCP 会在执行内核信任边界启动本地进程，
因此配置（包括更新）仅限 Admin。

Agent Tool Catalog 只解析 Enabled、可访问 Record；带 Server Ref 的 Skill 进一步收窄。
Model 看到工具前先按 Mode/Policy Filter，Invocation 前再次 Resolve/Check。缺失或歧义 Tool Name
关闭失败。

MCP URL、Header 与 Environment Dictionary 中的 Secret 存于 `integration_secrets`，以 `SECRETS_KEK`
加密；Integration Record 只保留 `secret://` 引用（第四阶段迁移已把原 Fernet 值搬入）。Dictionary
Update 替换本次提交的 Dictionary；省略的 Key 会移除，已提交的 Masked/Blank Value
保留相应旧值。Response 做 Mask。客户端只能回传 Mask 或该 Record 已持有的引用；真实新值在同一事务内
经 Secret Service 写入。

## 入站 A2A

入站 `/api/a2a` 使用 `X-Api-Key` 中的 Service API Key，在 Key Owner 的 Personal Authority
下提交正常 Agent Execution。JSON-RPC Method 为 `message/send`、`message/stream`、
`tasks/get`、`tasks/cancel`；`/.well-known/agent-card.json` 公开可读。
Service Key 只显示一次、Hash 存储、可撤销且有 Audit。Auditor Owner 的 Key 不能调用 A2A。
Service Key 不隐式选择 Team；Team Scope 交互 API 使用 Session Auth 与 `X-Workspace-Id`。

Remote Agent Call 是非确定 Activity。Request Identity、Timeout/Call-start、Result Reference 与
Failure 都持久化。Circuit/Open State 可阻止 Provider Call，但不能决定 Run Terminal State。

## 凭据、Scope 与 stdio 隔离（第四阶段）

- **CredentialProxy。** 只有执行内核的 CredentialProxy 在 MCP 连接建立或请求发送的那一刻解析
  `secret://` 引用（import-linter 契约禁止其他模块接触解析器）。明文从不写回 Record、运行时快照、事件、
  日志、manifest 或沙箱文件系统。首次解析前，内核用存储的 key check value 校验每个已配置的 KEK；已知 id
  下的错误密钥失败关闭。
- **外泄拦截。** 工具参数、模型工具调用参数、修复参数以及每次 MCP 发送（`MCPClientManager.invoke`）
  都做凭据模式扫描（AWS 密钥、PEM 私钥、bearer/GitHub/Slack/OpenAI 类 token、URL 密码、`secret://`
  字面量等）。命中即在发送前以 `CREDENTIAL_LEAK_BLOCKED` 拒绝并累加
  `credential_leak_blocked_total{surface,kind}`；Activity 输出与进度在写入前脱敏。审批卡只列集成名与
  scope（`credential_scopes`），从不含值。
- **Service Key Scope。** 密钥带显式 scope：`a2a:invoke`、`runs:read`、`approvals:decide`、`kb:read:{id}`，
  可绑定一个团队（`team_id`）。第四阶段之前创建的密钥标记为 `legacy_full`，保持原有完整行为，UI 中有标识。
  绑定团队的密钥在团队外被拒。`a2a:invoke` 下的 `tasks/get`、`tasks/cancel` 与续接任务只限本密钥发起的
  任务。审计员不能创建密钥。`approvals:decide` 允许密钥以 `service_key:<id>` 身份、按其所有者的资格决定本工作区的
  T0/T1 审批；T2/T3 与法定人数审批返回 `APPROVER_NOT_ELIGIBLE` 并带类型化 `reason`（详见治理平面文档）。
- **stdio MCP 运行在 mcp-runner。** 默认每个 stdio MCP 集成运行在独立加固的 `mcp-runner` 容器（Docker，
  经 sandbox broker）或 Pod（Kubernetes）中：uid 10001、只读根文件系统、无 shell、bearer 保护的
  streamable HTTP；内核经 HTTP 连接，从不创建子进程。凭据只存在于 runner 环境。elicitation、MCP Tasks
  与 `_meta` 都经 runner 透传。空闲 runner 自行退出，内核回收遗留的 runner Pod/Secret。
  `MCP_STDIO_IN_PROCESS=true` 恢复进程内启动，仅限开发，每次连接打警告。配置见
  [部署](../operations/deployment.zh-CN.md#治理平面配置第四阶段)与 `mcp-runner/README.zh-CN.md`。

## 安全规则

- Global Integration 仅 Admin 创建；Private Integration 绑定一个 Personal/Team OwnerScope。
- Global Skill 只能引用 Global Integration。
- 每个 Integration Tool 都需明确 Policy；未声明工具采用保守且要求审批。
- Private Host/Port 需部署 Allowlist，Redirect 重新校验。
- Log、Public Event 与 Evidence 不包含 Credential 或原始 Authentication Header。
