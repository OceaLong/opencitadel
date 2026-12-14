# Agent Capabilities

[中文](agent-capabilities.zh-CN.md)

This document covers everything an Agent Run can call: the tool catalog and how
tools are exposed to the model, Skills, MCP and A2A integrations,
`code_execute`, the sandbox and the governed Web Operator. Tools never run
outside the [execution kernel](execution-kernel.md): every call is a
`tool.call` (or `child_run.start`) Activity with a frozen contract, the Run's
policy decision and, when required, a human approval
([governance](governance.md)).

Code anchors:

| Concern | Code |
|---------|------|
| Catalog assembly, invoke, preview, retrieve | `api/app/application/execution/agent_tool_catalog.py` |
| Catalog contract (`ToolDefinition`, `CatalogSnapshot`) | `api/app/application/execution/tool_catalog.py` |
| Exposure tiers, `tool_search` | `api/app/application/execution/tool_exposure.py` |
| Tool policies, default tiers, capability filter | `api/app/domain/models/tool_policy.py`, `api/app/domain/services/tools/capability_policy.py` |
| Tool packs | `api/app/domain/services/tools/` |
| `code_execute` callback bridge | `api/app/application/execution/code_callbacks.py` |
| Skills | `api/app/domain/models/skill.py`, `api/app/domain/services/skills/`, `api/app/application/services/skill_service.py`, `api/app/application/execution/loaded_skills.py` |
| MCP / A2A | `api/app/infrastructure/external/tools/mcp_client.py`, `mcp_runner_launcher.py`, `a2a_client.py`, `api/app/application/services/integration_server_service.py` |
| Sandbox drivers | `api/app/infrastructure/external/sandbox/` |

## Tool catalog

`AgentToolCatalog` rebuilds the catalog for every Activity from the Run's
immutable input and owner scope; nothing is cached across Runs. Assembly is
table driven (`_TOOL_ASSEMBLY`): each entry pairs a domain `ToolSpec` (name,
session modes, optional retrieval entry point) with a builder.

| Pack | Tools | Modes | Default policy |
|------|-------|-------|----------------|
| `context` | `context_read_source` | agent | read-only |
| `mcp` | `mcp_<server>_<tool>` per enabled server | agent, ask | per integration record, else conservative |
| `a2a` | `get_remote_agent_cards`, `call_remote_agent` | agent, ask | per integration record, else conservative |
| `search` | `search_web` | agent | web read |
| `file` | `read_file`, `find_files`, `search_in_file` / `write_file`, `replace_in_file` | agent | code read / workspace write (`filesystem` group) |
| `shell` | `shell_execute`, `shell_read_output`, `shell_wait_process`, `shell_write_input`, `shell_kill_process` | agent | interactive (`shell` group) |
| `browser` | `browser_view`, `browser_screenshot`, `browser_console_view` / `browser_navigate`, `browser_click`, `browser_input`, `browser_move_mouse`, `browser_press_key`, `browser_select_option`, `browser_scroll_up`, `browser_scroll_down`, `browser_console_exec`, `browser_restart` | agent | web read / interactive (`browser` group) |
| `image_generation` | `generate_image` | agent | generation, external write |
| `vision` | `analyze_image`, `inspect_image_region` | agent | web read |
| `memory` | `memory_save` | agent | external write, always approve |
| `ask_user` | `ask_user` | agent | clarification card |
| `artifact` | `artifact_write`, `artifact_finalize` | agent | workspace write |
| `knowledge_base` | `kb_search`, `graph_search`, `get_document` | agent, ask | read-only; `kb_search` is the retrieval entry |
| `tool_search` | `tool_search` | agent | read-only |
| `delegate` | `agent_delegate` | agent | interactive, Activity `child_run.start` |
| `plan` | `plan_write`, `plan_update` | agent | kernel state (`plan` group) |
| `code_execute` | `code_execute` | agent | interactive (`shell` group) |
| `skill_load` | `skill_load` | agent | read-only |

Some packs are conditional on the Run, not only on the mode:

- `context_read_source`: only when the Run's definition has a `context.prepare`
  handler.
- `search_web`: absent when `SEARCH_PROVIDER=none`.
- `analyze_image`, `inspect_image_region`: only when the Run's chat model declares
  `capabilities.vision`. `generate_image` is always listed in `agent` mode but
  returns a failure unless the model declares `capabilities.image_generation`.
- `knowledge_base`: one pack per knowledge-base version bound to the session.
- `agent_delegate`: only when the pinned definition routes `child_run.start` and
  the Run's delegation depth is below `agent.delegation.max_depth`.
- `plan_write` / `plan_update`, `code_execute` and `skill_load`: only for Runs
  pinned to `agent.v3`, `agent.v4` or `agent.v5`; `code_execute` also needs
  `activity.tool_timeout_seconds` > 30, and `skill_load` needs at least one listed
  skill.

Every tool declares a `ToolExecutionPolicy`: `capability`, `effect`
(`read_only`, `workspace_write`, `external_write`, `interactive`,
`irreversible`, `kernel_state`), `idempotency`, `approval` (`never`, `policy`,
`always`), `concurrency_group`, approval-card metadata (`approval_kind`,
prompt/choices/feedback parameters), `exposure_tier`, `activity_type` and
`preview_capability`. A tool without a declared policy (an MCP or A2A tool the
integration record does not describe) gets `CONSERVATIVE_TOOL_POLICY`:
interactive, unknown idempotency, always approve. A `workspace_write` tool whose
group is not serial is pinned to `filesystem` so writes of one round never run
in parallel.

`definitions()` returns a `CatalogSnapshot`: the exposed `ToolDefinition`s,
a fingerprint over roster, policies and skill authorization, and the Run-bound
policy evaluator. The fingerprint is diagnostic; authorization at send time is
decided by the recorded per-tool contract (below).

### Capability filter

`CapabilityPolicy` intersects, in this order:

1. Session mode. `ask` Runs see only `read_only` tools with
   `knowledge_read`, `code_read` or `integration_read` capability; integration
   tools in `ask` mode must declare `integration_read`.
2. The Run grant issued at admission: the primary Skill's `allowed_tools`
   (`None` = unrestricted, `[]` = no tools; exact names, `*` patterns and the
   `a2a` group token) and its `mcp_server_refs` / `a2a_server_refs`.
3. Narrowing only: each loaded skill's allow-list and a delegated child's
   `tool_allowlist`.

Kernel tools are never removed by an allow-list: `plan_write`, `plan_update`,
`context_read_source`, `tool_search`, `skill_load` (`NARROWING_EXEMPT_TOOLS`),
and only when they come from their own pack. A Skill can narrow what a Run may
call; it can never add a tool the platform, the requester's scope or the
policy does not already allow.

## Exposure tiers and `tool_search`

![Tool pipeline](../assets/diagrams/capabilities-tool-pipeline.png)

Large catalogs are not sent to the model whole (`tool_exposure.py`):

- `core` tools are exposed every round. `deferred` tools are exposed only after
  a `tool_search` hit recorded on the Run. MCP and A2A tools default to
  `deferred`; so do `graph_search`, `get_document`, `generate_image`,
  `analyze_image`, `inspect_image_region` and `memory_save`. An integration
  record (or the `@tool` declaration) may set a tier explicitly.
- Tiering is enabled only when the catalog contains `tool_search`, the Run's
  planner is `agent.v3`, `agent.v4` or `agent.v5`, and either the deferred tools
  reach `tool_search_threshold` (default 12) or the schema estimate
  (`ceil(canonical JSON bytes / 4)`) exceeds `tool_schema_budget_tokens`
  (default 8,192). Otherwise every tool is exposed and `tool_search` itself is
  hidden (reason `full`).
- `tool_search(query, limit)` is a deterministic lexical search over deferred
  tool names, descriptions and parameter names (same tokenizer as context lookup:
  NFKC casefold words plus CJK bigrams); no model or embedding is involved. It
  returns at most 8 full schemas (`limit` 1-8), ranked by matched terms.
- Hits are recorded by the planner as `RecordToolExposure` ->
  `ToolExposureChanged` and projected into `execution_tool_exposure`; later
  rounds expose them. The system prompt lists the not-yet-exposed deferred
  tools by name and one-line description (`deferred_catalog`); above 40 entries
  it only counts them by pack.
- A call to a deferred tool the Run has not exposed fails deterministically
  (`not_exposed_message`) without being frozen or sent.
- Plan gate: when `agent.plan_required` is on, the Run's round limit exceeds
  `agent.plan_threshold_rounds` (default 6) and no plan is recorded yet, the
  round sees only `plan_write` and read-only tools (reason `plan_required`), and
  `tool_search` finds read-only tools only. Without `plan_write` in the roster
  the gate is off for that round.

`GET /api/execution-runs/{run_id}/tools` returns the exposed tools and the
latest exposure plan.

## Invocation path

A model round's calls are frozen by the planner (contract, arguments, policy
decision) and scheduled by the round scheduler
([execution kernel](execution-kernel.md#parallel-tool-calls-and-approval-sets)).
`tool.call` then runs `AgentToolCatalog.invoke()`:

1. Refuse credentials or `secret://` references in the arguments
   (`_refuse_credential_arguments`); credentials are injected by the kernel's
   credential proxy at send time only.
2. Rebuild the catalog; a build failure on authorization becomes
   `ToolContractChanged("authorization_changed")`, an I/O failure
   `ToolPreparationFailed`.
3. Resolve exactly one pack that owns the tool name; re-describe the tool and
   require the same contract digest as the frozen invocation. Validate the
   arguments against the contract schema and run pack-level argument checks.
4. Preflight in the send transaction: verify the invocation's authority and
   knowledge-base versions, bind and hold the Run grant (no revocation can
   commit between the last check and the send), re-check the kill switch and
   the frozen policy verdict, authorize usage, and recompute the preview when
   the approval bound one (a different digest is `preview_changed`).
5. Send through the effect journal when the contract requires an operation
   (`EffectService.invoke`), else directly. Results are JSON objects; reserved
   fields (`_kernel_state`, `_effect_outcome`, `_context_resource_evidence`,
   the MCP Task receipt) can only be set by trusted packs.
6. Untrusted output (web pages, MCP and A2A results, script output) is fenced
   before it reaches the model.

`tool.preview` calls `AgentToolCatalog.preview()`: a read-only dry run of one
bound intent that never sends. Native tools declare `preview_capability`; an
MCP tool may offer a companion (`<tool>.x-preview` on the same server or the
name in its `_meta["x-preview"]`) that the server annotates `readOnlyHint=true`
and not destructive and that the integration record classifies `read_only`.
A2A tools never preview. Only native packs with `safe` idempotency record a
`native_safe` effect capability; MCP and A2A contracts are `manual_only`.

## Skills

A Skill is an owner-scoped execution profile the user selects explicitly
(`api/app/domain/models/skill.py`):

| Field | Meaning |
|-------|---------|
| `system_prompt`, `body` | instructions rendered into model context |
| `resources` | inline `template` / `script` / `reference` files; inline content is delivered into the sandbox under `/home/ubuntu/.skills`, `path` resources are rendered as unavailable |
| `allowed_tools` | `None` unrestricted, `[]` no tools; exact names, `*` patterns, `a2a` group |
| `mcp_server_refs`, `a2a_server_refs` | integrations that may contribute tools; explicit MCP/A2A patterns need matching refs; global Skills may only reference global integrations |
| `recommended_model_id` | used only when the caller did not choose a model |
| `agent_params` | `temperature_override` is frozen into the Run input; `max_iterations` / `max_retries` are stored but not consumed (the Execution Policy rules) |
| `override_base_rules` | stored; read only by evaluation, never by execution |
| `metadata`, `license`, `source_format` | SKILL.md interop; not read by execution |
| `visibility`, owner, team, `enabled`, `is_builtin` | authorization and lifecycle |

### Bindings and `skill_load`

A session binds up to 16 skills (`sessions.skill_bindings`, each
`{skill_id, primary}`, at most one primary; `skill_id` remains the primary's
compatibility field).

- The primary's full text is frozen at admission and inlined into the platform
  instructions.
- The other bindings are listed by metadata only (name, description,
  allowed-tools summary, examples), and only for Runs pinned to `agent.v3`,
  `agent.v4` or `agent.v5` with prepared context; other pins keep the primary
  alone. Disabled or invisible skills are not listed.
- The model calls `skill_load(name)` (core, read-only, no approval). The result
  is a short acknowledgement (name, `content_digest`, `allowed_tools`); the
  trusted adapter adds kernel state `skill_loaded`, and the v3 planner passes
  loaded skills to every later `context.prepare`, `model.call` and `tool.call`
  of the Run. From the next round the skill is a protected context source
  (`skill:<n>` handle) and its allow-list narrows the catalog.
- Limits: at most 16 loaded skills per Run; rendered instructions of the
  primary plus loaded skills share 262,144 characters (`SKILL_TOO_LARGE`, `SKILL_BUDGET_EXCEEDED`); at most 256
  allowed-tool patterns (`SKILL_ALLOWED_TOOLS_TOO_LARGE`); unknown or ambiguous
  names fail with `SKILL_NOT_LISTED` / `SKILL_NAME_AMBIGUOUS`.
- A loaded skill whose content changes, or that is disabled or revoked, fails
  context preparation with `CONTEXT_RESOURCE_VERSION_CHANGED` /
  `CONTEXT_RESOURCE_AUTHORIZATION_REVOKED`. A listed but unloaded skill that
  changes simply stops being loadable.
- A delegated child inherits the parent's bindings, re-frozen at its own
  admission.

### SKILL.md import and export

`POST /api/skills/import` and `GET /api/skills/{skill_id}/export`
(`text/markdown`) follow agentskills.io frontmatter: `name`, `description`,
`allowed-tools`, `metadata` (plus `category`, `icon`, `examples`), optional
`license`; the body becomes `body`. Import caps the document at 524,288 characters,
the frontmatter at 16,384 characters, `metadata` at 8 KiB (depth 4) and `allowed-tools` at 128
entries, and parses YAML with a safe loader without anchors, aliases or
implicit timestamps. Export writes the frontmatter with `yaml.safe_dump` and
checks that it parses back unchanged. Other endpoints: `GET /api/skills`,
`GET /api/skills/{skill_id}`, `POST /api/skills`, `PUT /api/skills/{skill_id}`,
`DELETE /api/skills/{skill_id}`. Built-in skills are seeded by
`SkillService.seed_builtin_skills()`.

## MCP integrations

MCP servers are integration records (`mcp_servers` table,
`MCPServerRecord`): `transport` (`stdio`, `sse`, `streamable_http`), `command` /
`args` or `url`, `headers`, `env`, `transport_options`, `tool_policies`, owner
scope and visibility. `headers`, `env` and a whole `url` may be `secret://`
references to `integration_secrets`; responses mask them. Endpoints:
`GET|POST /api/integrations/mcp-servers`,
`PUT|DELETE /api/integrations/mcp-servers/{server_id}` and
`PATCH /api/integrations/mcp-servers/{server_id}/enabled`. Tutorial: [MCP integrations](../tutorials/03-mcp-integrations.md).

Runtime behaviour (`mcp_client.py`, `domain/services/tools/mcp.py`):

- The kernel's MCP connection pool holds one manager per owner scope and
  enabled-server configuration; tools are named `mcp_<server>_<tool>` (a hash
  prefix when the name would be too long). Each tool's policy comes from the
  record's `tool_policies`, else `CONSERVATIVE_TOOL_POLICY`.
- Remote servers (`sse`, `streamable_http`) are reached directly from the
  kernel under the deployment outbound policy.
- `stdio` servers run in a dedicated [mcp-runner](../../mcp-runner/README.md)
  container, one per integration record, owner scope and kernel manager,
  started through the sandbox broker (Docker) or as a Kubernetes Pod. The
  integration's resolved `env` exists only in that container. Without
  `MCP_RUNNER_IMAGE` stdio integrations fail with `MCP_RUNNER_NOT_CONFIGURED`;
  `MCP_STDIO_IN_PROCESS=true` spawns them inside the kernel for development
  only. `MCP_RUNNER_MAX_RUNNERS` (32) bounds runners per kernel process
  (`MCP_RUNNER_LIMIT_REACHED`).
- Elicitation: a server's `elicitation/create` during a call becomes a pending
  row in `execution_mcp_input_requests` and an off-stream public `ask` event.
  The requester (or a team owner/admin) answers with
  `POST /api/execution-runs/{run_id}/input-requests/{request_id}/commands/answer`
  (list: `GET /api/execution-runs/{run_id}/input-requests`); an unanswered
  request expires. Nothing answers on the user's behalf. The kernel binds the
  input-request port before any MCP manager exists; if it cannot, elicitation
  stays disabled for that kernel.
- Experimental MCP Tasks: a call that returns a running Task is journaled as a
  `pending` effect; the `tool.call` Activity defers and later resumes polling
  the same Task without re-sending. A Task does not survive its runner.
- The latest `initialize` negotiation and tool-list digest per server are kept
  in `integration_mcp_negotiation` (operational record only).

## A2A outbound tools

A2A servers are integration records (`a2a_servers`: `base_url`,
`tool_policies`, owner scope, visibility;
`GET|POST /api/integrations/a2a-servers`, `PUT|DELETE .../{server_id}`,
`PATCH .../{server_id}/enabled`).
The `a2a` pack exposes two tools: `get_remote_agent_cards` (cards of the enabled
remote agents; remote-controlled text is treated as untrusted) and
`call_remote_agent(id, query)`. Their policy is the one all enabled servers
agree on in `tool_policies`; any disagreement or omission falls back to
`CONSERVATIVE_TOOL_POLICY`. Calls go through an SSRF-safe HTTP client under the
deployment outbound policy (`a2a_client.py`). Inbound A2A (other agents calling
OpenCitadel) is a separate API surface.

## `code_execute`

`code_execute` (`domain/services/tools/code_execute_tool.py`) runs a Python
script in the session sandbox. The script can call native-safe read-only tools
through the pre-installed `opencitadel_tools` client; the sandbox never
connects to the kernel.

- Limits: source at most 256 KiB; timeout default 60 s, max 120 s, and the
  script must end 30 s before the `tool.call` timeout; stdout excerpt 16 KiB,
  fenced, with a read-back path; Python only (`/venv/bin/python`, working
  directory `/home/ubuntu`).
- Callbacks: the script writes requests into a per-execution spool;
  `CodeCallbackBridge` long-polls `/api/callbacks/pending` over the data plane
  and treats every entry as untrusted. A callback is executed only if the tool
  resolves in the current catalog with a frozen contract of
  `effect=read_only` and `capability=native_safe`, within
  `code_tool_callbacks_max` (default 50). Each callback is a full invocation
  (`uuid5(code_invocation_id, "callback:<ordinal>")`) that goes through
  `AgentToolCatalog.invoke()`, so scope, grant, kill switch and policy are
  re-checked. Callback results go back to the script only; the model sees the
  script output and `sub_invocations` digests.
- Approval: the script text is part of the arguments, so an approval binds the
  exact script (`CODE_EXECUTE_INTERACTIVE`, approval per policy like `shell`).

Sandbox-side protocol details are in [sandbox/README.md](../../sandbox/README.md).

## Sandbox

Each Agent session that uses file, shell, browser, `code_execute` or skill
resources gets a sandbox container (`sandbox/`) created on demand by
`PooledSandboxFactory` (warm pool, quota and memory admission, reclaim
leadership). Drivers: Docker (directly, or through the sandbox broker that owns
the Docker socket) or Kubernetes Pods (`SANDBOX_DRIVER` `auto` / `docker` /
`kubernetes`). TTL and resource limits come from the active Operations Policy;
image, network, proxy and namespace from deployment settings.

![Placement](../assets/diagrams/capabilities-placement.png)

- Data plane: HTTP on port 8080 only, every request with
  `Authorization: Bearer HMAC(SANDBOX_TOKEN_SEED, sandbox_id)`; the seed never
  enters the sandbox.
- Chromium (DevTools 127.0.0.1:8222) and x11vnc (127.0.0.1:5900) listen on
  loopback; the kernel's Playwright client reaches CDP through `/cdp`, and the
  UI's VNC take-over goes through the API WebSocket
  `/api/sessions/{session_id}/vnc` to the sandbox `/vnc` proxy.
- Egress goes through the sandbox egress proxy (`SANDBOX_HTTP(S)_PROXY`,
  Compose default `opencitadel-sandbox-egress:3128`).
- Kubernetes: `runtime_class_name` from the Operations Policy; a missing
  RuntimeClass fails the call with `RUNTIME_CLASS_MISSING` before any Pod is
  created. `chromium_sandbox` decides whether Chromium keeps its own sandbox.

Process layout, endpoints and isolation details: [sandbox/README.md](../../sandbox/README.md).

## Web Operator

A Web Operator is an Agent session (or scheduled job) with an ownership
declaration and an exact host allowlist; it uses the normal browser tools,
approvals and evidence, not a separate workflow
(`api/app/domain/models/operator.py`).

- The session declares `operator_scope` (`owned` or `third_party_saas`) and one
  or more `operator_domains`. `normalize_operator_domains()` keeps unique
  lowercase IDNA host names without trailing dots, accepts bare hosts and URLs
  with an empty or `/` path, and rejects credentials, paths, queries,
  fragments and wildcards. Ports are not part of the allowlist. Operator
  sessions and jobs require at least one domain; each admitted Run freezes the
  list in its input.
- `PlaywrightBrowser` routes every request through `_guard_route()`: apart from
  `about:`, `blob:` and `data:`, every request (navigations, redirects,
  subresources) must be an absolute HTTP(S) URL whose host matches an allowed
  host exactly (`assert_operator_url_allowed`), otherwise it is aborted. There is no DNS/IP or port
  check; network isolation is the sandbox egress boundary.
- Page content returned to the model is wrapped as untrusted text.
  `browser_view`, `browser_screenshot` and `browser_console_view` are reads;
  every other browser tool is `interactive` and requires an approval per
  policy, bound to the frozen invocation. VNC take-over lets a person watch or
  act in the isolated Chromium, but cannot produce an Activity result.
- `third_party_saas` records what the user declared; it grants no extra
  capability. Tutorial: [governed Web Operator](../tutorials/04-governed-web-operator.md).

## Configuration

| Setting | Default | Meaning |
|---------|---------|---------|
| Execution Policy `agent.tool_search_threshold` | 12 | deferred tools that enable tiering |
| Execution Policy `agent.tool_schema_budget_tokens` | 8192 | schema estimate that enables tiering |
| Execution Policy `agent.code_tool_callbacks_max` | 50 | callbacks per `code_execute` call |
| Execution Policy `agent.parallel_tool_calls` / `max_tool_calls_per_round` | 4 / 16 | round scheduling |
| Execution Policy `agent.plan_required` / `plan_threshold_rounds` | `false` / 6 | plan gate |
| Execution Policy `activity.tool_timeout_seconds` | 120 | `tool.call` timeout |
| Execution Policy `activity.mcp_connect_timeout_seconds` | 30 | MCP connect timeout |
| `SEARCH_PROVIDER` | `bing_html` | `searxng`, `tavily`, `bing_api`, `bing_html`, `none` (`search_web` not registered) |
| `SEARCH_ENDPOINT`, `SEARCH_API_KEY` | - | required by `searxng` (endpoint) and `tavily` / `bing_api` (key); checked at startup |
| `SANDBOX_DRIVER`, `SANDBOX_IMAGE`, `SANDBOX_NETWORK`, `SANDBOX_ADDRESS` | `auto`, -, -, - | sandbox driver and placement; a fixed address disables the pool |
| `SANDBOX_BROKER_URL`, `SANDBOX_BROKER_TOKEN` | - | Docker access through the broker |
| `SANDBOX_TOKEN_SEED` | - | data-plane token seed (>= 32 chars in production) |
| `SANDBOX_HTTP_PROXY`, `SANDBOX_HTTPS_PROXY`, `SANDBOX_NO_PROXY`, `SANDBOX_CHROME_ARGS` | - | sandbox egress and Chromium flags |
| `SANDBOX_RUNTIME`, `SANDBOX_K8S_NAMESPACE` | -, `default` | Docker runtime, Kubernetes namespace |
| `MCP_RUNNER_IMAGE` | - | enables stdio MCP runners |
| `MCP_RUNNER_*` | see [mcp-runner](../../mcp-runner/README.md) | runner limits and placement |
| `MCP_STDIO_IN_PROCESS` | `false` | development only |

Other `agent.*` fields (rounds, retries, token cap, delegation, plan gate) are
described in [execution kernel](execution-kernel.md).

## Operational notes

- An MCP or A2A tool without an entry in `tool_policies` always requires
  approval; describe read-only tools explicitly (with `integration_read` for
  `ask` mode) to make them usable without approval.
- Changing an integration record invalidates the pooled manager; Runs that
  froze a tool contract and find a different contract at send time fail with
  `TOOL_CONTRACT_CHANGED` (renewable by the planner) instead of sending.
- `code_execute` callbacks are rejected unless the tool's frozen contract is
  `read_only` and `native_safe`; MCP tools are therefore not callable from
  scripts.
