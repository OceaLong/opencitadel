# mcp-runner

[English](README.md)

`mcp-runner` 在一个独立的加固容器里运行恰好一个 **stdio MCP 服务器**，并通过
**streamable HTTP** 把它提供给 OpenCitadel 执行内核。这样 stdio 集成永远不会在内核
进程里运行，集成凭据也只存在于这一个容器中，绝不会进入 Agent 沙箱。MCP 集成如何
接入工具目录见
[Agent 能力](../docs/architecture/agent-capabilities.zh-CN.md#mcp-集成)。

## 目录内容

| 路径 | 作用 |
|------|------|
| `app/main.py` | 从环境变量读取配置、ASGI 应用（`/healthz`、需 Bearer 的 `/mcp`）、子进程生命周期、空闲退出 |
| `app/bridge.py` | `ChildBridge`：HTTP 客户端会话与唯一 stdio 子进程之间的 JSON-RPC 多路复用 |
| `Dockerfile` | 精简的 `python:3.12-slim` 运行镜像 |
| `tests/` | 使用本地 stdio fixture 服务器的进程级测试 |

## 内核如何使用

启动器位于 API 代码中（`api/app/infrastructure/external/tools/mcp_runner_launcher.py`，
池为 `McpRunnerPool`）：

- 每个 MCP 集成记录、归属范围和内核 MCP manager（一个连接池条目）对应一个 runner。
  因此每个 manager 都有自己的服务器进程，该进程发起的 elicitation 一定属于这个
  manager 的调用。runner 在 manager 首次连接时启动，记录不变时复用，配置变化时退役，
  manager 释放时停止。
- 只有执行内核会启动 runner。未配置 `MCP_RUNNER_IMAGE` 时 stdio 集成以
  `MCP_RUNNER_NOT_CONFIGURED` 失败（API 进程中同样如此）。每个内核进程最多
  `MCP_RUNNER_MAX_RUNNERS`（默认 32）个 runner，超出以 `MCP_RUNNER_LIMIT_REACHED`
  失败。其他启动器错误：`MCP_RUNNER_INVALID_CONFIG`、`MCP_RUNNER_LAUNCH_FAILED`、
  `MCP_RUNNER_START_TIMEOUT`（`MCP_RUNNER_READY_TIMEOUT_SECONDS`，默认 60）。
- 启动失败或被取消时会删除只启动了一半的容器或 Pod。调度器 tick 调用连接池的
  `release_stale()`，进而执行 `reap_idle()`：无会话持有超过
  `MCP_RUNNER_IDLE_SECONDS` 的 runner 被停止；本进程未跟踪、且已结束或超过 Pod 上
  注解的启动期限（`opencitadel.io/mcp-runner-start-deadline`）的本部署 Kubernetes
  runner Pod 被删除。其他副本正在运行的 Pod 留给它们自己空闲退出。
- 内核关停不会停止 runner：连接关闭后，每个 runner 在
  `MCP_RUNNER_IDLE_SECONDS` 内没有客户端就自行退出。Docker 会删除容器
  （`remove=True`）。仍存在一个 Docker 竞态：broker 创建请求被取消、而删除请求先于
  容器创建到达时，会留下一个无人连接的 runner，它随后空闲退出。

### Docker（Compose）

由唯一持有 Docker socket 的 `opencitadel-sandbox-broker`
（`POST/GET/DELETE /v1/mcp-runners`）创建，加固方式与沙箱相同：uid/gid 10001、只读
根文件系统、`cap_drop: ALL`、`no-new-privileges`、`init`（tini 作为 PID 1）、tmpfs
`/tmp`（64 MiB，`noexec`）和 `/home/runner`（128 MiB，0700）、内存/CPU/pids 限制，
以及可选的 Docker runtime（`MCP_RUNNER_RUNTIME`，为空则用 `SANDBOX_RUNTIME`）。容器
加入 `MCP_RUNNER_NETWORK`（Compose：`opencitadel-mcp-runner-network`，只与内核和
出口代理共享）。

### Kubernetes（Helm `mcpRunner.*`）

以沙箱 Pod 的安全上下文创建 Pod，`runtimeClassName` 取自
`MCP_RUNNER_RUNTIME_CLASS_NAME`（为空则用 `SANDBOX_RUNTIME_CLASS_NAME`），开启
`shareProcessNamespace` 回收僵尸进程，`activeDeadlineSeconds` 为
`MCP_RUNNER_MAX_LIFETIME_SECONDS`（默认 24 小时）作兜底，环境变量来自归属该 Pod 的
独立 Secret（随 Pod 一起回收）。chart 的 NetworkPolicy 只允许内核访问 8090 入站，
出站只允许 DNS 和出口代理。

### 凭据与出站

集成的 `env` 在连接时由内核凭据代理解析，只放进 runner 的环境（容器 env 或 Pod
Secret）；它从不出现在标签、注解、日志或错误信息中。集成不能设置 `MCP_RUNNER_*` 或
代理变量；启动器根据沙箱代理配置设置 `HTTP(S)_PROXY` / `NO_PROXY`，因此服务器的出站
流量都经过出口代理。env 键名必须匹配 `[A-Za-z_][A-Za-z0-9_]{0,127}`，值最长 32 KiB，
参数最多 64 个。

## Runner 进程

| 变量 | 含义 |
|------|------|
| `MCP_RUNNER_COMMAND` | 服务器可执行文件（必填） |
| `MCP_RUNNER_ARGS` | 字符串参数的 JSON 数组 |
| `MCP_RUNNER_TOKEN` | 每个 runner 独立的 Bearer token，至少 32 字符（必填） |
| `MCP_RUNNER_HOST` / `MCP_RUNNER_PORT` | 监听地址，默认 `0.0.0.0:8090` |
| `MCP_RUNNER_IDLE_SECONDS` | 无客户端多久后退出（0 = 不退出；启动器按 `MCP_RUNNER_IDLE_SECONDS` 设置，默认 600） |
| `MCP_RUNNER_MAX_REQUEST_BYTES` | 请求体上限，默认 4 MiB（超出返回 413） |
| `MCP_RUNNER_MAX_SESSIONS` | 并发 HTTP 会话数，默认 8（启动器按 `MCP_RUNNER_MAX_SESSIONS` 设置，默认 4） |

其余变量构成服务器的环境；`MCP_RUNNER_*` 变量在启动时从 runner 自身环境中移除，
也不会传给子进程。子进程与 runner 同 uid，仍可能从 runner 进程（`/proc/1/environ`）
读到 token：token 用来防护网络上的其他调用方，而不是它所服务的服务器（后者本来就
持有集成凭据）。配置无效时以状态码 2 退出。

接口：

- `POST/GET/DELETE /mcp`：streamable HTTP，要求 `Authorization: Bearer <token>`
  （恒定时间比较），否则 401。没有会话 id 的请求必须是 `POST`，并会打开新会话
  （子进程未就绪或达到 `max_sessions` 时返回 503）；未知会话 id 返回 404。
- `GET /healthz`：子进程存活时返回 `{"ok": true}`，否则 503；无需鉴权，不含细节。

生命周期：子进程退出时 runner 以状态码 1 退出。SIGTERM 先停止 HTTP 服务（10 秒优雅
关停），再停止子进程。

## 转发内容

`ChildBridge` 原样转发 JSON-RPC 消息，只改写 id，保证不同 HTTP 会话的请求在唯一的
子进程会话上不会冲突：

- 客户端请求获得 runner 本地 id；响应以原 id 返回到发出请求的会话和 SSE 流；
- 第一个 `initialize` 转发给子进程并缓存结果；之后的会话直接拿缓存结果，它们的
  `notifications/initialized` 不会重复发送；
- 子进程发起的请求（`elicitation/create`、`roots/list`、`ping` 等）发往当前唯一在途
  请求的 SSE 流（`related_request_id`）；无法确定唯一请求时，子进程收到 JSON-RPC
  错误而不是被猜测路由。`initialize` 时未声明 elicitation 的会话不会收到
  `elicitation/create`。内核在声明 elicitation 时会对每个会话的调用串行化；
- `notifications/progress` 按 `progressToken` 发给请求方；其他子进程通知
  （`tools/list_changed`、日志、任务状态）发给所有已连接会话；
- 客户端的 `notifications/cancelled` 改写为子进程侧 id；会话断开会取消其在途请求；
- 实验性 Task（`tasks/get`、`tasks/result`、`tasks/cancel`）是普通请求。runner
  存活期间，Task 可以跨同一 manager 的重连存活，但不能跨 runner 本身存活（manager
  清理、空闲退出、记录变更、内核重启、节点丢失），此时内核报告 Task 丢失。

内核客户端不声明 sampling 和 roots，因此服务器发出的 `sampling/createMessage` 与
`roots/list` 永远拿不到数据。

## 镜像

```bash
docker compose build opencitadel-mcp-runner
docker build mcp-runner --build-arg MCP_SERVER_PACKAGES="mcp-server-fetch==<version>"
```

基于 `python:3.12-slim` 的两阶段构建（`uv==0.13.6`，`uv sync --frozen`）。PyPI 上的
服务器包通过 `MCP_SERVER_PACKAGES` 打进镜像（命令例如 `python -m mcp_server_fetch`）。
运行阶段删除 pip、apt/dpkg、perl、setuid 辅助程序和所有 shell，以 uid 10001 运行，
期望只读根文件系统并把 `/tmp` 和 `/home/runner` 挂载为可写。需要 Node.js 或 shell
的服务器要用同样方式构建派生镜像；否则其依赖包必须能通过出口白名单获取。

## 测试

```bash
make test-mcp-runner     # 即 cd mcp-runner && uv run pytest -q
```

CI 的 `mcp-runner tests` job 运行同一套测试。测试用 `tests/stdio_fixture_server.py`
启动 runner 进程，并使用 MCP SDK 客户端，覆盖：Bearer 拒绝、请求大小限制、强 token
与 JSON 参数校验、工具与 `_meta` 往返且子进程环境中没有 token、elicitation（接受与
拒绝）、实验性 Task、多会话共享一个子进程以及 Task 跨重连存活、子进程退出、SIGTERM
与空闲退出。启动器渲染由 API 侧测试覆盖
（`api/tests/app/infrastructure/external/tools/test_mcp_runner_launcher.py`、
`api/tests/app/deploy/test_mcp_runner_render.py`）。gVisor/Kata 下的 runner Pod 需要
在相应集群上验证。
