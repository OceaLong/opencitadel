# Governance

[中文](governance.zh-CN.md)

Governance decides whether a tool call the model proposes may run, who has to
approve it, and what is re-checked at the moment it is sent. A model can propose
a call; it can never expose, approve or execute a capability by itself. All of
this lives inside the execution kernel's Run/Activity protocol, so every
decision is a durable, hash-chained event rather than an in-memory check.

The same section covers the Runtime Policy control plane (the typed, versioned
settings governance reads) and the rule for which configuration source owns
which value.

![Policy decision funnel](../assets/diagrams/governance-policy-funnel.png)

## Effect contracts

Every registered tool carries a `ToolExecutionPolicy`
(`api/app/domain/models/tool_policy.py`):

| Field | Values | Meaning |
| --- | --- | --- |
| `capability` | `knowledge_read`, `code_read`, `integration_read`, `web_read`, `generation`, `execution`, `unknown` | what kind of access the tool gives |
| `effect` | `read_only`, `workspace_write`, `external_write`, `interactive`, `irreversible`, `kernel_state` | what it changes; `kernel_state` (plan tools) only mutates the Run's own state |
| `idempotency` | `safe`, `idempotent_with_key`, `non_idempotent`, `unknown` | whether a retry is safe |
| `approval` | `never`, `policy`, `always` | declared approval mode |
| `approval_kind` | `tool_effect` (default), `clarification` | which card the UI renders |
| `exposure_tier` | `core`, `deferred` | `deferred` tools appear only after a `tool_search` hit |
| `preview_capability` | `none`, `dry_run`, `diff`, `plan` | what a `tool.preview` dry run produces |

A tool without a declared policy gets `CONSERVATIVE_TOOL_POLICY`: capability
`unknown`, effect `interactive`, idempotency `unknown`, approval `always`.
`ToolExecutionPolicy.requires_approval()` is the single rule used by the
baseline: only `read_only` and `kernel_state` effects with `approval=never` are
approval-free.

At round time the tool's policy is frozen into a versioned `RecordedContract`
(`api/app/domain/execution/tool_contract.py`, schema versions 1–3). Its
`EffectContract.capability` (`api/app/domain/execution/effect.py`) describes how
an external effect can be recovered after an uncertain outcome:

| Effect capability | Recovery |
| --- | --- |
| `native_safe` | may be re-run as an Activity retry |
| `dedupe_resolve` | provider idempotency key plus a resolver (`key_scope`, `retention_seconds` required) |
| `dedupe_only` | idempotency key only |
| `resolve_only` | resolver only |
| `manual_only` | never retried blindly; an unknown outcome needs a human resolution |

Unknown outcomes are handled by the effect journal and exposed under
`/api/execution-runs/{run_id}/effects` (`queries`, `resolutions`, `abandon`); see
[execution kernel](execution-kernel.md).

Each call is bound to a `ToolApprovalSubject`: the invocation id is derived from
the call id, tool name, contract digest, arguments digest, scope digest and
authorization epoch (`finalize_subject` in
`api/app/application/execution/invocation_contracts.py`). Two intentional calls
with equal arguments stay two invocations.

## Policy engine and risk tiers

Policy is evaluated with Cedar (`cedarpy`) in
`api/app/domain/services/policy/`. Cedar answers Allow/Deny, so each request is
evaluated in four stages and the answers are folded into one `RiskTier`
(`model.decide`):

| Stage result | Tier | Outcome |
| --- | --- | --- |
| `invoke` denied | `T3` | `deny` (`POLICY_DENIED`), no approval request |
| `auto` allowed | `T0` | `allow`, runs without approval |
| `single_approval` allowed | `T1` | one approval |
| otherwise | `T2` | quorum of distinct approvers |

The fourth stage, `self_approval`, independently sets
`self_approval_permitted`. Any engine error, a wrong result count or a Cedar
evaluation error in any stage is `T3`/`POLICY_UNAVAILABLE` (fail closed).

Request encoding (`schema.py`): the principal is `RunPrincipal::"agent:{run_id}"`
(requester, team, scope type, purpose, depth); every tool is evaluated as
`Tool::Action::"__any__"` with its metadata in `context.tool.*` (`name`,
`family`, `effect`, `capability`, `idempotency`, `approval`, `approval_kind`,
`exposure_tier`, `integration_kind`); remediations are
`Remediation::Action::"restart"|"scale"|"rollback"`. The context also carries
`stage`, `is_child_run` and `batch_size` (always 1 for runtime requests). Arguments a tool marks
`x-policy-visible` reach Cedar only through the closed `context.args_view`
record (`amount: Long`, `currency`, `recipient_domain`, `namespace`,
`target_host`, `path_prefix`); wrongly typed values are dropped, never coerced.
`context.suspicion_score` is a Cedar `decimal` when the round had a safety
finding. The full argument map still enters the request's `input_digest`.

After Cedar, two floors apply in every entry point (runtime and simulation):

- `quorum_floor`: a `T2` in a personal workspace becomes `T3`/
  `QUORUM_UNSATISFIABLE` (the only possible approver is the requester).
- `safety_floor`: with `safety.injection_detector=external`, a score of at
  least `0.75` raises an allowed or approval-routed tier by at most one
  (`tier_bumped_by_safety`). It never denies, never raises `T2` to `T3`, and
  never produces a `T2` in a personal workspace or under `governance.tiers=baseline`.

### Built-in policy sets

`api/app/domain/services/policy/baseline.py` ships three texts. The Run's frozen
`governance.tiers` selects one; a published workspace Cedar text is appended,
never substituted, so it can add permits and forbids but cannot remove a
built-in `forbid`:

| Text | Tool calls | Remediation |
| --- | --- | --- |
| `BASELINE_POLICY_TEXT` / `REMEDIATION_BASELINE_POLICY_TEXT` (`tiers=baseline`, default) | equivalent to `requires_approval()`: approval-free → T0, all else T1; never T2/T3. Self-approval in a personal workspace or for a `clarification` | all T1; self-approval only in a personal workspace |
| `TEMPLATE_POLICY_TEXT` (`tiers=template`) | `read_only` + `native_safe` → T0; `workspace_write`/`interactive` and `external_write` with `dedupe_*` → T1; `external_write` + `manual_only` and every `irreversible` effect → T2; self-approval only for `clarification` | T1, except `rollback` (`irreversible`) → T2 |

`T3` never comes from the built-in texts: it comes from the kill switch,
workspace `forbid` rules, `QUORUM_UNSATISFIABLE` or an unavailable policy.

### Freeze, re-check and drift

`api/app/application/execution/policy_evaluation.py` evaluates every call twice
with identical inputs (no wall clock, budget or batch size; the reviewer
feedback argument is excluded):

1. **Freeze** in `model.call` (`freeze_calls`): the decision is recorded as
   `PolicyEvaluated` with tier, composed policy revision digest, input digest and
   matched `@id`s. Publishing new policy only affects new Runs.
2. **Send-time preflight** in `tool.call`: re-evaluated against the same frozen
   revision. A different tier or digest fails the call `POLICY_DRIFT` and sends
   nothing.

A frozen revision that cannot be loaded, verified or compiled yields
`POLICY_UNAVAILABLE`; it never falls back to the baseline.

**Kill switch.** Operations Policy `kill_switch` (`tool_names`,
`integration_ids`, `run_ids`) is read live with `require_fresh=True` before
every evaluation and again by the send preflight, so an already approved call is
still stopped (`KILL_SWITCH`, nothing sent). It can only deny. `run_ids`
matches the Run and every Run it was delegated from. Remediations match
`run_ids` only; `patrol.remediation=disabled` stops all remediation. A failed or
stale Operations read is `POLICY_UNAVAILABLE`.

**Delegation shortcut.** Operations `delegation.auto_approve_read_only` (off by
default) releases an `agent_delegate` call whose explicit `tool_allowlist` names
only read-only tools without a reviewer. Only a plain T1 is lowered; denials,
T2 and safety-raised tiers stay.

### Workspace Cedar and simulation

Administrators manage the workspace text under
`/api/admin/runtime-policy/cedar`:

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/admin/runtime-policy/cedar` | active text and effective set (admins and auditors; anyone else gets 403 and an audit row `runtime_policy.cedar.read_denied`) |
| POST | `/validate` | validate without publishing (admin) |
| POST | `/simulate` | dry-run one subject; returns decision and matched ids (admin) |
| POST | `/revisions` | publish (admin, `expected_head_version`) |

`validate_cedar_text` (`api/app/domain/runtime_policy/cedar.py`) enforces a 256
KiB limit, static policies only, a unique non-blank `@id` per policy, no
collision with built-in `@id`s, schema validity, and that the text compiles
appended to every built-in text (`baseline`/`template` × `tool`/`remediation`).
Publishing stores the text in `runtime_policy_cedar_revisions` and creates a new
Execution revision referencing its digest in the same transaction.
`PolicySimulationService` composes through the same function as runtime, and
sends nothing, appends no event and writes no audit row.

## Previews

Preview-capable tools run a `tool.preview` Activity before the approval request
for `T1`/`T2` calls; the result is `PreviewProduced`, and its digest is bound
into the approval subject (subject schema v2). `PreviewGate` in
`api/app/application/execution/decisions/tool_intent.py` decides per call:

- Not preview-capable or preview failed: T1 is approved without one (card
  `preview_unavailable`); T2 likewise unless the frozen
  `governance.require_preview` is on, then `PREVIEW_REQUIRED` (no approval, no
  send). Clarification calls never preview.
- Only Run definitions whose manifest has a `tool.preview` handler preview.
- At send time the preview is recomputed. A different digest sends nothing and
  fails the send `TOOL_PREVIEW_CHANGED`; `ApprovalSuperseded` retires the old
  approval and the call gets a fresh preview and a new approval (inbox
  `preview_changed=true`). After `PREVIEW_CHANGE_LIMIT` (3) consecutive changes the
  call fails `TOOL_PREVIEW_UNSTABLE`.

## Approvals

![Governed tool invocation](../assets/diagrams/governance-approval-sequence.png)

Approval is a formal fact in the Run's event stream (`ApprovalRequested`,
`ApprovalDecided`, `ApprovalQuorumProgress`, `ApprovalEscalated`,
`ApprovalExtended`, `ApprovalExpired`, `ApprovalSuperseded`,
`ApprovalBatchRequested`, `ApprovalBatchExpired`, plus `ApprovalTimerDeferred`
when a timer fires while the approval cannot be decided yet) projected into
`execution_approval_projection`. Prompt text, chat messages and model output
cannot approve anything; only the decision endpoints can.

### Endpoints (`api/app/interfaces/endpoints/approval_routes.py`)

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/approvals` | inbox of the active workspace; `status` (`pending`, `approved`, `rejected`, `declined_with_feedback`, `cancelled`, `expired`), `limit` 1–200 (default 50), `offset`, `group_by=root_run` |
| POST | `/api/approval-batches/{approval_id}/commands/decide` | one approval; `decision` = `approved` / `rejected` / `declined_with_feedback`, `feedback` ≤ 2048 chars; non-auditor |
| POST | `/api/approval-batches/{batch_id}/commands/decide-batch` | 1–16 distinct invocations of one round, each with `expected_subject_digest`; non-auditor |
| POST | `/api/service/approval-batches/{approval_id}/commands/decide` | service key with declared `approvals:decide` |

Inbox items carry the frozen `tier`, `matched_policy_ids`, `quorum_progress`
(`approvals` of `required` while a T2 is pending), `preview_status`
(`ready`/`preview_unavailable`/`none`), `preview_changed`, `preview_summary`,
`credential_scopes` (integration names and scopes, never values), and for
delegated child Runs the `lineage` and the parent's `brief`.

**Batches.** The gated calls of one round share an approval batch but are
decided per invocation. `decide-batch` returns a per-item status: `applied`,
`subject_changed` (the digest the reviewer saw is stale) or `not_pending`.
While a batch is pending, ungated calls of the round keep running.
`declined_with_feedback` returns the reviewer's text to the model as a
`TOOL_DECLINED` result and the Run continues.

### Who may decide (`approver_eligibility.py`)

Always: auditors never decide (`AUDITOR_CANNOT_DECIDE`); a second vote by the
same approver is refused (`QUORUM_DUPLICATE_APPROVER`); in a team the actor must
still be a member, read under the team's approver lock; a `clarification` is the
requester's to answer; a T2 is never self-approved;
`governance.self_approval=deny` forbids every other self-approval
(`SELF_APPROVAL_FORBIDDEN`). Refusals are 403 with the code in `data.code`;
nothing is written.

| Frozen `governance.tiers` | Eligible deciders | Requester self-approval |
| --- | --- | --- |
| `baseline` | any team member | allowed for T1 |
| `template` | team `owner`/`admin`, or a member of one of the team's approver groups | only if the frozen decision has `self_approval_permitted` |

Eligibility is re-checked for every quorum vote, so a vote from a user who left
the team, was disabled or became an auditor is dropped. `governance.quorum`
(default 2, range 2–5) sets the distinct approvers a T2 needs.

Approver groups are team-scoped (`approver_groups`, `approver_group_members`)
and managed by team owners/admins under `/api/teams/{team_id}/approver-groups`
(`GET`, `POST`, `PATCH /{group_id}`, `DELETE /{group_id}`,
`PUT|DELETE /{group_id}/members/{user_id}`).

**Service keys as approvers.** A key with an explicitly declared
`approvals:decide` scope decides as `service_key:<id>` with its owner's
standing. It may decide only a T0/T1 approval that needs one approver and is not
a clarification. Refusals are `APPROVER_NOT_ELIGIBLE` with `data.reason`:
`SERVICE_KEY_TIER_NOT_ALLOWED`, `SERVICE_KEY_QUORUM_NOT_ALLOWED`,
`SERVICE_KEY_KIND_NOT_ALLOWED`, `SERVICE_KEY_SCOPE_MISMATCH` (key not bound to
the approval's team / not the personal owner's unbound key),
`SERVICE_KEY_OWNER_NOT_ELIGIBLE`, `SERVICE_KEY_REVOKED`,
`SERVICE_KEY_SCOPE_MISSING` (`legacy_full` keys have no approval power). A key
created by the requester counts as the requester.

### Expiry and escalation

Requesting an approval schedules a durable timer. The window is Operations
Policy `approval.ttl_minutes` (default 1440, max 43 200). On expiry the frozen
`governance.on_expire` applies: `cancel_run` (default), `decline_with_feedback`
(model gets `TOOL_DECLINED`, Run continues) or `extend_once` (`ApprovalExtended`,
then decline). Before that, a pending approval escalates along
`governance.escalation.chain` (`approver_group` → `team_owner` → `webhook`),
first hop at `at_fraction` (default 0.75) of the TTL. The webhook URL is
validated against the outbound SSRF policy at send time and delivered through
the outbox destination `approval.escalation`.

### Audit of decisions

Every decision writes an approval audit row into
`execution_approval_audit_outbox` in the same transaction; a failed audit write
rolls the decision back. The kernel delivers rows to the audit chain with
backoff and parks a row after `MAX_DELIVERY_ATTEMPTS` (10) failures
(`execution_approval_audit_parked_rows` gauge,
`api/app/infrastructure/execution/postgres_approval_audit.py`).

## Run principals and delegated grants

Each Run acts as principal `agent:{run_id}` under a `DelegatedGrant` issued in
its admission transaction (`api/app/application/execution/run_grants.py`,
tables `execution_run_principals`, `execution_delegated_grants`):

- Tools and integrations come from the requester's Skill (allow-list and
  MCP/A2A server refs); an invisible or disabled Skill grants nothing; no Skill
  grants `*` (the requester's own authority, re-checked on every send). Kernel
  tools (plan, context paging, `tool_search`, `skill_load`) are never removed.
- Knowledge-base versions are the ones the Run is bound to; budget comes from
  the frozen policy.
- Default lifetime `DEFAULT_GRANT_TTL` = 30 days.
- A delegated child Run inherits requester and team, depth `parent + 1`, and a
  grant narrowed to its parent's; a revoked, expired or missing parent grant
  refuses the child.

At send time `PostgresRunGrantGuard`
(`api/app/infrastructure/security/run_grant_authorization.py`) holds the grant
row `FOR SHARE` and the requester's `users`/`team_members` rows `FOR KEY SHARE`
until the physical send returns. Revocation
(`POST /api/execution-runs/{run_id}/grant/revoke`, also done by Run
cancellation), team removal, team deletion or user deletion therefore either
commits first (the call fails `TOOL_AUTHORIZATION_CHANGED`, nothing sent) or
waits for the send. A user status change committed mid-send stops only the next
send. The database side of this check is described in
[security](security.md#run-grant-envelope).

Programmatic calls from `code_execute` are re-checked one by one under the
parent invocation's frozen scope and grant; only tools whose frozen contract is
`read_only` + `native_safe` are callable from code (`TOOL_NOT_CALLABLE_FROM_CODE`),
at most `agent.code_tool_callbacks_max` (default 50) per call
(`api/app/application/execution/code_callbacks.py`).

## Runtime Policy control plane

Runtime Policy is the single authority for live domain behaviour. PostgreSQL
stores immutable typed revisions and one atomic head; Redis only carries refresh
hints.

| Family | Model | Semantics |
| --- | --- | --- |
| Execution Policy | `api/app/domain/runtime_policy/execution.py` | frozen into every Run at admission (`RunPolicySnapshot`); retries, approvals, restarts and replay see the same values |
| Operations Policy | `api/app/domain/runtime_policy/operations.py` | live; read fresh at each boundary (traffic, scheduler, patrol, sandbox, source access, GC, retention, kill switch, egress) |

### Governance-relevant fields

| Field | Family | Default | Effect |
| --- | --- | --- | --- |
| `governance.tiers` | Execution | `baseline` | built-in policy text |
| `governance.cedar_revision_digest` | Execution | none | appended workspace Cedar revision |
| `governance.self_approval` | Execution | `policy` | `deny` forbids self-approval |
| `governance.quorum` | Execution | 2 (2–5) | T2 approvers |
| `governance.on_expire` | Execution | `cancel_run` | or `decline_with_feedback`, `extend_once` |
| `governance.escalation.{at_fraction,chain,webhook_url}` | Execution | 0.75, `approver_group → team_owner → webhook`, none | escalation |
| `governance.require_preview` | Execution | false | T2 without usable preview → `PREVIEW_REQUIRED` |
| `safety.secret_scan` | Execution | true | redact secrets from tool results before the model sees them |
| `safety.injection_detector` | Execution | `heuristic` | `off` / `heuristic` / `external` (requires `safety.external_endpoint`) |
| `agent.delegation.{max_depth,max_fanout,default_budget_fraction}` | Execution | 1, 4, 0.25 | delegation bounds |
| `approval.ttl_minutes` | Operations | 1440 | approval window |
| `delegation.auto_approve_read_only` | Operations | false | see above |
| `kill_switch.{tool_names,integration_ids,run_ids}` | Operations | empty | deny-only |
| `egress_proxy.mode` | Operations | `denylist` | see [security](security.md#egress) |
| `patrol.remediation` | Operations | `disabled` | remediation switch |

`governance` and `safety` (and later agent fields) enter the canonical policy
bytes only when they differ from defaults, so older revisions and Run snapshots
keep their digests.

### Revisions, head and CAS

Tables: `execution_policy_revisions`, `operations_policy_revisions`,
`runtime_policy_cedar_revisions`, `runtime_policy_heads`. Revisions are
immutable (trigger `opencitadel_reject_runtime_policy_revision_mutation`). The
head names one Execution and one Operations revision and a monotonically
increasing version.

| Method | Path |
| --- | --- |
| GET | `/api/runtime-policies/execution`, `/api/runtime-policies/operations` |
| GET / POST | `/api/runtime-policies/{execution|operations}/revisions` |
| POST | `/api/runtime-policies/{execution|operations}/revisions/{revision_id}/restore` |

All are admin-only. Creating a revision activates it atomically; every write
carries `expected_head_version` and a mismatch returns 409
`runtimePolicy.headConflict` with the current head (the UI keeps the draft).
Restore copies a historical revision into a new one.

Readers (`api/app/application/services/runtime_policy_reader.py`) verify family,
schema version and canonical digest of both revisions against the head. Refresh
interval `POLICY_HEAD_REFRESH_INTERVAL_SECONDS` (default 5 s), maximum staleness
`POLICY_MAX_STALENESS_SECONDS` (default 30 s). Errors are fail-closed 503s:
`runtimePolicy.integrity`, `runtimePolicy.unavailable` (with `transient`),
`runtimePolicy.stale`. After a verified read, a transient storage failure may
serve the cached pair inside the staleness window while readiness reports
unavailable.

An empty database is seeded by the migration (`api/app/migrate_runtime_policy_seed.py`)
with vector search, rerank, GraphRAG and OCR off; bootstrap never replaces an
existing head. `SANDBOX_RUNTIME_CLASS_NAME`,
`SANDBOX_RUNTIME_CLASS_USER_NAMESPACES` and `SANDBOX_CHROMIUM_SANDBOX` only seed
the first Operations head.

## Configuration sources

Every value has exactly one authority; nothing is copied between them and there
is no environment fallback for policy fields.

| Kind | Authority | Examples |
| --- | --- | --- |
| Process topology, secrets, safety limits | Deployment Settings (`api/core/config.py`, `.env`, Kubernetes Secrets) | DB credentials, `JWT_SECRET`, `SECRETS_KEK`, sandbox driver/image, execution capacity, queue retention |
| Live domain behaviour | Runtime Policy head (PostgreSQL) | agent limits, governance, kill switch, sandbox limits, retention |
| Integrations | owner-scoped rows | inference endpoints/models/bindings, MCP and A2A servers, Skills |
| Product data | domain tables | sessions, jobs, packs, knowledge versions |

Change rules: a new policy field goes into the typed model, the seed, the admin
form, the OpenAPI contract and tests; a new deployment setting goes into
`api/core/config.py` and `deploy/config/.env.reference` and the Compose/Helm
adapters (and `.env.example` only if it is a basic startup choice). Secrets never
go into Runtime Policy revisions, public projections or UI events. See
[deployment](../operations/deployment.md).

## Evidence and metrics

Formal Run, approval and Activity projections feed the per-session governance
profile and the admin overview (`GovernanceProfileService`,
`GovernanceOverviewService`). Evidence packages record each invocation's
contract, tier, policy revision digest, matched ids, approval decisions and
preview digest; packaging and signing are described in
[security](security.md#audit-chain-evidence-and-compliance). A pending or
rejected approval never appears as a successful tool execution.

Counters (labels are bounded kinds, never identifiers; most are recorded in the
kernel): `policy_decisions_total{tier,outcome}`, `policy_drift_total`,
`approval_escalations_total{level}`, `credential_leak_blocked_total{surface,kind}`,
`secret_redactions_total{source_kind,kind}`, `credential_redactions_total{surface,kind}`,
`injection_classifier_fallbacks_total{reason}`,
`evidence_anchor_unavailable_total{kind}`, plus the `governance_*` series
(`governance_policy_denials_total`, `governance_tool_executions_total`,
`governance_approval_decision_seconds`, `governance_remediation_transitions_total`,
`governance_audit_chain_verifications_total`;
`api/app/infrastructure/observability/governance_metrics.py`). See
[observability](../operations/observability.md).

## Operational notes

- Treat a 409 head conflict as concurrent administration: reload, re-apply,
  publish. Never retry blindly.
- Back up the revision tables and `runtime_policy_heads` together.
- Switching `governance.tiers` to `template` only affects new Runs; check that
  each team has an owner/admin or approver group before switching, or T1 calls
  will wait until expiry.
- Use the kill switch for emergencies; it takes effect within the 5 s refresh
  interval and a read older than 30 s fails closed.
- Simulate workspace Cedar against representative tools before publishing.

Related: [execution kernel](execution-kernel.md), [agent capabilities](agent-capabilities.md),
[security](security.md), [Ops Patrol](ops-patrol.md),
[10-minute governance demo](../tutorials/07-ten-minute-governance-demo.md).
