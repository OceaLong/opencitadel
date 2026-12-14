# 部署

[English](deployment.md)

OpenCitadel 提供两种部署形态：单机 Docker Compose（`docker-compose.yml`，由
`make quickstart` 驱动）和 Kubernetes Helm Chart（`deploy/helm/opencitadel`）。
两者运行同一组进程：无状态 API、以数据库为准的执行内核、一次性迁移、UI，
以及位于出站代理之后的隔离沙箱平面。PostgreSQL 是唯一事实来源；Redis 只用于
缩短唤醒延迟；对象存储保存文件和执行原文。

本文完整覆盖 Compose 部署（配置、域名与 HTTPS、迁移、健康检查、沙箱出站、
密钥、备份与恢复），并概述 Helm 路径。Chart 各项取值见
[Chart README](../../deploy/helm/opencitadel/README.zh-CN.md)。

![Compose 拓扑](../assets/diagrams/deploy-compose-topology.png)

## 进程与数据库角色

| 进程 | Compose 服务 | 入口 | PostgreSQL 登录角色 |
| --- | --- | --- | --- |
| 迁移（一次性） | `opencitadel-migrate` | `python -m app.migrate` | `POSTGRES_MIGRATION_USER`（默认 `opencitadel_migration_runtime`） |
| API | `opencitadel-api` | API 镜像默认命令 | `POSTGRES_USER`（默认 `opencitadel_app`） |
| 执行内核 | `opencitadel-execution-kernel` | `python -m app.execution_kernel_main` | `POSTGRES_KERNEL_USER`（默认 `opencitadel_execution_kernel_runtime`） |
| 沙箱 broker | `opencitadel-sandbox-broker` | `python -m app.infrastructure.external.sandbox.broker` | 无 |
| UI | `opencitadel-ui` | Next.js，监听 `:3000` | 无 |
| 网关 | `opencitadel-nginx` | `nginx:alpine` + `deploy/nginx/generate-config.sh` | 无 |

PostgreSQL 管理员（`POSTGRES_ADMIN_USER`，默认 `postgres`）只供数据库容器的初始化
脚本（`deploy/helm/opencitadel/files/postgres/init-app-role.sh`，挂载为
`/docker-entrypoint-initdb.d/10-opencitadel-app-role.sh`）和备份工具使用。
Compose 在 API 与内核的环境里显式清空管理员和迁移凭据，内核使用自己的登录角色而
不是 `POSTGRES_USER`。

内核负责命令准入、Run 决策、Activity、定时器、outbox 投递、投影器、自动化和维护
tick，不存在第二个 worker 服务。重启或扩容内核是安全的：claim 在 PostgreSQL 中
带 fencing。详见 [执行内核](../architecture/execution-kernel.zh-CN.md)。

## Compose 服务与 profile

没有 profile 的服务总会启动；可选服务通过 `.env` 中的 `COMPOSE_PROFILES`（逗号
分隔）或命令行 `--profile` 启用。`.env.example` 默认 `COMPOSE_PROFILES=local`。

| Profile | 服务 | 用途 |
| --- | --- | --- |
| （无） | `opencitadel-postgres` | `pgvector/pgvector:pg16`，数据卷 `postgres_data` |
| （无） | `opencitadel-redis` | `redis:7-alpine`，开启 AOF；密码取 `REDIS_PASSWORD` |
| （无） | `opencitadel-migrate`、`opencitadel-api`、`opencitadel-execution-kernel`、`opencitadel-ui`、`opencitadel-nginx` | 核心应用 |
| （无） | `opencitadel-sandbox-broker` | 唯一挂载 `/var/run/docker.sock` 的服务；`:8090` 上的 token 鉴权生命周期 API |
| （无） | `opencitadel-sandbox-egress` | Squid 代理 `:3128`，供沙箱和 MCP runner 出站 |
| `local` | `opencitadel-minio` | 内置对象存储（`STORAGE_PROVIDER=minio`） |
| `patrol` | `opencitadel-ops-collector` | 只读 Ops Patrol MCP 服务，`:8090`（ops 网络） |
| `actuator` | `opencitadel-ops-actuator` | 写权限受限的修复 MCP 服务，`:8091`（仅 ops 网络） |
| `demo` | `ops-console` | 示例工单后台，端口 `OPS_CONSOLE_PORT`（默认 `9099`） |
| `observability` | `opencitadel-otel-collector` | 本地 OTLP 接收端 `127.0.0.1:4317`，写入 `./tmp/otel` |
| `acceptance` | `acceptance-inference` | 确定性推理夹具，仅供 `make acceptance-e2e` |
| `fixed-sandbox` | `opencitadel-sandbox` | 固定沙箱容器，供 `scripts/tests/egress_allowlist_check.sh` 使用 |
| `mcp-runner-image` | `opencitadel-mcp-runner` | 只构建镜像，Compose 不启动；用 `docker compose build opencitadel-mcp-runner` 构建 |

网络：`opencitadel-network`（应用）、`opencitadel-ops-network`（API、内核到
Collector/Actuator）、`opencitadel-sandbox-network` 与
`opencitadel-mcp-runner-network`（均为 `internal: true`，除出站代理外无外网路由），
以及 `opencitadel-egress-network`（代理的出网一侧）。所有资源都带
`com.opencitadel.acceptance.project` / `com.opencitadel.acceptance.run` 标签
（默认 `none`），验收清理据此只选中自己创建的资源。

## 快速开始

```bash
make quickstart            # 即 bash scripts/quickstart.sh
bash scripts/quickstart.sh --demo
make configure             # 只写 .env，不启动任何服务
```

`scripts/quickstart.sh` 需要 Docker、Compose v2 且 daemon 可连通。它 source
`scripts/configure-local.sh` 后依次：

1. 首次运行时由 `.env.example` 生成 `.env`（权限 `0600`，经硬链接原子落盘），并为
   以下每一项生成互不相同的 64 位十六进制值：`API_KEY_SECRET`、
   `AUDIT_SIGNING_KEY`、`JWT_SECRET`、`SESSION_SECRET`、`SANDBOX_BROKER_TOKEN`、
   `SANDBOX_TOKEN_SEED`、`PUBLIC_CURSOR_SECRET`、
   `DATABASE_AUTHORIZATION_SIGNING_SECRET`、`METRICS_TOKEN`、
   `POSTGRES_ADMIN_PASSWORD`、`POSTGRES_MIGRATION_PASSWORD`、`POSTGRES_PASSWORD`、
   `POSTGRES_KERNEL_PASSWORD`、`REDIS_PASSWORD`、`MINIO_SECRET_KEY`、
   `OPS_COLLECTOR_TOKEN`、`OPS_ACTUATOR_TOKEN`、`BOOTSTRAP_ADMIN_PASSWORD`。同时写入
   `BOOTSTRAP_ADMIN_EMAIL`（默认 `admin@example.com`）和 `SECRETS_KEK`（48 字节随机数
   的 URL-safe base64），`SECRETS_KEK_ID=primary`。shell 中已导出的值优先于生成值。
2. 之后再运行时保留所有已存值。已有 `.env` 若不含任何安装密钥会被拒绝，而不是重新
   生成；缺少 `SECRETS_KEK` 时，仅在未设置 `SECRETS_KEK_ID` 的情况下补生成（否则直接
   停止，因为已存的集成密钥需要原 KEK）。
3. 从 `FRONTEND_BASE_URL` 推导网关配置（见 [域名与 HTTPS](#域名与-https)）；在原生
   Linux 且使用标准 socket 时，从 `/var/run/docker.sock` 读取 `DOCKER_SOCK_GID`。
4. 先构建 `opencitadel-sandbox`，再执行
   `docker compose up -d --build --wait --wait-timeout <QUICKSTART_WAIT_TIMEOUT_SECONDS>`
   （默认 300）。失败时打印 `ps --all` 以及 migrate、API、内核、Nginx 最近 80 行日志。
5. 带 `--demo` 时把 `local,patrol,demo` 写入 `.env` 的 profile，并在 API 容器内运行
   `python -m app.seed_demo`。可选的 `DEMO_INFERENCE_BASE_URL`、
   `DEMO_INFERENCE_CREDENTIAL`、`DEMO_INFERENCE_MODEL`、`DEMO_INFERENCE_PROVIDER`
   （默认 `openai`）从 API 容器环境读取，需写进 `.env`；配置后 seed 顺带注册推理
   Endpoint，留空则跳过。
6. 打印访问地址（默认 `http://localhost:8088`）、登录邮箱，以及仅在首次成功启动时
   打印一次的管理员初始密码。

首次登录后，在 **设置 → 推理管理** 中添加 Endpoint、Model 和 chat 绑定；推理没有
环境变量兜底。参见 [10 分钟自托管](../tutorials/01-self-host-10-minutes.zh-CN.md)。

`make build` 只构建沙箱、MCP runner、API、内核与 UI 镜像，不启动服务。stdio MCP
集成需要 runner 镜像：`docker compose build opencitadel-mcp-runner`（它属于
`mcp-runner-image` profile，quickstart 不会构建）。

## 配置

| 文件 | 作用 |
| --- | --- |
| `.env.example` | 复制为 `.env` 的精简模板：`OPENCITADEL_ENV_FILE`、`COMPOSE_PROJECT_NAME`、`COMPOSE_PROFILES`、`ENV`、`STORAGE_PROVIDER`、`FRONTEND_BASE_URL`、执行对象保留期 |
| `.env` | 私有安装文件。Compose 用它做变量插值，migrate、API、内核通过 `env_file: ${OPENCITADEL_ENV_FILE:-.env}` 加载 |
| `.env.api` | 可选的 API 专用文件（`OPENCITADEL_API_ENV_FILE`），放证据签名密钥预置值；预置值绝不放进 `.env` |
| `deploy/config/.env.reference` | 所有可选覆盖项的注释版参考。只把需要的行复制进 `.env`，不要整份加载 |

环境变量只描述拓扑、身份、凭据和端点。运行行为（知识库处理、审批、沙箱运行时类、
出站模式、Patrol 准入等）存放在 PostgreSQL 中的类型化 Runtime Policy 版本里，通过
**设置 → 运行时策略** 或 `/api/runtime-policies` 修改。迁移在空库上写入首个
Execution / Operations Policy 头版本，后续迁移保留已有头版本。

最常改动的配置：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `FRONTEND_BASE_URL` | `http://localhost:8088` | 公开 Origin。OAuth 回调（`/api/auth/oauth`）和 `COOKIE_SECURE` 跟随它，除非显式设置 |
| `ENV` | `development` | `production` 启用严格密钥校验（见下） |
| `STORAGE_PROVIDER` | `minio` | 腾讯云 COS 用 `cos`，并填 `COS_SECRET_ID`、`COS_SECRET_KEY`、`COS_REGION`、`COS_BUCKET`；此时 `COMPOSE_PROFILES` 去掉 `local` |
| `MINIO_PUBLIC_ENDPOINT` | 空 | 模型可直接抓取图片的地址；留空则图片以 base64 内联 |
| `TRUSTED_PROXY_CIDRS` | `127.0.0.1/32,::1/128` | 允许携带 `X-Forwarded-For` 的对端；显式设为空则不信任任何对端 |
| `OUTBOUND_ALLOWED_PORTS` | `80,443,8080,8443,8090,8091,11434` | API/内核出站客户端可连接的端口 |
| `OUTBOUND_PRIVATE_HOST_ALLOWLIST` | 空 | 精确的私网主机名（例如内部 Ollama） |
| `CORS_ORIGINS` | 空 | 默认经 Nginx 同源访问 |
| `SEARCH_PROVIDER` | `bing_html` | `searxng`（`SEARCH_ENDPOINT`）、`tavily` / `bing_api`（`SEARCH_API_KEY`）或 `none` |
| `SMTP_HOST` … `SMTP_USE_TLS` | 空 | 开启定时任务的邮件通知通道 |
| `GOOGLE_CLIENT_ID` / `GITHUB_CLIENT_ID`（及 secret） | 空 | 开启对应 SSO 按钮 |
| `OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` | `90` | 应用排水窗口 |
| `OPENCITADEL_STOP_GRACE_PERIOD` | `120s` | API 与内核的 Compose `stop_grace_period` |
| `EXECUTION_OBJECT_RETENTION_DAYS` | `30` | 私有执行原文；pin、录制与未决副作用优先于时长 |

`ENV=production` 时，`DeploymentSettings`（`api/core/config.py`）在以下条件不满足时
拒绝启动：`API_KEY_SECRET`、`JWT_SECRET`、`SESSION_SECRET`、`AUDIT_SIGNING_KEY`
非占位值、至少 32 字符且互不相同；已设置 `SECRETS_KEK` 且与上述密钥不同；
`SANDBOX_TOKEN_SEED`（以及设置了 `SANDBOX_BROKER_URL` 时的 `SANDBOX_BROKER_TOKEN`）
至少 32 字符；`COOKIE_SECURE` 为 true（即 HTTPS Origin）；数据库密码至少 16 字符；
`REDIS_PASSWORD` 至少 16 字符；`STORAGE_PROVIDER=minio` 时两个 MinIO 密钥都不是
`minioadmin`；迁移进程显式配置了迁移凭据；设置了管理员邮箱时其初始
密码至少 12 字符；`TRUSTED_PROXY_CIDRS` 不含宽泛私网段（请填写入口代理的精确地址或
/24 及更窄的子网）。

## 域名与 HTTPS

网关是 `opencitadel-nginx`。其入口钩子 `deploy/nginx/generate-config.sh` 从
`deploy/nginx/templates/` 选一个模板渲染到 `nginx_conf` 卷：

- `HTTPS_ENABLED=false`（默认）：`default.http.conf.template`，监听容器 80 端口；
  `OPENCITADEL_DOMAIN` 为空时变成 `server_name _`。
- `HTTPS_ENABLED=true`：`default.https.conf.template`。80 端口 `301` 跳转到公开
  Origin；443 端口用 `/etc/letsencrypt/live/${OPENCITADEL_DOMAIN}/fullchain.pem`
  与 `privkey.pem` 终止 TLS 1.2/1.3，并加 HSTS。`OPENCITADEL_DOMAIN` 为空或跳转
  Origin 不是合法 `https://` Origin 时启动失败。

`make quickstart` 从 `FRONTEND_BASE_URL` 推导网关配置，`.env` 中的显式值优先：

| 推导值 | `http://host:port` Origin | `https://host:port` Origin |
| --- | --- | --- |
| `NGINX_PORT`（宿主 → 80） | URL 端口（缺省 80） | `80` |
| `NGINX_HTTPS_PORT`（宿主 → 443） | `8443` | URL 端口（缺省 443） |
| `OPENCITADEL_DOMAIN` | URL 主机名 | URL 主机名 |
| `HTTPS_ENABLED` | `false` | `true` |

直接 `docker compose up` 不做这一推导，使用 Compose 默认值（`NGINX_PORT=8088`、
`NGINX_HTTPS_PORT=443`），不走 quickstart 时需自行设置端口与域名覆盖。

为域名启用 HTTPS：

1. DNS 指向主机，放通 80 与 443 端口。
2. 准备证书（例如在 80 端口空闲时执行
   `certbot certonly --standalone -d citadel.example.com`），确保
   `/etc/letsencrypt/live/citadel.example.com/` 存在。渲染 Nginx 配置不会申请证书。
3. 在 `.env` 中设置：

   ```dotenv
   FRONTEND_BASE_URL=https://citadel.example.com
   LETSENCRYPT_DIR=/etc/letsencrypt
   ENV=production
   TRUSTED_PROXY_CIDRS=<前面还有代理时填其精确地址>
   ```

   `LETSENCRYPT_DIR` 以只读方式挂载到 `/etc/letsencrypt`；默认是仓库内的空占位目录
   `deploy/nginx/letsencrypt/`。
4. 再次运行 `make quickstart`（已有密钥保持不变）。
5. 验证：

   ```bash
   curl -I http://citadel.example.com           # 301 到 https://citadel.example.com/
   curl -I https://citadel.example.com/api/health/ready
   docker compose exec opencitadel-nginx cat /etc/nginx/conf.d/default.conf
   ```

回退时把 `FRONTEND_BASE_URL` 改回 HTTP Origin，删除显式的 `HTTPS_ENABLED`、
`OPENCITADEL_DOMAIN`、`COOKIE_SECURE`、`OAUTH_REDIRECT_BASE` 与端口覆盖，`ENV` 改为
非 production，再运行 quickstart。证书续期后执行
`docker compose restart opencitadel-nginx` 生效。

两个模板都下发 `X-Content-Type-Options`、`Referrer-Policy` 和带
`frame-ancestors 'none'` 的 CSP；只有 HTTPS 下发 HSTS。`/api/` 关闭缓冲、读写超时
86400 秒，以支持 SSE 与 VNC WebSocket。详见 [Nginx 网关](../../deploy/nginx/README.zh-CN.md)。

## 数据库迁移

`python -m app.migrate`（`api/app/migrate.py`）每次部署运行一次：

1. 获取 PostgreSQL advisory lock，使并发部署者（Helm 的 API initContainer）串行执行。
2. 对 `api/alembic/versions` 执行 `alembic upgrade head`（单一谱系，从
   `0001greenfield_initial` 到 `0070delegated_usage_summary`）。
3. 若不存在则写入 Runtime Policy 头版本与执行定义头版本。

API 启动时检查数据库是否处于 Alembic head，不是则快速失败（`api/app/main.py`）。
Compose 中 API 与内核等待 `opencitadel-migrate` 成功结束后才启动。

角色在首次迁移前创建。全新数据卷上，初始化脚本创建扩展 `vector`、`uuid-ossp`、
`pgcrypto`、`pg_trgm`；NOLOGIN 组角色 `opencitadel_execution_api` 与
`opencitadel_execution_kernel`；以及三个互不相同的登录角色（迁移、API、内核），全部
`NOSUPERUSER NOBYPASSRLS`。迁移角色获得数据库与 schema 的 `CREATE`（用于在临时
schema 中校验固定 DDL），运行时角色没有。脚本拒绝管理员、迁移、API、内核之间出现
相同用户名或密码。外部数据库需预先创建等价角色并检查：

```sql
SELECT rolname, rolsuper, rolbypassrls FROM pg_roles
WHERE rolname IN ('opencitadel_app', 'opencitadel_execution_kernel_runtime',
                  'opencitadel_migration_runtime');
```

初始化脚本只在空数据目录上运行。事后修改 `.env` 中的角色密码不会同步到 PostgreSQL。

## 健康检查与关停

| 组件 | 探针 | 含义 |
| --- | --- | --- |
| API | `GET /api/health/live` | 事件循环可服务时返回 `{"status":"live"}` |
| API | `GET /api/health/ready` | 完整 `ApiRuntime` 构建后才返回 `200 ready`；之前及排水期间返回 `503 not_ready`（Compose healthcheck） |
| API | `GET /api/status` | 依赖诊断（PostgreSQL、Redis 等）；任一组件异常返回 `503`。不是探针 |
| 内核 | `python -m app.execution_kernel_health liveness` | 心跳标记（`/tmp/opencitadel-execution-kernel.health`）新于 `EXECUTION_KERNEL_HEALTH_MAX_AGE_SECONDS`（30） |
| 内核 | `python -m app.execution_kernel_health readiness` | 存活 + Runtime Policy 就绪 + 以内核角色连接 + 执行表存在且仅有追加权限（Compose healthcheck） |
| UI | `:3000` 上的 `GET /healthz` | Next.js 进程 |
| Broker | `:8090` 上的 `GET /healthz` | broker 进程 |
| 出站代理 | TCP `3128` 且状态文件不是 `reload_failed` | Squid 正常接受连接 |

收到 `SIGTERM` 后 API 撤回就绪、内核停止 claim 新工作，然后两者最多等待
`OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS`（90）让在途工作完成。平台宽限期必须更长：
Compose 用 `stop_grace_period: 120s`；Helm 用 `shutdown.timeoutSeconds: 90` 与
`shutdown.terminationGracePeriodSeconds: 120`，宽限期更小时拒绝渲染。

常用命令：

```bash
docker compose ps
docker compose logs -f opencitadel-migrate opencitadel-api opencitadel-execution-kernel
curl -s http://localhost:8088/api/health/ready
```

保留数据重建容器：保持 `.env` 与项目名不变，执行
`docker compose down && make quickstart`。`down --volumes` 会删除安装数据。

## 沙箱平面与出站

只有 `opencitadel-sandbox-broker` 挂载 Docker socket。它以 uid 10001 运行，通过
`DOCKER_SOCK_GID` 加入 socket 所属组（默认 `0`，适配 Docker Desktop；原生 Linux 上
quickstart 自动探测）。API 与内核通过 `SANDBOX_BROKER_URL` + `SANDBOX_BROKER_TOKEN`
调用它，从不接触 socket。每个沙箱的数据面 token 为
`HMAC(SANDBOX_TOKEN_SEED, sandbox_id)`，由 API 与内核计算，种子不进入沙箱。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `SANDBOX_DRIVER` | `docker` | Helm 使用 `kubernetes` |
| `SANDBOX_IMAGE` | `opencitadel-sandbox` | 由 quickstart 构建 |
| `SANDBOX_NETWORK` | `<project>_opencitadel-sandbox-network` | 保持为空；写裸网络名会报 "network not found" |
| `SANDBOX_RUNTIME` | 空（daemon 默认） | `runc`、`sysbox-runc` 或 `runsc`，需先在 daemon 注册 |
| `MCP_RUNNER_IMAGE` | `opencitadel-mcp-runner`（Compose） | 为空则禁用 stdio MCP（`MCP_RUNNER_NOT_CONFIGURED`） |
| `MCP_STDIO_IN_PROCESS` | `false` | `true` 在内核进程内启动 stdio 服务，仅限开发 |
| `MCP_RUNNER_MAX_RUNNERS` 等 | 见 `.env.reference` | 单个 runner 的内存、CPU、pids、空闲、寿命与会话上限 |

`SANDBOX_RUNTIME_CLASS_NAME`、`SANDBOX_RUNTIME_CLASS_USER_NAMESPACES`、
`SANDBOX_CHROMIUM_SANDBOX` 只作为首个 Operations Policy 头的种子值。

沙箱与 MCP runner 位于内部网络，唯一出口是 `opencitadel-sandbox-egress`（Squid，
`deploy/squid/squid.conf`）。Squid 先拒绝非安全端口（允许 80、443、8080、8443）、
443/8443 以外的 `CONNECT`、`.localhost`/`.local`/`.internal` 与元数据主机名，以及私网、
回环、链路本地、CGNAT、文档、基准测试（`198.18.0.0/15`）和组播地址段；然后 include
一个由 Operations Policy 字段 `egress_proxy.mode` 决定的部署级文件：

- `denylist`（默认）：其余目的地全部放行。
- `allowlist`：只放行 `source_access.url_allowlist` 中的主机及其子域；列表为空则拒绝
  全部出站。

API 渲染该 include 并发布（Compose 中 `EGRESS_POLICY_PUBLISHER=file` 写入共享卷
`squid-conf-d`；Helm 中写 ConfigMap），时机为启动时、每次发布 Operations Policy 时，
以及每 300 秒 ±20% 一次以修复漂移；发布记审计 `runtime_policy.egress_proxy.publish`。
`deploy/squid/entrypoint.sh` 每 `EGRESS_CONF_POLL_SECONDS`（5）秒轮询该文件，逐行
校验、执行 `squid -k parse` 后安装为 `/tmp/opencitadel-egress/allowlist.conf` 并发送
`SIGHUP`。被拒绝的文件记日志，原 include 继续生效；reload 失败写入
`reload_failed`，使 healthcheck 失败。尚无合法 include 时由 `EGRESS_PROXY_MODE` 播种
（`allowlist` 播种为全部拒绝），请与策略模式保持一致。已建立的 `CONNECT` 隧道在
reconfigure 后仍保持，需要立即切断时重启代理。

两个脚本可检查运行中的栈：`scripts/tests/egress_allowlist_check.sh`（需要
`COMPOSE_PROFILES=local,fixed-sandbox`）和 `scripts/tests/mcp_runner_compose_check.sh`
（需要 runner 镜像）。DNS 对公网域名返回 `198.18.0.0/15` 地址的主机（部分 VPN/TUN
工具）会按设计被拦截。参见 [安全](../architecture/security.zh-CN.md)。

## 密钥与轮换

已有数据库绝不能重新生成 `.env`：存量数据由这些值加密或签名。请把 `.env`（以及
`.env.api`）与数据分开备份到密钥管理系统。

| 密钥 | 保护对象 | 轮换方式 |
| --- | --- | --- |
| `API_KEY_SECRET`（`API_KEY_SECRET_ID`） | 推理凭据信封（`fernet_v2`） | 旧值放入 `API_KEY_PREVIOUS_SECRETS`（`{"<id>":"<old>"}`），设置新 id 与新值，重启 API 与内核，逐个重新保存推理 Endpoint，最后删除旧项 |
| `JWT_SECRET` | 访问令牌 | 旧值放入 `JWT_PREVIOUS_SECRETS`，直到在途令牌过期 |
| `AUDIT_SIGNING_KEY`（`AUDIT_SIGNING_KEY_ID`） | 审计链 HMAC | 旧值放入 `AUDIT_PREVIOUS_SIGNING_KEYS` |
| `DATABASE_AUTHORIZATION_SIGNING_SECRET` | RLS 授权上下文（`app.auth_signature`）；为空回退 `SESSION_SECRET` | 数据库在首次迁移时记录其副本。修改后运行 `python -m app.rotate_db_signing_secret`，再重启 API 与内核 |
| `PUBLIC_CURSOR_SECRET` | SSE 游标；为空由 `API_KEY_SECRET` 派生 | 直接替换，旧游标失效 |
| `SECRETS_KEK`（`SECRETS_KEK_ID`） | `integration_secrets` 与已存的证据签名密钥 | 见下文 |
| `SANDBOX_BROKER_TOKEN`、`SANDBOX_TOKEN_SEED`、`METRICS_TOKEN`、`OPS_*_TOKEN` | 内部服务鉴权 | 替换后重启相关服务 |

KEK 轮换（平台管理员）：

1. 设置新的 `SECRETS_KEK` 与新的 `SECRETS_KEK_ID`，把旧的 id/key 放入
   `SECRETS_PREVIOUS_KEKS`，下发到每一个 API 与内核进程。
2. `GET /api/admin/secrets/kek` 按 key id 报告行数以及是否有轮换在运行。
3. `POST /api/admin/secrets/kek/rotate`，请求体 `{"confirm_kek_id": "<新 id>"}`，
   分批（`batch_size` 默认 200，可选 `max_rows`）以当前 KEK 重新加密；重复调用直到
   `complete`。确认 id 不符、并发轮换、密钥不匹配分别返回
   `KEK_ROTATION_CONFIRMATION_MISMATCH`、`KEK_ROTATION_IN_PROGRESS`、
   `KEK_KEY_MISMATCH`。每次调用记审计 `admin.kek_rotation`。
4. 状态显示完成后才删除旧 KEK，然后重启。

证据包 Ed25519 密钥由 API 首次启动时生成，以 `SECRETS_KEK` 加密存储。预置密钥
（`EVIDENCE_SIGNING_PRIVATE_KEY_B64`、`EVIDENCE_SIGNING_KEY_ID`）只放 `.env.api`，
轮换时使用新 key id。公钥由 `GET /api/compliance/signing-keys` 提供，证据包可用
`python scripts/verify_evidence_package.py` 离线校验。证据锚定（`EVIDENCE_ANCHOR`、
`EVIDENCE_ANCHOR_URL`）与内容预算（`EVIDENCE_MAX_CONTENT_BYTES`）属于 API 配置。
信任模型见 [治理](../architecture/governance.zh-CN.md)。

## 可观测性

`METRICS_TOKEN` 保护 `GET /api/metrics`（`Authorization: Bearer …`；未设置 token 时
返回 404）。内核在 `EXECUTION_KERNEL_METRICS_PORT`（默认 `9108`，`0` 关闭；无 token
时只监听 loopback）暴露 Prometheus 指标。OpenTelemetry 导出默认关闭，需同时设置
`OTEL_ENABLED`、`OTEL_SERVICE_NAME`、`OTEL_EXPORTER_ENDPOINT`；`observability`
profile 提供本地 collector `http://opencitadel-otel-collector:4317`（先让 `./tmp/otel`
可写）。指标、告警与面板见 [可观测性](observability.zh-CN.md)。

## Kubernetes（Helm）

```bash
helm lint deploy/helm/opencitadel --set publicUrl=https://citadel.example.com
helm upgrade --install opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --create-namespace \
  --set publicUrl=https://citadel.example.com
```

Chart 默认 `env.ENV=production`、`SANDBOX_DRIVER=kubernetes`，内置单副本
PostgreSQL、Redis、MinIO，API 与内核各两副本并带 HPA，启用 NetworkPolicy 与出站代理。
迁移作为 API Deployment 的 initContainer 运行（`migrate.enabled`）。没有 HTTPS
Origin（`publicUrl`、`env.FRONTEND_BASE_URL` 或启用的 `ingress.host`）时生产渲染失败。
凭据首次安装时生成到按角色拆分的 Secret，升级时复用；`helm template` 无法查询已有
Secret，需显式传入或使用 `existingSecrets`。NOTES 会给出读取首个管理员登录信息的命令。
Ingress 默认关闭：把 `/api` 路由到 `<release>-api:8000`，`/` 路由到
`<release>-ui:3000`。以下可选开关默认都关闭：`pdb.enabled`（API 与内核的
PodDisruptionBudget）、`monitoring.serviceMonitor` / `monitoring.prometheusRule` /
`monitoring.grafanaDashboards`（见[可观测性](observability.zh-CN.md)）、
`observability.otel.*`（对应 `OTEL_*` 变量）、`evidenceSigning.*`（仅注入 API 的证据
签名密钥预置）和 `backup.enabled`。完整取值见 [Chart README](../../deploy/helm/opencitadel/README.zh-CN.md)。
Ops Collector 与 Actuator 也可用 `deploy/kustomize/` 单独部署，见
[Ops Patrol 运维](ops-patrol.zh-CN.md)。

## 主机准备

单台 Ubuntu 主机可用 root 运行 `deploy/scripts/host-tune.sh`：把
`somaxconn`/`tcp_max_syn_backlog` 设为 65535、`vm.swappiness=10`，创建 4 GiB swap
文件，Docker JSON 日志按 100 MB × 3 轮转并重启 Docker。
`deploy/scripts/verify-host-health.sh before|after` 记录内存、swap、`vmstat` 和容器
快照。参见 [部署脚本](../../deploy/scripts/README.zh-CN.md)。

## 备份与恢复（Compose）

```bash
bash scripts/backup.sh backups/2026-12-11          # 默认：backups/<时间戳>
bash scripts/verify-backup.sh backups/2026-12-11
bash scripts/restore.sh backups/2026-12-11 restore_drill_20261211
```

三个脚本都封装 `scripts/backup_tool.py`（只依赖标准库和 Docker CLI）。在仓库根目录、
使用与运行中栈相同的 `.env` 和 `COMPOSE_PROJECT_NAME` 执行；工具总会附加
`--profile local`。

备份：

- 只支持内置 MinIO（`STORAGE_PROVIDER=minio`、`MINIO_ENDPOINT=opencitadel-minio:9000`、
  `/data` 为命名卷）。COS、外部 MinIO 和 bind mount 会被拒绝，需要使用存储方自己的
  快照流程。
- 目标目录必须不存在，以 `0700` 创建。
- 停止除 PostgreSQL、Redis 外所有运行中的服务（需要维护窗口），然后写入
  `postgres.dump`（`pg_dump -Fc`）、`roles.sql`（`--roles-only --no-role-passwords`）、
  `table-counts.tsv` 和 `minio-data.tar.gz`（经 `alpine:3.20` 打包，可用
  `OPENCITADEL_BACKUP_ARCHIVE_IMAGE` 覆盖）。停止的服务在 `finally` 中重新启动，
  失败或 `SIGTERM` 时同样执行。
- `manifest.json`（version 1）记录大小、SHA-256、对象索引与源镜像。只有所有步骤与
  重启都成功才标 `complete`，否则为 `partial`。
- 不备份 Redis、沙箱文件和密钥。

`verify-backup.sh` 离线校验 manifest 与各文件。`restore.sh` 先校验，再要求一个
不同于源项目的全新 `restore_<name>` 目标；创建新数据卷和无网络的独立 PostgreSQL
容器，用随机恢复超级用户恢复角色与 dump，逐表比对行数，把对象解压到空卷并比对对象
索引。结果写入 `restore-<target>.json`，状态 `payload_verified`，
`application_smoke_verified: false`；容器停止、数据卷保留。这是恢复演练，不是切换：
请把数据卷挂到另一个隔离项目，从密钥管理系统重新设置角色密码，保留原加密与签名密钥，
并在接受前检查登录、会话历史、一份知识库文档、一份已导出的证据包和待处理审批。

Helm 的 `backup.enabled` CronJob 只是把数据库 `pg_dump` 到 PVC（`backup.schedule`
默认 `0 2 * * *`，`backup.retention` 保留 7 份）。备份工具的回归测试
无需 Docker：
`python3 -m unittest discover -s scripts/tests -p test_backup_tooling.py -v`。

## 发布镜像

发布 tag 会构建、扫描（Trivy）并推送 9 个镜像，附带 SBOM 与 provenance 证明：`api`、
`execution-kernel`、`migrate`、`sandbox-broker`、`ui`、`sandbox`、`mcp-runner`、
`ops-collector`、`ops-actuator`（`.github/workflows/release.yml`）。Chart 使用
`api`（也用于 migrate initContainer）、`execution-kernel`、`ui`、`sandbox`、
`mcp-runner`、`ops-collector`、`ops-actuator`；broker 只用于 Compose。请按 digest
部署。`acceptance-inference` 夹具从不发布，只存在于 Compose `acceptance` profile。

## 恢复被隔离的 owner scope

规划器反复失败导致内核隔离 Run 后，管理员可在管理后台首页（`/admin`）的
**执行恢复** 卡片中提交 owner scope（`user:<id>` 或 `team:<id>`）和原因，或用内核
凭据运行 `python -m app.rebuild_execution_projection --scope user:<id>`。恢复会重放
原始事件，只释放校验通过的 Run，绝不重放结果未知的外部写入。参见
[执行内核](../architecture/execution-kernel.zh-CN.md)。
