# Frontend

[中文](frontend.zh-CN.md)

The web UI (`ui/`) is a Next.js 16 / React 19 App Router application. It is a
**projection client**: it submits commands to the API and renders the formal
views the API returns (sessions, Runs, approvals, resource versions, evaluation
batches). Workflow state is never inferred from a connection, a timer or local
state; an SSE event only tells the UI that it should re-read a view.

In Compose the UI runs as the standalone server `node server.js` on port 3000
behind nginx, which routes `/api/` to the API and everything else to the UI.
The browser therefore talks to one origin and all API calls go to `/api`.

![Frontend routes and data flow](../assets/diagrams/frontend-route-data-flow.png)

## Source layout

| Path | Contents |
| --- | --- |
| `ui/src/app/` | App Router routes (`page.tsx`, `layout.tsx`), `healthz/route.ts`, `error.tsx`, `global-error.tsx`, `loading.tsx`, `not-found.tsx` |
| `ui/src/providers/` | React context providers mounted by the root layout and `AppShell` |
| `ui/src/hooks/` | Domain hooks: session detail and streams, execution workbench, pagination, capabilities, inference settings |
| `ui/src/lib/api/` | The only place that knows API paths: `fetch.ts` transport, one client module per domain, `generated/schema.d.ts`, `types/` |
| `ui/src/lib/session-events/` | SSE event normalization, ordered event store, timeline projections, streaming-text reducer |
| `ui/src/lib/execution-view/` | Workbench state: URL selection, playback, trace loading, action availability, event subscription |
| `ui/src/lib/analysis-view/`, `ui/src/lib/evaluation-view/` | View helpers for analysis (baselines, diffs, chart contracts) and evaluation pages |
| `ui/src/lib/data/` | `ClientDataScope` and `ScopedResourceCache` |
| `ui/src/components/` | UI by domain: `session/`, `execution/`, `admin/`, `settings/`, `knowledge/`, `patrol/`, `automation/`, `evaluation/`, `analysis/`, `resource/` (version status, build candidates), `workspace/` (session and knowledge context panels), `tool-use/` (tool-call renderers), `ui/` (Radix-based primitives) |
| `ui/src/i18n/` | next-intl request config, locale detection, `translate()` for non-React code |
| `ui/messages/` | `en.json`, `zh.json` — the only translation catalogs |

## Routes

Navigation is defined in `ui/src/lib/nav-modules.ts` (icon rail modules: Analysis,
Evaluations, Chat, Ops Patrol, Automation, Knowledge, plus Admin) and
`ui/src/lib/admin-nav.ts` (admin side panel). Approvals and Teams have no rail icon;
they are reached from the header indicator and the account menu.

| Module | Routes | Notes |
| --- | --- | --- |
| Chat | `/`, `/sessions`, `/sessions/[id]`, `/runs/[id]` | `/` starts a session (model, skill, knowledge/context and operator-scope pickers); `/sessions` redirects to `/`; `/sessions/[id]` is the conversation workbench; `/runs/[id]` is the Live/Playback execution workbench |
| Approvals | `/approvals` | Cross-session reviewer inbox; header indicator polls every 60 s |
| Knowledge | `/knowledge`, `/knowledge/[id]` | Knowledge bases, candidate builds, version history |
| Automation | `/automation` | Scheduled jobs and their firing history |
| Ops Patrol | `/patrols`, `/patrols/new`, `/patrols/[id]`, `/patrols/[id]/edit`, `/patrol-runs`, `/patrol-runs/[id]` | Patrol packs, runs, evidence and remediation |
| Analysis | `/analysis`, `/analysis/comparisons/[id]` | Captured analysis, comparisons, exports |
| Evaluations | `/evaluations` and `datasets`, `datasets/[id]`, `configs`, `configs/[id]`, `rubrics`, `rubrics/[id]`, `suites`, `suites/[id]`, `recordings`, `environments`, `batches/[id]`, `reviews` | Evaluation control plane |
| Admin | `/admin`, `/admin/users`, `/admin/teams`, `/admin/invitations`, `/admin/execution-definitions`, `/admin/observability`, `/admin/audit`, `/admin/governance`, `/admin/compliance`, `/admin/compliance/report`, `/admin/compliance/sessions/[sessionId]` | Visible to `global_role` admin or auditor (`AdminGuard`); items marked `adminOnly` are hidden from auditors |
| Teams | `/teams`, `/teams/[id]` | Workspaces, members, approver groups |
| Shell-less | `/login`, `/register`, `/invitations/[token]`, `/share/artifact/[token]` | Rendered without the app shell |

Settings are a dialog, not a route (`ui/src/components/open-citadel-settings.tsx`):
General (language, theme, password), Inference, Skills, Memory,
Integrations (MCP servers, A2A agents, service keys) and an admin-only Runtime
section (Runtime Policy) that auditors can read.

## Provider stack

`ui/src/app/layout.tsx` mounts, outermost first:

1. `NextIntlClientProvider` — locale and messages resolved on the server.
2. `ThemeProvider` — light/dark; an inline script applies the stored
   `opencitadel-theme` before hydration to avoid a flash.
3. `ClientDataProvider` — owns the authenticated data scope.
4. `AuthProvider` — loads the current user via `authApi.me()`, revalidates on
   `popstate`/`pageshow`, reacts to the `auth:required` window event.
5. `AppShell` — layout and route guard, plus `SessionsProvider`,
   `PatrolPacksProvider`, `SettingsDialogProvider`, `LoginPromptProvider`,
   `PageTitleProvider`. The session and patrol providers are mounted once at the
   shell level so switching modules does not tear down their SSE connections.

`AppShell` redirects anonymous users away from `/admin`, `/teams` and
`/approvals` to `/login`; other pages use `useRequireAuth` to prompt for login
when an action needs it.

### Scoped client data

`ClientDataProvider` (`ui/src/providers/client-data-provider.tsx`) defines the
scope as `{ userId, workspaceId }`. The active workspace is stored per user in
`localStorage` (`opencitadel-active-workspace:<userId>`) and mirrored to
`opencitadel-active-workspace`, which the transport sends as `X-Workspace-Id`.

Shared resources (`inference`, `skills`) are cached in a
`ScopedResourceCache` keyed by scope and resource. Each key has a generation
number; invalidating a scope or a resource bumps the generation, so a response
that started under the old generation is returned to its caller but never
stored. Logging out clears every entry. Hooks that hold their own data
(execution workbench, approvals) build their request keys from
`user.id + workspaceId + scopeRevision` and abort in-flight requests when the
key changes.

## API client

All HTTP goes through `ui/src/lib/api/fetch.ts`:

- Base URL `NEXT_PUBLIC_API_BASE_URL` (default `/api`), `credentials: "include"`.
- `X-CSRF-Token` is echoed from the `__Host-csrf_token` cookie (HTTPS) or
  `csrf_token` (HTTP) on every non-GET/HEAD/OPTIONS request.
- `X-Workspace-Id` from the active workspace, or an explicit `workspaceId`
  snapshot (`snapshotRequestOptions`) for multi-page reads.
- On 401 the client calls `POST /auth/refresh` once (shared promise) and
  retries; if refresh fails it dispatches `auth:required`.
- Responses use the envelope `{ code, msg, data, error_key, error_params }`.
  Errors become `ApiError`; `error_key` is translated through
  `translate()`, so backend messages are localized by key.

Domain modules (`session.ts`, `execution-view.ts`, `approvals.ts`,
`knowledge.ts`, `evaluations.ts`, `admin.ts`, `patrols.ts`, …) wrap these
helpers. Types come from `generated/schema.d.ts`, produced by
`npm run api:generate` (`ui/scripts/generate-api-contract.mjs` exports the
FastAPI OpenAPI schema through `ui/scripts/export-openapi.py` and runs
`openapi-typescript`). `npm run api:check` fails when the file is stale.

### SSE handling

The browser does not use `EventSource`; streams are read with `fetch` so the
same CSRF, workspace and refresh logic applies. `parseSSEStream` splits frames
on blank lines and handles `event:`, `data:` (JSON) and `id:`.

| Helper | Method | Resume token | Used by |
| --- | --- | --- | --- |
| `createSSEStream` | POST with JSON body | in body (`event_id`) | `POST /sessions/{id}/chat` (message submission and reconnect), `POST /sessions/stream` (session list) |
| `createAuthenticatedEventStream` | GET | `Last-Event-ID` header | `GET /execution-runs/{id}/events/stream`, `GET /evaluation/batches/{id}/events/stream` |
| `createIngestStream` | GET | `?event_id=` | `GET /knowledge-bases/{id}/ingest`, `GET /notifications/stream` |

Session conversation (`ui/src/hooks/use-session-streams.ts`): events are
normalized (`lib/session-events/normalize.ts`) and appended to a
`SessionEventStore` that de-duplicates by fingerprint and keeps order;
timeline items are derived projections. While a session is `running` or
`waiting` the hook keeps a stream open, resumes from the last event id after a
drop, and shows `reconnecting` and then `stale` after repeated empty retries.

Execution workbench (`ui/src/lib/execution-view/event-subscription.ts`):
the subscription first anchors at the newest public event (`latest=true`),
then streams with `Last-Event-ID`. Every new event, de-duplicated by
`event_id`, only **invalidates** the workbench, which re-reads its bounded
pages. A `refresh` event re-anchors; `permission_denied`, 401 or 403 stop the
subscription; 409 re-anchors; other failures reconnect with exponential
backoff from 1 s to 30 s. Feed cursors never become playback positions; the
playback `at` is a separate URL parameter.

## Approvals UI

- `/approvals` (`ui/src/app/approvals/page.tsx`) lists `GET /approvals` with a
  status filter (`pending`, `approved`, `rejected`, `declined_with_feedback`,
  `cancelled`, `expired`) and `group_by=root_run`, so delegated child Runs sit
  next to their root. Items with the same `batch_id` (tool calls proposed in
  one model turn) are grouped by `groupApprovalBatches` and can be decided in
  one request with per-item verdicts.
- Single decisions go to `POST /approval-batches/{approval_id}/commands/decide`,
  batch decisions to `POST /approval-batches/{batch_id}/commands/decide-batch`; chat text is
  never an approval channel. After a decision the client fires
  `APPROVALS_CHANGED_EVENT`, which refreshes the header
  `ApprovalsIndicator` immediately instead of waiting for its 60 s poll.
- Inside a session the workbench uses `useExecutionApprovalDecision`: the
  decision target is re-checked against the current Run view, and a write
  whose outcome is uncertain stays locked (no automatic retry) until a fresh
  authorized read reconciles it. Approval cards are in
  `ui/src/components/execution/approval-*.tsx` and
  `ui/src/components/session/approval-*.tsx`.
- Clarifications use `ClarificationCard`
  (`ui/src/components/session/clarification-card.tsx`). An agent question is answered
  through the same approval decision (the chosen option as `approved`, decline as
  `rejected`); an MCP elicitation (`source: "mcp_input"`) renders its requested schema as
  a form and posts to
  `POST /execution-runs/{run_id}/input-requests/{request_id}/commands/answer`
  (`ui/src/lib/api/input-requests.ts`) with `accept` or `decline`.

## Internationalization

- Locales `en` (default) and `zh`, no URL prefix (`localePrefix: "never"`).
  The server picks the `NEXT_LOCALE` cookie, else the `Accept-Language` header
  (`ui/src/i18n/request.ts`), and loads `messages/<locale>.json`.
- Components use `useTranslations`; code outside React (`fetch.ts`, error
  mapping) uses `translate()` from `ui/src/i18n/translate.ts`.
- `npm run i18n:check` runs the catalog checker tests and
  `scripts/check-i18n-keys.mjs`, which rejects missing, unused or mismatched
  keys between the two catalogs and validates dynamic keys against
  `contracts/i18n-runtime-keys.json`.

## Other browser integrations

- VNC: `vnc-viewer.tsx` uses `@novnc/novnc` over the WebSocket
  `/api/sessions/{id}/vnc`, which the API proxies to the session sandbox.
- Markdown and diagrams: `react-markdown` + `remark-gfm`, `mermaid`.
- Charts: `recharts` (admin usage and governance overviews).
- Long timelines: `@tanstack/react-virtual`.

## Build and runtime configuration

| Variable | Where | Default | Effect |
| --- | --- | --- | --- |
| `NEXT_PUBLIC_API_BASE_URL` | build arg (`ui/Dockerfile`) and dev | `/api` | Browser API base URL |
| `NEXT_PUBLIC_API_PROXY_TARGET` | `next.config.ts` rewrites | `http://localhost:8088` | Where `next dev` proxies `/api/*` |
| `PORT`, `HOSTNAME` | runtime image | `3000`, `0.0.0.0` | Standalone server bind |

`next.config.ts` sets `output: "standalone"` and the next-intl plugin. Tests run
with Vitest (`src/**/*.test.ts(x)`); see [ui/README.md](../../ui/README.md) for
commands.

## Related documentation

- [Architecture overview](overview.md) · [Execution kernel](execution-kernel.md) · [Governance](governance.md)
- [Execution analysis](execution-analysis.md) · [Evaluation](evaluation.md)
