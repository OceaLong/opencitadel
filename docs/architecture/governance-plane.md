# Governance Plane

[简体中文](governance-plane.zh-CN.md)

Governance is part of the Run/Activity protocol. A model can propose a tool
call, but cannot expose, approve, or execute a capability by itself.

## End-to-end path

![governance sequence](../assets/diagrams/governance-sequence.png)

## Capability narrowing

A callable tool must pass every boundary:

1. platform registration and explicit `ToolExecutionPolicy`;
2. authenticated role, OwnerScope, and Operator domain;
3. Run family/mode;
4. selected Skill `allowed_tools` and MCP/A2A server refs;
5. exposure filtering before model invocation;
6. lookup and policy validation again at Activity execution.

Missing policy falls back to `capability=unknown`, `effect=interactive`,
`idempotency=unknown`, and `approval=always`. A Skill can only narrow existing
authority.

## Effect and approval contract

Policies declare capability, effect (`read_only`, `workspace_write`,
`external_write`, `interactive`), idempotency, approval mode, and concurrency
group. The model-call Activity serializes the server-derived
`requires_approval` and risk summary into the durable model result; the pure
Agent decision validates these fields before it can request a tool Activity.

Approval is a formal event and projection with stable identities for the Run,
approval, and subject Activity. The decision endpoint records actor, status,
time, and feedback. Reject, expiry, cancellation, duplicate decisions, and a
decision for the wrong owner all fail without calling the provider.

Approvals are a closed loop rather than an open-ended wait:

- **Inbox.** `GET /api/approvals?status=pending` lists the caller's pending
  approvals in the active personal/team workspace (with
  `approved`/`rejected`/`cancelled`/`expired` also selectable). Omitting `status`
  returns all states; pagination uses `limit` (default 50, maximum 200) and
  `offset`. `POST /api/approval-batches/{approval_id}/commands/decide` submits
  the dedicated decision.
- **Notification.** When a Run raises `ApprovalRequested`, the formal projector
  sends a durable notification so the reviewer is alerted instead of polling.
- **Timeout.** Requesting an approval schedules a durable self-cancelling
  timeout command. When it fires the approval transitions to the terminal
  `expired` status (an `ApprovalExpired` event), the Run leaves the waiting
  state by cancelling the Run with `approval_expired`, and the provider is never called. The window is the
  `approval.ttl_minutes` Operations Policy field (default one day), not an
  environment variable.

## Invocation safety

Each tool request has a unique Activity/Invocation identity. Equal arguments in
two intentional calls do not collapse into one invocation. Claim generation
fences stale workers. Calls with uncertain external effects are not blindly
repeated after a crash; they enter explicit unknown-outcome resolution.
Physical-capacity holds for an uncertain outcome remain retained until
reconciliation confirms settlement; a UI timeout cannot release them.

Arguments and large results use object references and digests. Public events
contain only bounded, sanitized summaries. Workspace writes occur inside the
session sandbox; external writes remain subject to the provider's own
idempotency key where available.

## Phase-3 agent capability touchpoints

Phase 3 changes what is proposed and how it is decided, not who may approve
(tiers, quorum, escalation and Cedar policy are phase 4):

- **Approval batches.** The gated calls of one round share an
  `ApprovalBatch` and are still decided per Invocation, each bound to its own
  `ToolApprovalSubject` digest. A batch decision with any stale digest is
  refused as a whole. `declined_with_feedback` returns the reviewer's text to
  the model as a `TOOL_DECLINED` result, and the Run continues. While a batch
  is pending, the round's ungated calls keep running.
- **Exposure is not authority.** Deferred tools found by `tool_search` are only
  shown to the model; every call still passes lookup, grant and policy checks at
  execution. A call to a tool that was not exposed returns a failed result and
  is never sent.
- **Delegation narrows.** A child Run's tool set is the intersection of the
  parent's tools and the delegation allow-list, and its grant is a subset of the
  parent's. Child approvals appear in the inbox grouped by root Run
  (`group_by=root_run`) with the brief and lineage. Cancelling or revoking the
  parent cascades to its children.
- **Programmatic calls.** `code_execute` callbacks are re-checked one by one
  under the parent Invocation's frozen scope and grant. Only read-only or
  `native_safe` tools are callable from code (`TOOL_NOT_CALLABLE_FROM_CODE`),
  so a script cannot reach a write that would need approval.
- **MCP input requests.** Server elicitation is shown to the requester as a
  clarification card. It is never auto-answered and is not an approval;
  credential-like fields are declined.
- **Skills.** Loading a skill with `skill_load` can only narrow the tool set.

## Policy plane (phase 4)

Phase 4 decides *who may approve what* with a Cedar policy set evaluated per
tool Invocation.

- **Risk tiers.** Every evaluation yields one `RiskTier`: `T0` runs without
  approval, `T1` needs one approval, `T2` needs a quorum of distinct approvers
  (`governance.quorum`, default 2, at most 5), `T3` is denied with
  `POLICY_DENIED` and no approval request. Cedar is binary, so the policy set
  is evaluated in four stages (`invoke`, `auto`, `single_approval`,
  `self_approval`) whose Allow/Deny answers map to the tier and to the
  self-approval flag. Tool facts (effect, capability, exposure tier,
  integration) are in `context.tool`; arguments that a tool marks
  `x-policy-visible` reach Cedar only through the typed `context.args_view`
  slots (`amount`, `currency`, `recipient_domain`, `namespace`, `target_host`,
  `path_prefix`).
- **Baseline and template.** `governance.tiers=baseline` (default) is
  behaviour-equivalent to the pre-phase-4 `requires_approval()` rule: every call
  that needed approval is T1, every other call T0; it never produces T2/T3.
  `governance.tiers=template` selects the recommended template: read-only and
  `native_safe` tools T0, other writes T1, `manual_only` external writes and
  every `irreversible` effect (including remediation rollback) T2. A workspace Cedar text is
  appended to the built-in set and can never remove a built-in `forbid`; its
  `@id` values must not collide with built-in ids. Administrators edit, validate,
  simulate and publish it under `/api/admin/runtime-policy/cedar`
  (`GET`, `POST /validate`, `POST /simulate`, `POST /revisions`). Simulation
  uses the same composed set as runtime, returns the decision and matched policy
  ids, and sends nothing and writes no event.
- **Frozen per Invocation.** The decision is frozen when the round is declared
  (`PolicyEvaluated`: tier, policy revision digest, policy input digest, matched
  ids). A later publish affects new Runs only. At send time the call is
  re-evaluated; a different tier or digest parks it as `POLICY_DRIFT` without
  sending. A missing or unreadable Cedar revision fails closed
  (`POLICY_UNAVAILABLE`).
- **Kill switch.** Operations Policy `kill_switch` (`tool_names`,
  `integration_ids`, `run_ids`) is read live at freeze *and* at send time, so
  an already approved call is still stopped (`KILL_SWITCH`, nothing sent). It can
  only deny. A `run_ids` entry stops that Run and every Run delegated from it.
  Remediation actions match `run_ids` only (`tool_names` and `integration_ids`
  never stop them); `patrol.remediation=disabled` stops all remediation.
  Propagation is bounded by the policy refresh interval (5 s); a read older
  than 30 s fails closed.
- **Who may approve.** T2 is never self-approved; a personal workspace cannot
  satisfy a quorum (`QUORUM_UNSATISFIABLE` at evaluation). Under `baseline` any
  team member may decide and the requester may approve their own T1, unless
  `governance.self_approval=deny`. Under `template` only team OWNER/ADMIN or
  members of a team approver group (`/api/teams/{team_id}/approver-groups`) are
  eligible and a T1 requester gets `SELF_APPROVAL_FORBIDDEN` unless policy
  permits self-approval. Eligibility applies to single, batch and remediation
  decisions and is re-checked for every quorum vote: a vote from a user who has
  since left the team, been disabled or become an auditor is dropped; a second
  vote by the same approver is refused (`QUORUM_DUPLICATE_APPROVER`).
- **Service keys as approvers (T1 only).** A key with `approvals:decide`
  (`POST /api/service/approval-batches/{approval_id}/commands/decide`) decides as
  its own identity `service_key:<id>` -- the command actor, the `ApprovalDecided`
  actor and the audit `actor_user_id`, with `metadata.approver` naming the key
  and its owner. It may decide only a T0/T1 approval that needs one approver; a
  T2/T3, a quorum approval, an approval without a frozen tier and a
  clarification are refused `APPROVER_NOT_ELIGIBLE` with a typed `data.reason`
  (`SERVICE_KEY_TIER_NOT_ALLOWED`, `SERVICE_KEY_QUORUM_NOT_ALLOWED`,
  `SERVICE_KEY_KIND_NOT_ALLOWED`). The key must be bound to the approval's team,
  or be the personal workspace owner's unbound key (`SERVICE_KEY_SCOPE_MISMATCH`).
  It acts with its owner's standing under the rules above, read under the same
  approver lock (`SERVICE_KEY_OWNER_NOT_ELIGIBLE` when the owner could not
  decide), and a key created by the Run's requester counts as the requester:
  where self-approval is forbidden it gets `SELF_APPROVAL_FORBIDDEN`. A key and
  its owner count as one approver at most. The scope must be declared
  explicitly: a `legacy_full` key has no approval power
  (`SERVICE_KEY_SCOPE_MISSING`). The key is re-read share-locked in the deciding
  transaction, so a revocation or expiry committed first refuses the decision
  (`SERVICE_KEY_REVOKED`) and a later revocation waits for it to commit.
- **Escalation and expiry.** A pending approval escalates along
  `governance.escalation.chain` (`approver_group` → `team_owner` → `webhook`),
  the first hop at `at_fraction` (default 75 %) of the TTL (`ApprovalEscalated`).
  The webhook URL passes the outbound SSRF policy at send time, the payload
  carries identities and tier only, and delivery is at-least-once with a bounded
  deadline. `governance.on_expire` is `cancel_run` (default, unchanged
  behaviour), `decline_with_feedback` (the model gets `TOOL_DECLINED` and the
  Run continues) or `extend_once` (`ApprovalExtended`, then decline).
- **Audit in the decision transaction.** Every decision (single, batch, vote,
  and aggregate-rejected decisions) writes its approval audit row in the same
  transaction; an audit write failure rolls the decision back. The kernel
  delivers the rows to the audit chain with backoff and parks a row after 10
  failed attempts (`execution_approval_audit_parked_rows`). A supersession
  after a changed preview is a kernel fact (`ApprovalSuperseded` in the Run's
  hash-chained event stream), not an outbox row; the superseded approval keeps
  its own decision row and the re-approval's decision row carries
  `preview_changed: true`.
- **Preview.** Preview-capable tools (`file.write` diff, MCP `x-preview`
  companion dry run, remediation Actuator plan) produce `PreviewProduced`; the
  preview digest is part of the approval subject. A different preview at send
  time sends nothing and goes back to approval: the send settles
  `TOOL_PREVIEW_CHANGED`, `ApprovalSuperseded` retires the old approval (it
  never authorizes again), the call is re-previewed (a remediation carries the
  recomputed plan) and a new single approval for the same invocation binds the
  new preview digest. Its card says the preview changed since the previous
  approval (`preview_changed`), its quorum and approver eligibility are
  evaluated afresh, and its decision is audited like any other. Only after it
  is approved does the send run, recomputing again. After 3 consecutive changes
  the call fails `TOOL_PREVIEW_UNSTABLE`; a recompute that errors stays a
  retryable `TOOL_PREPARATION_FAILED`. With `governance.require_preview=true` a T2 call without a usable
  preview is denied `PREVIEW_REQUIRED`. A preview never reveals content the
  Run's read policy would deny.
- **Run principal and grant.** Each Run acts as `agent:{run_id}` under a
  delegated grant bound to the requester (default lifetime 30 days); a child
  Run's grant is a subset of its parent's. Every send re-checks the grant and the
  requester's standing while holding the grant row: revocation
  (`POST /api/execution-runs/{id}/grant/revoke`), Run cancellation, team removal
  or deactivation stops unsent calls (`TOOL_AUTHORIZATION_CHANGED`, nothing
  sent).
- **Untrusted content.** Tool, knowledge and memory text enters the model
  context fenced as untrusted; `safety.secret_scan` redacts secret spans before
  the model sees them (the formal result is unchanged) and
  `safety.injection_detector=heuristic` records a suspicion score in the context
  manifest. `external` (Agent definition v5) also sends each new set of
  untrusted text, redacted, to `safety.external_endpoint` from the read-only
  `safety.classify` Activity (SSRF-guarded, 10 s deadline, keyed by the text
  digest so unchanged text is not sent again). A score of 0.75 or more raises
  that round's tool tiers by at most one and never denies; the score and the
  raise are recorded on the frozen decision, so the send-time evaluation
  matches. Under `governance.tiers=baseline` the raise stops at T1 (baseline
  never produces T2: any member approves, and a team smaller than the quorum
  could never approve a raised T2); under `template` a team T1 can become T2,
  and in a personal workspace never. Any classifier failure falls back to the
  heuristic score (`injection_classifier_fallbacks_total{reason}`); evaluation
  replays serve the recorded classification and never call out. Runs on older
  definitions (Agent v1–v4, Ask) keep the heuristic score; admission logs a
  warning for them.
- **Credentials.** Integration credentials live in `integration_secrets`; only
  the kernel CredentialProxy resolves them at send time, and arguments that
  match a credential pattern are refused before send
  (`CREDENTIAL_LEAK_BLOCKED`). See
  [integrations](integrations-a2a-service-keys.md).

Governance counters on the Prometheus endpoints (labels are bounded kinds,
never identifiers): `policy_decisions_total{tier,outcome}`,
`policy_drift_total`, `approval_escalations_total{level}`,
`credential_leak_blocked_total{surface,kind}`,
`secret_redactions_total{source_kind,kind}`,
`credential_redactions_total{surface,kind}`,
`injection_classifier_fallbacks_total{reason}`,
`evidence_anchor_unavailable_total{kind}` and
`sandbox_chromium_sandbox_fallback_total{reason}` (`outcome` is derived from
`tier`; most counters are recorded in the kernel, so scrape its metrics port).
The chart's optional
PrometheusRule (`monitoring.prometheusRule.enabled`) alerts on policy drift,
blocked credential leaks, evidence anchor failures and parked approval audit
rows.

## Evidence

Formal Run, approval, and Activity projections feed the governance profile.
The independent audit hash chain records user/admin actions and policy denials.
Evidence export is deterministic, redacted, manifested, and signed (Ed25519 plus
the compatibility HMAC, optionally anchored by RFC 3161 or a transparency log;
see [admin and compliance](admin-auditor-compliance.md)). A pending
or rejected approval never appears as a successful tool execution.

See [execution kernel](execution-kernel.md), [security model](security-model.md),
[admin and compliance](admin-auditor-compliance.md), and
[Ops Patrol](ops-patrol.md).
