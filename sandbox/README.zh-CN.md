# OpenCitadel 沙箱

[English](README.md)

沙箱是 Agent 会话中文件、shell、浏览器和 `code_execute` 工具运行的隔离容器。
执行内核按需为每个会话创建一个（Docker 或 Kubernetes），只通过 8080 端口上带鉴权的
HTTP 数据面与其通信，且从不把平台凭据交给它。内核如何使用沙箱（工具包、审批、
Web Operator、`code_execute` 回调）见
[Agent 能力](../docs/architecture/agent-capabilities.zh-CN.md)。

## 目录内容

| 路径 | 作用 |
|------|------|
| `Dockerfile` | Ubuntu 22.04 镜像：Python 3.12（`/venv`，uv 管理）、Node.js 24、Chromium、Xvfb、x11vnc、supervisord、中日韩字体；以用户 `ubuntu` 运行 |
| `supervisord.conf` | 启动 `xvfb`、`chrome`、`x11vnc`、`app`（组 `services`） |
| `app/main.py` | FastAPI 应用：`/api/*` 路由、`/vnc` 与 `/cdp` 代理、token 与保活中间件 |
| `app/services/` | `file.py`、`shell.py`、`supervisor.py`、`callbacks.py` |
| `tools_client/opencitadel_tools.py` | `code_execute` 脚本使用的纯标准库客户端，安装到 `/venv/lib/python3.12/site-packages` |
| `tests/` | pytest 测试 |

## 进程与端口

| 进程 | 监听 | 说明 |
|------|------|------|
| `app`（uvicorn、FastAPI） | `0.0.0.0:8080` | 沙箱网络里唯一可访问的端口 |
| `chrome`（Chromium） | DevTools `127.0.0.1:8222` | 显示 `:1`，配置目录 `/home/ubuntu/.browser-profile`，额外参数来自 `CHROME_ARGS` |
| `x11vnc` | `127.0.0.1:5900` | 共享、无密码；只能经 `/vnc` 访问 |
| `xvfb` | 显示 `:1`，1280x1080x24 | |

`supervisord` 以 `autoshutdown=true` 运行；回调会话保存在进程内存里，所以 API
必须只用一个 uvicorn worker（不要通过 `UVI_ARGS` 加 `--workers`）。

## 数据面 API

所有 `/api/*` 和 `/cdp/*` HTTP 请求都需要
`Authorization: Bearer <SANDBOX_ACCESS_TOKEN>`（恒定时间比较）。该变量未设置时，
沙箱对所有请求返回 503；请求头缺失或错误返回 401。内核与 API 用
`HMAC(SANDBOX_TOKEN_SEED, sandbox_id)` 派生 token，只注入派生值，种子从不进入
容器。WebSocket 路由（`/vnc`、`/cdp/devtools/...`）在握手时校验同一个 token。
`/openapi.json` 不在受保护前缀内。

| 方法 | 路径 | 用途 |
|------|------|------|
| POST | `/api/file/read-file`、`write-file`、`replace-in-file`、`search-in-file`、`find-files`、`upload-file`、`check-file-exists`、`delete-file` | 文件操作 |
| GET | `/api/file/download-file` | 下载 |
| POST | `/api/shell/exec-command`、`read-shell-output`、`wait-process`、`write-shell-input`、`kill-process` | shell 会话 |
| GET | `/api/supervisor/status`、`/api/supervisor/timeout-status` | 进程与空闲超时状态 |
| POST | `/api/supervisor/stop-all-processes`、`shutdown`、`restart`、`stop-chrome`、`start-chrome`、`restart-chrome`、`activate-timeout`、`extend-timeout`、`cancel-timeout` | 进程控制与空闲超时 |
| POST | `/api/callbacks/sessions` | 打开 `code_execute` 回调会话 |
| GET | `/api/callbacks/pending` | 长轮询排队的回调 |
| POST | `/api/callbacks/{callback_id}/result` | 回填回调结果 |
| DELETE | `/api/callbacks` | 删除该执行的 spool |
| WS | `/vnc` | 桥接到 x11vnc（noVNC 子协议） |
| GET / WS | `/cdp/json...`、`/cdp/devtools/{target}` | Chrome DevTools 代理 |

### 文件

`FileService` 用 `os.path.realpath` 解析每个路径，拒绝落在
`SANDBOX_ALLOWED_ROOTS = ("/home/ubuntu", "/tmp", "/workspace")` 之外的路径
（`path outside sandbox allowed roots`）。可选的 `sudo cat` / `sudo tee` 分支中，
路径都经 `shlex.quote()` 转义。技能资源投递到 `/home/ubuntu/.skills`。

### Shell

`exec-command` 在进程退出且输出读取结束后返回 `completed`；两者共用 5 秒等待预算，
否则返回 `running`，调用方再用 `read-shell-output` 或 `wait-process` 继续。请求超时
或被取消不会停止后台输出收集。替换或删除 shell 会话会让其读取器退役，之前的输出
不会混入下一条命令。输出读取失败会让 `exec-command` / `wait-process` 显式失败。
进程无法创建时返回 `data.error_code = SHELL_COMMAND_NOT_STARTED`（确定未执行，可
安全重试）。`kill-process` 结束整个进程组。

### `code_execute` 回调

脚本通过预装客户端调用只读工具：

```python
import opencitadel_tools

hits = opencitadel_tools.call("kb_search", query="refund policy")  # -> dict
```

`call()` 把 `<nonce>.req.json` 写入
`/home/ubuntu/.opencitadel/callbacks/<OPENCITADEL_EXECUTION_ID>/`，每 50 毫秒轮询
`<nonce>.res.json`。超过 `OPENCITADEL_CALLBACK_TIMEOUT_S`（默认 110 秒）抛
`TimeoutError`；被拒绝或失败的调用抛带 `code` 的
`opencitadel_tools.CallbackError`。客户端不发起任何网络请求。沙箱从不主动连接
内核，由内核来消费 spool：

1. `POST /api/callbacks/sessions`，携带 `execution_id`、每次执行独立的
   `callback_token`（至少 32 字符）、`allowed_callbacks`、`max_calls`（默认 50，
   最大 200）、`max_in_flight`（默认 4，最大 16）和 `ttl_s`（默认 300，最大 900）。
   用同一 token 重开是幂等的；token 或允许列表不同返回 409
   `CALLBACK_SESSION_CONFLICT`。最多同时打开 4 个会话（503
   `CALLBACK_SESSION_SLOTS_EXHAUSTED`）。
2. `GET /api/callbacks/pending?wait_s=0..25` 长轮询。请求按到达顺序获得确定性的
   执行内 id（`000000`、`000001`……）；每个请求只返回一次，`redeliver=true` 返回
   所有尚未回填的请求。
3. `POST /api/callbacks/{callback_id}/result`，内容为 `{"result": {...}}` 或
   `{"error": {"code", "message"}}`。相同内容重复提交无副作用，不同内容返回 409。
4. `DELETE /api/callbacks` 删除 spool 并关闭会话。

第 2-4 步还要求 `X-OpenCitadel-Execution-Id` 和 `X-OpenCitadel-Callback-Token`；
token 与只保存在 API 内存中的摘要比对。执行未知、token 错误或会话过期返回 403
`CALLBACK_SESSION_NOT_AUTHORIZED`。入队前沙箱自己会拒绝：不在允许列表中的名称
（`TOOL_NOT_CALLABLE_FROM_CODE`）、格式错误的请求（`CALLBACK_REQUEST_INVALID`）、
超过 64 KiB 或 32 个参数的请求（`CALLBACK_ARGUMENTS_TOO_LARGE`）、超过 `max_calls`
的调用（`CALLBACK_LIMIT_EXCEEDED`）、积压超过 64 个文件（`CALLBACK_QUEUE_FULL`）。
结果上限 1 MiB。已有 `max_in_flight` 个请求在等结果时，新请求留在 spool 中等待。
非法 JSON、非有限数值、孤立代理项、嵌套超过 32 层以及非普通文件，会被回复
`CALLBACK_REQUEST_INVALID` 或被隔离；被替换为符号链接的 spool 目录不会被跟随。

信任边界：脚本与沙箱 API 以同一个 `ubuntu` 用户运行，可以读取、伪造或删除任何
spool 文件，包括其他执行的。沙箱侧检查只是纵深防御；内核会复核每个回调
（native-safe 只读契约、调用预算、参数 schema），录制/回放忽略脚本提供的
`created_at`。API 重启后内核会收到 403，脚本随之超时。客户端已放弃的请求，如果
内核已经取走，仍可能被执行；迟到的结果留在 spool 中，直到 `DELETE /api/callbacks`。

### 空闲超时

`SERVER_TIMEOUT_MINUTES`（默认 60）是空闲销毁超时；内核按当前 Operations Policy 的
`ttl_minutes` 设置它。激活后，在自动续期开启期间，每次 `/api/*` 调用（超时相关
接口除外）都会再延长 3 分钟。

## 隔离

- 镜像创建的 `ubuntu` 用户没有 sudoers 条目，容器以该用户运行。
- 内核侧驱动（`api/app/infrastructure/external/sandbox/`）施加来自 Operations
  Policy 的容器边界（TTL、CPU、内存、pids）和来自部署配置的镜像、网络、代理、标签。
- Docker：`SANDBOX_RUNTIME` 为动态沙箱选择 runtime（默认 `runc`，可选
  `sysbox-runc`、`runsc`）；为空则使用 daemon 默认值。设置 `SANDBOX_BROKER_URL`
  时，沙箱 broker（`opencitadel-sandbox-broker`）是唯一持有 Docker socket 的服务。
- Kubernetes：Operations Policy 的 `sandbox.runtime_class_name` 成为 Pod 的
  `runtimeClassName`（DNS-1123 子域名）。内核先读取 RuntimeClass：不存在为
  `RUNTIME_CLASS_MISSING`，被 RBAC 禁止为 `RUNTIME_CLASS_UNVERIFIABLE`，API 临时
  错误为 `RUNTIME_CLASS_PREFLIGHT_UNAVAILABLE`；这些情况下不会创建 Pod，预热池最多
  退避 60 秒。
- Chromium 沙箱由 `sandbox.chromium_sandbox` 和
  `sandbox.runtime_class_user_namespaces` 决定：

| `chromium_sandbox` | `runtime_class_user_namespaces` | 结果 |
|--------------------|--------------------------------|------|
| `disabled` | 任意 | 传入 `--no-sandbox` |
| `enabled` | 任意 | 从不传入 `--no-sandbox`（即使在 `SANDBOX_CHROME_ARGS` 中也会被移除） |
| `auto`（默认） | `true` | Chromium 保留自身沙箱 |
| `auto`（默认） | `false` | 保留 `--no-sandbox`；计入 `sandbox_chromium_sandbox_fallback_total` |

  该计数器统计的是构建容器配置的次数，由构建配置的进程（内核，或使用 broker 时的
  broker）计数，不是运行时探测。决策前会移除 `SANDBOX_CHROME_ARGS` 中所有
  `--no-sandbox` 写法。broker 拒绝未知的创建字段，因此 broker 需要与 API、内核同版
  升级。
- 出站流量走 `SANDBOX_HTTP_PROXY` / `SANDBOX_HTTPS_PROXY` 配置的代理（Compose：
  `opencitadel-sandbox-egress:3128`，同时通过 `SANDBOX_CHROME_ARGS` 传给 Chromium）。

真实的 gVisor/Kata/sysbox runtime 以及其中的 Chromium 沙箱需要在相应主机上验证，
测试套件不覆盖它们。

## 构建与运行

```bash
docker compose build opencitadel-sandbox
```

构建参数默认使用阿里云镜像源（`PIP_INDEX_URL`、`UV_INDEX_URL`、
`PYPI_FILES_MIRROR`、Ubuntu apt）和 `registry.npmmirror.com`；`UV_VERSION` 为
0.13.6。默认使用动态沙箱；固定容器只存在于 Compose 的 `fixed-sandbox` profile
（或由 `SANDBOX_ADDRESS` 指向的外部服务）。该 profile 不注入 `SANDBOX_ACCESS_TOKEN`，
在配置 token 和对应调用方凭据之前，其数据面一律返回 503。

本地开发：

```bash
cd sandbox
uv sync --frozen
SANDBOX_ACCESS_TOKEN=replace-with-a-strong-local-token \
  uv run uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

## 测试

```bash
make test-sandbox        # 即 cd sandbox && uv run pytest -q
```

CI 的 `Sandbox tests` job 运行同一套测试，覆盖文件路径约束与接口、shell 服务行为
（未启动错误、进程组终止）、supervisor 与配置、回调队列、`/cdp` 与 `/vnc` 代理鉴权，
以及镜像契约。
