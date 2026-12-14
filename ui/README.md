# OpenCitadel UI

[中文](README.zh-CN.md)

Next.js 16 / React 19 web UI for OpenCitadel: Agent sessions and the execution
workbench, approvals, knowledge bases, automation, Ops Patrol, analysis,
evaluation, teams, settings and platform administration. The UI is a
projection client — it submits commands to the API and renders the views the
API returns; it never decides workflow state itself.

Architecture: [Frontend](../docs/architecture/frontend.md) ·
[Architecture overview](../docs/architecture/overview.md).

![Frontend routes and data flow](../docs/assets/diagrams/frontend-route-data-flow.png)

## Layout

| Path                                                 | Contents                                                                                                                               |
| ---------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| `src/app/`                                           | App Router routes, root `layout.tsx`, `healthz/route.ts`                                                                               |
| `src/providers/`                                     | `ClientDataProvider`, `AuthProvider`, `ThemeProvider`, sessions / patrol packs / settings dialog / login prompt / page title providers |
| `src/hooks/`                                         | Domain hooks (session detail and streams, execution workbench, pagination, capabilities)                                               |
| `src/lib/api/`                                       | `fetch.ts` transport and SSE helpers, per-domain clients, `generated/schema.d.ts`                                                      |
| `src/lib/session-events/`, `src/lib/execution-view/` | Event normalization and store, workbench state and event subscription                                                                  |
| `src/components/`                                    | Components by domain; `components/ui/` holds Radix-based primitives                                                                    |
| `src/i18n/`, `messages/`                             | next-intl config and the `en` / `zh` catalogs                                                                                          |
| `scripts/`                                           | OpenAPI type generation (`generate-api-contract.mjs`, `export-openapi.py`) and i18n checkers                                           |

## Running locally

Full stack (recommended): run `make quickstart` at the repository root and
open `http://localhost:8088` — nginx serves the UI and proxies `/api`.

UI dev server against that stack:

```bash
cd ui
npm ci
npm run dev            # http://localhost:3000
```

`next dev` rewrites `/api/*` to `NEXT_PUBLIC_API_PROXY_TARGET` (default
`http://localhost:8088`, the Compose nginx). When you sign in or follow
invitations/OAuth from `:3000`, set the backend's `FRONTEND_BASE_URL` to
`http://localhost:3000` so links and redirects return to the dev server.

## Scripts

| Script                               | Purpose                                                                                                                     |
| ------------------------------------ | --------------------------------------------------------------------------------------------------------------------------- |
| `npm run dev` / `build` / `start`    | Next.js dev server, production build (`output: "standalone"`), production server                                            |
| `npm run test`                       | Vitest (`src/**/*.test.ts(x)`, setup in `src/test-utils/setup.ts`)                                                          |
| `npm run typecheck`                  | `tsc --noEmit`                                                                                                              |
| `npm run lint` / `lint:fix`          | ESLint with `--max-warnings=0`                                                                                              |
| `npm run format` / `format:check`    | Prettier (with the Tailwind plugin)                                                                                         |
| `npm run i18n:check`                 | Catalog checker tests + `scripts/check-i18n-keys.mjs` (missing, unused, mismatched and dynamic keys)                        |
| `npm run api:generate` / `api:check` | Regenerate / verify `src/lib/api/generated/schema.d.ts` from the FastAPI OpenAPI schema (needs `uv` and the `api/` project) |

`make quality-check` runs `format:check`, `i18n:check`, `api:check`, `typecheck`
and `lint`; CI ("UI tests") runs the same plus `test` and `build`. `make test-ui`
runs the Vitest suite.

## Environment variables

| Variable                       | Default                 | Purpose                                            |
| ------------------------------ | ----------------------- | -------------------------------------------------- |
| `NEXT_PUBLIC_API_BASE_URL`     | `/api`                  | Browser API base; also a build arg in `Dockerfile` |
| `NEXT_PUBLIC_API_PROXY_TARGET` | `http://localhost:8088` | Target of the `/api/*` rewrite in `next.config.ts` |
| `PORT`, `HOSTNAME`             | `3000`, `0.0.0.0`       | Standalone server bind in the container image      |

## Conventions

- Call the API only through `src/lib/api/` (`fetch.ts` adds credentials,
  CSRF, `X-Workspace-Id` and one-shot token refresh). Do not hard-code API
  paths in components.
- Use types from `generated/schema.d.ts`; after backend schema changes run
  `npm run api:generate`.
- `messages/en.json` and `messages/zh.json` are the only translation sources;
  update both. User-facing strings in components go through `useTranslations`.
- Authenticated shared data is scoped by `userId + workspaceId` through
  `ClientDataProvider`; do not cache it in module globals.

## Container image

`Dockerfile` builds on `node:22-alpine` in three stages (deps, builder, runner)
and runs `node server.js` on port 3000. The Compose service is
`opencitadel-ui`; its health check is `GET /healthz`.
