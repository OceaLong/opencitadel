# 部署指南

[English](deployment.md)

OpenCitadel 只部署一个无状态 API 与一个数据库权威执行内核。PostgreSQL 是必需组件；
Redis 只降低唤醒延迟。当前 Schema 使用从 `0001greenfield` 到
`0030evaluation_judge_history` 的单一绿地迁移链，包含执行、分析和评测的增量迁移。
应部署到新数据库，由 `app.migrate` 升级至当前 Head，不导入早期开发 Catalog。

## 进程

| 进程      | Compose 服务                   | 数据库凭据                            |
| --------- | ------------------------------ | ------------------------------------- |
| Migration | `opencitadel-migrate`          | `POSTGRES_MIGRATION_*`                |
| API       | `opencitadel-api`              | `POSTGRES_USER` / `POSTGRES_PASSWORD` |
| 执行内核  | `opencitadel-execution-kernel` | `POSTGRES_KERNEL_*`                   |
| UI        | `opencitadel-ui`               | 无                                    |

PostgreSQL 管理员凭据用于初始化及可选的 Helm 数据库备份 Job；API 与执行内核运行时容器不得接收。执行内核运行 Command Inbox、
Run 决策、Activity、Timer、Outbox、正式投影、自动化与维护 Tick；不存在第二执行服务。

每个角色只加载一次部署配置，并且只构建自己的手工强类型对象图：API 持有 `ApiRuntime`，
执行进程持有 `KernelRuntime`。两者的 `TaskSupervisor` 以及 PostgreSQL、Redis、对象存储、
Provider 和连接池资源完全独立。

## Compose 快速启动

```bash
make quickstart
```

首次运行创建权限为 `0600` 的私有 `.env`，生成互相独立的随机密钥与密码，构建沙箱镜像，
并启动 PostgreSQL、Redis、MinIO、API、执行内核、UI 与 Nginx。就绪检查通过后，终端显示
初始管理员登录信息，访问 `http://localhost:8088`。再次运行保留已有配置与凭据；健康检查
失败会返回错误，并给出诊断命令。

只准备配置、不启动容器时运行 `make configure`。精简的
[`.env.example`](../../.env.example) 只列基础选择；
[完整参考](../../deploy/config/.env.reference) 分类列出可选集成、外部服务、密钥轮换与高级调优。
将需要覆盖的项复制到 `.env` 即可，参考文件不参与运行时加载。
原环境变量名称与显式覆盖继续有效。

旧安装若把 `OPENCITADEL_ENV_FILE` 错误指向 `.env.example`，Quickstart 会修复该指针。
已有数据库重启前，须从原 Secret 备份或运行部署的 Secret 来源，确认此前进程实际使用的
加密/签名凭据已保存在 `.env`。此前被忽略的值不能靠重新启用恢复加密数据；已有数据库
不得重新生成凭据。

| 分类           | 运维需要提供的内容                                         |
| -------------- | ---------------------------------------------------------- |
| 基础启动       | 按需设置站点地址、项目名、Profile、部署模式、存储 Provider |
| 自动生成凭据   | 新的本地安装无需填写；保留并备份 `.env`                    |
| 内置服务       | Compose 自动推导数据库、Redis、MinIO 与沙箱地址            |
| 可选集成       | 使用时填写 COS、外部服务、OAuth 或 Demo 推理输入           |
| 高级调优       | 需要时才设置连接池、并发、网络例外与超时                   |
| 运行行为与推理 | 在 **设置 → 运行时策略 / 推理** 管理，持久存入 PostgreSQL  |

`FRONTEND_BASE_URL` 是站点公开 Origin，OAuth 回调与 Cookie 安全默认值从它推导。
`make quickstart` 还会推导 Nginx 域名、TLS 模式与宿主端口；已有
`OAUTH_REDIRECT_BASE`、`COOKIE_SECURE`、`OPENCITADEL_DOMAIN`、`HTTPS_ENABLED`、
`NGINX_PORT` 与 `NGINX_HTTPS_PORT` 显式覆盖优先。自定义宿主端口后直接运行
`docker compose up`，仍需配套高级端口覆盖。生产使用 `ENV=production`、真实 HTTPS
Origin 与运维提供的证书，见 [HTTPS 配置](https-domain-setup.zh-CN.md)。
可信代理 CIDR 与外部网络例外仍需符合实际部署拓扑。

新的本地安装自动生成以下独立凭据：

- `POSTGRES_ADMIN_PASSWORD`、`POSTGRES_MIGRATION_PASSWORD`、
  `POSTGRES_PASSWORD`、`POSTGRES_KERNEL_PASSWORD`、`REDIS_PASSWORD`
- `API_KEY_SECRET`、`AUDIT_SIGNING_KEY`、`JWT_SECRET`、`SESSION_SECRET`、
  `DATABASE_AUTHORIZATION_SIGNING_SECRET`、`PUBLIC_CURSOR_SECRET`
- `SANDBOX_BROKER_TOKEN`、`SANDBOX_TOKEN_SEED`、`MINIO_SECRET_KEY`
- `OPS_COLLECTOR_TOKEN`、`OPS_ACTUATOR_TOKEN`、`METRICS_TOKEN`、
  `BOOTSTRAP_ADMIN_PASSWORD`

用户名（`POSTGRES_ADMIN_USER`、`POSTGRES_USER`）、Key ID（`API_KEY_SECRET_ID`、
`AUDIT_SIGNING_KEY_ID`）、轮换 Map 与 `OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` 均有默认值。
`SANDBOX_TOKEN_SEED` 供 API 与内核派生每个沙箱的数据面 Token。Ops Server 只在启用时
校验自身 Token，因此不用的 Profile 不会阻塞基础 Compose 渲染。云存储继续支持
`STORAGE_PROVIDER=cos` 与 `COS_*` 覆盖。

密码学密钥至少使用 32 个随机字节。生产环境 `TRUSTED_PROXY_CIDRS` 拒绝与沙箱/Pod 网络
重叠的宽 RFC1918 段；按需精确设置代理 CIDR、`OUTBOUND_ALLOWED_PORTS` 与
`OUTBOUND_PRIVATE_HOST_ALLOWLIST`。

## 启动与恢复

Compose 启动 PostgreSQL/Redis，执行一次性 migration，再启动 API、执行内核、UI 与代理。
API 遇到未到 Alembic head 的 schema 会拒绝启动。

```bash
docker compose logs -f opencitadel-migrate
docker compose logs -f opencitadel-api
docker compose logs -f opencitadel-execution-kernel
```

执行内核可安全重启或扩容：Claim 使用数据库 fencing，待处理工作从 PostgreSQL 回收。
Redis 可被清空或重启；没有提示时内核会轮询 pending 行。不要把 Redis Key 当作备份数据。

重建默认本地安装的容器并保留状态时，保留 `.env`，使用同一个 Compose Project：

```bash
docker compose down
make quickstart
```

保留命名 Volume；`down --volumes` 会删除安装数据。自定义环境文件或项目时，两条命令
必须使用相同的文件选择与项目。Migration 会再次执行，但已有管理员与 Runtime Policy
Head 会保留；自动生成的初始登录信息只在第一次成功启动后显示。

2026-10-10 的本地实测覆盖全新 `make quickstart`、删除项目全部容器但保留 Volume，
以及再次 `make quickstart`。两次均通过 API Liveness/Readiness 并提供 UI；原 HTTP 登录
Cookie 仍有效，保存的凭据、管理员身份及 PostgreSQL Seed 的基础知识库策略 Revision
均未改变。该结果验证本地启动与恢复路径，不代表可移植容量基准或完整验收套件通过。

## 健康探针与有界排空

API 暴露两个无需认证且语义分离的进程探针：

- `/api/health/live`：HTTP 进程仍能提供服务时成功；
- `/api/health/ready`：完整 `ApiRuntime` 构建完成后才成功，并在排空归属任务前变为不可用。

`/api/status` 继续作为依赖诊断，不作为 Kubernetes Liveness Probe。Kernel 使用
`python -m app.execution_kernel_health readiness|liveness`；归属明确的 Heartbeat 原子写入
Marker，并在关闭时删除。Readiness 还会校验 Runtime Policy、Schema 与专用 Kernel 数据库角色。

应用有界排空默认 `OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS=90`。Compose 使用
`stop_grace_period: 120s`；Helm 使用 `shutdown.timeoutSeconds: 90` 与
`shutdown.terminationGracePeriodSeconds: 120`。平台终止宽限必须始终大于应用超时。

## 存储与沙箱

生产对象存储必须被所有 API 与内核副本共享。使用 COS 或 S3 兼容 MinIO 私有 Bucket；
本地文件系统不适合多副本。

Compose 将 Docker 访问隔离在 `opencitadel-sandbox-broker`。API 和内核只拿到窄化、
Token 认证的 HTTP 端点，不接触 Docker Socket。Quickstart 自动检测原生 Linux 的
Socket Group；特殊 Daemon 可显式覆盖 `DOCKER_SOCK_GID`。Kubernetes 使用执行内核专用 ServiceAccount 与受限 Sandbox Pod RBAC。
保持 Squid 沙箱 Egress Proxy 开启。每个沙箱的数据面 Token 在 API 与内核两侧派生为
`HMAC(SANDBOX_TOKEN_SEED, sandbox_id)`；Seed 绝不进入沙箱容器，任何副本都能无共享 Token 状态
地重新附着并认证。

### 沙箱出站允许清单

代理始终先拒绝不安全端口、443/8443 以外的 CONNECT、本地与元数据域名，以及私网、链路本地、
基准测试段（`198.18.0.0/15`）与元数据地址段（解析到这些地址段的域名同样拒绝）。其余由部署全局
Operations Policy `egress_proxy.mode` 决定：

- `denylist`（默认，与原行为一致）：其他目的地放行。
- `allowlist`：只放行 `source_access.url_allowlist` 中的域名及其子域，其余拒绝；列表为空即全部
  拒绝。此时每一项必须是普通 DNS 名（IDNA 转 punycode；IP 字面量、端口、URL 以及除前缀
  `*.`/`.` 之外的通配在发布策略时即被拒绝）。同一列表也约束知识库网页来源。

允许清单条目必须是普通 DNS 名。发布策略时拒绝：IP 字面量及形似 IP 的名字（末级 label 为纯数字或
`0x…`）、端口、URL、除前缀 `*.`/`.` 之外的通配、IDNA 映射会改变原输入的名字（`ß`、全角或兼容字符）、
以及本身是公共后缀的条目。公共后缀检查只用内置的常见多级后缀小表（`co.uk`、`com.cn`、`com.au`、
`github.io` 等），不是完整 Public Suffix List：其他共享后缀下的条目需人工审核。

API 把该模式渲染为 `allowlist.conf` 并发布到 `/etc/squid/opencitadel.d`：Compose 通过
`squid-conf-d` 卷共享（API 设 `EGRESS_POLICY_PUBLISHER=file`、`EGRESS_POLICY_CONF_DIR`）；Helm 使用
`<release>-egress-proxy-allowlist` ConfigMap（见 Chart README；kubelet 传播延迟约 1 分钟）。API 在启动、
每次发布 Operations Policy 以及每约 5 分钟（带抖动）原子写入，使 Helm 回滚、手工修改或 GitOps 同步造成的
漂移自动恢复；渲染结果不变则不写。已存文件来自比本 API 更高的策略版本时，仅当数据库 head 不低于该版本才保留；
数据库恢复后以 head 为准。拒绝、写入与失败均记日志并审计为 `runtime_policy.egress_proxy.publish`
（trigger、模式、原模式、结果、版本）。

Squid 不直接读取发布文件。代理入口脚本（`deploy/squid/entrypoint.sh`）每 `EGRESS_CONF_POLL_SECONDS`
秒（默认 5）检查它：复制、逐行按严格语法校验（注释、`http_access allow|deny all`、允许清单 `acl`/`allow`
行且域名为 LDH；仅可打印 ASCII，禁止反斜杠）、执行 `squid -k parse`，通过后才安装为
`/tmp/opencitadel-egress/allowlist.conf`（`squid.conf` include 的路径）并发送 SIGHUP。被拒绝的文件记
`ERROR` 日志，原配置继续生效。启动时若尚无有效发布（无文件，或文件未通过校验——否则会让 Squid 崩溃循环），
生效的是 `EGRESS_PROXY_MODE` 种子（Compose 环境变量，默认 `denylist`；Helm 为 `egressProxy.mode`）：
`allowlist` 种子为 `deny all`（fail-closed），只有 `denylist` 种子为 `allow all`。应与 Operations Policy
模式保持一致。若无法向 Squid 发信号，入口脚本记 `ERROR` 并在 `/tmp/opencitadel-egress/status` 写入
`reload_failed`，使 Compose healthcheck 与 Kubernetes readiness 探针失败。

模式切换或允许清单变更作用于新请求。已建立的 CONNECT 隧道（HTTPS、WebSocket）不会因 reconfigure 断开，
会持续到任一端关闭；需立即切断时重启 egress 代理。

`scripts/tests/egress_allowlist_check.sh` 针对运行中、含固定沙箱的 Compose 栈
（`COMPOSE_PROFILES=local,fixed-sandbox`）验证：仅允许 `example.com` 时 `https://example.com`
放行，`https://httpbin.org`、`http://10.0.0.1` 与元数据地址返回 403。若本机 DNS 把公网域名解析为
`198.18.0.0/15` 的 fake IP（部分 VPN/TUN 工具），`example.com` 也会被拒绝；该网段按设计保持阻断。

## 配置与 Secret

Migration 在空库中 Seed 类型化 Execution/Operations Policy Revision 及其原子 Head。
Admin 通过 **设置 → 运行时策略** 或 `/api/runtime-policies` 管理后续不可变 Revision。
环境变量只承载部署拓扑、身份、Credential、Endpoint 与 Bootstrap，不覆盖 Policy Field。

推理 Endpoint 凭据只以 `API_KEY_SECRET` 存为版本化 `fernet_v2` 信封。集成凭据（MCP url/headers/env）
不在此列：它们存于 `integration_secrets`，以 `SECRETS_KEK` 加密（轮换见下文治理配置）。`API_KEY_SECRET`
轮换步骤：

1. 按旧 Key ID 把旧密钥加入 `API_KEY_PREVIOUS_SECRETS`。
2. 设置新的 `API_KEY_SECRET_ID` 与 `API_KEY_SECRET`。
3. 重启 API 与执行内核副本。
4. 轮换 Provider 凭据并保存受影响的推理 Endpoint；新写入使用当前 Key。
5. 确认没有存量信封使用旧 ID 后，再删除旧 Key。

审计签名密钥通过 `AUDIT_PREVIOUS_SIGNING_KEYS` 同样轮换，Session JWT 通过
`JWT_PREVIOUS_SECRETS` 轮换：把旧 Key 按其 ID 移入 previous map，设置新的 `JWT_SECRET`，
再重启副本；在途 Token 在过期前继续验证。新安装自动生成独立的
`DATABASE_AUTHORIZATION_SIGNING_SECRET`；未设置时仍回退 `SESSION_SECRET`，兼容已有部署
及其 Seed 的 RLS `app.rls_signing_secret` 值。数据库在首次迁移时记录该 Secret；已有数据库的值发生变化时，先执行 `python -m app.rotate_db_signing_secret`（可重复执行，同一事务内更新并校验签名探针），再重启 API 与执行内核。不得
记录明文 Secret，也不得把它们写进 Runtime Policy。

证据包 Ed25519 签名密钥（`evidence_signing_keys`）：

- 默认由 API 首次启动自动生成，私钥以 `SECRETS_KEK` 加密入库；多副本同时启动也只产生一个
  有效密钥。签名密钥只存在于 API 进程：执行内核、评测等进程不构建密钥环、不读取预置私钥。
- `SECRETS_KEK` 轮换后，旧 KEK 须保留在 `SECRETS_PREVIOUS_KEKS` 中，直到签名私钥已在当前 KEK 下：
  下文的 KEK 轮换端点会重加密它，每次 API 启动也会。提前删除旧 KEK 会导致 API 启动失败（Fail Closed）。
- 预置密钥：`EVIDENCE_SIGNING_PRIVATE_KEY_B64` 与 `EVIDENCE_SIGNING_KEY_ID` 只提供给 API——
  Compose 写入 API 专用 env 文件（`OPENCITADEL_API_ENV_FILE`，默认 `.env.api`，不要写进共享
  `.env`），Helm 使用 `evidenceSigning.*`。所有 API 副本配置一致，库中只登记公钥。轮换预置
  密钥须换新的 key id（同一 id 换 Key 会被拒绝）。预置密钥生效后若移除这两项，API 拒绝启动
  （Fail Closed），不会自动切回库内生成的密钥；请恢复配置或改用新的预置 key id。
- 退役密钥的私钥被清除、公钥保留以验证旧证据包；数据库降级在仍有签名密钥时拒绝执行。

证据包信任模型（离线校验器按此实现）：

- 可信公钥来自 `GET /api/compliance/signing-keys`（或其归档副本），不能只信任包内文件；包内
  `signing-keys.json` 列出的每个密钥都必须与可信集合一致。
- `manifest.json` 的 `file_hashes` 覆盖包内其他所有成员（含 `signing-keys.json`）。只有
  `signatures.json` 与历史兼容的 `chain-signature.txt` 刻意不在其中（它们签的就是 manifest）；
  其余任何未列出的成员或哈希不符的成员都应判为校验失败。
- `signatures.json` 中每条签名按 `(algorithm, key_id)` 匹配，`signed` 指明所签成员
  （`manifest.json`）；同时包含 Ed25519 与兼容的 HMAC-SHA256 签名。会话与巡检证据包相同。
- 导出过程中若其他副本轮换了密钥，导出会用新的有效密钥重新签名（有限次重试）。
- 锚定（`anchor=true`，`EVIDENCE_ANCHOR=rfc3161|transparency_log`）：回执覆盖
  `sha256(manifest.json)`，原样写入 `anchor/receipt.bin`，摘要写入 `anchor/receipt.json`。
  这两个成员与签名一样不在 `file_hashes` 中，只有 manifest 锚定状态为 `anchored` 时才被接受。
  锚定失败不阻断导出，manifest 标 `anchor_unavailable`，每次尝试都记入 `evidence_anchors`。

离线校验：
`python scripts/verify_evidence_package.py pkg.zip --public-keys keys.json [--tsa-root tsa-root.pem]`。
`keys.json` 是 `GET /api/compliance/signing-keys` 的归档；也可用 `--keys-url` 拉取（仅 https，http 只允许回环地址；拒绝重定向），Cookie 取自
`OPENCITADEL_COOKIE`。设置 `AUDIT_SIGNING_KEY` 时会同时校验 HMAC，旧包只有这一种签名。报告依次为
`signature`、`chain`、`anchor` 三段，最后一行是 `result`。

| 退出码 | 含义 |
| --- | --- |
| 0 | 校验通过：签名可信、哈希全部一致，且无锚定或 RFC 3161 证书链已用 `--tsa-root` 校验。 |
| 1 | 有检查项失败（含畸形或恶意的压缩包与 JSON）。 |
| 2 | 参数错误，或可信公钥 / TSA 根证书 / `--keys-url` 不可用。 |
| 3 | 未完全可信：只用包内密钥验了签，或锚定无法离线完整校验（未提供 `--tsa-root` 时 RFC 3161 报 `OK (UNVERIFIED CHAIN)`、缺少 `rfc3161-client`、透明日志回执）。 |

Bootstrap 后，通过 **设置 → 推理** 或 `/api/inference` 配置 Endpoint、类型化 Model 与用途
Binding。Chat、Embedding、Rerank 消费者不存在环境变量 Key 回退；Binding 无法解析时通过
`/api/capabilities` 报告并 Fail Closed。可选 `DEMO_INFERENCE_*` 变量只供显式 Demo Seed
命令使用。

Compose 与 Helm 共用相同初始策略 Seed。新数据库的知识库默认文本提取和关键词检索，
向量检索、重排、GraphRAG 与 OCR 关闭。首次 Ask/Agent 使用只需 Chat 推理，文本索引本身
无需推理模型。需要增强能力时，先配置可选 Binding，再在 **设置 → 运行时策略** 开启对应
字段。升级保留已有策略 Head 与历史；开启增强或重建已有知识库前参阅
[知识库教程](../tutorials/02-internal-knowledge-base.zh-CN.md)。

### 治理平面配置（第四阶段）

第四阶段的全部部署配置集中在此。策略行为（层级、法定人数、kill switch、出站模式、沙箱 RuntimeClass、
安全扫描）属于 Runtime Policy，不在这里；见[运行时策略](../architecture/runtime-policy-control-plane.zh-CN.md#第四阶段治理字段)。
所有键（含默认值，注释形式）列在 `deploy/config/.env.reference`；Helm 中没有专用 value 的键经 `env.*` 传入。

| 配置 | 默认 | 读取方 | 说明 |
| --- | --- | --- | --- |
| `SECRETS_KEK` | 空（production 必填） | API、内核 | ≥32 字节随机数的 URL-safe base64，弱值启动即拒绝。加密 `integration_secrets` 与证据签名私钥。不得原地修改。Helm：`secrets.secretsKek`（只生成一次、永不重新生成；升级时丢失则失败）。 |
| `SECRETS_KEK_ID` | `primary` | API、内核 | 小写 id（≤32 字符）。轮换须换新 id；已存 id 下换成不同密钥会使 key check value 校验失败并停止启动。Helm：`secrets.secretsKekId`。 |
| `SECRETS_PREVIOUS_KEKS` | `{}` | API、内核 | 轮换期间为 `{"<旧 id>": "<旧密钥>"}`，旧密文经它继续可读。Helm：`secrets.secretsPreviousKeks`。 |
| `EVIDENCE_SIGNING_PRIVATE_KEY_B64`、`EVIDENCE_SIGNING_KEY_ID` | 空（由 API 生成密钥） | 仅 API | 可选 Ed25519 预置；只放 API 专用 env 文件（`.env.api`）或 Helm `evidenceSigning.*`，不得放共享文件/Secret。轮换换新 key id。 |
| `EVIDENCE_MAX_CONTENT_BYTES` | `1048576`（上限 64 MiB） | API | `include_content` 导出中脱敏原文的总预算；超出部分只保留引用。 |
| `EVIDENCE_ANCHOR` | `none` | API | `rfc3161`（需可选依赖组 `anchor`，缺失则启动即报错）或 `transparency_log`。失败从不阻断导出。 |
| `EVIDENCE_ANCHOR_URL` | 空 | API | 绝对 http(s) URL，`EVIDENCE_ANCHOR` 非 `none` 时必填。 |
| `EVIDENCE_ANCHOR_TIMEOUT_SECONDS` | `10`（上限 120） | API | 单次锚定请求时限。 |
| `SANDBOX_RUNTIME` | 空（Docker daemon 默认） | 沙箱 broker 调用方（Docker 驱动） | `runc`、`sysbox-runc` 或 `runsc`；重启生效。Kubernetes 改用 Operations Policy `sandbox.runtime_class_name`。 |
| `SANDBOX_RUNTIME_CLASS_NAME`、`SANDBOX_RUNTIME_CLASS_USER_NAMESPACES`、`SANDBOX_CHROMIUM_SANDBOX` | 空、`false`、`auto` | 迁移种子 | 只作为首个 Operations Policy 头的种子，之后改策略。Helm：`sandbox.runtimeClassName`、`runtimeClassUserNamespaces`、`chromiumSandbox`。 |
| `EGRESS_PROXY_MODE` | `denylist` | 出站代理 | 空 include 卷的种子；与 Operations Policy `egress_proxy.mode` 保持一致（`allowlist` 种子为全部拒绝）。Helm：`egressProxy.mode`。 |
| `MCP_STDIO_IN_PROCESS` | `false` | 内核 | `true` 在内核进程内启动 stdio MCP：仅限开发，每次连接打警告。Helm：`mcpRunner.stdioInProcess`。 |
| `MCP_RUNNER_IMAGE` | 空 | 内核 | runner 镜像；留空则不启用启动器，stdio 集成报 `MCP_RUNNER_NOT_CONFIGURED`（绝不静默回退到进程内）。 |
| `MCP_RUNNER_NAME_PREFIX`、`MCP_RUNNER_NETWORK`、`MCP_RUNNER_RUNTIME`、`MCP_RUNNER_RUNTIME_CLASS_NAME` | `opencitadel-mcp-runner`、`SANDBOX_NETWORK`、`SANDBOX_RUNTIME`、`SANDBOX_RUNTIME_CLASS_NAME` | 内核 | runner 放置；出站只经沙箱代理。 |
| `MCP_RUNNER_MEMORY_LIMIT`、`MCP_RUNNER_CPU_LIMIT`、`MCP_RUNNER_PIDS_LIMIT` | `512m`、`0.5`、`256` | 内核 | 单个 runner 的资源上限。 |
| `MCP_RUNNER_IDLE_SECONDS`、`MCP_RUNNER_READY_TIMEOUT_SECONDS`、`MCP_RUNNER_MAX_SESSIONS`、`MCP_RUNNER_MAX_LIFETIME_SECONDS`、`MCP_RUNNER_MAX_RUNNERS` | `600`、`60`、`4`、`86400`、`32` | 内核 | 空闲停止、启动时限、单 runner 会话数、Pod `activeDeadlineSeconds`、单内核进程 runner 数（超出报 `MCP_RUNNER_LIMIT_REACHED`）。 |

KEK 轮换（平台管理员）：

1. 设置新的 `SECRETS_KEK` 并配**新的** `SECRETS_KEK_ID`，把旧的一对移入 `SECRETS_PREVIOUS_KEKS`，
   下发到**所有** API 与内核进程。新写入使用新密钥，既有密文经 previous 映射继续可读。
2. `GET /api/admin/secrets/kek` 返回 `integration_secrets` 与已存证据签名私钥按 kek id 的行数、
   `remaining_by_kek_id`、`unconfigured_kek_ids`（任何已配置 KEK 都读不了的数据）以及是否有轮换在 `running`。
3. `POST /api/admin/secrets/kek/rotate`，请求体 `{"confirm_kek_id": "<新 id>"}`，把两者重加密到当前 KEK。
   `confirm_kek_id` 必须等于处理该请求的副本当前的 `SECRETS_KEK_ID`，否则返回 400
   `KEK_ROTATION_CONFIRMATION_MISMATCH`（例如某副本仍是旧配置）。全集群同时只跑一个轮换（数据库 advisory lock，
   第二个调用返回 409 `KEK_ROTATION_IN_PROGRESS`）。按批提交（`batch_size`，默认 200），单次调用最多处理
   `max_rows` 行（默认 10000）：重复调用直到 `complete` 为 true。失败或未完成的调用由下一次接着做；被其他事务
   锁住的行计入 `remaining_by_kek_id`，不会被当成已完成。每次调用写审计 `admin.kek_rotation`（只含 kek id 与计数，
   不含任何密钥材料）。某 kek id 的密钥与登记不符时返回 409 `KEK_KEY_MISMATCH`。
4. 只有状态显示 `complete`（任何旧 id 下都没有数据）后，才从 `SECRETS_PREVIOUS_KEKS` 删除旧的一对，再重启 API 与内核。

## 可观测性

本地初始化自动生成 `METRICS_TOKEN`，供需认证的 API 指标使用；外部部署可显式提供。设置
`EXECUTION_KERNEL_METRICS_PORT`（默认 `9108`）开放内网 Kernel Prometheus 端点，
并用网络策略限制抓取方。重点监控：

- Command、Activity、Timer、Outbox 的 pending 数量与最老年龄；
- Activity Claim 过期、未知结果、重试和审批等待；
- Projector Lag 与哈希/完整性失败；
- PostgreSQL 连接、容量、锁与强制 RLS 错误；
- 沙箱配额、Provider 延迟与对象存储失败。
- 治理计数器：`policy_decisions_total`、`policy_drift_total`、`approval_escalations_total`、
  `credential_leak_blocked_total`、`secret_redactions_total`、`credential_redactions_total`、
  `injection_classifier_fallbacks_total`、`evidence_anchor_unavailable_total`、`sandbox_chromium_sandbox_fallback_total` 与
  `execution_approval_audit_parked_rows` 仪表。开启 `monitoring.prometheusRule.enabled` 后，Chart 对策略漂移、
  凭据外泄拦截、证据锚定失败与审批审计搁置告警。其中多数在内核记录：须同时抓取内核指标端口（`9108`），
  否则这些告警没有数据；见[可观测性运维手册](observability.zh-CN.md#治理计数器第四阶段)。

完整性或 OwnerScope 错误会关闭失败，必须调查；不得修改事件行绕过。

OpenTelemetry GenAI Trace 导出、Compose `observability` profile、Helm
`observability.otel.*` 与 Grafana 面板见[可观测性运维手册](observability.zh-CN.md)。

## Helm

Chart 位于 `deploy/helm/opencitadel`。

```bash
helm lint deploy/helm/opencitadel --set publicUrl=https://citadel.example.com
helm upgrade --install opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --create-namespace \
  --set publicUrl=https://citadel.example.com
```

自包含首次安装只需提供公开 HTTPS Origin。Chart 默认内置 PostgreSQL、Redis 与 MinIO，
根据 Release 自动推导服务地址及沙箱 Namespace，互相独立的凭据生成并保存到按角色划分的
Secret。升级复用已有 Secret；备份数据库和对象存储时也保留它们。Helm NOTES 提供初始管理员
登录信息的读取命令。Ingress/TLS、外部服务与 Secret Manager 覆盖见
[Chart 指南](../../deploy/helm/opencitadel/README.zh-CN.md)。保持
`networkPolicy.enabled=true`，分离 API/Kernel/Migration 数据库用户，并按 Activity 负载
配置 `executionKernel.replicas` 与 HPA。可选 Ops Collector 与 Actuator 必须网络隔离；
Actuator 只允许 API/Kernel 到达，且仍要求持久审批。其 RBAC 是按允许 Namespace 渲染的
Namespaced `Role`/`RoleBinding`，而非集群级 `ClusterRole`。

Chart 提供这些模板，但并非全部默认开启：`networkPolicy.enabled=true` 与 `egressProxy.enabled=true` 默认启用；`pdb.enabled`、`backup.enabled`、`monitoring.serviceMonitor.enabled`、`monitoring.prometheusRule.enabled` 默认关闭。备份 CronJob 还要求 Chart 托管 PostgreSQL。Squid 先执行静态地址/端口 ACL，再执行部署全局出站 include（Operations Policy `egress_proxy.mode`，默认 `denylist`；Helm 见 Chart README 的 `egressProxy.mode` 与 `egressProxy.allowlist.*`，Compose 见下文出站一节）。Prometheus Operator CRD、Selector 与实际抓取必须配置后才有告警数据；启用 ServiceMonitor 时自动生成 API 抓取强 Token，或显式覆盖 `secrets.metricsToken`。Compose Nginx 模板设置 CSP/nosniff 与 HTTPS HSTS；Helm 只在启用 Ingress 时通过 ingress-nginx Annotation 提供安全响应头，Controller 必须允许该配置。

Chart 托管 PostgreSQL 时，`files/postgres/init-app-role.sh` 会在绿地迁移前创建互相独立的
Migration、API 与 Kernel 角色。外部数据库必须在安装前配置等价角色。验证运行时角色的
`rolsuper=false` 且 `rolbypassrls=false`；API 与 Kernel 容器不得拥有 Schema 或 Migration
凭据。

## 发布产物与供应链

Release Tag 发布八个镜像：`api`、`execution-kernel`、`migrate`、`sandbox-broker`、
`ui`、`sandbox`、`ops-collector` 和 `ops-actuator`。`.github/workflows/security.yml` 执行 Gitleaks、CodeQL
与 Trivy；Release Workflow 在发布前扫描每个镜像，并附加 SBOM 与签名 provenance。
部署时应验证 provenance 并使用不可变 Digest，不依赖 `latest`。

`e2e/fixtures/` 下的确定性推理 Provider 不是发布产物。它只存在于 Compose
`acceptance` Profile，禁止加入 Helm、Kustomize、Quickstart、生产设置或 Release
镜像矩阵。

## 评测运行时部署

评测由同一个执行内核持有四个关键循环：`evaluation-scheduler`、`evaluation-reconciler`、`evaluation-scoring`、`evaluation-cleanup`；API 只做授权、校验与持久化准入。循环异常会撤下内核 Readiness 并请求关闭。录制/隔离 Subject 与 Judge 都提交正式 Run，没有独立执行服务。默认部署不启用受控物理环境 Adapter；本地 Docker Adapter 需非生产 `ENV`、`EVALUATION_LOCAL_DOCKER_ENABLED=true` 与只读管理员清单 `EVALUATION_TEST_INVENTORY_PATH`，并配置物理预算库存。验收 Profile 的清单与 Broker Journal 卷由专用覆盖文件注入，不应复制到生产。详见[评测控制面](../architecture/evaluation-control-plane.zh-CN.md)与[受控评测环境](../evaluation-environments.md)。

## 确定性验收门禁

运行与 CI 相同的全栈验收入口：

```bash
./scripts/run-acceptance-e2e.sh --disposable
```

Runner 持有唯一 Compose Project 与 Run Namespace，通过公共控制面配置推理，执行真实
Execution Kernel 与 Collector，并写入 `tmp/acceptance/<run-id>/manifest.json`。证据
Schema 为 `contracts/acceptance-evidence.schema.json`；任一必需 ID 缺失、重复、跳过、
中断或失败都会使门禁失败。

清理严格绑定 `com.docker.compose.project`、`com.opencitadel.acceptance.project` 与
`com.opencitadel.acceptance.run` Label。动态 Sandbox 还必须带有
`opencitadel.io/sandbox=true` 和 Run Scope 名称前缀。带 `--disposable` 时，本次运行
归属的 Volume 必须归零；不带时保留并报告 Volume 与产品历史，但 Container、Network
和动态 Sandbox 仍须排空。

无论门禁成功或失败，CI 都把 `tmp/acceptance/` 发布为 `acceptance-evidence` Artifact。
重试前检查 Manifest 的 `failure_reason`、`logs/stack.log` 和 Playwright Trace/截图。
不得用宽泛 Docker Prune 替代 Runner 清理。

完整 Execution 验收还要求 `ACCEPTANCE_CAPACITY_REPORT`、
`ACCEPTANCE_CAPACITY_FIXTURE_MANIFEST` 提供有效 AC21 实测证据，以及原始私有
`OfflineProofContext`。常规 CLI 未构造该 Context，完整参考轮次复用与原生采集器也尚未
完成。AC21 保留为已知失败，不使用替代 Report、Fixture 或较小工作负载使其通过。
详见[容量工具当前状态](../../scripts/execution_capacity/README.md)。

当前 CI Workflow 报告尚未完整的验收面，不阻断 Job；这不会把失败或跳过的 Requirement
改成通过。部署验证与其他用例通过，不代表发布门禁全部通过。

## 发布门禁

下列 API 命令只排除 `test_execution_visualization_closed_loop.py` 的六项当次验收消费者。
验收 Runner 在原生 strict 报告与恢复回执校验后执行这些断言，保留 `strict-pytest.xml`，
要求六项全部通过且零跳过。

```bash
cd api
uv run pytest -q --ignore=tests/app/integration/test_execution_visualization_closed_loop.py
uv run lint-imports
uv run ruff check --select F821 app tests

cd ../ui
npm run i18n:check
npm run typecheck
npm run lint
npm run test
npm run build

cd ..
docker compose config
helm lint deploy/helm/opencitadel --set publicUrl=https://citadel.example.com
./scripts/run-acceptance-e2e.sh --disposable
```

数据库执行/RLS 测试需要一次性 PostgreSQL，覆盖追加式事件、Owner 隔离、角色授权、
Inbox 幂等、Timer/Outbox 恢复、Snapshot 与 Projector Rebuild。

## 本地 Compose 备份与隔离恢复

在仓库根目录运行，并使用启动当前服务时的 `.env`、`COMPOSE_FILE` 覆盖文件、
Profile 和 `COMPOSE_PROJECT_NAME`：

```bash
bash scripts/backup.sh backups/2026-09-07
bash scripts/verify-backup.sh backups/2026-09-07
bash scripts/restore.sh backups/2026-09-07 restore_drill_20260907
```

备份目标目录必须不存在。脚本在内存中读取已解析的 Compose 配置，确定数据库、
管理员用户名和实际命名 MinIO 卷，不保存完整配置或密钥。备份期间停止运行中的
应用服务和 MinIO，然后采集数据库与对象快照；成功、失败或 SIGTERM 都通过
`finally` 恢复先前运行的服务。请安排维护窗口，API、内核及其他 Compose 应用服务
在此期间不可用，PostgreSQL 与 Redis 保持运行。必须先停止项目外的写入方；脚本
无法隔离外部写入。SIGKILL 或主机故障无法执行清理，此时须检查源服务并按维护
记录启动原先运行的服务后，才能结束维护。

只有 PostgreSQL 自定义格式导出、角色定义（不含角色密码）、各表行数、本地对象
归档都成功，且已停止的服务恢复启动后，`manifest.json` 才记录 `complete`。
对象卷缺失、导出或归档错误、服务重启失败均以非零状态退出；残留产物标为
`partial`，不能恢复。Manifest 包含版本、源配置标识、逐文件大小与 SHA-256，以及
每个归档对象的内容摘要。`verify-backup.sh` 可离线检查这些信息，并拒绝链接、
路径越界和不完整备份。摘要用于发现损坏，不能认证不可信备份。请将整个目录
（包括 Manifest）保存到有访问控制的加密备份存储；数据库导出包含用户密码散列
和业务数据。原有加密密钥、签名密钥及运行时凭据必须另存到密钥管理系统，恢复
业务功能时仍需使用。

当前流程只支持端点为 `opencitadel-minio:9000` 的本地命名卷 MinIO。外部 MinIO、
COS/S3、目录绑定挂载及自定义存储必须使用对应供应商的一致性对象快照方案；脚本
会直接失败，不会把仅数据库副本标为完整备份。Redis 属于可重建的协调与缓存状态，
不在备份范围；沙箱临时文件和日志也不包含。Helm 的 PostgreSQL CronJob 仍只是
数据库备份，不能代替完整应用恢复。

恢复命令先校验所有产物，之后才访问 Docker。目标必须是全新的 `restore_<名称>`，
如果存在同名目标容器或卷则拒绝执行。脚本创建本次调用专用的新卷，以及无网络、
不发布端口的 PostgreSQL 容器。它先恢复角色，再以遇错即停方式恢复数据库，比较
所有表的行数，并只向全新的空对象卷解压归档。之后重新读取对象卷，逐文件比较
大小与摘要。检查结束后停止恢复容器，保留卷用于人工验收。失败恢复保留
`partial` 报告；下一次应换新目标名，不覆盖残留数据。

`restore-<目标>.json` 记录准确的容器名、卷名、恢复超级用户、源 Manifest 摘要；
数据验证成功时标为 `payload_verified`，但明确保留
`application_smoke_verified: false`。这是恢复演练，不会自动切换生产环境。按报告
中的资源标识，将恢复卷挂到另外隔离的 Compose 项目进行应用验收。使用备份时的
PostgreSQL/MinIO 镜像版本与应用代码版本，从密钥管理系统重新设置运行时角色密码
（角色备份不含密码），保留原加密/签名密钥，并配置恢复后的 MinIO 地址与凭据。
演练时关闭调度、集成与对外通知，验收界面只绑定本机。不要把恢复卷挂到在线项目，
也不要用新建空应用覆盖恢复数据。

批准切换前，应在隔离应用中记录以下验收：

1. 已知本地用户能登录和修改密码，旧会话失效。
2. 历史会话与代表性附件可打开。
3. 已知知识库文档能够检索，存储内容能够读取。
4. 已导出的证据包使用原签名密钥通过签名与内容校验
   （`scripts/verify_evidence_package.py`）。
5. 在不派发生产动作的前提下检查待执行任务与审批状态，验收后才开启外部集成。

无需 Docker 守护进程即可运行编排回归测试：

```bash
python3 -m unittest discover -s scripts/tests -p test_backup_tooling.py -v
```

这些测试使用记录命令的 Docker 替身和合成数据库/对象数据，验证失败处理、参数、
执行顺序及 Manifest/内容校验，不能替代真实 Docker/PostgreSQL/MinIO 恢复和应用演练。
真实恢复需要运行中的 Docker，以及源 PostgreSQL 镜像和 `alpine:3.20`（缺少镜像时
Docker 可能拉取）。

## 执行异常与校验恢复

外部写入使用独立观测：`execution_effect_rows` 与 `execution_effect_oldest_age_seconds`
从持久化操作读取，年龄从操作创建开始计算，包含准备时间。请求指标按查询、人工结算、放弃及处理状态分组；
查询与人工结算指标分别保留 `pending`、`unknown`、`applied`、`not_applied` 记录，采集器重启后仍可读取。
这些是保留记录数的 gauge，不是终身累计 counter。可选 Helm 告警区分未知操作积压与新发生的核验基础设施失败；
二者都不代表业务写入失败，也不能授权重发。应在工作台查询原 operation 或提交有证据的人工结算。
新查询成功不删除旧失败历史，也不释放物理计费 hold。Embedding 拒绝写入有界的
`embedding_space_mismatch` 日志，原因为 `model_identity` 或 `descriptor_changed`，不包含凭据和正文；
应按可验证 descriptor 重建相应向量，不能混查维度相同但空间不同的数据。

`execution_effect_integrity_conflict_rows` 统计结论或业务结果存在矛盾的保留操作，
可选 `OpencitadelEffectIntegrityConflict` 告警提示核查原始证据。
工作台说明隔离原因并禁用普通核验动作；后续匹配旧结论的回执不能解除隔离。
如需停止等待，可取消 Run，但不能重发原写入或清除其计费 hold。

管理台展示空间投影滞后、隔离 Run、planner 自动重试时间及持久化恢复结果。
planner 异常分别在 5 秒、10 秒后重试，第三次失败隔离该 Run，并向所属用户或团队
保存站内提示；其他 Run 继续执行。管理员在“执行恢复”填写 `user:<id>` 或
`team:<id>` 及恢复原因，提交后刷新查看 pending、completed、partial 或 failed。

只有执行内核能重建投影。恢复期间该空间暂停新的决策及 Activity 派发；内核回放
原始事件并核验状态和必要决策输入后，只释放校验通过的 Run。原始输入缺失或损坏
的 Run 保持隔离，partial 结果列出其 ID；修复数据或代码后再试。恢复过程留有审计，
不会重放结果未知的外部写操作。使用内核数据库凭据运行
`python -m app.rebuild_execution_projection --scope user:<id>` 也会执行上述校验，
并报告实际解除隔离的 Run 数量。

关闭业务调度只停止新定时任务，在途对账、保留清理、连接回收、通知投递、复检和
恢复继续运行。投递、复检和恢复各有独立受监管循环。准入硬上限在同一数据库事务
内统计待处理及活跃工作流；父子 Run 共享容量，全部终态才释放。超限的新执行链
返回 HTTP 429，已有执行链重试不重复占用。

本次模型变更按新项目初始化数据库。已经应用初始迁移的数据库不会因再次运行
同一迁移自动新增表或字段。`app.migrate` 会将当前迁移链的未应用 Revision 升级到
Head；禁止将新建库验收指向生产数据。
