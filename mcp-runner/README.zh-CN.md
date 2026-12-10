# mcp-runner

[English](README.md)

`mcp-runner` 在独立加固容器中只运行一个 **stdio MCP 服务**，经 **streamable HTTP**
暴露给 OpenCitadel 执行内核。内核进程不再启动 stdio MCP 子进程（开发开关
`MCP_STDIO_IN_PROCESS=true` 除外），Agent 沙箱也从不持有集成凭据。

## 使用方式

- 每个 MCP 集成记录 + 所属范围（个人 / 团队 / 全局）+ **内核 MCP 管理器**（即一个连接池
  条目：所属范围 + 已启用服务配置哈希）一个 runner。每个管理器因此有自己的服务进程，与
  进程内 stdio 一致，服务发起的 elicitation 只会属于该管理器唯一在途的调用。代价：按
  管理器而非按记录起容器（多个内核副本、多个范围或工具策略变更都会各起一个）。runner 在
  管理器首次连接时启动，管理器被清理（连接池闲置 TTL、失效）或记录变更时停止。
- 内核关停时不主动停止 runner：内核停止（或崩溃）后连接断开，每个 runner 在无客户端
  `MCP_RUNNER_IDLE_SECONDS`（默认 600 秒）后自行退出。Docker 自动删除容器（`--rm`）。
  Kubernetes 中已退出的 Pod 会以 Succeeded/Failed 对象留存：内核定期回收
  （`release_stale`）删除本部署（runner 与部署标签、生成的名称）中本进程未跟踪且处于
  Succeeded/Failed、或超过 Pod 上由创建它的副本标注的启动截止时间仍 Pending 的 runner Pod（Running 的 Pod 可能属于其它副本，留给其闲置退出）；Pod 的 Secret
  归属该 Pod，随之被垃圾回收。`activeDeadlineSeconds`（`MCP_RUNNER_MAX_LIFETIME_SECONDS`，
  默认 24 小时）兜底。
- 启动失败或被取消（Run 取消、截止时间）时，先删除启动了一半的容器/Pod 再抛错。Docker
  仍有一个竞态：broker 请求被中断且删除请求先于容器创建到达 broker 时，容器仍会启动；
  没有客户端连接，它在 `MCP_RUNNER_IDLE_SECONDS` 后退出并由 `--rm` 删除。
- 每个内核进程最多 `MCP_RUNNER_MAX_RUNNERS`（默认 32，Helm `mcpRunner.maxRunners`）个
  runner，超出时连接以 `MCP_RUNNER_LIMIT_REACHED` 失败。
- 只有执行内核启动 runner。API 进程中的 stdio 集成（如通知渠道校验）以
  `MCP_RUNNER_NOT_CONFIGURED` 失败。
- Docker（Compose）：由 `opencitadel-sandbox-broker`（`/v1/mcp-runners`）创建，加固同
  沙箱：非 root uid 10001、只读根、`cap_drop: ALL`、`no-new-privileges`、`init`（回收
  僵尸进程）、tmpfs `/tmp` 与 `/home/runner`、内存/CPU/pids 限制、可选 Docker 运行时
  （`MCP_RUNNER_RUNTIME`，空 = `SANDBOX_RUNTIME`）。只接入内部网络 `opencitadel-mcp-runner-network`，该网络仅
  内核与 egress 代理加入。
- Kubernetes（Helm `mcpRunner.*`）：Pod 使用沙箱 Pod 的 securityContext（配置时加
  `runtimeClassName`：`MCP_RUNNER_RUNTIME_CLASS_NAME`，空 = `SANDBOX_RUNTIME_CLASS_NAME`），`shareProcessNamespace` 回收僵尸进程，环境变量来自归属该 Pod
  的 per-runner Secret。NetworkPolicy：入站只允许内核访问 8090，出站只有 DNS 与 egress
  代理。
- 凭据：集成的 `env` 由内核凭据代理在连接时解析，只放进 runner 的环境（容器 env /
  Pod Secret），不写日志、不进标签、不出现在错误信息里。
- 出站：`HTTP(S)_PROXY` 取沙箱代理配置，MCP 服务不能覆盖。

## runner 进程

| 变量 | 含义 |
|------|------|
| `MCP_RUNNER_COMMAND` | 服务可执行文件（必填） |
| `MCP_RUNNER_ARGS` | 字符串参数的 JSON 数组 |
| `MCP_RUNNER_TOKEN` | per-runner Bearer token，至少 32 字符（必填） |
| `MCP_RUNNER_PORT` | 监听端口，默认 `8090` |
| `MCP_RUNNER_IDLE_SECONDS` | 无客户端连接超过该时长即退出（0 = 不退出） |
| `MCP_RUNNER_MAX_REQUEST_BYTES` | 请求体上限，默认 4 MiB（超出返回 413） |
| `MCP_RUNNER_MAX_SESSIONS` | 并发 HTTP 会话数，默认 8（启动器按配置 `MCP_RUNNER_MAX_SESSIONS` 设置，默认 4） |

其余变量都是 MCP 服务的环境。`MCP_RUNNER_*` 不进入服务的环境变量。服务与 runner 同一
uid，仍可从 runner 进程读到 token（`/proc/1/environ`）：token 防的是其它调用方（沙箱、网络
上的其它负载），不是它所服务的进程本身（该进程本就持有集成凭据）。

- `POST/GET/DELETE /mcp`：streamable HTTP，`Authorization: Bearer <token>` 常量时间比较，
  否则 401。
- `GET /healthz`：服务进程存活时返回 `{"ok": true}`（无需鉴权、无其它信息）。
- 服务进程退出则 runner 退出（状态码 1）。SIGTERM 先关 HTTP，再关闭服务 stdin 并终止它。

## 转发内容

JSON-RPC 消息原样转发（只改写 id）。内核管理器通常只有一个 HTTP 会话；重连时新会话
共享同一个服务会话：

- 工具、`_meta`（W3C trace context）、通知：`tools/list_changed` 发给所有会话，progress
  发给发起请求的会话；
- **elicitation**（`elicitation/create`）发给唯一在途的请求（走该请求的 SSE 流），内核的
  回答再转回服务。无法确定唯一请求时（多个并发调用）服务收到 JSON-RPC 错误而不是被猜测
  的路由；内核在提供 elicitation 时按会话串行调用，正常不会出现。未声明 elicitation 的
  会话不会收到该请求；
- **实验性 Tasks**（`tasks/get`、`tasks/result`、`tasks/cancel`）作为普通请求转发；runner
  存活期间，同一管理器重连后 Task 仍可继续。Task 不会比它的 runner 活得久（管理器清理、
  闲置退出、记录变更、内核重启、节点丢失）：内核照旧报 `MCP_TASK_LOST`/传输失败，与进程内
  服务结束时相同；
- 首个 `initialize` 到达服务，之后的会话收到缓存结果（stdio 服务只初始化一次）。

不支持：服务发起的 `sampling/createMessage`、`roots/list` 按 elicitation 的方式路由，但
内核客户端不提供这两项能力。

## 镜像

`docker compose build opencitadel-mcp-runner` 基于 `python:3.12-slim` 构建，runner 在
虚拟环境中，镜像内无包管理器、pip 与 shell。PyPI 上的服务包用
`--build-arg MCP_SERVER_PACKAGES="mcp-server-fetch==<版本>"` 预装（命令如
`python -m mcp_server_fetch`）。需要 Node.js 或 shell 的服务请同样方式构建派生镜像
（多阶段构建后拷入）；否则依赖需经 egress 白名单拉取。

## 测试

```bash
cd mcp-runner && uv run pytest -q
```

测试以本地 stdio fixture 服务为子进程启动 runner，用 MCP SDK 客户端验证：缺失/错误
Bearer 拒绝、请求大小上限、工具与 `_meta` 往返、子进程环境变量不含 token、elicitation（接受
与拒绝）、实验性 Tasks、多会话共享子进程、子进程退出、SIGTERM 与闲置退出。gVisor/Kata
下的 runner Pod 为 `external_evidence_required`。
