# 教程 1：自托管 OpenCitadel

[English](01-self-host-10-minutes.md)

本教程在一台机器上从全新克隆走到第一个 Agent 任务：用 `make quickstart`
启动本地 Compose 栈，以初始管理员登录，接入一个对话模型，然后在沙箱里跑一个任务。
这是本地评估环境；生产加固见[部署指南](../operations/deployment.md)。

## 准备工作

- Docker Engine 或 Docker Desktop，带 Compose v2。`docker info` 必须成功；
  缺少 Docker、Compose v2 或守护进程未运行时脚本会直接报错退出。
- `openssl` 或可读的 `/dev/urandom`（用于生成密钥）。
- 一个能访问到的推理端点：托管服务的 API Key（OpenAI、Anthropic、Gemini、
  Azure OpenAI）或本机 Ollama。Agent 任务要求模型支持工具调用。
- 首次冷构建的时间：基础镜像、浏览器/系统包和语言依赖只下载一次，网络慢时
  可能超过十分钟；之后启动复用缓存层。

## 1. 启动

```bash
git clone https://github.com/OceaLong/opencitadel.git
cd opencitadel
make quickstart
```

`make quickstart` 执行 `scripts/quickstart.sh`，它先 source
`scripts/configure-local.sh`，然后：

1. **创建私有 `.env`**（权限 `0600`）：不存在时从 `.env.example` 生成，
   随机生成各项独立密钥，包括 `BOOTSTRAP_ADMIN_PASSWORD` 和集成凭据主密钥
   `SECRETS_KEK`（同时写入 `SECRETS_KEK_ID=primary`），并写入
   `BOOTSTRAP_ADMIN_EMAIL`（默认 `admin@example.com`）。已有 `.env` 永不重新生成，
   每次重跑都保留已存的密钥。
2. **构建沙箱镜像**：`docker compose build opencitadel-sandbox`。内核每个任务
   用这个镜像起一个沙箱容器。
3. **启动整个栈**：`docker compose up -d --build --wait --wait-timeout <秒数>`，最多等待
   `QUICKSTART_WAIT_TIMEOUT_SECONDS`（默认 `300`）秒，直到所有服务健康、迁移完成。
4. **打印登录信息**。

输出末尾大致如下：

```text
OpenCitadel is ready.
  URL: http://localhost:8088
  Login: admin@example.com
  First administrator password: <64 位十六进制>
After login, add an endpoint, model and chat binding in Settings → Inference.
Optional deployment settings: deploy/config/.env.reference
```

生成的密码只在第一次成功启动时打印。之后再跑会显示
`Password: stored BOOTSTRAP_ADMIN_PASSWORD in <路径>/.env (or your configured identity provider).`，
忘了就去 `.env` 里查。

如果没有就绪，脚本会打印 `docker compose ps --all` 以及
`opencitadel-migrate`、`opencitadel-api`、`opencitadel-execution-kernel`、
`opencitadel-nginx` 最近 80 行日志。排除问题后重跑 `make quickstart`，
已保存的凭据会继续沿用。

只想生成 `.env` 不启动容器，用 `make configure`。可选覆盖项见
`deploy/config/.env.reference`。

### 默认值的含义

| 配置 | Quickstart 取值 | 作用 |
| ---- | --------------- | ---- |
| `ENV` | `development` | 开发模式，不要直接对公网暴露 |
| `COMPOSE_PROFILES` | `local` | 启动自带的 MinIO 对象存储 |
| `STORAGE_PROVIDER` | `minio` | 产物和上传文件写入自带 MinIO |
| `FRONTEND_BASE_URL` | `http://localhost:8088` | 对外地址；quickstart 据此推导 nginx 端口和 HTTPS 开关 |

由于地址是 localhost 上的明文 HTTP，不要求安全 Cookie。任何多人共用或公网部署，
先按[部署指南](../operations/deployment.md)中配置与密钥、HTTPS 的章节处理。

### 健康检查

```bash
curl -fsS http://localhost:8088/api/health/live
curl -fsS http://localhost:8088/api/health/ready
```

`live` 表示 API 进程存活；`ready` 表示其运行时依赖可用。

## 2. 登录

打开打印出来的地址（默认 <http://localhost:8088>），用 `BOOTSTRAP_ADMIN_EMAIL`
和生成的密码登录。初始账号是全局管理员，能看到全部设置页签。

## 3. 接入对话模型

推理配置分三层，全部显式：**端点**（Endpoint）持有 Provider、Base URL 和凭证；
带类型的**模型**挂在端点下；**用途绑定**为每种用途选定模型。完整模型见
[推理](../architecture/inference.zh-CN.md)。

打开账号菜单 → **系统设置** → **推理管理**（左侧导航栏的设置图标直达同一页签），然后：

1. **新增端点**：填端点名称，选 Provider（`OpenAI`、`Anthropic`、`Gemini`、
   `Ollama` 或 `Azure OpenAI`），填 Base URL 和凭证。
2. 在该端点下**新增模型**：显示名称、Provider 侧的模型名，模型类型选 `chat`。
   可点**探测**确认端点可用。
3. 在**用途绑定**里，把**对话**绑定到这个模型。

凭证只保存在服务端，之后不会再回显，端点上只显示"已配置凭证"。在对话模型可用之前，
首页会提示"请先配置模型"。

第一个任务只需要这些。知识库不需要额外模型即可使用（文本解析 + 关键词检索）；
向量、重排、GraphRAG、OCR 都是可选项，见[教程 2](02-internal-knowledge-base.zh-CN.md)。

## 4. 跑第一个任务

在**对话**首页输入一个任务，例如：

> 总结企业 AI Agent 的三个主要趋势，并把结果保存为 report.md

从首页发起的会话以 **Agent** 模式运行：Agent 先规划，再在隔离沙箱里调用工具，
并实时流式展示步骤。生成的文件作为会话产物出现。需要人工审批的工具调用会停在
会话里的审批卡片上，同时出现在**待我审批**（页头提示，路由 `/approvals`）；
详见[治理](../architecture/governance.zh-CN.md)。

## 可选：用 Ollama 跑本地模型

1. 在宿主机安装 Ollama，拉取一个支持工具调用的模型。
2. 在 `.env` 里把宿主网关加入私有出站白名单（精确主机名，不支持通配）：

   ```bash
   OUTBOUND_PRIVATE_HOST_ALLOWLIST=host.docker.internal
   ```

   端口 `11434` 已在默认 `OUTBOUND_ALLOWED_PORTS`
   （`80,443,8080,8443,8090,8091,11434`）中。API 和内核容器已把
   `host.docker.internal` 映射到宿主网关。
3. 重跑 `make quickstart` 让配置生效。
4. 新增端点，Provider 选 `Ollama`，Base URL 填
   `http://host.docker.internal:11434/v1`，再加一个 `chat` 模型并绑定对话用途。

只用本地推理并不等于整套离线：网页浏览、依赖下载、外部集成仍然需要网络。

## 可选：演示数据

```bash
bash scripts/quickstart.sh --demo
```

它会把 `local`、`patrol`、`demo` 三个 Compose profile 写进 `.env`，栈就绪后在
API 容器里执行 `python -m app.seed_demo`。如果希望种子数据顺带注册推理端点，先在
`.env` 中设置 `DEMO_INFERENCE_BASE_URL`、`DEMO_INFERENCE_CREDENTIAL`、
`DEMO_INFERENCE_MODEL`、`DEMO_INFERENCE_PROVIDER`。完整演示流程见
[教程 7](07-ten-minute-governance-demo.zh-CN.md)，巡检部分见
[教程 6](06-ops-patrol.zh-CN.md)。

## 常见问题

| 现象 | 检查什么 |
| ---- | -------- |
| `ERROR: Docker daemon is unavailable` | 启动 Docker Desktop / Docker Engine 后重跑 |
| `ERROR: Existing .env has no installation secrets` | 放着一份手工复制的模板；全新安装就先挪走，已有数据库则恢复原来的 `.env` |
| `SECRETS_KEK is missing but SECRETS_KEK_ID is set` | 集成凭据主密钥丢了，需要恢复；quickstart 不会生成新密钥，因为已存的集成凭据依赖它 |
| 启动超时 | 机器慢就调大 `QUICKSTART_WAIT_TIMEOUT_SECONDS`；看打印出的日志，尤其是 `opencitadel-migrate` |
| 提示"请先配置模型" | 没有生效的对话绑定，完成第 3 步 |
| Agent 第一次调模型就失败 | 探测模型；检查凭证，以及模型是否支持工具调用 |
| 连不上 Ollama | 确认设置了 `OUTBOUND_PRIVATE_HOST_ALLOWLIST=host.docker.internal` 并已重启；Ollama 在宿主机上监听 |

## 下一步

- [教程 2：内部知识库](02-internal-knowledge-base.zh-CN.md)
- [教程 3：MCP 集成](03-mcp-integrations.zh-CN.md)
- [部署指南](../operations/deployment.zh-CN.md)
