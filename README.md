<div align="center">

# OpenCitadel

### The governed, self-hosted AI agent platform

**Models propose. OpenCitadel decides. Every step leaves evidence.**

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12+-green.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.130+-teal.svg)](https://fastapi.tiangolo.com/)
[![Next.js](https://img.shields.io/badge/Next.js-16-black.svg)](https://nextjs.org/)
[![Docker](https://img.shields.io/badge/docker--compose-ready-blue.svg)](https://docs.docker.com/compose/)

[简体中文](README.zh-CN.md) · [Quick start](#quick-start) · [Documentation](docs/README.md) · [Demo video](https://www.bilibili.com/video/BV1QGNi6BERh/?vd_source=4ce3545913066879813a27e759a60c52) · [GitHub](https://github.com/OceaLong/opencitadel)

</div>

---

Once an agent can drive a browser, a shell, files and internal systems, the hard question is
no longer "can it do this?" but **"should it, who approved it, and can we prove what happened?"**

OpenCitadel answers all three inside the execution protocol itself. Every tool call the model
proposes has its contract frozen and its risk tier set by Cedar policy; risky calls are
previewed and approved by a human, then re-checked live right before they are sent. The whole
path is a hash-chained event log in PostgreSQL that exports as an offline-verifiable evidence
package. Data, model calls and files never leave your network.

![One governed tool call](docs/assets/diagrams/readme-governed-call.png)

## Why OpenCitadel

<table>
<tr>
<td width="33%" valign="top">

### 🛡️ Models only propose

A tool call is a proposal, not an action. Cedar policy assigns T0–T3: T0 runs, T1/T2 are
dry-run previewed and approved, T3 is denied. The kill switch is live, and if anything
changes before sending, nothing is sent.

</td>
<td width="33%" valign="top">

### 🔍 Every step is evidence

Frozen contracts, policy verdicts, previews, approvals and send receipts are all
hash-chained events. An audit chain plus Ed25519-signed evidence packages, with optional
RFC 3161 anchoring, let auditors verify offline.

</td>
<td width="33%" valign="top">

### 🏠 Fully self-hosted

Models, data and files stay on your network. Forced RLS tenant isolation, secrets
decrypted only at send time, sandboxes and mcp-runner on their own networks behind an
egress proxy. Start on Compose, scale out on Helm.

</td>
</tr>
</table>

Most agent-governance offerings are point solutions; OpenCitadel is an integrated platform:

| Capability        | MCP gateways     | Agent firewalls / guardrails | Read-only diagnostics (k8sgpt, etc.) | **OpenCitadel**                                                     |
| ----------------- | ---------------- | ---------------------------- | ------------------------------------ | ------------------------------------------------------------------- |
| Coverage          | MCP traffic only | Single interception point    | Read-only, no execution              | Browser / shell / file / MCP / A2A — the full tool chain            |
| Policy            | Routing rules    | Rules / classifiers          | —                                    | Cedar policy + T0–T3 risk tiers + kill switch                       |
| Human-in-the-loop | —                | Approval point               | —                                    | Durable per-invocation approval, batch approval, previews + VNC takeover |
| Crash recovery    | —                | —                            | —                                    | Event-sourced kernel; unknown outcomes parked, never blindly retried |
| Evidence          | Access logs      | Logs                         | —                                    | Hash-chained events and audit + Ed25519-signed evidence packages    |
| Deployment        | Gateway          | Sidecar / SDK                | CLI                                  | Full self-hosted platform (Compose / Helm)                          |

> Web Operator targets **enterprise-owned / self-hosted systems**; third-party SaaS requires an ownership declaration and audit trail—not a waiver of legal risk.

## Demo video

[![Demo video cover](docs/assets/images/img.png)](https://www.bilibili.com/video/BV1QGNi6BERh/?vd_source=4ce3545913066879813a27e759a60c52)

## Platform map

Every surface runs through the same governance plane and the same execution kernel — chat,
patrol remediation, evaluations and automation have no side door.

![Platform map](docs/assets/diagrams/readme-platform-map.png)

| Module          | Route                              | Description                                                                                  |
| --------------- | ---------------------------------- | -------------------------------------------------------------------------------------------- |
| **Agent chat**  | `/`, `/sessions/[id]`              | Agent / Ask Runs, per-invocation approval, clarification cards, VNC takeover, durable replay |
| **Approvals**   | `/approvals`                       | Approval inbox with risk tier and lineage; approve, reject or decline with feedback, in batches |
| **Workbench**   | `/runs/[id]`                       | Run projections, pinned playback, detail bodies, approval decisions and exports              |
| **Analysis**    | `/analysis`                        | Captured evidence sources, comparisons and artifact diffs                                    |
| **Evaluations** | `/evaluations`                     | Datasets, suites, configs, rubrics, Subject / Judge batches, recordings, human review, isolated environments |
| **Ops Patrol**  | `/patrols`, `/patrol-runs`         | Read-only infrastructure checks + approval-gated remediation: closed-world collector, server-side assertions, signed evidence |
| **Knowledge**   | `/knowledge`                       | Versioned builds, atomic publish, session version binding, retrieval Q&A                     |
| **Automation**  | `/automation`                      | Scheduled jobs, webhooks, notifications                                                      |
| **Integrations**| Settings → Integrations            | MCP (stdio / SSE / streamable HTTP, with elicitation) and A2A remote agents                  |
| **Teams**       | `/teams`, `/teams/[id]`            | Team workspaces, members and invitations                                                     |
| **Admin**       | `/admin/*`                         | Usage, users and quotas, teams, invitations, audit, governance, execution definitions, observability, compliance evidence |

## Quick start

```bash
git clone https://github.com/OceaLong/opencitadel.git
cd opencitadel
make quickstart
```

1. Open **http://localhost:8088** and sign in with the admin login printed on first start
2. In **Settings → Inference**, configure an **Endpoint**, **Model** and **Chat Binding** (bring your own API key)
3. Send a message from the home page to run your first agent task; calls that need approval show up in the chat and in `/approvals`

To see governance and patrol right away, `bash scripts/quickstart.sh --demo` also enables the
`patrol` and `demo` profiles and seeds Ops demo data — then follow the
[10-minute governance demo](docs/tutorials/07-ten-minute-governance-demo.md).

> `make quickstart` builds the sandbox image and uses bundled MinIO by default. The first build
> downloads a browser and system packages; later starts reuse the images. New knowledge bases
> start with text extraction + keyword search; vector, rerank, GraphRAG and OCR switch on once
> models are configured.

Step by step: [self-hosting tutorial](docs/tutorials/01-self-host-10-minutes.md). Production, HTTPS and domains: [deployment guide](docs/operations/deployment.md).

## Architecture

Two processes, one source of truth: the **API** only writes commands and reads projections;
the **execution kernel** alone makes state decisions and appends events. They meet only
through PostgreSQL rows; the Redis stream is a lossy wake-up hint. One chat turn, from the
message to SSE frames back in the browser:

![Core request path](docs/assets/diagrams/overview-core-request-path.png)

| Design                       | What it means                                                                                         | Read more                                               |
| ---------------------------- | ----------------------------------------------------------------------------------------------------- | ------------------------------------------------------- |
| Event-sourced kernel         | Six Run families share one deterministic state machine; idempotent command inbox, lease-fenced Activities, crash recovery | [Execution kernel](docs/architecture/execution-kernel.md) |
| Governance in the protocol   | Freeze contract → Cedar tier → preview → approval → send-time re-check, each step an event            | [Governance](docs/architecture/governance.md)           |
| Progressive tool exposure    | Exposure tiers + `tool_search`, on-demand skills, plan gate, restricted `code_execute`, child-Run delegation | [Agent capabilities](docs/architecture/agent-capabilities.md) |
| Isolated networks            | Sandboxes, mcp-runner and Ops services on their own internal networks; egress through Squid (denylist by default, allowlist optional) | [Security](docs/architecture/security.md) |
| Governed write plane         | `ops-collector` is read-only; `ops-actuator` accepts only restart, scale and rollback, after policy and approval | [Ops Patrol](docs/architecture/ops-patrol.md)           |
| Evaluation as Runs           | Subject / Judge calls are ordinary Runs; `make eval-gate` replays a suite with zero model calls in CI | [Evaluation](docs/architecture/evaluation.md)           |

Runtime topology, layering and composition: [architecture overview](docs/architecture/overview.md).

## Documentation map

| You are                | Start here |
| ---------------------- | ---------- |
| Trying it out          | [Self-hosting tutorial](docs/tutorials/01-self-host-10-minutes.md) · [10-minute governance demo](docs/tutorials/07-ten-minute-governance-demo.md) |
| Building use cases     | [Internal knowledge base](docs/tutorials/02-internal-knowledge-base.md) · [MCP integrations](docs/tutorials/03-mcp-integrations.md) · [Governed Web Operator](docs/tutorials/04-governed-web-operator.md) · [Refund reconciliation & compliance](docs/tutorials/05-refund-reconciliation-compliance.md) |
| Ops / DevOps           | [Deployment](docs/operations/deployment.md) · [Observability](docs/operations/observability.md) · [Ops Patrol tutorial](docs/tutorials/06-ops-patrol.md) · [Patrol operations](docs/operations/ops-patrol.md) · [Helm](deploy/helm/opencitadel/README.md) |
| Platform / backend     | [Architecture overview](docs/architecture/overview.md) · [Execution kernel](docs/architecture/execution-kernel.md) · [Governance](docs/architecture/governance.md) · [Security](docs/architecture/security.md) · [Inference](docs/architecture/inference.md) · [Knowledge base](docs/architecture/knowledge-base.md) |
| Quality / evaluation   | [Evaluation](docs/architecture/evaluation.md) · [Execution analysis](docs/architecture/execution-analysis.md) · [Frontend](docs/architecture/frontend.md) |
| Contributing           | [Contributing](.github/CONTRIBUTING.md) · [Security policy](.github/SECURITY.md) · [Docs index](docs/README.md) |

## Local development

```bash
# Full first-party gate: lint, contracts, API / UI / sandbox / mcp-runner / patrol / actuator suites
make test

# Or run API / UI tests separately
cd api && uv sync --all-groups && uv run pytest --ignore=tests/app/integration/test_execution_visualization_closed_loop.py
cd ui && npm ci && npm run test

# CI evaluation gate: replay the built-in suite with zero model calls
make eval-gate
```

- API integration tests need the configured PostgreSQL; strict mode (`make test-api-strict`) also needs Redis and other services. The excluded visualization closed-loop test consumes artifacts from the local full-stack acceptance run (`make acceptance-e2e`, see [e2e](e2e/README.md)) and is not part of CI.
- `.env.example` holds six site choices (env file, Compose project and profiles, `ENV`, storage provider, frontend URL) plus execution-object retention defaults; credentials are generated once and kept in private `.env`. `make configure` prepares it without starting containers; advanced overrides live in [`deploy/config/.env.reference`](deploy/config/.env.reference).

<details>
<summary><b>Repository layout</b></summary>

| Directory                         | Responsibility                                                                                          |
| --------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `api/`                            | API and execution kernel; domain, application, adapters, composition and tests                          |
| `ui/`                             | Next.js application and frontend tests                                                                  |
| `sandbox/`                        | Isolated browser, shell and VNC runtime                                                                 |
| `mcp-runner/`                     | Per-integration isolated runtime for stdio MCP servers                                                  |
| `ops-collector/`, `ops-actuator/` | Independently deployed read and approved-write services                                                 |
| `deploy/`                         | Nginx, Squid egress, Helm, Kustomize, OTel collector config, env reference and host scripts             |
| `demo/`                           | OpsConsole example and disposable Patrol fixture lab                                                    |
| `e2e/`                            | Browser acceptance scenarios, providers and evidence collectors                                         |
| `scripts/`                        | Bootstrap, backup, acceptance orchestration and capacity tooling; tests live in `tests/` subdirectories |
| `contracts/`                      | Shared acceptance and i18n schemas                                                                      |
| `docs/`                           | Maintained architecture, operations and tutorials                                                       |

Service code and tests live with their service; deployment assets go in `deploy/`, runnable examples in `demo/`.
Module guides: [api](api/README.md) · [ui](ui/README.md) · [sandbox](sandbox/README.md) · [mcp-runner](mcp-runner/README.md) · [scripts](scripts/README.md) · [full list](docs/README.md#module-guides)

</details>

## License

[Apache License 2.0](LICENSE)
