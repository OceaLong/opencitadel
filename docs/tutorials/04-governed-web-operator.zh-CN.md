# 受治理的 Web Operator

[English](04-governed-web-operator.md)

内置 **Web Operator** Skill（`slug: web-operator`，定义在
`api/app/application/services/skill_service.py`）在 Run 独占的隔离沙箱里驱动一个
Chromium。本教程让它操作仓库自带的 OpsConsole 工单后台（`demo/ops-console`），全程受三道控制：

- **精确主机边界**：会话启动时声明，每一次浏览器请求都会检查；
- **逐次调用审批**：每个交互型浏览器调用都要审批，通过专用审批命令决定，而不是在对话里回一句话；
- **证据链**：审计哈希链、执行链和签名 ZIP，事后可以逐项核验。

栈起来之后大约需要 20 分钟。

## 前置条件

- Docker 与 Compose v2，已检出本仓库。
- 一个支持工具调用的对话模型。可以在 seed 之前把 `DEMO_INFERENCE_BASE_URL`、
  `DEMO_INFERENCE_CREDENTIAL`、`DEMO_INFERENCE_MODEL`（以及可选的
  `DEMO_INFERENCE_PROVIDER`，默认 `openai`）写进 `.env`；也可以之后在
  **设置 → Inference** 里添加端点、模型和 `chat` 绑定。

## 1. 用 demo profile 启动

```bash
bash scripts/quickstart.sh --demo
```

`--demo` 会追加 Compose profile `local`、`patrol`、`demo`，构建沙箱镜像、等待就绪，
再在 `opencitadel-api` 里执行 `python -m app.seed_demo`。`demo` profile 会启动
`ops-console`，发布到宿主端口 `${OPS_CONSOLE_PORT:-9099}`。

| 访问位置 | OpsConsole 地址 |
|---|---|
| 你本机的浏览器 | `http://localhost:9099` |
| 沙箱里的浏览器（Agent） | `http://ops-console:9099` |

演示账号 `agent` / `agent123`。沙箱里的 `localhost` 指沙箱自己，不是你的电脑。
OpenCitadel 地址以 quickstart 打印为准（默认 `http://localhost:8088`）。

## 2. 让沙箱浏览器访问到 OpsConsole

沙箱 Chromium 用 `SANDBOX_CHROME_ARGS` 启动，默认值是
`--proxy-server=http://opencitadel-sandbox-egress:3128`。出口代理
（`deploy/squid/squid.conf`）始终拒绝私网、回环、链路本地和元数据地址段，且只放行
80、443、8080、8443 端口。`ops-console:9099` 是 Compose 私网地址加非标准端口，
所以默认配置下这次导航会被代理拒绝。

本地演示时，让 Chromium 直连 `ops-console`（该容器和沙箱同在
`opencitadel-sandbox-network`），在 `.env` 里设置：

```bash
SANDBOX_CHROME_ARGS="--proxy-server=http://opencitadel-sandbox-egress:3128 --proxy-bypass-list=ops-console"
```

然后重新执行 `bash scripts/quickstart.sh --demo`，让 `opencitadel-sandbox-broker`（负责创建沙箱容器）、
`opencitadel-api` 和 `opencitadel-execution-kernel` 重建生效；改动前已创建的沙箱仍用旧参数，需新开会话。seed 是幂等的。真实内网系统不要未经安全评审就加
bypass，参见 [安全](../architecture/security.md)。

运维策略里的 `egress_proxy.mode`（设置 → Runtime policy）改变不了这一点：`denylist`（默认）
放行公网主机，`allowlist` 只放行 `source_access.url_allowlist` 里的主机，两种模式都先执行私网拒绝规则。

## 3. 启动 Web Operator 会话

1. 登录后进入 **对话**（`/`）。
2. 选择 **Web Operator** Skill 和对话模型。
3. 输入任务，例如：
   > 打开 http://ops-console:9099，用 agent/agent123 登录，打开工单 ORD-1001，
   > 把状态改为 in_progress，并添加备注 "checked by operator"。
4. 发送时会弹出 **Web Operator 范围** 对话框
   （`ui/src/components/session/operator-scope-dialog.tsx`）：
   - **系统归属**：保持 **自有基础设施**（`owned`），另一项是 **第三方 SaaS**（`third_party_saas`）。
   - **允许域名**：保持默认 `ops-console, localhost`。
5. 点击 **启动 Web Operator 会话**。

UI 会在 `POST /api/sessions` 里带上 `operator_scope` 与 `operator_domains`，API
记一条 `operator_scope_declared` 审计事件并保存到会话上。这个对话框只对 `web-operator`
Skill 弹出；其他 Skill 启动时没有主机边界，除非通过 API 或自动化任务（第 8 步）带上这两个字段。

### 边界如何生效

| 层 | 代码 | 行为 |
|---|---|---|
| 主机名规范化 | `api/app/domain/models/operator.py` | 只接受精确主机名：scheme 和端口会被去掉；路径、查询串、凭据和 `*` 通配一律拒绝；编辑列表时转小写并做 IDNA 编码 |
| 导航 | `api/app/infrastructure/external/browser/playwright_browser.py`（`navigate`） | `browser_navigate` 指向名单外主机时，在加载页面前直接报错 |
| 每个请求 | 同文件 `_guard_route` | 子资源、跳转、点击离开名单时被中止（`blockedbyclient`）；`about:`、`blob:`、`data:` 放行 |
| Run 载荷 | `api/app/application/execution/agent_tool_catalog.py` | Run 启动时把名单冻结进去 |

## 4. 审批交互型浏览器调用

浏览器工具有两种策略（`api/app/domain/services/tools/browser.py`）：

| 工具 | 策略 | effect | 基线档位 |
|---|---|---|---|
| `browser_view`、`browser_screenshot`、`browser_console_view` | `WEB_READ` | read_only | T0，无需审批直接执行 |
| `browser_navigate`、`browser_restart`、`browser_click`、`browser_input`、`browser_move_mouse`、`browser_press_key`、`browser_select_option`、`browser_scroll_up` / `browser_scroll_down`、`browser_console_exec` | `INTERACTIVE_BROWSER` | interactive | T1，每次调用一次审批 |

默认执行策略（`governance.tiers = "baseline"`）下，凡不是只读（或内核状态）的调用都需要一次审批。
Run 请求审批时，会话里出现审批卡片，展示冻结的工具名、参数和风险信息：

- **批准** 针对这一条已持久化的调用发送
  `POST /api/approval-batches/{approval_id}/commands/decide`。在对话里打 "同意" 不起作用。
- **拒绝** 需要填写原因。多个调用同时等待时，卡片提供 **全部批准** / **全部拒绝（取消 Run）**。
- 待审批项也会出现在 **待我审批**（`/approvals`）。

谁能批：个人工作区里发起人可以自批；团队工作区里基线策略不允许自批，需要其他团队成员或审批组来批。
待审批超过运维策略 `approval.ttl_minutes`（默认 1440）会过期，之后怎么处理由执行策略
`governance.on_expire`（默认 `cancel_run`）决定。`template` 档位集和 T2 多人会签见
[治理](../architecture/governance.md)。

批准后的调用在真正发送前会再评估一次策略；如果期间策略变了，会按 policy drift 拒绝，而不是沿用旧结论执行。

## 5. 观察或接管浏览器

会话运行中，工作台上会出现 **接管浏览器**，打开沙箱浏览器的 VNC 画面，可以查看页面或手动处理。
手动操作不会让待完成的工具调用或审批自动结束；Run 只会通过自己的工具结果和审批决定往下走。

## 6. 调整主机名单

会话头部的 Operator 面板显示归属和允许域名。点 **允许域名** 打开 **Operator 域名** 对话框，
通过 `PATCH /api/sessions/{id}` 替换整个名单；Operator 会话不能保存空名单。新名单对之后启动的 Run 生效。

## 7. 核验证据

Run 结束后，用管理员或审计员账号：

| 步骤 | 位置 | 检查什么 |
|---|---|---|
| 审计链 | **管理后台 → 审计日志**（`/admin/audit`），**验证链** | 只追加审计哈希链完整；能看到 `operator_scope_declared` 和审批事件 |
| 会话画像 | **管理后台 → 证据中心**（`/admin/compliance`），打开该会话 | `/admin/compliance/sessions/{sessionId}` 展示 Run、审批、Activity 时间线；**验证链** 校验执行链 |
| 证据包 | **证据中心 → 下载证据包** | `manifest.json` 列出每个成员的哈希以及 `operator_scope`、`operator_domains`；签名在 `signatures.json` 和 `chain-signature.txt` |

在同一页点 **下载公钥**，离线校验 ZIP：

```bash
python scripts/verify_evidence_package.py evidence-<sessionId>.zip \
  --public-keys opencitadel-evidence-signing-keys.json
```

退出码：`0` 校验通过，`1` 校验失败，`2` 用法错误，`3` 未完全可信（例如只用包内自带公钥校验）。
脚本依赖 `cryptography`，见 [scripts](../../scripts/README.md)。

## 8. 定时执行同一任务

**自动化**（`/automation`）→ **新建任务** 里，在 **Skill ID**、**模型 ID** 旁边有
**Operator 范围** 和 **Operator 域名** 两个字段；Operator 任务至少要填一个域名。
每次触发都会启动一个带同样冻结边界和审批门的 Agent Run，审批进入待我审批。
参见 [自动化与交付物](../architecture/automation-artifacts.md)。

## 排障

| 现象 | 可能原因 |
|---|---|
| 导航报错提到代理，或页面一直打不开 | 第 2 步 bypass 没配，或容器没重建 |
| `operator domain is not allowed: <host>` | URL 主机不在冻结名单里；改域名后启动新的 Run。启动会话时主机名请用小写 |
| 发送时提示没有模型 | 没有 `chat` 绑定；去设置 → Inference 配置 |
| Run 一直处于等待 | 有待审批项；看卡片或 `/approvals` |
| 没有接管浏览器按钮 | 会话不在运行中，或你不是当前工作区下的会话所有者 |

## 延伸阅读

- [Agent 能力](../architecture/agent-capabilities.md)：Skill、工具与浏览器工具包
- [治理](../architecture/governance.md)：档位、审批、Cedar 策略
- [执行内核](../architecture/execution-kernel.md)：Run、Activity、以事件形式记录的审批
- [部署](../operations/deployment.md)：Compose profile 与 `.env`
- [OpsConsole](../../demo/ops-console/README.md)：演示页面与稳定元素 ID
