<div align="center">

# OpenCitadel

### 受治理的私有化 AI Agent 平台

**模型只提议，平台来决定，每一步都留下证据**

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12+-green.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.130+-teal.svg)](https://fastapi.tiangolo.com/)
[![Next.js](https://img.shields.io/badge/Next.js-16-black.svg)](https://nextjs.org/)
[![Docker](https://img.shields.io/badge/docker--compose-ready-blue.svg)](https://docs.docker.com/compose/)

[English](README.md) · [快速开始](#快速开始) · [文档中心](docs/README.zh-CN.md) · [演示视频](https://www.bilibili.com/video/BV1QGNi6BERh/?vd_source=4ce3545913066879813a27e759a60c52) · [GitHub](https://github.com/OceaLong/opencitadel)

</div>

---

Agent 能操作浏览器、Shell、文件和内部系统之后，真正的难题不再是“能不能做”，而是
**“该不该做、谁批准的、出了事能不能说清楚”**。

OpenCitadel 把这三个问题做进了执行协议本身：模型提出的每个工具调用都要先冻结契约、经
Cedar 策略定级，高风险的先预览再由人审批，发送前还要实时复核一遍；整个过程是 PostgreSQL
里的哈希链事件，最后可以导出离线验签的证据包。数据、模型调用和文件全部留在你自己的网络里。

![一次受治理的工具调用](docs/assets/diagrams/readme-governed-call.zh-CN.png)

## 为什么是 OpenCitadel

<table>
<tr>
<td width="33%" valign="top">

### 🛡️ 模型只提议

工具调用不是动作，是提议。Cedar 策略把每次调用定为 T0–T3：T0 直接放行，T1/T2 先
dry-run 预览再审批，T3 直接拒绝。kill switch 实时生效，发送前有任何变化就不发送。

</td>
<td width="33%" valign="top">

### 🔍 每一步可举证

契约冻结、策略判定、预览、审批、发送回执全是哈希链事件。审计链加 Ed25519 签名证据包，
可选 RFC 3161 时间戳锚定，交给审计方离线验签。

</td>
<td width="33%" valign="top">

### 🏠 完全私有化

模型、数据、文件都在自有网络。强制 RLS 租户隔离，凭据发送瞬间才解密，沙箱与
mcp-runner 独立网络、出站统一走代理。Compose 单机起步，Helm 水平扩展。

</td>
</tr>
</table>

现有 Agent 治理方案多是单点工具，OpenCitadel 是一体化平台：

| 能力     | MCP 网关类  | Agent 防火墙 / Guardrails | 只读诊断类（k8sgpt 等） | **OpenCitadel**                                    |
| -------- | ----------- | ------------------------- | ----------------------- | -------------------------------------------------- |
| 治理范围 | 仅 MCP 流量 | 策略拦截单点              | 只读、无执行            | 浏览器 / Shell / 文件 / MCP / A2A 全工具链         |
| 策略     | 路由规则    | 规则 / 分类器             | —                       | Cedar 策略 + T0–T3 风险分级 + kill switch          |
| 人工介入 | —           | 审批单点                  | —                       | 逐 Invocation 持久审批、批量审批、预览 + VNC 接管  |
| 崩溃恢复 | —           | —                         | —                       | 事件溯源内核，结果未知显式挂起，绝不盲目重试       |
| 证据     | 访问日志    | 日志                      | —                       | 哈希链事件与审计 + Ed25519 签名证据包              |
| 部署形态 | 网关        | Sidecar / SDK             | CLI                     | 完整私有化平台（Compose / Helm）                   |

> Web Operator 场景限定于**企业自有 / 自建系统**；第三方 SaaS 需声明归属并留痕，不构成法律风险消除。

## 演示视频

[![演示视频封面](docs/assets/images/img.png)](https://www.bilibili.com/video/BV1QGNi6BERh/?vd_source=4ce3545913066879813a27e759a60c52)

## 平台全景

所有入口都经过同一个治理面、同一个执行内核——对话、巡检修复、评测、自动化没有旁路。

![平台全景](docs/assets/diagrams/readme-platform-map.zh-CN.png)

| 模块            | 入口                               | 说明                                                                           |
| --------------- | ---------------------------------- | ------------------------------------------------------------------------------ |
| **Agent 对话**  | `/`、`/sessions/[id]`              | Agent / Ask Run、逐 Invocation 审批、澄清卡片、VNC 接管、持久回放              |
| **审批**        | `/approvals`                       | 审批收件箱：风险等级与审批链路，批准、拒绝或附意见退回，支持批量               |
| **执行工作台**  | `/runs/[id]`                       | Run 投影、固定回放边界、详情正文、审批与导出                                   |
| **分析**        | `/analysis`                        | 捕获证据源、比较及产物差异                                                     |
| **评测**        | `/evaluations`                     | 数据集、套件、配置、评分细则、Subject / Judge 批次、录制、人工复核与隔离环境   |
| **Ops 巡检**    | `/patrols`、`/patrol-runs`         | 只读基础设施巡检 + 审批制修复闭环：闭世界采集器、服务端断言、签名证据包        |
| **知识库**      | `/knowledge`                       | 版本化构建、原子发布、会话版本绑定、检索问答                                   |
| **自动化**      | `/automation`                      | 定时任务、Webhook、通知                                                        |
| **协议集成**    | 设置 → 集成                        | MCP（stdio / SSE / streamable HTTP，含 elicitation）与 A2A 远程 Agent          |
| **团队**        | `/teams`、`/teams/[id]`            | 团队工作区、成员与邀请                                                         |
| **管理后台**    | `/admin/*`                         | 用量、用户与配额、团队、邀请、审计、治理、执行定义、可观测性、合规证据         |

## 快速开始

```bash
git clone https://github.com/OceaLong/opencitadel.git
cd opencitadel
make quickstart
```

1. 打开 **http://localhost:8088**，用首次启动打印的管理员账号登录
2. 在 **设置 → 推理** 中配置 **Endpoint**、**Model** 与 **Chat Binding**（自带 API Key）
3. 回到首页发一条消息，跑第一个 Agent 任务；需要审批的调用会出现在对话里和 `/approvals`

想直接看治理和巡检效果：`bash scripts/quickstart.sh --demo` 会额外启用 `patrol`、`demo`
profile 并写入 Ops 演示数据，然后跟着 [10 分钟治理演示](docs/tutorials/07-ten-minute-governance-demo.zh-CN.md) 走一遍。

> `make quickstart` 会构建沙箱镜像并默认使用内置 MinIO；首次构建要下载浏览器和系统依赖，
> 之后复用镜像。新知识库默认文本提取 + 关键词检索，向量、重排、GraphRAG、OCR 配好模型后按需开启。

详细步骤见 [自托管教程](docs/tutorials/01-self-host-10-minutes.zh-CN.md)；生产部署、HTTPS 与域名见 [部署指南](docs/operations/deployment.zh-CN.md)。

## 架构

两个进程，一个事实来源：**API** 只写命令、读投影；**执行内核**独占状态决策与事件追加。
两者之间只通过 PostgreSQL 行交互，Redis stream 只是可丢失的唤醒提示。下图是一轮对话从
发消息到 SSE 回流的完整链路：

![核心链路](docs/assets/diagrams/overview-core-request-path.png)

| 设计                 | 说明                                                                                                     | 深入阅读                                                    |
| -------------------- | -------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| 事件溯源内核         | 6 类 Run 共用确定性状态机；命令幂等入收件箱，Activity 带租约栅栏，崩溃可恢复                              | [执行内核](docs/architecture/execution-kernel.zh-CN.md)     |
| 治理嵌入协议         | 冻结契约 → Cedar 定级 → 预览 → 审批 → 发送前复核，每步都是事件                                            | [治理](docs/architecture/governance.zh-CN.md)               |
| 渐进披露的工具面     | 暴露分层 + `tool_search`、技能按需加载、计划门控、受限 `code_execute`、子 Run 委派                        | [Agent 能力](docs/architecture/agent-capabilities.zh-CN.md) |
| 隔离网络             | 沙箱、mcp-runner、Ops 服务各在独立内网；出站经 Squid 代理（默认 denylist，可切 allowlist）               | [安全](docs/architecture/security.zh-CN.md)                 |
| 受治理写平面         | `ops-collector` 只读；`ops-actuator` 只接受重启、扩缩容、回滚三个注册动作，且必须先过策略与审批          | [Ops 巡检](docs/architecture/ops-patrol.zh-CN.md)           |
| 评测即 Run           | Subject / Judge 都是普通 Run；`make eval-gate` 零模型调用回放做 CI 门禁                                   | [评测](docs/architecture/evaluation.zh-CN.md)               |

运行拓扑、分层与装配见 [系统架构](docs/architecture/overview.zh-CN.md)。

## 文档地图

| 你是              | 从这里开始                                                                                                                                                                                                                                       |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 第一次体验        | [自托管教程](docs/tutorials/01-self-host-10-minutes.zh-CN.md) · [10 分钟治理演示](docs/tutorials/07-ten-minute-governance-demo.zh-CN.md)                                                                                                         |
| 企业场景          | [内部知识库](docs/tutorials/02-internal-knowledge-base.zh-CN.md) · [MCP 集成](docs/tutorials/03-mcp-integrations.zh-CN.md) · [受治理 Web Operator](docs/tutorials/04-governed-web-operator.zh-CN.md) · [退款对账与合规](docs/tutorials/05-refund-reconciliation-compliance.zh-CN.md) |
| 运维 / DevOps     | [生产部署](docs/operations/deployment.zh-CN.md) · [可观测性](docs/operations/observability.zh-CN.md) · [Ops 巡检教程](docs/tutorials/06-ops-patrol.zh-CN.md) · [巡检运维](docs/operations/ops-patrol.zh-CN.md) · [Helm](deploy/helm/opencitadel/README.zh-CN.md) |
| 平台 / 后端       | [系统架构](docs/architecture/overview.zh-CN.md) · [执行内核](docs/architecture/execution-kernel.zh-CN.md) · [治理](docs/architecture/governance.zh-CN.md) · [安全](docs/architecture/security.zh-CN.md) · [推理](docs/architecture/inference.zh-CN.md) · [知识库](docs/architecture/knowledge-base.zh-CN.md) |
| 质量 / 评测       | [评测](docs/architecture/evaluation.zh-CN.md) · [执行分析](docs/architecture/execution-analysis.zh-CN.md) · [前端](docs/architecture/frontend.zh-CN.md)                                                                                         |
| 开源贡献          | [贡献指南](.github/CONTRIBUTING.zh-CN.md) · [安全政策](.github/SECURITY.zh-CN.md) · [文档中心](docs/README.zh-CN.md)                                                                                                                             |

## 本地开发

```bash
# 完整一方门禁：lint、契约、API / UI / sandbox / mcp-runner / patrol / actuator 测试
make test

# 分别跑 API / UI 测试
cd api && uv sync --all-groups && uv run pytest --ignore=tests/app/integration/test_execution_visualization_closed_loop.py
cd ui && npm ci && npm run test

# CI 评测门禁：零模型调用回放内置 suite
make eval-gate
```

- API 集成测试需要已配置的 PostgreSQL；严格模式 `make test-api-strict` 还要 Redis 等依赖。被排除的可视化闭环测试依赖本地全栈验收（`make acceptance-e2e`，见 [e2e](e2e/README.zh-CN.md)），不在 CI 中运行。
- `.env.example` 只列六项站点选择（env 文件、Compose 项目与 profile、`ENV`、存储类型、前端地址）及执行对象保留期默认值；凭据首次自动生成并保存在私有 `.env`。只准备配置可运行 `make configure`，高级覆盖见 [`deploy/config/.env.reference`](deploy/config/.env.reference)。

<details>
<summary><b>仓库目录</b></summary>

| 目录                              | 职责                                                                            |
| --------------------------------- | ------------------------------------------------------------------------------- |
| `api/`                            | API 与执行内核；领域、应用、适配器、装配及测试                                  |
| `ui/`                             | Next.js 应用及前端测试                                                          |
| `sandbox/`                        | 隔离的浏览器、Shell 与 VNC 运行时                                               |
| `mcp-runner/`                     | 按集成隔离运行 stdio MCP Server 的运行时                                        |
| `ops-collector/`、`ops-actuator/` | 独立部署的只读采集与审批写入服务                                                |
| `deploy/`                         | Nginx、Squid 出口代理、Helm、Kustomize、OTel 采集器配置、环境变量参考与主机脚本 |
| `demo/`                           | OpsConsole 示例与一次性 Patrol 故障实验室                                       |
| `e2e/`                            | 浏览器验收场景、Provider 与证据采集器                                           |
| `scripts/`                        | 启动、备份、验收编排与容量工具；测试归入各自的 `tests/` 子目录                  |
| `contracts/`                      | 验收与 i18n 的共享契约                                                          |
| `docs/`                           | 持续维护的架构、运维与教程                                                      |

服务代码与测试随服务维护，部署资源统一放入 `deploy/`，可运行示例放入 `demo/`。
模块说明：[api](api/README.zh-CN.md) · [ui](ui/README.zh-CN.md) · [sandbox](sandbox/README.zh-CN.md) · [mcp-runner](mcp-runner/README.zh-CN.md) · [scripts](scripts/README.zh-CN.md) · [完整列表](docs/README.zh-CN.md#模块说明)

</details>

## 许可证

[Apache License 2.0](LICENSE)
