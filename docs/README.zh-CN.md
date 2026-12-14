# OpenCitadel 文档中心

[English](README.md)

OpenCitadel 文档导航入口。每份文档成对维护：`*.md`（英文）与 `*.zh-CN.md`（中文）。文档以当前代码为准；行为变化时
在同一改动中同步更新两份文档，并运行 `./scripts/check-docs.sh`。

## 教程

| # | 教程 | 内容 |
| - | ---- | ---- |
| 1 | [10 分钟自托管](tutorials/01-self-host-10-minutes.zh-CN.md) | `make quickstart`、首次登录、配置推理、第一个 Run |
| 2 | [内部知识库](tutorials/02-internal-knowledge-base.zh-CN.md) | 构建、发布并绑定版本化知识库 |
| 3 | [MCP 集成](tutorials/03-mcp-integrations.zh-CN.md) | 注册 MCP 服务并在治理下使用其工具 |
| 4 | [受治理 Web Operator](tutorials/04-governed-web-operator.zh-CN.md) | 在精确主机范围与审批下操作 OpsConsole 演示 |
| 5 | [退款对账与合规](tutorials/05-refund-reconciliation-compliance.zh-CN.md) | Skill 驱动的 Run 与审批，再以审计员身份复核 |
| 6 | [Ops Patrol](tutorials/06-ops-patrol.zh-CN.md) | Compose 只读巡检、Kubernetes 审批修复、kind 演练 |
| 7 | [10 分钟治理演示](tutorials/07-ten-minute-governance-demo.zh-CN.md) | 演示环境上的端到端治理闭环 |

## 运维

| 文档 | 范围 |
| ---- | ---- |
| [部署](operations/deployment.zh-CN.md) | Compose 服务与 profile、配置、HTTPS/域名、数据库角色与迁移、备份恢复、Helm 概要 |
| [可观测性](operations/observability.zh-CN.md) | OpenTelemetry Trace/指标/日志、本地 Collector、管理状态页 |
| [Ops Patrol 运维](operations/ops-patrol.zh-CN.md) | Collector/Actuator 部署、RBAC、恢复与排障 |
| [Helm Chart](../deploy/helm/opencitadel/README.zh-CN.md) | Kubernetes 安装与 Values |

## 架构

| 文档 | 范围 |
| ---- | ---- |
| [系统概览](architecture/overview.zh-CN.md) | 进程与拓扑、后端分层、装配、事务、健康检查、技术选型 |
| [执行内核](architecture/execution-kernel.zh-CN.md) | Command、事件存储、决策、Activity、效果、委派、上下文、投影、恢复 |
| [Agent 能力](architecture/agent-capabilities.zh-CN.md) | 工具目录与暴露分级、MCP、A2A、Skill、沙箱、Web Operator |
| [治理](architecture/governance.zh-CN.md) | 效果契约、风险分级、策略评估、审批、预览、授权、Runtime Policy |
| [安全](architecture/security.zh-CN.md) | 信任边界、认证、团队/工作区、RLS、服务密钥、密钥管理、出网、审计与证据 |
| [推理](architecture/inference.zh-CN.md) | Endpoint、Model、Binding、韧性、思考模式、Token 用量 |
| [知识库](architecture/knowledge-base.zh-CN.md) | 摄取、版本、检索、绑定、长期记忆 |
| [自动化与交付物](architecture/automation-artifacts.zh-CN.md) | 定时任务、Webhook、通知、交付物、分享链接、文件 |
| [Ops Patrol](architecture/ops-patrol.zh-CN.md) | Pack、Run、采集器信任边界、断言、证据、修复 |
| [执行分析](architecture/execution-analysis.zh-CN.md) | 执行视图、分析源、比较、导出 |
| [评测](architecture/evaluation.zh-CN.md) | 数据集、Suite、批次、Judge、隔离环境、回放与 CI 评测门禁 |
| [前端](architecture/frontend.zh-CN.md) | Next.js 路由、数据隔离、API 客户端、SSE、审批界面、i18n |

## 模块说明

| 模块 | 范围 |
| ---- | ---- |
| [API](../api/README.zh-CN.md) | 后端目录、本地运行、测试 |
| [UI](../ui/README.zh-CN.md) | 前端目录、脚本、约定 |
| [Sandbox](../sandbox/README.zh-CN.md) | 隔离的浏览器/Shell/文件运行时 |
| [mcp-runner](../mcp-runner/README.zh-CN.md) | 隔离的 stdio MCP 运行时 |
| [Ops Collector](../ops-collector/README.zh-CN.md) | Patrol 只读 MCP 服务（Kubernetes、注册的 Prometheus 查询与 HTTP 探测） |
| [Ops Actuator](../ops-actuator/README.zh-CN.md) | 审批写入 MCP 服务：重启、扩缩容或回滚已注册工作负载 |
| [Nginx 网关](../deploy/nginx/README.zh-CN.md) | 边缘代理、SSE/WebSocket、TLS |
| [部署脚本](../deploy/scripts/README.zh-CN.md) | 主机调优与健康检查 |
| [仓库脚本](../scripts/README.zh-CN.md) | Quickstart、备份恢复、文档检查、本地验收与巡检夹具 |
| [E2E 验收](../e2e/README.zh-CN.md) | 本地隔离全栈验收 |
| [OpsConsole 演示](../demo/ops-console/README.zh-CN.md) | Web Operator 演示后台 |
| [Patrol 故障实验室](../demo/patrol/README.zh-CN.md) | 一次性 kind 集群夹具 |

## 项目

[贡献指南](../.github/CONTRIBUTING.zh-CN.md) · [安全政策](../.github/SECURITY.zh-CN.md) · [行为准则](../.github/CODE_OF_CONDUCT.zh-CN.md)
