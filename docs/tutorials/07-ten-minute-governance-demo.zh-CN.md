# 十分钟治理演示

[English](07-ten-minute-governance-demo.md)

用一套 Compose 栈，在十分钟左右演示完整的治理闭环：只读 Ops 巡检、可复现的 Finding、
一次持久化的浏览器审批、审计链与执行链校验，以及离线验签的证据包。全部在本地运行，不需要 Kubernetes 集群。

## 1. 启动并初始化数据

```bash
bash scripts/quickstart.sh --demo
```

执行过程：

| 步骤 | 来源 | 结果 |
|---|---|---|
| 生成 `.env` | `scripts/configure-local.sh` | 首次运行生成并保存 `BOOTSTRAP_ADMIN_PASSWORD`、`OPS_COLLECTOR_TOKEN` 等安装期密钥 |
| 选择 profile | `scripts/quickstart.sh` | 追加 `local`、`patrol`、`demo`：`opencitadel-ops-collector` 和 `ops-console` 随核心栈一起启动 |
| 构建并等待 | `scripts/quickstart.sh` | 先构建沙箱镜像，再 `docker compose up -d --build --wait` |
| 初始化数据 | `python -m app.seed_demo`（`api/app/seed_demo.py`） | 注册带 Collector bearer token 的 `ops-collector` MCP server 和九条只读工具策略；可选注册演示推理端点、模型与 `chat` 绑定；创建草稿巡检包 **Demo Governance Patrol** |

quickstart 会打印访问地址（默认 `http://localhost:8088`）、管理员账号，首次运行时还会打印生成的密码。
初始化是幂等的，随时可以重跑 quickstart。

推理这一步：运行 quickstart 前在 `.env` 里设置 `DEMO_INFERENCE_BASE_URL`、
`DEMO_INFERENCE_CREDENTIAL`、`DEMO_INFERENCE_MODEL`（可选 `DEMO_INFERENCE_PROVIDER`，默认 `openai`）；
否则登录后在 **设置 → Inference** 里添加端点、模型和 `chat` 绑定。第 3 节需要支持工具调用的模型；
第 2 节的巡检判定不依赖模型。

## 2. 运行巡检并制造一个 Finding

预置巡检包有三项检查，目标都是 Collector 已注册的对象（默认值见 `docker-compose.yml` 中的
`OPS_COLLECTOR_HTTP_PROBES` 和 `OPS_COLLECTOR_DEPENDENCIES`）：

| 检查 ID | 探针 | 目标 | 失败级别 |
|---|---|---|---|
| `dependency-health` | `dependency_status` | `primary-dependencies`（PostgreSQL） | critical |
| `endpoint-health` | `http_probe` | `primary-endpoint`（`http://opencitadel-api:8000/api/status`） | critical |
| `demo-console-health` | `dependency_status` | `demo-console-tcp`（TCP `ops-console:9099`） | warning |

1. 打开 **巡检**（`/patrols`），选中 **Demo Governance Patrol**。
2. 点 **重新验证**。验证以一个正式的执行内核 Run 进行，用 Collector 的实时能力清单校验巡检包。
3. 点 **激活**（当前版本验证通过后可点）。
4. 点 **立即运行**，打开这次运行（`/patrol-runs/{id}`），三项检查全部通过。

然后故意让第三项失败：

```bash
docker compose --profile demo stop ops-console
```

再点一次 **立即运行**。`demo-console-health` 失败并产生一条 warning 级 Finding。
TCP 连接被拒时 Collector 仍返回 `status="ok"`、`data.healthy=false` 的信封，于是服务端
`PatrolAssertionEngine` 对 `$.healthy eq true` 求值并记为 FAIL；结论不由模型决定。
（如果对已停止的目标用 `http_probe`，会返回 `status="unavailable"` 并跳过断言求值；
seed 有意避开了这一点，原因见 `api/app/seed_demo.py` 的模块说明。）

继续之前先恢复目标：

```bash
docker compose --profile demo start ops-console
```

如果改过 `COMPOSE_PROJECT_NAME`，两条命令都要加 `--project-name <name>`。
Finding 上可以 **确认**、标记 **已处理** 或 **误报**；运行详情里的 **下载证据包** 可导出这次的 Collector 证据。

## 3. 审批一次浏览器操作

这一步需要沙箱浏览器能访问 `ops-console`。默认配置下沙箱出口代理会拒绝私网地址和 9099 端口，
请先按 [受治理的 Web Operator 第 2 步](04-governed-web-operator.zh-CN.md#2-让沙箱浏览器访问到-opsconsole)
修改 `.env`。

1. 打开 **对话**（`/`），选择 **Web Operator** Skill 和模型。
2. 输入：`Open http://ops-console:9099 and sign in as agent/agent123.`
3. 在 **Web Operator 范围** 对话框里保持 **自有基础设施** 和允许域名
   `ops-console, localhost`，点 **启动 Web Operator 会话**。
4. 第一个 `browser_navigate` 调用会停在审批卡片上，展示冻结的工具、参数和风险。点 **批准**。

**批准** 针对这一条已持久化的调用发送
`POST /api/approval-batches/{approval_id}/commands/decide`。它不会往对话里发消息，也不授权其他任何调用；
下一个交互型调用会再次请求审批。

## 4. 核验证据

| 内容 | 位置 |
|---|---|
| 治理趋势 | **管理后台 → 治理概览**（`/admin/governance`）：待审批数、审计链状态、按天的治理事件、审批结果、Ops 巡检趋势、修复结果 |
| 审计哈希链 | **管理后台 → 审计日志**（`/admin/audit`）→ **验证链** |
| 会话时间线 | **管理后台 → 证据中心**（`/admin/compliance`）→ 打开 Web Operator 会话 → Run、审批、Activity 时间线；**验证链** 校验执行链 |
| 签名证据包 | 证据中心 → **下载证据包**；`manifest.json` 列出每个成员的 SHA-256，签名在 `signatures.json` 和 `chain-signature.txt` |

离线校验证据包。先在证据中心页面点 **下载公钥**（保存为
`opencitadel-evidence-signing-keys.json`，即 `GET /api/compliance/signing-keys` 的返回内容），然后：

```bash
python scripts/verify_evidence_package.py evidence-<sessionId>.zip \
  --public-keys opencitadel-evidence-signing-keys.json
```

| 退出码 | 含义 |
|---|---|
| `0` | 校验通过：签名、文件哈希和锚定（如有）都正常 |
| `1` | 校验失败：被篡改、有未登记或重复成员、密钥不对、锚定不匹配 |
| `2` | 用法或配置错误 |
| `3` | 未完全可信：只用包内自带公钥校验，或锚定无法离线完整校验 |

篡改测试：解压证据包，改一下 `audit-report.md`，重新打包后再跑脚本，退出码为 `1`。

## 本演示不覆盖的内容

Compose 演示没有 Kubernetes 目标，所以停在 Finding 这一步。提案 → 审批 → Ops Actuator → 复检
的修复闭环需要一次性 kind 集群，见 [Ops 巡检教程](06-ops-patrol.zh-CN.md) 和运维手册
[operations/ops-patrol](../operations/ops-patrol.zh-CN.md)。

## 延伸阅读

- [治理](../architecture/governance.md)：档位、审批、证据
- [Ops 巡检架构](../architecture/ops-patrol.md)：巡检包、Collector、断言引擎
- [执行内核](../architecture/execution-kernel.md)：Run 与验证 Run
- [部署](../operations/deployment.md)：profile、`.env`、凭据
