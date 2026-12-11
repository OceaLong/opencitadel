# 教程 3：通过 MCP 接入内部系统

[English](03-mcp-integrations.md)

MCP（Model Context Protocol）服务器能在不改平台代码的前提下，为 Agent 提供访问
内部 API、数据库和 SaaS 的工具。在 OpenCitadel 中，MCP 服务器是一条按归属作用域
管理的**集成**（Integration）记录；执行内核在组装 Run 的工具目录时连接它，发现的
每个工具都和原生工具一样经过能力过滤和审批闸门。背景见
[Agent 能力](../architecture/agent-capabilities.zh-CN.md)和
[治理](../architecture/governance.zh-CN.md)。

本教程依次注册一个远程 HTTP 服务器、一个私网主机名后的内部服务器、一个打包进
`mcp-runner` 容器的 stdio 服务器，然后声明工具策略并在会话中验证。

## 传输方式与注册权限

| 传输 | 字段 | 运行位置 | 谁能创建 |
| ---- | ---- | -------- | -------- |
| `streamable_http`（默认） | `url`，可选 `headers` | 远程服务；内核通过 HTTP 连接 | 任何用户（私有） |
| `sse` | `url`，可选 `headers` | 使用 SSE 传输的远程服务 | 任何用户（私有） |
| `stdio` | `command`、`args`，可选 `env` | 每个集成一个加固的 `mcp-runner` 容器 | 仅管理员 |

`api/app/application/services/integration_server_service.py` 还会校验：

- `visibility` 取 `private`（绑定当前工作区作用域）或 `global`（仅管理员）；
  更新时不能修改。
- 只有管理员能声明或修改 `tool_policies`。
- 注册时按出站策略校验 HTTP URL：端口必须在 `OUTBOUND_ALLOWED_PORTS`
  （默认 `80,443,8080,8443,8090,8091,11434`）中；私网地址一律拒绝，除非精确主机名
  列在 `OUTBOUND_PRIVATE_HOST_ALLOWLIST` 里。
- 注册不会探测服务器。工具在 Run 组装目录时才被发现。

## 在哪里管理

账号菜单 → **系统设置** → **协议集成** → **MCP 服务器**。**添加服务器**打开一个对话框，
粘贴一条 JSON 资源（字段即 API 请求体）。每行服务器有启用开关、编辑表单（密钥值脱敏，
留空表示保持不变）和删除。同一页签还管理 A2A Agent 和服务 API Key。

API（均在 `/api` 下，作用于当前工作区）：

| 方法 | 路径 | 用途 |
| ---- | ---- | ---- |
| `GET` | `/integrations/mcp-servers` | 列表（密钥脱敏） |
| `POST` | `/integrations/mcp-servers` | 创建 |
| `PUT` | `/integrations/mcp-servers/{id}` | 整体替换配置 |
| `PATCH` | `/integrations/mcp-servers/{id}/enabled` | `{"enabled": false}` 停用 |
| `DELETE` | `/integrations/mcp-servers/{id}` | 删除 |

## 示例 1：远程 HTTP 服务器

粘贴到**添加服务器**（把 URL 换成你审核过的服务器）：

```json
{
  "name": "docs_reader",
  "transport": "streamable_http",
  "url": "https://mcp.example.com/mcp",
  "description": "Public documentation reader",
  "enabled": true,
  "visibility": "private"
}
```

记录立即保存，无需重启。如果服务器用的是旧的 SSE 传输（路径常为 `/sse`），
改用 `"transport": "sse"`。

## 示例 2：带令牌的内部服务器

内部服务通常在私网地址上，并且需要凭证。

1. 在 `.env` 里放行精确主机名，必要时加端口：

   ```bash
   OUTBOUND_PRIVATE_HOST_ALLOWLIST=mcp-gateway.internal
   # OUTBOUND_ALLOWED_PORTS=80,443,8080,8443,8090,8091,11434   （默认值；需要时追加端口）
   ```

   重启整个栈（`make quickstart` 会重新应用 `.env`）。
2. 注册：

   ```json
   {
     "name": "internal_crm",
     "transport": "streamable_http",
     "url": "http://mcp-gateway.internal:8080/mcp",
     "headers": { "Authorization": "Bearer <token>" },
     "enabled": true,
     "visibility": "private"
   }
   ```

凭证处理：

- `headers` 和 `env` 中键名像凭证的值（包含 `authorization`、`token`、`api_key`、
  `secret`、`password`、`cookie` 等，或以 `_key` 结尾），以及带查询串或密码的 URL，
  会被移入 `integration_secrets` 表并用 `SECRETS_KEK` 加密。记录里只留 `secret://`
  引用，读取时返回脱敏值。
- 没有 `SECRETS_KEK` 时，含凭证的保存会失败，报错里会提到 `SECRETS_KEK`。
  quickstart 会生成这个密钥，备份时务必一起保存。
- 不要把集成凭证放进部署变量或运行时策略。

## 示例 3：在 mcp-runner 中运行 stdio 服务器

stdio 服务器永远不在 API 或内核进程里运行。内核请沙箱 broker 为每个集成（按归属作用域）
启动一个 `mcp-runner` 容器，挂在内部网络 `opencitadel-mcp-runner-network` 上，只有内核和
出站代理能访问。runner 包装 stdio 进程，通过 streamable HTTP 和每个 runner 独立的令牌
提供给内核。细节见 `mcp-runner/README.md`。

1. **把服务器打进 runner 镜像。** 镜像名 `opencitadel-mcp-runner`（Compose profile
   `mcp-runner-image`；Compose 只构建、不启动它）。PyPI 包通过构建参数
   `MCP_SERVER_PACKAGES` 加入：

   ```bash
   MCP_SERVER_PACKAGES="mcp-server-fetch==<version>" \
     docker compose build opencitadel-mcp-runner
   ```

   `make quickstart` 不构建这个镜像；`make build` 会构建（不带额外包）。镜像里没有
   shell、pip 和包管理器，`npx`、`uvx` 之类命令跑不起来；需要 Node.js 的服务器要做派生镜像。
2. **注册**（管理员）：

   ```json
   {
     "name": "web_fetch",
     "transport": "stdio",
     "command": "python",
     "args": ["-m", "mcp_server_fetch"],
     "env": {},
     "enabled": true,
     "visibility": "global"
   }
   ```

   `env` 中的值由内核在连接时解析，只放进 runner 的环境变量。
3. runner 在首次使用时启动，无客户端连接满 `MCP_RUNNER_IDLE_SECONDS`（默认 600）后退出。
   资源限制来自 `MCP_RUNNER_MEMORY_LIMIT`（`512m`）、`MCP_RUNNER_CPU_LIMIT`（`0.5`）、
   `MCP_RUNNER_PIDS_LIMIT`（`256`），以及每个内核进程最多 `MCP_RUNNER_MAX_RUNNERS`（`32`）个。
   runner 的出站流量走出站代理。

`MCP_STDIO_IN_PROCESS=true` 会改为在内核进程内启动 stdio 服务器，只用于开发，每次连接都会
打告警日志。`MCP_RUNNER_IMAGE` 为空时 stdio 集成不可用（`MCP_RUNNER_NOT_CONFIGURED`）。

## 声明工具策略

发现的工具以 `mcp_<服务器名>_<工具名>` 暴露给模型（非法字符替换、最长 64 字符），例如
`mcp_web_fetch_fetch`。未声明时，每个 MCP 工具都用保守策略：
`capability=unknown`、`effect=interactive`、`approval=always`。也就是说：

- 每次调用都要人工审批；
- **Ask** 会话里不提供该工具——Ask 只接受声明为 `capability=integration_read` 且
  `effect=read_only` 的集成工具。

管理员按源工具名（服务器上报的名字）在 `tool_policies` 中声明，可通过编辑表单或 `PUT`：

```json
{
  "tool_policies": {
    "fetch": {
      "capability": "integration_read",
      "effect": "read_only",
      "idempotency": "safe",
      "approval": "never"
    }
  }
}
```

`effect` 取 `read_only`、`workspace_write`、`external_write`、`interactive`、
`irreversible`；`approval` 取 `never`、`policy`、`always`。只要不是只读，无论 `approval`
怎么填都需要审批。工作区治理规则仍可能要求审批（见[治理](../architecture/governance.zh-CN.md)）。
MCP 工具默认是延迟暴露：目录较大时（延迟工具数达到 `agent.tool_search_threshold`，默认 12，
或超过 `agent.tool_schema_budget_tokens`，默认 8192），Agent 要先通过 `tool_search` 找到
它们再调用。在策略里写 `"exposure_tier": "core"` 可让某个工具每轮都暴露。

## 在会话中验证

1. 开一个对话（Agent 模式），问：*你能用哪些 MCP 工具？用 fetch 工具抓取
   https://example.com 并总结。*
2. 如果工具没有只读声明，会话里和**待我审批**（`/approvals`）都会出现
   **工具操作需要审批**卡片，批准或拒绝。
3. 如果服务器发起 elicitation，会话里会出现一张标明来自该 MCP 服务的输入卡片；
   其中文字按外部内容对待。
4. 工具调用、所用策略和审批决定都记录在 Run 轨迹中。

连接超时取自执行策略的**工具活动**分组：`activity.mcp_connect_timeout_seconds`（30）
和 `activity.tool_timeout_seconds`（120）。

## 常见问题

| 现象 | 原因 / 处理 |
| ---- | ----------- |
| 注册时报 URL 错误 | 端口不在 `OUTBOUND_ALLOWED_PORTS`，或私网主机不在 `OUTBOUND_PRIVATE_HOST_ALLOWLIST` |
| 保存 stdio、global 或 `tool_policies` 时被拒绝 | 这些需要管理员；否则改为注册私有 HTTP 服务器 |
| 工具一直不出现 | 服务器已停用、连不上或传输方式不对；看 `docker compose logs opencitadel-execution-kernel` |
| `MCP_RUNNER_NOT_CONFIGURED` | `MCP_RUNNER_IMAGE` 为空，或 stdio 检查发生在内核之外 |
| stdio 服务器起不来 | runner 镜像没构建或缺包；用 `MCP_SERVER_PACKAGES` 重新构建 |
| `MCP_RUNNER_LIMIT_REACHED` | 单个内核进程的 runner 数超过 `MCP_RUNNER_MAX_RUNNERS` |
| Ask 会话里没有该工具 | 声明 `capability=integration_read`、`effect=read_only` |

## 安全检查清单

- 只注册审核过的服务器；除非确实面向所有人，`visibility` 保持私有。
- 存进去的凭证用最小权限的服务账号。
- 只读工具显式声明，其余一律走审批。
- 不用的服务器停用（`enabled: false`）。
- `SECRETS_KEK` 和数据库一起备份。

## 下一步

- [教程 4：受治理的网页操作员](04-governed-web-operator.zh-CN.md)
- [Agent 能力](../architecture/agent-capabilities.zh-CN.md)
- [部署指南](../operations/deployment.zh-CN.md)
