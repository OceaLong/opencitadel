# 前端

[English](frontend.md)

Web UI（`ui/`）是 Next.js 16 / React 19 的 App Router 应用。它是一个**投影客户端**：
向 API 提交命令，渲染 API 返回的正式视图（会话、Run、审批、资源版本、评测批次）。
工作流状态从不由连接、计时器或本地状态推断；SSE 事件只是通知 UI 去重新读取视图。

在 Compose 中 UI 以 standalone 服务 `node server.js` 运行在 3000 端口，前面是
nginx：`/api/` 转给 API，其余转给 UI。浏览器因此只面对一个源，所有 API 调用都走
`/api`。

![前端路由与数据流](../assets/diagrams/frontend-route-data-flow.png)

## 源码结构

| 路径 | 内容 |
| --- | --- |
| `ui/src/app/` | App Router 路由（`page.tsx`、`layout.tsx`）、`healthz/route.ts`、`error.tsx`、`global-error.tsx`、`loading.tsx`、`not-found.tsx` |
| `ui/src/providers/` | 由根 layout 和 `AppShell` 挂载的 React Context Provider |
| `ui/src/hooks/` | 领域 hook：会话详情与流、执行工作台、分页、能力、推理设置 |
| `ui/src/lib/api/` | 唯一知道 API 路径的地方：`fetch.ts` 传输层、每个领域一个客户端模块、`generated/schema.d.ts`、`types/` |
| `ui/src/lib/session-events/` | SSE 事件归一化、有序事件 store、时间线投影、流式文本 reducer |
| `ui/src/lib/execution-view/` | 工作台状态：URL 选择、回放、trace 加载、动作可用性、事件订阅 |
| `ui/src/lib/analysis-view/`、`ui/src/lib/evaluation-view/` | 分析页（基线、差异、图表契约）与评测页的视图辅助 |
| `ui/src/lib/data/` | `ClientDataScope` 与 `ScopedResourceCache` |
| `ui/src/components/` | 按领域划分的组件：`session/`、`execution/`、`admin/`、`settings/`、`knowledge/`、`patrol/`、`automation/`、`evaluation/`、`analysis/`、`resource/`（版本状态、候选构建）、`workspace/`（会话与知识上下文面板）、`tool-use/`（工具调用渲染）、`ui/`（基于 Radix 的基础组件） |
| `ui/src/i18n/` | next-intl 请求配置、语言检测、供非 React 代码用的 `translate()` |
| `ui/messages/` | `en.json`、`zh.json`，唯一的翻译目录 |

## 路由

导航定义在 `ui/src/lib/nav-modules.ts`（图标栏模块：分析、评测、Chat、Ops 巡检、
自动化、知识库，另加管理端）和 `ui/src/lib/admin-nav.ts`（管理端侧栏）。审批与团队
没有图标栏入口，分别从顶栏指示器和账户菜单进入。

| 模块 | 路由 | 说明 |
| --- | --- | --- |
| Chat | `/`、`/sessions`、`/sessions/[id]`、`/runs/[id]` | `/` 发起会话（模型、技能、知识 / 上下文、操作员范围选择器）；`/sessions` 重定向到 `/`；`/sessions/[id]` 是对话工作台；`/runs/[id]` 是 Live/Playback 执行工作台 |
| 审批 | `/approvals` | 跨会话的审批收件箱；顶栏指示器每 60 秒轮询一次 |
| 知识库 | `/knowledge`、`/knowledge/[id]` | 知识库、候选构建、版本历史 |
| 自动化 | `/automation` | 定时任务及其触发历史 |
| Ops 巡检 | `/patrols`、`/patrols/new`、`/patrols/[id]`、`/patrols/[id]/edit`、`/patrol-runs`、`/patrol-runs/[id]` | 巡检包、运行、证据与修复 |
| 分析 | `/analysis`、`/analysis/comparisons/[id]` | 捕获式分析、对比、导出 |
| 评测 | `/evaluations` 及 `datasets`、`datasets/[id]`、`configs`、`configs/[id]`、`rubrics`、`rubrics/[id]`、`suites`、`suites/[id]`、`recordings`、`environments`、`batches/[id]`、`reviews` | 评测控制面 |
| 管理端 | `/admin`、`/admin/users`、`/admin/teams`、`/admin/invitations`、`/admin/execution-definitions`、`/admin/observability`、`/admin/audit`、`/admin/governance`、`/admin/compliance`、`/admin/compliance/report`、`/admin/compliance/sessions/[sessionId]` | `global_role` 为 admin 或 auditor 可见（`AdminGuard`）；标记 `adminOnly` 的条目对审计员隐藏 |
| 团队 | `/teams`、`/teams/[id]` | 工作区、成员、审批组 |
| 无外壳页面 | `/login`、`/register`、`/invitations/[token]`、`/share/artifact/[token]` | 不渲染应用外壳 |

设置是对话框而不是路由（`ui/src/components/open-citadel-settings.tsx`）：
通用（语言、主题、密码）、推理、技能、记忆、集成（MCP 服务、A2A 智能体、
服务密钥），以及仅管理员可编辑、审计员可只读查看的运行时（Runtime Policy）分区。

## Provider 栈

`ui/src/app/layout.tsx` 从外到内挂载：

1. `NextIntlClientProvider`：语言与文案在服务端解析。
2. `ThemeProvider`：明暗主题；hydration 前用内联脚本应用已存的
   `opencitadel-theme`，避免闪烁。
3. `ClientDataProvider`：持有已认证数据的作用域。
4. `AuthProvider`：通过 `authApi.me()` 加载当前用户，在 `popstate` / `pageshow`
   时重新校验，响应 `auth:required` 窗口事件。
5. `AppShell`：布局与路由守卫，并挂载 `SessionsProvider`、`PatrolPacksProvider`、
   `SettingsDialogProvider`、`LoginPromptProvider`、`PageTitleProvider`。会话和巡检
   Provider 在外壳层只挂一次，切换模块不会断开它们的 SSE 连接。

`AppShell` 会把匿名用户从 `/admin`、`/teams`、`/approvals` 重定向到 `/login`；
其他页面在动作需要登录时通过 `useRequireAuth` 弹出登录提示。

### 带作用域的客户端数据

`ClientDataProvider`（`ui/src/providers/client-data-provider.tsx`）把作用域定义为
`{ userId, workspaceId }`。当前工作区按用户存在 `localStorage`
（`opencitadel-active-workspace:<userId>`），并镜像到
`opencitadel-active-workspace`，由传输层作为 `X-Workspace-Id` 发送。

共享资源（`inference`、`skills`）缓存在按作用域 + 资源名做键的
`ScopedResourceCache` 中。每个键带代号（generation）；作废作用域或资源会递增代号，
旧代号期间发出的请求结果仍返回给调用方，但不会写入缓存。登出会清空全部条目。
自己持有数据的 hook（执行工作台、审批）用 `user.id + workspaceId + scopeRevision`
构造请求键，键变化时中止在途请求。

## API 客户端

所有 HTTP 都经过 `ui/src/lib/api/fetch.ts`：

- 基础 URL 为 `NEXT_PUBLIC_API_BASE_URL`（默认 `/api`），`credentials: "include"`。
- 所有非 GET/HEAD/OPTIONS 请求回显 `X-CSRF-Token`，值取自 `__Host-csrf_token`
  cookie（HTTPS）或 `csrf_token`（HTTP）。
- `X-Workspace-Id` 取当前工作区；多页读取可用 `snapshotRequestOptions` 固定一个
  `workspaceId` 快照。
- 遇到 401 时只调用一次 `POST /auth/refresh`（共享 Promise）并重试；刷新失败则派发
  `auth:required`。
- 响应信封为 `{ code, msg, data, error_key, error_params }`。错误转为 `ApiError`，
  `error_key` 经 `translate()` 翻译，后端消息按键本地化。

各领域模块（`session.ts`、`execution-view.ts`、`approvals.ts`、`knowledge.ts`、
`evaluations.ts`、`admin.ts`、`patrols.ts` 等）封装这些辅助函数。类型来自
`generated/schema.d.ts`，由 `npm run api:generate` 生成
（`ui/scripts/generate-api-contract.mjs` 通过 `ui/scripts/export-openapi.py` 导出
FastAPI 的 OpenAPI schema，再调用 `openapi-typescript`）。文件过期时
`npm run api:check` 会失败。

### SSE 处理

浏览器不用 `EventSource`，而是用 `fetch` 读取流，从而复用同一套 CSRF、工作区和
刷新逻辑。`parseSSEStream` 以空行切分帧，解析 `event:`、`data:`（JSON）和 `id:`。

| 辅助函数 | 方法 | 续传标记 | 使用方 |
| --- | --- | --- | --- |
| `createSSEStream` | POST + JSON body | body 里的 `event_id` | `POST /sessions/{id}/chat`（发消息与重连）、`POST /sessions/stream`（会话列表） |
| `createAuthenticatedEventStream` | GET | `Last-Event-ID` 请求头 | `GET /execution-runs/{id}/events/stream`、`GET /evaluation/batches/{id}/events/stream` |
| `createIngestStream` | GET | `?event_id=` | `GET /knowledge-bases/{id}/ingest`、`GET /notifications/stream` |

会话对话（`ui/src/hooks/use-session-streams.ts`）：事件先归一化
（`lib/session-events/normalize.ts`），再追加到按指纹去重并保持顺序的
`SessionEventStore`；时间线条目是派生投影。会话处于 `running` 或 `waiting` 时
hook 保持一条流，断线后从最后的事件 id 续传，多次空重试后状态依次显示
`reconnecting`、`stale`。

执行工作台（`ui/src/lib/execution-view/event-subscription.ts`）：订阅先锚定到最新
一条公开事件（`latest=true`），再带 `Last-Event-ID` 打开流。每个新事件按
`event_id` 去重后只做**作废**，由工作台重新读取其有界分页。`refresh` 事件触发重新
锚定；`permission_denied`、401、403 终止订阅；409 重新锚定；其他失败按 1 秒到
30 秒的指数退避重连。feed 游标从不变成回放位置；回放的 `at` 是独立的 URL 参数。

## 审批 UI

- `/approvals`（`ui/src/app/approvals/page.tsx`）以状态过滤（`pending`、`approved`、
  `rejected`、`declined_with_feedback`、`cancelled`、`expired`）和
  `group_by=root_run` 读取 `GET /approvals`，委派出去的子 Run 紧挨其根 Run 展示。
  同一 `batch_id` 的条目（同一轮模型调用提出的多个工具调用）由
  `groupApprovalBatches` 聚合，可一次请求逐项给出裁决。
- 单条决策走 `POST /approval-batches/{approval_id}/commands/decide`，批量决策走
  `POST /approval-batches/{batch_id}/commands/decide-batch`；聊天文本永远不是审批
  通道。决策后客户端派发 `APPROVALS_CHANGED_EVENT`，顶栏 `ApprovalsIndicator`
  立即刷新，不必等 60 秒轮询。
- 会话内工作台使用 `useExecutionApprovalDecision`：决策目标会对照当前 Run 视图再
  校验一次；结果不确定的写操作保持锁定（不自动重试），直到一次新的已授权读取完成
  对账。审批卡片位于 `ui/src/components/execution/approval-*.tsx` 和
  `ui/src/components/session/approval-*.tsx`。
- 澄清使用 `ClarificationCard`（`ui/src/components/session/clarification-card.tsx`）。
  Agent 提出的问题走同一个审批决策（所选选项为 `approved`，拒绝为 `rejected`）；MCP
  elicitation（`source: "mcp_input"`）按其请求的 schema 渲染表单，以 `accept` 或
  `decline` 提交到
  `POST /execution-runs/{run_id}/input-requests/{request_id}/commands/answer`
  （`ui/src/lib/api/input-requests.ts`）。

## 国际化

- 语言为 `en`（默认）和 `zh`，URL 不带语言前缀（`localePrefix: "never"`）。
  服务端优先取 `NEXT_LOCALE` cookie，否则看 `Accept-Language` 请求头
  （`ui/src/i18n/request.ts`），再加载 `messages/<locale>.json`。
- 组件使用 `useTranslations`；React 之外的代码（`fetch.ts`、错误映射）使用
  `ui/src/i18n/translate.ts` 的 `translate()`。
- `npm run i18n:check` 运行目录检查器测试和 `scripts/check-i18n-keys.mjs`：拒绝两份
  目录之间缺失、未使用或不一致的键，并按 `contracts/i18n-runtime-keys.json` 校验
  动态键。

## 其他浏览器集成

- VNC：`vnc-viewer.tsx` 用 `@novnc/novnc` 连接 WebSocket
  `/api/sessions/{id}/vnc`，由 API 代理到会话沙箱。
- Markdown 与图：`react-markdown` + `remark-gfm`、`mermaid`。
- 图表：`recharts`（管理端用量与治理总览）。
- 长时间线：`@tanstack/react-virtual`。

## 构建与运行配置

| 变量 | 位置 | 默认值 | 作用 |
| --- | --- | --- | --- |
| `NEXT_PUBLIC_API_BASE_URL` | 构建参数（`ui/Dockerfile`）与开发环境 | `/api` | 浏览器侧 API 基础 URL |
| `NEXT_PUBLIC_API_PROXY_TARGET` | `next.config.ts` rewrites | `http://localhost:8088` | `next dev` 把 `/api/*` 代理到哪里 |
| `PORT`、`HOSTNAME` | 运行镜像 | `3000`、`0.0.0.0` | standalone 服务监听地址 |

`next.config.ts` 设置了 `output: "standalone"` 和 next-intl 插件。测试用 Vitest
（`src/**/*.test.ts(x)`）；命令见 [ui/README.zh-CN.md](../../ui/README.zh-CN.md)。

## 相关文档

- [架构总览](overview.zh-CN.md) · [执行内核](execution-kernel.zh-CN.md) · [治理](governance.zh-CN.md)
- [执行分析](execution-analysis.zh-CN.md) · [评测](evaluation.zh-CN.md)
