# OpenCitadel UI

[English](README.md)

OpenCitadel 的 Next.js 16 / React 19 Web UI：Agent 会话与执行工作台、审批、知识库、
自动化、Ops 巡检、分析、评测、团队、设置和平台管理。UI 是投影客户端：向 API 提交
命令、渲染 API 返回的视图，自己从不决定工作流状态。

架构说明：[前端](../docs/architecture/frontend.zh-CN.md) ·
[架构总览](../docs/architecture/overview.zh-CN.md)。

![前端路由与数据流](../docs/assets/diagrams/frontend-route-data-flow.png)

## 目录结构

| 路径                                                 | 内容                                                                                                                 |
| ---------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `src/app/`                                           | App Router 路由、根 `layout.tsx`、`healthz/route.ts`                                                                 |
| `src/providers/`                                     | `ClientDataProvider`、`AuthProvider`、`ThemeProvider`，以及会话 / 巡检包 / 设置对话框 / 登录提示 / 页面标题 Provider |
| `src/hooks/`                                         | 领域 hook（会话详情与流、执行工作台、分页、能力）                                                                    |
| `src/lib/api/`                                       | `fetch.ts` 传输层与 SSE 辅助函数、各领域客户端、`generated/schema.d.ts`                                              |
| `src/lib/session-events/`、`src/lib/execution-view/` | 事件归一化与 store、工作台状态与事件订阅                                                                             |
| `src/components/`                                    | 按领域划分的组件；`components/ui/` 是基于 Radix 的基础组件                                                           |
| `src/i18n/`、`messages/`                             | next-intl 配置与 `en` / `zh` 文案目录                                                                                |
| `scripts/`                                           | OpenAPI 类型生成（`generate-api-contract.mjs`、`export-openapi.py`）和 i18n 检查脚本                                 |

## 本地运行

推荐整套启动：在仓库根目录执行 `make quickstart`，打开 `http://localhost:8088`，
由 nginx 提供 UI 并代理 `/api`。

在这套服务之上跑 UI 开发服务器：

```bash
cd ui
npm ci
npm run dev            # http://localhost:3000
```

`next dev` 会把 `/api/*` 重写到 `NEXT_PUBLIC_API_PROXY_TARGET`（默认
`http://localhost:8088`，即 Compose 的 nginx）。如果从 `:3000` 登录或走邀请 / OAuth，
需要把后端的 `FRONTEND_BASE_URL` 设为 `http://localhost:3000`，链接和回跳才会回到
开发服务器。

## 脚本

| 脚本                                 | 用途                                                                                                      |
| ------------------------------------ | --------------------------------------------------------------------------------------------------------- |
| `npm run dev` / `build` / `start`    | Next.js 开发服务器、生产构建（`output: "standalone"`）、生产服务器                                        |
| `npm run test`                       | Vitest（`src/**/*.test.ts(x)`，初始化文件 `src/test-utils/setup.ts`）                                     |
| `npm run typecheck`                  | `tsc --noEmit`                                                                                            |
| `npm run lint` / `lint:fix`          | ESLint，`--max-warnings=0`                                                                                |
| `npm run format` / `format:check`    | Prettier（含 Tailwind 插件）                                                                              |
| `npm run i18n:check`                 | 目录检查器测试 + `scripts/check-i18n-keys.mjs`（缺失、未使用、不一致和动态键）                            |
| `npm run api:generate` / `api:check` | 从 FastAPI OpenAPI schema 重新生成 / 校验 `src/lib/api/generated/schema.d.ts`（需要 `uv` 和 `api/` 工程） |

`make quality-check` 会跑 `format:check`、`i18n:check`、`api:check`、`typecheck`
和 `lint`；CI 的 "UI tests" job 在此之外还跑 `test` 和 `build`。`make test-ui` 只跑 Vitest。

## 环境变量

| 变量                           | 默认值                  | 用途                                                |
| ------------------------------ | ----------------------- | --------------------------------------------------- |
| `NEXT_PUBLIC_API_BASE_URL`     | `/api`                  | 浏览器侧 API 基础地址；也是 `Dockerfile` 的构建参数 |
| `NEXT_PUBLIC_API_PROXY_TARGET` | `http://localhost:8088` | `next.config.ts` 中 `/api/*` 重写的目标             |
| `PORT`、`HOSTNAME`             | `3000`、`0.0.0.0`       | 容器镜像里 standalone 服务的监听地址                |

## 约定

- 只通过 `src/lib/api/` 调用 API（`fetch.ts` 负责凭据、CSRF、`X-Workspace-Id` 和
  一次性 token 刷新）。不要在组件里硬编码 API 路径。
- 使用 `generated/schema.d.ts` 中的类型；后端 schema 变更后执行
  `npm run api:generate`。
- `messages/en.json` 和 `messages/zh.json` 是唯一的翻译来源，两份要同步更新。组件
  里面向用户的文字一律经 `useTranslations`。
- 已认证的共享数据通过 `ClientDataProvider` 按 `userId + workspaceId` 划分作用域，
  不要缓存在模块级全局变量里。

## 容器镜像

`Dockerfile` 基于 `node:22-alpine` 分三个阶段（deps、builder、runner），在 3000
端口运行 `node server.js`。Compose 服务名为 `opencitadel-ui`，健康检查是
`GET /healthz`。
