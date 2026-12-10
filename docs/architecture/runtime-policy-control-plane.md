# Runtime Policy Control Plane

[简体中文](runtime-policy-control-plane.zh-CN.md)

Runtime Policy is the authority for typed live domain policy settings.
Deployment Settings retain process safety and maintenance limits described in
[configuration sources](config-source-governance.md). PostgreSQL
stores immutable typed revisions and one atomic head; Redis carries refresh hints
only and is never a source of truth.

![runtime policy](../assets/diagrams/runtime-policy.png)

## Policy families

Execution Policy is snapshot semantics. Admission writes its revision ID and
validated common plus family-bounded policy snapshot into every Run. Agent limits, model
resilience, activity timeouts, memory, and knowledge behavior therefore
cannot drift during retries, approvals, restarts, or replay.

With `governance.require_preview` (off by default), a T2 tool call needs a usable
tool preview before approval; otherwise it is denied `PREVIEW_REQUIRED`, with no
approval request and no send. Only the Agent v4 and v5 definitions run previews: Runs
still pinned to v1–v3 run none, their approval cards show `preview_unavailable`
for preview-capable tools, and with this setting on their T2 calls are denied.
An MCP tool previews only when its server lists an `x-preview` companion tool,
and the preview shows only if an administrator classifies that companion as a
read the Run may call without approval; otherwise the card shows
`preview_unavailable` (`read_not_permitted`).
A remediation restart plan includes the desired replica count, so an HPA
scaling the workload between approval and send stops the restart
(`TOOL_PREVIEW_CHANGED`, nothing sent) and asks for approval of the recomputed
plan; a capability baseline change or a plan the Actuator now refuses still
fails the proposal, so propose it again.

Phase-3 Agent fields (Execution Policy, frozen per Run; v3–v5 definitions
enforce them, v1/v2 pins keep their released behaviour):

| Field | Default | Effect |
| --- | --- | --- |
| `agent.parallel_tool_calls` | 4 (1..8) | tool calls active at once within a round |
| `agent.max_tool_calls_per_round` | 16 | calls one model turn may declare |
| `agent.retrieval_mode` | `on_demand` | `always` keeps the automatic `retrieval:0` pre-step; `on_demand` and `off` skip it (the model searches with `kb_search` when that tool is available) |
| `memory.recall_mode` | `always` | memory recall before the first round, on demand, or off |
| `agent.plan_required`, `agent.plan_threshold_rounds` | off, 6 | plan-gate the rounds of Runs whose round limit exceeds the threshold until a plan is recorded |
| `agent.tool_schema_budget_tokens`, `agent.tool_search_threshold` | 8192, 12 | when deferred tools are hidden behind `tool_search` |
| `agent.code_tool_callbacks_max` | 50 | tool callbacks one `code_execute` may make |
| `agent.run_token_cap` | 2,000,000 | Run-level token cap (`RUN_TOKEN_CAP_EXCEEDED`) |
| `agent.max_attempts` | 3 | total attempts of one retryable Activity |
| `agent.stream_reasoning_summary` | off | publish provider reasoning summaries to the progress stream |
| `agent.delegation.{max_depth, max_fanout, default_budget_fraction}` | 1, 4, 0.25 | delegation limits |

These fields join the canonical policy bytes only when they hold a non-default
value, so revisions and Run snapshots hashed before phase 3 keep verifying.
Operations Policy adds the live `delegation.auto_approve_read_only` setting
(off by default): when on, an `agent_delegate` call whose explicit
`tool_allowlist` names only read-only tools is released without a reviewer.
Only a plain T1 approval is lowered; denials, T2 and safety-raised tiers stand,
and an unreadable Operations Policy keeps the approval.

Operations Policy is live semantics. Consumers require a fresh verified head
before traffic admission, scheduler actions, Patrol admission/remediation,
sandbox allocation, source access, garbage collection, or retention work. A
policy tightening applies to the next boundary check; already committed domain
history remains visible.

### Phase-4 governance fields

Execution Policy (frozen per Run; like the phase-3 fields they enter the
canonical bytes only when non-default, so earlier revisions keep verifying):

| Field | Default | Effect |
| --- | --- | --- |
| `governance.tiers` | `baseline` | `baseline` is equivalent to the pre-phase-4 approval rule (T0/T1 only); `template` selects the recommended template (T2 for `manual_only` external writes and `irreversible` effects) |
| `governance.cedar_revision_digest` | none | published workspace Cedar text, appended to the built-in set; a missing or unreadable revision fails closed (`POLICY_UNAVAILABLE`) |
| `governance.self_approval` | `policy` | `deny` forbids requester self-approval even where policy permits it |
| `governance.quorum` | 2 (2..5) | distinct approvers a T2 call needs |
| `governance.on_expire` | `cancel_run` | or `decline_with_feedback` / `extend_once` |
| `governance.escalation.{at_fraction, chain, webhook_url}` | 0.75, `approver_group → team_owner → webhook`, none | escalation of a still-pending approval; the webhook is SSRF-checked at send time |
| `governance.require_preview` | off | T2 without a usable preview is denied `PREVIEW_REQUIRED` |
| `safety.secret_scan` | on | redact secret spans from tool results before they enter the model context |
| `safety.injection_detector`, `safety.external_endpoint` | `heuristic`, none | suspicion score in the context manifest; `external` (Agent definition v5) also classifies new untrusted text at the endpoint (`safety.classify`): a score ≥ 0.75 raises the round's tool tiers by one, never to T2 under `tiers=baseline`, never a deny; any classifier failure falls back to the heuristic score |

Publishing Cedar text (`POST /api/admin/runtime-policy/cedar/revisions`) stores
it in `runtime_policy_cedar_revisions` and creates a new Execution revision
referencing its digest in the same transaction, so a Run freezes the Cedar
revision with the rest of its snapshot. Text is limited to 256 KiB; publication
compiles the composed set and rejects `@id` collisions with built-in policies.

Operations Policy (live; read at every boundary check):

| Field | Default | Effect |
| --- | --- | --- |
| `kill_switch.{tool_names, integration_ids, run_ids}` | empty | deny-only emergency list checked at freeze and at send time (`KILL_SWITCH`); `run_ids` matches the evaluating Run and every Run it was delegated from, so an entry stops that Run and its descendants; remediation actions match `run_ids` only (`tool_names`/`integration_ids` never stop them; use `patrol.remediation=disabled` to stop all remediation) |
| `egress_proxy.mode` | `denylist` | `allowlist` lets the sandbox egress proxy reach only `source_access.url_allowlist` hosts (empty list = no egress); private and metadata ranges stay denied in both modes |
| `sandbox.runtime_class_name` | empty | Kubernetes sandbox Pod `runtimeClassName` (gVisor, Kata); a missing RuntimeClass fails sandbox creation with `RUNTIME_CLASS_MISSING` (`RUNTIME_CLASS_PREFLIGHT_UNAVAILABLE` while the API server cannot be asked) |
| `sandbox.runtime_class_user_namespaces` | false | operator assertion (never probed) that the runtime gives Chromium usable user namespaces |
| `sandbox.chromium_sandbox` | `auto` | `auto` drops `--no-sandbox` only when the assertion above is true; `enabled` never passes it; `disabled` always does |

The `SANDBOX_RUNTIME_CLASS_NAME`, `SANDBOX_RUNTIME_CLASS_USER_NAMESPACES` and
`SANDBOX_CHROMIUM_SANDBOX` settings only seed the first Operations head; see
[deployment](../operations/deployment.md#governance-plane-settings-phase-4).

## Integrity and consistency

Each revision contains a sequence, schema version, canonical digest, author,
note, and timestamp. The head identifies exactly one Execution and one Operations
revision and carries a monotonically increasing version. Readers verify:

1. both referenced revisions exist and have the expected family;
2. supported schema versions and canonical digests match;
3. the pair belongs to the current atomic head;
4. the last verified read is within the configured staleness window.

Integrity failure and excessive staleness fail closed at fresh behavioral
boundaries. Before initialization, storage unavailability blocks work. After a
verified read, transient storage failure may serve the cached pair within the
maximum staleness window; readiness still reports `runtimePolicy.unavailable`.
Persistent policy/integrity errors are rejected immediately. Readiness exposes
stable reason keys for these distinct cases.

## Mutation model

Only administrators may create and activate revisions through
`/api/runtime-policies/{execution|operations}/revisions`; each successful create
atomically activates the new revision. History and restore are under the same
family path. Writes include the
expected head version and use compare-and-swap. Conflicts return the current head
without discarding the caller's draft. Restore is append-only: it copies a
historical policy into a new revision and atomically activates that revision.

The admin UI renders every typed field with bounds, shows a semantic diff and
history, requires confirmation for restore, and handles head conflicts by
preserving edits until the operator explicitly reloads.

## Process lifecycle

An empty database receives an explicit initial Execution Policy: knowledge
vector search, reranking, and GraphRAG are off, and OCR is off. Text extraction
and keyword search work without optional models. Administrators enable
enhancements after configuring inference. This initial policy is distinct from
schema-version-1 deserialization defaults, which preserve historical payloads
and digests. Bootstrap never replaces an existing head or rewrites revisions.

API and execution kernel initialize readers from PostgreSQL; migration
bootstrap verifies or seeds the typed revision/head pair. A short local refresh interval bounds propagation even if Redis is
down. Fresh Execution Policy reads attempt PostgreSQL on every admission;
Operations reads refresh when due and enforce the verified-cache age. Refresh
hints reduce latency but contain no policy data. Processes reject
policy-dependent work until initialization and verification succeed.

## Sandbox boundary

Deployment Settings choose sandbox driver, image, network, proxies, namespace,
and broker endpoint. Each authenticated sandbox create request carries the active
Operations revision ID plus a closed `SandboxContainerPolicy` containing TTL,
memory, CPU, and PID limits. The broker labels the resource with the revision ID
and never reconstructs behavior from environment variables.

## Operational checks

- Watch Runtime Policy readiness and integrity metrics on every process.
- Alert when readers approach the maximum staleness window.
- Audit every revision create, activation, conflict, and restore.
- Treat a head conflict as concurrent administration, not as a retryable blind write.
- Back up revision and head tables together; never restore only one side.
