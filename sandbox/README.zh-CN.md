[English](README.md) · [简体中文](README.zh-CN.md)

# OpenCitadel 沙箱服务

基于 Ubuntu 22.04 构建的沙箱环境，提供隔离的代码执行、浏览器自动化和远程桌面访问能力。

## 技术栈

- Ubuntu 22.04
- Python 3.12 + FastAPI（依赖管理：uv）
- Node.js 24 (LTS)
- Chromium（浏览器自动化）
- Xvfb + x11vnc（虚拟显示 + VNC）
- Supervisor（进程管理）

## 架构

沙箱通过 Supervisor 管理多个进程：

| 进程    | 端口           | 说明                                                        |
| ------- | -------------- | ----------------------------------------------------------- |
| FastAPI | 8080           | REST API（文件操作、Shell 执行）+ 受 token 保护的 `/vnc`、`/cdp` 反代 |
| Chrome  | 8222（仅回环） | 浏览器实例，只能经 8080 的 `/cdp/...` 访问                   |
| Xvfb    | -              | 虚拟显示器 (:1)                                             |
| x11vnc  | 5900（仅回环） | VNC 服务，只能经 8080 的 WebSocket `/vnc` 访问              |

## API 接口

| 方法 | 路径                           | 说明            |
| ---- | ------------------------------ | --------------- |
| POST | `/api/file/read-file`          | 读取文件        |
| POST | `/api/file/write-file`         | 写入文件        |
| POST | `/api/file/upload-file`        | 上传文件        |
| GET  | `/api/file/download-file`      | 下载文件        |
| POST | `/api/shell/exec-command`      | 执行命令        |
| POST | `/api/shell/read-shell-output` | 读取 Shell 输出 |
| GET  | `/api/supervisor/status`       | 获取进程状态    |
| POST | `/api/callbacks/sessions`      | 开启 code.execute 回调会话（内核） |
| GET  | `/api/callbacks/pending`       | 长轮询待处理的工具回调（内核）     |
| POST | `/api/callbacks/{id}/result`   | 回填回调结果（内核）               |
| DELETE | `/api/callbacks`             | 清空本次执行的回调 spool（内核）   |

所有 `/api/*` 都要求 `Authorization: Bearer <SANDBOX_ACCESS_TOKEN>`；未配置 Token 返回 503，错误或缺失 Header 返回 401。动态沙箱由 API/内核通过 `HMAC(SANDBOX_TOKEN_SEED, sandbox_id)` 派生并注入独立 Token；Seed 不进入沙箱。`/openapi.json` 位于该前缀之外。CDP/VNC 端口没有此 HTTP 中间件，应保持内部网络与 API 代理边界。

### `code.execute` 工具回调

`code.execute` 运行的脚本可以通过预装的客户端库调用只读工具。该库只依赖标准库（`tools_client/opencitadel_tools.py`，镜像中复制到 `/venv/lib/python3.12/site-packages`）：

```python
import opencitadel_tools

hits = opencitadel_tools.call("kb_search", query="退款政策")  # -> dict
```

沙箱不主动连接内核。`call()` 在 `/home/ubuntu/.opencitadel/callbacks/<OPENCITADEL_EXECUTION_ID>/` 下写入 `<nonce>.req.json`，每 50 ms 轮询 `<nonce>.res.json`；超过 `OPENCITADEL_CALLBACK_TIMEOUT_S`（默认 110）抛 `TimeoutError`。被拒绝或执行失败时抛 `opencitadel_tools.CallbackError`，带 `code`（如 `TOOL_NOT_CALLABLE_FROM_CODE`）。客户端本身不产生网络或其它文件副作用。

内核经数据面取走并回填：

1. `POST /api/callbacks/sessions`，传 `execution_id`、每次执行独立且不可猜测的 `callback_token`（至少 32 字符）、`allowed_callbacks`（native_safe 只读工具名）、`max_calls`、`max_in_flight`、`ttl_s`。同 token 重开幂等（内核崩溃恢复），token 不同返回 409。
2. `GET /api/callbacks/pending?wait_s=0..25` 长轮询直到有新请求。每个请求获得执行内确定性 id（按到达顺序 `000000`、`000001`…），供录制/回放对齐。请求只返回一次；`redeliver=true` 返回所有尚未回填的请求。
3. `POST /api/callbacks/{id}/result`，body 为 `{"result": {...}}` 或 `{"error": {"code", "message"}}`，唤醒脚本。相同内容重复提交无副作用，不同内容返回 409。
4. 脚本结束后 `DELETE /api/callbacks` 删除 spool 并关闭会话。

第 2–4 步除 Bearer token 外还必须带 `X-OpenCitadel-Execution-Id` 与 `X-OpenCitadel-Callback-Token`；token 与只存在 API 进程内存中的摘要做恒定时间比对，随会话过期。未知执行、token 错误、会话过期统一返回 403，结果只能写入对应执行的 spool。入队前沙箱直接回错误：不在白名单的工具（`TOOL_NOT_CALLABLE_FROM_CODE`）、格式错误（`CALLBACK_REQUEST_INVALID`）、超过 64 KiB 或 32 个参数（`CALLBACK_ARGUMENTS_TOO_LARGE`）、超过 `max_calls`（`CALLBACK_LIMIT_EXCEEDED`）、spool 积压超过 64 个文件（`CALLBACK_QUEUE_FULL`）。未回填的请求达到 `max_in_flight` 时，新请求留在 spool 中等待（背压）。畸形条目不会拖垮队列：非法 JSON、`NaN`/`Infinity`（含 `1e400` 这类溢出数）、孤立代理字符、嵌套超过 32 层的参数，以及用目录、FIFO 或符号链接冒充的请求文件，能回错误的回 `CALLBACK_REQUEST_INVALID`，否则隔离且不再重试。`/pending` 不会因为 spool 内容而失败。spool 目录被换成符号链接时绝不跟随。

信任边界：脚本与沙箱 API 同一 uid，该用户还有 sudo。脚本能读写、伪造、删除任何 spool 文件，包括其它执行的 spool，执行之间没有文件系统隔离。因此沙箱侧检查只是纵深防御：内核必须对每个回调重新校验（native_safe/read_only、次数、参数 schema），录制/回放必须容忍脚本注入的条目。`created_at` 来自脚本，不具确定性，录制/回放对齐时必须排除。

错误响应带稳定的 `data.error_code`。未知执行、token 错误、会话过期统一返回 403 `CALLBACK_SESSION_NOT_AUTHORIZED`。开会话可能返回 503 `CALLBACK_SESSION_SLOTS_EXHAUSTED`（最多 4 个会话，持有 Bearer token 的脚本可能占用槽位）或 409 `CALLBACK_SESSION_CONFLICT`（该 id 已用其它 token 或白名单开启）。内核应把这两种情况都按沙箱故障处理。

运维说明：

- 会话只保存在单个 API 进程的内存中。沙箱 API 必须以单个 uvicorn worker 运行（不要经 `UVI_ARGS` 加 `--workers`）。API 重启后内核得到 403，脚本超时。
- 客户端调用超时后会删除自己的请求文件。如果内核此前已取走该请求，可能仍会执行，迟到的 `.res.json` 会留在 spool 中，直到 `DELETE /api/callbacks` 清理。

### Shell 完成与输出

`exec-command` 在进程退出且输出读取任务完成后返回 `completed`；命令是否成功由返回码判断。两个阶段共用原有的五秒总等待预算。任一阶段仍未完成时返回 `running`，可用 `read-shell-output` 查看已采集输出，或通过 `wait-process` 在请求指定的超时内再次等待。

等待请求超时或被取消后，后台仍继续采集输出。替换或移除 Shell 会话会停止旧读取任务，旧输出不会进入新命令的输出或控制台记录。输出读取失败时，`exec-command` 和 `wait-process` 会明确报错，不会携带残缺输出返回 `completed`。

### 路径 containment 与 sudo 转义

`FileService` 会将每个文件/目录路径与
`SANDBOX_ALLOWED_ROOTS = ("/home/ubuntu", "/tmp", "/workspace")`
（`app/services/file.py`）做校验。用 `os.path.realpath` 解析符号链接与
`..` 分量后，任何落在这些根目录之外的路径都会被拒绝，返回
`path outside sandbox allowed roots`（`app/services/file.py`）——与
API 侧 `source_validator.py` 相同的 `realpath` + `commonpath` 手法。
sudo 提权的文件读写通过 `sudo cat` / `sudo tee` 走 Shell，目标路径与任何
临时文件都经过 `shlex.quote()` 转义，避免恶意路径通过嵌套引号从命令字符串
中逃逸。相关测试见 `tests/test_file_path_containment.py`、
`tests/test_file_endpoints.py`、`tests/test_shell_service.py`。

## 本地开发

### 环境准备

```bash
pip install uv
uv sync --frozen
```

### 启动服务

在容器内或本地：

```bash
SANDBOX_ACCESS_TOKEN=replace-with-a-strong-local-token \
  uv run uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

## Docker 部署

沙箱服务通过根目录的 `docker-compose.yml` 统一部署。Dockerfile 在 `UV_INDEX_URL` 生效后执行 `uv sync --frozen`，依赖安装到 `/venv`，运行时通过 `PATH=/venv/bin` 解析 `uvicorn`。

`pip install uv` 与 `uv sync` 使用可覆盖的 build args（默认阿里云 PyPI、`UV_VERSION=0.13.6`、`UV_HTTP_TIMEOUT=300`）。npm 默认 `registry.npmmirror.com`。

```bash
docker compose build opencitadel-sandbox
```

默认生产路径使用动态沙箱。Deployment Settings 选择 Docker/Kubernetes Driver、镜像、网络、代理与 Namespace；活动 Operations Policy 在每次认证创建请求中携带 TTL 与资源限制。固定容器仅用于 `docker compose --profile fixed-sandbox` 或显式部署的外部沙箱服务。

镜像以 `ubuntu` 非 Root 用户运行，不授予 sudo 权限。当前 `fixed-sandbox` Compose Profile 没有注入 `SANDBOX_ACCESS_TOKEN`，所以 `/openapi.json` 健康检查可成功而数据面 API 仍返回 503；如需外部固定沙箱，必须显式注入 Token 并配置一致的调用方凭据。

### 运行时隔离与 Chromium 沙箱

以下配置只负责透传；在 gVisor/Kata/sysbox 主机上真实启动沙箱、以及其中 Chromium
自身沙箱是否可用，仍需在对应环境验证（`external_evidence_required`）。

- **Kubernetes**：Operations Policy 字段 `sandbox.runtime_class_name`（Helm 种子值
  `sandbox.runtimeClassName`，如 `gvisor`、`kata`；空 = 集群默认运行时）写入 Pod 的
  `runtimeClassName`。取值须为 DNS-1123 子域名（小写、≤253 字符、首尾不能是 `.`/`-`）。
  内核建 Pod 前先读取该 RuntimeClass：不存在时工具调用以 `RUNTIME_CLASS_MISSING`
  失败（终态、带类型的沙箱故障，诊断文本包含名称与 `kubectl get runtimeclass`），
  RBAC 不允许读取时为 `RUNTIME_CLASS_UNVERIFIABLE`；两种情况都不占配额、不建 Pod。
  检查过程中的其它错误（HTTP 429/5xx、传输错误、kubeconfig）为
  `RUNTIME_CLASS_PREFLIGHT_UNAVAILABLE`；预热池对这三种代码都按指数退避（上限 60 秒），
  代码变化时才记一次日志。
- **Docker / Compose**：`SANDBOX_RUNTIME` 选择 Docker 运行时。固定沙箱服务
  `opencitadel-sandbox` 使用 `runtime: ${SANDBOX_RUNTIME:-runc}`；动态沙箱（broker 或
  直连 Driver）读同一变量，空值保持 Docker daemon 默认。可选 `runc`（默认）、
  `sysbox-runc`（用户命名空间）、`runsc`（gVisor），非 runc 运行时需先安装并注册到
  Docker daemon。
- **Chromium**：`sandbox.chromium_sandbox` 按运行时决定是否传 `--no-sandbox`；
  `sandbox.runtime_class_user_namespaces` 是运维对「该运行时提供 Chromium 可用的用户
  命名空间」的声明。

| `chromium_sandbox` | `runtime_class_user_namespaces` | 结果                                                                 |
| ------------------ | ------------------------------- | -------------------------------------------------------------------- |
| `disabled`         | 任意                            | 传 `--no-sandbox`                                                    |
| `enabled`          | 任意                            | 从不传 `--no-sandbox`（`SANDBOX_CHROME_ARGS` 里带了也会去掉）        |
| `auto`（默认）     | `true`                          | 去掉 `--no-sandbox`，Chromium 保留自身沙箱                           |
| `auto`（默认）     | `false`                         | 保留 `--no-sandbox`，计入 `sandbox_chromium_sandbox_fallback_total` |

  `enabled` 而运行时无法承载 Chromium 沙箱时，浏览器会明确启动失败，不会静默回退。
  决策前会去掉 `SANDBOX_CHROME_ARGS` 中所有 `--no-sandbox` / `--no-sandbox=<值>` 写法，
  参数按 shell 规则解析并重新引用，带引号的参数保持完整。

  `sandbox_chromium_sandbox_fallback_total{reason="runtime_without_user_namespaces"}`
  在每次生成沙箱容器/Pod 配置、且 `auto` 解析为 `--no-sandbox` 时加一（显式 `disabled`
  不计）。它是配置计数，不是运行时探测：不会在镜像内试启动 Chromium。计数发生在生成配置
  的进程：Kubernetes 与直连 Docker 时为执行内核，设置 `SANDBOX_BROKER_URL` 时为沙箱 broker。

  **升级说明**：API/内核会在 broker 创建请求里携带 `chromium_sandbox` 与
  `runtime_class_user_namespaces`，而 broker 拒绝未知字段。`opencitadel-sandbox-broker`
  必须与 API、执行内核同一版本一起升级；旧 broker 会拒绝新内核的创建请求。

### 超时配置

沙箱闲置自动销毁时间通过环境变量配置（单位：分钟）：

```bash
SERVER_TIMEOUT_MINUTES=60   # 推荐（pydantic-settings 标准名）
```

执行内核从当前 Operations Policy 的 `ttl_minutes` 注入 `SERVER_TIMEOUT_MINUTES`；这不是 `SANDBOX_TTL_MINUTES` 环境变量覆盖项。

### 端口说明

在 Docker Compose 部署中，沙箱端口仅在容器网络内部可访问，不对外暴露：

- `8080` — FastAPI REST API，以及需携带 Bearer token 的反代 `ws://<ip>:8080/vnc`（VNC，桥接到
  x11vnc）与 `http://<ip>:8080/cdp`（Chrome DevTools；`/cdp/json/*` 与 `/cdp/devtools/...`）。
  这是沙箱网络内唯一可达的端口。
- `8222` / `5900` — Chrome DevTools 与 VNC RFB，仅绑定容器内 `127.0.0.1`。
