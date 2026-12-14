# OpenCitadel Documentation

[中文](README.zh-CN.md)

Navigation hub for OpenCitadel documentation. Every document is maintained as a pair: `*.md` (English) and
`*.zh-CN.md` (Chinese). Documents describe the code as it is; when behavior changes, update the pair in the same
change and run `./scripts/check-docs.sh`.

## Tutorials

| # | Tutorial | What you do |
| - | -------- | ----------- |
| 1 | [Self-host in 10 minutes](tutorials/01-self-host-10-minutes.md) | `make quickstart`, first login, inference setup, first Run |
| 2 | [Internal knowledge base](tutorials/02-internal-knowledge-base.md) | Build, publish and bind a versioned knowledge base |
| 3 | [MCP integrations](tutorials/03-mcp-integrations.md) | Register MCP servers and use their tools under governance |
| 4 | [Governed Web Operator](tutorials/04-governed-web-operator.md) | Drive the OpsConsole demo with exact host scope and approvals |
| 5 | [Refund reconciliation & compliance](tutorials/05-refund-reconciliation-compliance.md) | Skill-driven run with approvals, then auditor review |
| 6 | [Ops Patrol](tutorials/06-ops-patrol.md) | Read-only patrol on Compose, approved remediation on Kubernetes, kind rehearsal |
| 7 | [10-minute governance demo](tutorials/07-ten-minute-governance-demo.md) | End-to-end governance loop on the demo stack |

## Operations

| Document | Scope |
| -------- | ----- |
| [Deployment](operations/deployment.md) | Compose services and profiles, configuration, HTTPS/domain, DB roles and migrations, backup/restore, Helm summary |
| [Observability](operations/observability.md) | OpenTelemetry traces/metrics/logs, local collector, admin status pages |
| [Ops Patrol operations](operations/ops-patrol.md) | Collector/Actuator deployment, RBAC, recovery and troubleshooting |
| [Helm chart](../deploy/helm/opencitadel/README.md) | Kubernetes install and values |

## Architecture

| Document | Scope |
| -------- | ----- |
| [Overview](architecture/overview.md) | Processes and topology, backend layering, composition, transactions, health, technology choices |
| [Execution kernel](architecture/execution-kernel.md) | Commands, event store, decisions, activities, effects, delegation, context, projections, recovery |
| [Agent capabilities](architecture/agent-capabilities.md) | Tool catalog and exposure, MCP, A2A, skills, sandbox, Web Operator |
| [Governance](architecture/governance.md) | Effect contracts, risk tiers, policy evaluation, approvals, previews, grants, runtime policy |
| [Security](architecture/security.md) | Trust boundaries, authentication, teams/workspaces, RLS, service keys, secrets, egress, audit and evidence |
| [Inference](architecture/inference.md) | Endpoints, models, bindings, resilience, thinking, token usage |
| [Knowledge base](architecture/knowledge-base.md) | Ingestion, versions, retrieval, bindings, memory |
| [Automation & artifacts](architecture/automation-artifacts.md) | Scheduled jobs, webhooks, notifications, artifacts, share links, files |
| [Ops Patrol](architecture/ops-patrol.md) | Packs, runs, collector trust boundary, assertions, evidence, remediation |
| [Execution analysis](architecture/execution-analysis.md) | Execution views, analysis sources, comparison, export |
| [Evaluation](architecture/evaluation.md) | Datasets, suites, batches, judges, isolated environments, replay and the CI eval gate |
| [Frontend](architecture/frontend.md) | Next.js routes, data scoping, API client, SSE, approvals UI, i18n |

## Module guides

| Module | Scope |
| ------ | ----- |
| [API](../api/README.md) | Backend layout, local run, tests |
| [UI](../ui/README.md) | Frontend layout, scripts, conventions |
| [Sandbox](../sandbox/README.md) | Isolated browser/shell/file runtime |
| [mcp-runner](../mcp-runner/README.md) | Isolated stdio MCP runtime |
| [Ops Collector](../ops-collector/README.md) | Read-only Patrol MCP service (Kubernetes, registered Prometheus queries and HTTP probes) |
| [Ops Actuator](../ops-actuator/README.md) | Approved-write MCP service: restart, scale or roll back registered workloads |
| [Nginx gateway](../deploy/nginx/README.md) | Edge proxy, SSE/WebSocket, TLS |
| [Deployment scripts](../deploy/scripts/README.md) | Host tuning and health checks |
| [Repository scripts](../scripts/README.md) | Quickstart, backup/restore, docs check, local acceptance and patrol fixtures |
| [E2E acceptance](../e2e/README.md) | Local isolated full-stack acceptance |
| [OpsConsole demo](../demo/ops-console/README.md) | Web Operator demo back office |
| [Patrol fault lab](../demo/patrol/README.md) | Disposable kind cluster fixtures |

## Project

[Contributing](../.github/CONTRIBUTING.md) · [Security policy](../.github/SECURITY.md) · [Code of conduct](../.github/CODE_OF_CONDUCT.md)
