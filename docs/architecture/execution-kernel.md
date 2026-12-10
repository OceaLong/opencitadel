# Event-Sourced Execution Kernel

[简体中文](execution-kernel.zh-CN.md)

OpenCitadel has one execution runtime for Agent, Ask, knowledge ingestion,
automation, patrol, remediation, and evaluation subject/Judge Runs. PostgreSQL execution
events are the only lifecycle authority. Product tables store content and query
projections; Redis is only a disposable wake-up transport.

## Runtime topology

![Execution kernel and bounded read models](../assets/diagrams/execution-read-model.png)

The diagram separates lifecycle facts, off-stream progress, and query views.
Evaluation orchestrators submit commands through the same admission boundary;
they do not introduce another execution engine.

The API validates identity and owner scope, persists a command, and returns or
streams projections. It never executes workflow steps. The execution-kernel
process claims database work, calls registered Activity handlers, and reports
outcomes through new commands. A lost Redis notification is recovered by
polling pending PostgreSQL rows.

## Authoritative records

- `execution_events` is the append-only fact log. Every stream has an owner
  scope, monotonically increasing version, and verified hash chain.
- `execution_command_inbox` makes command submission idempotent and records a
  stable accepted or rejected result.
- `execution_activity_tasks` persists request generation, claim fencing,
  call-start, heartbeat, outcome, and unknown-outcome state.
- `execution_scheduled_commands` persists timers and cancellation.
- `execution_outbox` persists post-commit wake-ups. Delivery may repeat without
  changing business semantics.
- snapshots accelerate replay; each snapshot is integrity-checked and an
  invalid snapshot falls back to verified event replay.

`execution_run_projection`, `execution_resource_build_projection`, approval
and activity projections, and `execution_public_events` are rebuildable. They
may lag but cannot create facts or decide terminal state.

## Lease, tool intent and external effect recovery

Worker slots are reserved before claiming. Claims and heartbeats carry the
database clock, absolute lease deadline and claim generation; renewal never
extends the Activity's business deadline. Supervision covers the handler,
content write and settlement. A lost claim cannot publish formal content or
settle its result, even if an old handler later returns.

Tool recovery uses each Invocation's frozen `RecordedContract` and exact
`ToolApprovalSubject`, including arguments, target, scope and authorization
epoch. Selected schema, binding or permission drift stops before sending.
`ActivityFailed` v3 retains explicit no-send drift evidence; earlier event
versions upcast without rewriting stored hashes. Refreshing the intent creates
a new Invocation and approval in the same Run. The old approval is not reusable.

External effect facts remain in Run events. The operation/receipt indexes are
rebuildable; verification requests are durable work. An uncertain write waits
for an original-key provider query or evidence-backed human resolution.
`applied` without a complete result waits for material, while `not_applied`
settles the original Invocation without resending it. Late facts after Run
cancellation do not revive it. Business recovery does not clear physical usage
or budget holds. [Deployment recovery guidance](../operations/deployment.md)
describes the metrics and operator actions.

Queued human verification rechecks the actor before reading or copying evidence
and again when committing the result. Reclaimed queries consume the original
operation's query budget, including attempts whose responses were lost.
Contradictory outcomes or business results quarantine the live Run. Later receipts
remain evidence but cannot resume it or overwrite the original result; cancellation
remains available and accounting holds retain their independent authority.

KB and memory vectors carry an `EmbeddingSpaceDescriptor`; equal dimensions
or model IDs do not establish compatible spaces. Access and the frozen space
are rechecked before cache reuse. Providers without a verifiable immutable
revision cannot satisfy strict revision policy.

## Horizontal scale and single-writer projection

Multiple execution-kernel replicas run safely against the same database:

- **Inbox `SKIP LOCKED`.** Command-inbox claiming uses `FOR UPDATE SKIP LOCKED`,
  so replicas claim disjoint rows instead of contending on the same batch.
- **Safe-watermark projection.** Projectors only advance over positions below a
  stable snapshot watermark (`pg_snapshot_xmin`), so an event committed out of
  order behind an in-flight transaction is never skipped. A per-owner-scope
  `execution_scope_head` table records each scope's head position; pending-scope
  discovery degrades to a `head > checkpoint` index lookup instead of scanning.
- **Single-writer product state.** Execution-authoritative columns on product
  tables (session/patrol status, `active_execution_run_id`, and similar) are
  written only by the projector. Application services read the projection. Every
  such projected row carries a `last_event_position` column and the projector's
  `UPDATE` is guarded by `WHERE last_event_position IS NULL OR < :position`, so a
  slow or duplicated projection can never overwrite newer state.
- **Poison isolation.** A decision row that cannot be processed is quarantined
  by `run_id` in `execution_poisoned_runs` and counted
  (`execution_poisoned_runs_total`) rather than aborting the whole batch.
  Owner-scoped authorization revocation is handled locally. Unexpected failures
  in critical runtime lanes still withdraw readiness and request shutdown; poison
  isolation does not suppress durable-store or control-plane failures.

## Run and Activity protocol

Every production behavior is a `Run` in one of six families: `agent`, `ask`,
`kb_ingest`, `automation`, `patrol`, or `remediation`.

Evaluation subjects reuse the configured `agent` or `ask` family; a restricted
Judge is an `ask` child Run with source type `evaluation_judge`. Batch, score, and
review state belong to the [evaluation control plane](evaluation-control-plane.md),
not to additional Run families.

A Run accepts typed commands and produces typed events through a pure decision
handler. Only one terminal event can be accepted.

All nondeterministic work is an Activity. The request and invocation identity
are committed before an external call. A repeated delivery for the same
invocation reuses its persisted result; a new invocation executes even when
its arguments match a previous one. Claim generation fences stale workers.
Timeout, retry, approval, cancellation, and unknown outcome are explicit
states, never inferred from process death or transport metadata.

External writes require a persisted policy snapshot and formal approval before
call-start. Approval decisions use dedicated command endpoints and projections;
chat text cannot bypass the gate.

## Resource candidates

Knowledge rebuilds have one artifact authority: their immutable candidate
version. The candidate carries `build_id`, request idempotency key,
state, capability result, metrics, and publication timestamp. Build lifecycle
and progress come exclusively from the source Run projection.

At most one `building` candidate exists per resource. Publication validates the
complete candidate closure and compare-and-swaps `active_version_id`. Failures
and cancellation mark only the candidate; the active published version remains
readable. Session resource bindings pin a concrete published version.

## Public events and recovery

Live delivery and replay use sanitized database projections. Formal events
carry their original event position. Activity progress is an off-stream telemetry
source and is not a lifecycle fact; it cannot complete, fail, or cancel a Run.
Private Activity inputs and provider payloads never enter the public projection.

## Execution visualization read model

The formal projector and `PostgresActivityProgressSink` feed the per-Run
`execution_view_observations` journal. Each observation records its source
identity and source kind (`formal` or `progress`); insertion, deduplication,
ordering, and view updates share one transaction and per-Run serialization.
Formal source replay reuses its original observation cut. Progress telemetry
failure is nonfatal to the executing Activity, so a view must expose missing
coverage instead of assuming a complete history.

The typed query service reconstructs Run, step, timeline, approval, artifact, and
message views at one `PlaybackBoundary`. That boundary binds `run_id`,
`formal_position`, `progress_position`, `observed_order`, projection revision,
projector version, and observation time. Signed cursors also bind OwnerScope and
the query digest. An event position alone is therefore insufficient to identify
an execution-view cut. List/cohort captures, shadow generations, and read caches
accelerate bounded queries; they do not create execution facts. An unavailable
or expired cut is reported explicitly, and partial history retains completeness
and missing-interval metadata.

Analysis, comparisons, and exports consume captured sources and pins over these
read models. Their metrics and saved views do not override formal Run state;
current access checks and redaction still apply to retained query artifacts.

Recovery always starts from PostgreSQL: verify the event chain, load a valid
snapshot when available, replay later events, and reclaim expired database
work. Redis loss, process restart, and duplicate delivery are expected
conditions. If integrity or owner scope validation fails, execution stops
closed and emits operational evidence.

## Versioned long-running execution

Admission fixes an immutable definition pin in the accepted Run. The pin names
the planner, Activity handlers, context compiler and supported schemas; changing
the published head affects future admissions only. Workers publish expiring
capabilities and filter work before claiming it. Missing compatible workers
produce a derived version-unavailable diagnostic, without changing the Run's
lifecycle or retry count. Retirement checks include pending approvals and
unresolved external effects, including obligations on cancelled Runs.

Command recovery and ordinary physical dispatch share a verified Run loader.
It validates snapshot identity, serializer, definition pin and formal anchor,
then verifies and folds the event tail. A bad snapshot can be discarded; a bad
formal event chain cannot. Stored event hashes are verified before schema
upcasting. Snapshot state still has a loading cost even when the event tail is
small.

Agent and Ask context comes from accepted private inputs and formal results at
a fixed source boundary. Durable `context.prepare` builds a deterministic,
bounded manifest against every frozen model candidate. `context.compact` uses
independently admitted and settled summary calls, with persisted proposals and
receipts for recovery. Model and summary dispatch check the native wire payload
against that evidence, including provider fallback. Summaries do not become
system instructions, executable tool calls, original evidence or authority to
send requests.

Session checkpoints publish with compare-and-swap after their complete source
collection is available. Original evidence retains bounded indexes for exact
reads; current scope and source permissions are checked again on reads and
physical sends. Agent may request original spans through its read tool, while
Ask uses the kernel's original lookup without gaining execution tools. A
revoked or missing source makes dependent content unavailable. The version-2
Agent definition permits the configured number of tool rounds followed by one
tools-disabled final answer; that answer still has its own prepare and budget
admission.

Private object writes register durable ownership before uploading bytes, using
an independent bounded pool. Publication and collection share the scope append
lock. The collector keeps active work, approvals, unresolved effects, retained
Sessions including the recycle bin, parent/child dependencies, recordings, pins
and evaluation evidence. It keeps unverifiable dependency closures rather than
deleting them. Eligible collections receive an irreversible tombstone before
external deletion; bounded retries and later sweeps also remove late uploads.
The collector does not delete formal events. Retention defaults and the
development database rebuild requirement are documented in `api/README.md`.

## Governed agent capability (phase 3)

The Agent v3 definition (and v4, which adds the phase-4 `tool.preview` step, and
v5, which adds `safety.classify`)
plans with `decisions/agent_v3.py`. Runs pinned to v1 or v2 keep their released
sequential behaviour: no round batches, no tiering, no plan gate and no token
cap. Status markers below: **implemented** means available in the v3–v5
definitions; **pending SDK** means the
2026-07-28 MCP protocol surface, which waits for SDK support.

### Round batches (implemented)

A round is one `model.call` and everything it asks for. The planner submits the
whole round as one atomic `DeclareRoundBatch` command. The aggregate appends
`RoundBatchDeclared{round_index, call_order, batch_digest}` together with every
`ActivityRequested` and the round's `ApprovalBatchRequested` in one
transaction. The batch id is `uuid5(run_id, retry_generation, round_index)`.
The round scheduler (`round_scheduler.py`) releases calls under these rules:

- at most `policy.agent.parallel_tool_calls` calls (default 4, 1..8) are active
  at once, and a round holds at most `max_tool_calls_per_round` calls (default 16);
- calls in the same `concurrency_group` run serially, and every
  `workspace_write` tool has a serial group;
- an `external_write` or `interactive` call is a barrier: nothing declared after
  it is released until it is terminal, and terminal means its receipt has landed;
  an unknown outcome is not terminal.

Results go back to the model in `call_order`, not in completion order. A
declined call is filled with a `TOOL_DECLINED` placeholder that carries the
reviewer's feedback. The next context manifest records the
`round_batch_digest`. The same Run state always yields the same command set, so
two workers running the planner produce identical commands. Each call is still
its own Invocation with its own `ToolApprovalSubject` and phase-1
operation/receipt; parallelism changes scheduling only.

### Approval batches (implemented, waiting model A)

The gated calls of a round form one `ApprovalBatch` (`ApprovalBatchRequested`).
It is decided per Invocation through `DecideApprovalBatch` (1..16 items; a
subject-digest mismatch rejects the whole command) or one by one with
`DecideApproval` (v3 introduced `declined_with_feedback`; current v4 adds
phase-4 `revoked_approvers`), whose `decision` is `approved | rejected |
declined_with_feedback`. Under waiting model A the Run stays RUNNING while
ungated calls of the round run. It parks in `WAITING(approval)` only when
nothing else is active, through `WaitRun(approval)`, which requires a pending
approval. Any decision resumes it. A contract drift after approval fails only
the drifted call with `TOOL_CONTRACT_CHANGED`. Refreshing the intent requests a
new approval; the old one is never reused. Batch expiry
(`ApprovalBatchExpired`) follows the frozen `governance.on_expire` setting
(phase 4); expiry of an already decided batch is a no-op. An expiry or
escalation timer that fires while the approval cannot be decided (the Run waits
for something else, such as an unknown external outcome) is not consumed: it
records `ApprovalTimerDeferred` and is scheduled again with exponential backoff
(15 minutes, doubling, capped at 4 hours; the count rides on the command as
`deferrals`), so
`on_expire` and escalation still apply once the Run can decide it. The approvals inbox
can group by root Run (`group_by=root_run`), with the delegation brief and lineage.

### Activity-level retry (implemented)

A transient Activity failure is retried as a new attempt of the same logical
Activity, using `RetryActivity`, `ActivityAttemptScheduled`, a durable backoff
timer and `WAITING(activity_retry)`. `retry_generation` is not bumped, so
completed rounds are never re-run. `max_attempts` (default 3) is the total
number of attempts. Only `native_safe` tool calls, `model.call` provider faults
(5xx, timeouts, an open circuit) and transient `context.prepare` failures retry.
A v3 Activity failure never leads to `RunRetried`, which is reserved for
control-plane faults. A retried tool call that carries a subject digest must
carry one that was approved at least once, or that earlier ran without a gate;
a never-seen digest is refused. The v3 planner always sets the digest of a
tool call it retries. Known residual: the aggregate does not yet require a
digest on a `tool.call` retry, so a retry request without one is only checked
by Activity identity (which is fresh for every attempt).

### Streaming and reasoning (implemented)

Agent model calls stream `text_delta` progress events in order, sanitised, onto
the public progress stream, with a `stream_reset` on a mid-stream provider
reset. Candidates are never switched after the first chunk. The formal result
remains authoritative; when the delivered deltas disagree with it,
`opencitadel.model_call.stream_result_mismatch` is counted. Evaluation, Judge
and replay calls never stream. With thinking enabled (`thinking_mode` set to
`adaptive` or `budget` on the chat model), reasoning blocks are sent back only
within their own round and only to candidates that declare
`reasoning_passthrough`. They never enter summaries, checkpoints, request
snapshots or public projections. When Anthropic rejects a signature bound to a
rebuilt prefix, thinking blocks are stripped and the call is retried once
(`opencitadel.model_call.reasoning_dropped`).

The thinking mode never causes a provider error. The Anthropic adapter maps
the configured mode to a shape the model accepts, from a model-family table
(`app/domain/models/thinking_compat.py`): Fable, Mythos, Opus 4.7+, Sonnet 5+
and Haiku 5.5 take only adaptive thinking, so `budget` is sent as
`{"type": "adaptive"}` (the budget is dropped, `max_tokens` and the provider's
default effort stay as configured). Opus 4.6 and Sonnet 4.6 take both. Older
models (Haiku 4.5, Sonnet/Opus 4.5 and earlier, Claude 3.7) take only a
budget, so `adaptive` is sent with a default budget of `min(2048, max_tokens - 1)`
(or as configured when no budget of at least 1024 fits). Claude 3.x other than
3.7 has no extended thinking and gets none. Names whose version cannot be
parsed with confidence (`claude-opus-4.7` and gateway prefixes such as
`anthropic/` are understood) are sent as configured. If the provider still
answers with a thinking-shape 400 ("not supported" or a type-tag mismatch;
value errors such as budget bounds never count), the adapter resends once with
the other shape and remembers the refusal for the endpoint and model until the
process restarts; a remembered refusal overrides the table, so a wrong entry
recovers. A second refusal is final (no prompt-cache resend, no loop) and is
remembered too; thinking is turned off only after both shapes were refused. Each adjusted send is counted in
`opencitadel.model_call.thinking_adjusted` and logged once per process. The
model settings API returns `thinking_compatibility` (configured mode,
effective mode and budget, reason) and the settings page shows it as a warning
for Anthropic endpoints (computed from the saved model; hidden while an edit
changes a setting it depends on). The request actually sent is what the dispatch
records (native payload digest and request snapshot with `thinking`), so a
replay sends exactly the recorded shape: replay ignores the process's learned
refusals, follows the cassette when it recorded a fallback or a rejected
first attempt, and never teaches the live process.

### Delegation and child Runs (implemented)

`agent_delegate` (spec `agent.delegate`) is an interactive, approval-gated tool
executed by `child_run.start`. The child is admitted under the parent's exact
definition pin and frozen policy revision, with its own admission receipt. It
inherits the parent's requester, and its grant is narrowed to the delegation
allow-list (depth + 1). It sees only the brief and the explicit
`context_source_ids`. At delegation time each handle is resolved against the
delegating turn's manifest (otherwise `CONTEXT_SOURCE_NOT_IN_CLOSURE`; a
platform, plan, skill, reasoning, summary or ledger source is refused with
`DELEGATION_SOURCE_UNSUPPORTED`) and frozen into the child's trusted input: the
parent's source ref, the parent manifest's boundary and a bounded excerpt of
its original text (16 KiB shared by all sources, at most a quarter of
`read_bytes`). The child's context preparation adds each one as a protected
source named `delegated:<n>` (Run-independent), keeping the original kind;
tool, knowledge, memory and attachment text and the parent's model answers are
fenced as untrusted, and a cut excerpt says so. If the serialized child input
would exceed its bounded read, the excerpts are halved deterministically until
it fits (otherwise `DELEGATION_INPUT_TOO_LARGE`, nothing admitted). Source validation recomputes it from the child's input and
re-validates the recorded parent ref under the parent's boundary, so a revoked
or changed original fails the child too. `context_read_source` does not page a
delegated source. Its tool set is the intersection of the parent's tools and
the allow-list; kernel tools (`plan_*`, `context_read_source`, `tool_search`,
`skill_load`) are exempt from the allow-list. Limits come from
`policy.agent.delegation` (`max_depth` 1..2, `max_fanout`,
`default_budget_fraction`), and violations are refused with typed results
(`DELEGATION_DEPTH_EXCEEDED`, `DELEGATION_FANOUT_EXCEEDED`,
`DELEGATION_BUDGET_INVALID`). The `delegation_id` and the child Run id are
derived from the Invocation and the retry generation, so a re-poll never admits
a second child. The child's summary returns as the delegate call's tool result,
fenced as untrusted content. `DelegationStarted`, `DelegationCompleted` and
`DelegationFailed` record the lineage, and `execution_delegations` indexes it.

Cascade: when the parent is cancelled, the formal projector queues
`CancelRun(reason="parent_cancelled")` for every started or unknown child
through the outbox, revoking the child's grant first. A parent grant revocation
cascades the same way, and the kill switch is checked against the whole ancestor
chain. A child's unknown external effect stays a fact on the child; the parent
waits in `WAITING(effect)`.

Evaluation subjects. A replayed (recorded or `replay_full`) parent never admits
a child: its delegate call is served from the recording, whose `agent_delegate`
slot keeps the whole delegate result (fenced summary, artifact refs,
`child_run_id`). An isolated evaluation subject's catalog offers
`agent_delegate` under the live catalog's pin and depth rules (a child keeps it
only when its allow-list names it), with a contract bound to the environment
lease. Its send gate is the isolated one (kill switch, frozen contract and
environment authority; the admission transaction re-checks the lease under
lock), and it refuses any parent that is not an isolated evaluation subject, so
no path admits a non-isolated child. The child is bound in its admission
transaction: a budget binding with source type `delegation` in the
parent's namespace (same case, configuration, candidate proof, policy and
requester), a lineage row in the parent's work unit under the parent's root, an
environment binding on the parent's environment lease, and a prepared execution
lease that occupies no pool. Its environment binding narrows the parent's
isolated tools to the delegation allow-list, so its catalog and every send stay
in the environment. The child runs only inside its parent's held slot, so a
subject limit of 1 never deadlocks and is never exceeded: its transitions into
holding and every one of its activities require the parent's slot to be held,
and while the parent waits (for example on an approval for a parallel call)
the child's activities defer. Environment cleanup waits until every Run bound
to the lease, children included, is terminal. The child's sends reserve
against the parent's batch bucket once each, under their own logical model
rounds, and the result summary's `subject_usage` counts its sends once, with
the parent's (migration 0070). A refusal (no held parent slot, no environment, replayed parent) is a
typed tool result `DELEGATION_ADMISSION_REFUSED` with the reason code; a kernel
without the binder refuses with `DELEGATION_EVALUATION_BUDGET_UNAVAILABLE`.

### Token cap and usage, single source (implemented)

`RunUsageAccrued` is the only source of `RunState.usage_total`. It is appended
after `ActivityCompleted` of a `model.call` (the provider-reported total, or a
conservative estimate flagged `estimated`), of a `context.compact` summary
call, and of a `child_run.start` (the child's `usage_total`, including its
descendants). `ModelUsageRecorded` is metering only. The v3 planner fails the
Run with `RUN_TOKEN_CAP_EXCEEDED` before the next model call once
`policy.agent.run_token_cap` (default 2,000,000) is reached, so the overrun is
at most the round in flight. A child's cap is the parent's remaining tokens
times its budget fraction. Refused delegations release their fraction; unknown
ones keep it reserved. A child that hits its cap returns `BUDGET_EXHAUSTED` to
the parent. Token counts never enter public content. Judge calls are governed
by the evaluation budget and are not counted.

### RunPlan and `plan_required` (implemented)

`plan_write` and `plan_update` store content-addressed plan versions in
`execution_run_plans`. Each call builds on the `plan_base` the planner passes,
otherwise `PLAN_BASE_MISMATCH`. Between rounds the planner records each new
version with `RecordPlanVersion` / `PlanVersionProduced`, and `plan_head` names
the current one. The plan is a protected context source (`plan`, rendered right
after the platform text): compaction never rewrites it, and the model never
sees the plan id or digest. With `policy.agent.plan_required` and more than
`plan_threshold_rounds` rounds, rounds stay restricted to `plan_write` plus
read-only tools until a plan is recorded. A gated round that skips the plan
fails with `MODEL_PLAN_REQUIRED`. The plan tools are kernel tools: neither the
primary skill's allow-list nor a delegation's `tool_allowlist` removes them
(nor do the grant or the send-time skill check). As a safety net, a round whose
roster still has no `plan_write` is not restricted (the requirement could not
be met); this is logged and the round's public exposure block carries
`plan_gate: "unavailable"`. The Run view shows the plan timeline.

### Tool exposure tiers and `tool_search` (implemented)

Every tool has an `exposure_tier`. Platform tools have tiers in
`PLATFORM_EXPOSURE_TIERS`; MCP and A2A tools default to `deferred`. When the
number of deferred tools reaches `tool_search_threshold` (`>=`), or the
estimate of the whole catalog's schemas (bytes / 4) exceeds
`tool_schema_budget_tokens`, the round exposes
core tools plus `tool_search` (lexical search). A deferred tool found by search
is exposed from the next round on (`RecordToolExposure` /
`ToolExposureChanged`). Exposure never grants permission. Tiered rounds add a
compiler-rendered catalog of unexposed tools as a second system message, and
the manifest's `exposure_set` records the reason. Untiered digests are
unchanged. Calling an unexposed deferred tool returns a failed tool result
("call tool_search first") and the Run continues. Tiering applies only to
planners that record exposure (v3–v5); v1/v2 Runs keep the full catalog.
Approved Invocations do not drift because the whole-catalog fingerprint changes.

### `code_execute` and the callback bridge (implemented)

`code_execute` (core tier, v3–v5 only) runs a script in the sandbox. Each tool
the script calls goes back to the kernel through the per-execution callback
spool. The kernel re-checks every callback under the parent Invocation's frozen
scope and grant: credential scan, contract digest, authority, kill switch and
policy. Only tools in the grant that are both read-only and `native_safe` are
callable; others
return `TOOL_NOT_CALLABLE_FROM_CODE`. At most `code_tool_callbacks_max` callbacks
(default 50) are allowed. Each callback has a deadline, and revoking the grant
mid-script stops callbacks and kills the script's whole process group.
Callbacks are recorded as `sub_invocations` digests. Replay aligns them by
`(code_invocation_id, ordinal)` and makes zero real callbacks. Outcomes are
classified: a provable refusal before start is not applied, and anything else
after start is applied or unknown, never blindly re-run.

### MCP client value items (implemented on SDK 2025-11-25)

- **Elicitation.** A server's `elicitation/create` becomes a durable input
  request (`execution_mcp_input_requests`) and a public `ask` event that reuses
  the clarification card. It is never auto-answered. Only form mode is
  supported. Credential-like fields are screened after normalisation and
  declined (`MCP_INPUT_NOT_ALLOWED`). An invocation may make at most 3 requests.
  A timeout ends with `MCP_ELICITATION_TIMEOUT` and nothing is resent. Calls to
  an elicitation-capable server are serialised per owner scope (`MCP_SESSION_BUSY`
  at the deadline, never sent).
- **Tasks.** An experimental Task's id is journalled as a pending receipt as
  soon as it is known. The Activity polls with `deferred` and resumes from the
  journal after a lease loss, with a read-only authority gate before each
  resumed poll. `tasks/cancel` is sent only when the Run is terminal.
- **`_meta`.** `_meta.traceparent` carries the Run's deterministic trace
  identity. Nested `_meta` is stripped from results before they reach the model.
- **Negotiation.** The negotiated protocol version, a capabilities summary and
  an order-insensitive `tools_digest` go into `integration_mcp_negotiation`.
  `listChanged` marks the listing stale for the next catalog build.
- **Pending SDK.** The 2026-07-28 protocol surface (stateless mode,
  `server/discover`, MRTR, `Mcp-Method`, CIMD, `ttlMs`/`cacheScope`) waits for
  SDK support behind `McpInputRequestPort` / `McpTaskPort`.

### Skills: multiple bindings and `skill_load` (implemented)

A Session binds several skills (`sessions.skill_bindings`), one of them
primary. The primary's full text is in context, as before; the others appear
only as frozen metadata in a catalog. `skill_load` loads a listed skill. Its
text becomes a protected `skill:<n>` source, capped at 262,144 characters
(rendered text; the same cap applies to all loaded skills combined,
`SKILL_BUDGET_EXCEEDED`), and the tool result is only an acknowledgement.
Loading can only narrow the tool set. Kernel tools (`plan_*`,
`context_read_source`, `tool_search`, `skill_load`) are exempt from the
narrowing, as they are from the primary skill's allow-list. Loaded skills are re-checked by content digest, and unloaded
entries by their metadata. See [Skills](skills.md).

### Context sources and Run-independent handles

The model names every source by a Run-independent handle, never by an internal
id: `task`, `plan`, `retrieval:N`, `model:N`, `tool:R.P` (round R, position
P), `effects:N`, `history:N`, `attachment:N`, `skill:<n>` and `turn:N/...` for
an earlier turn of the conversation. `context_read_source` resolves
handles through the current manifest only. Identical inputs therefore produce
byte-identical requests across Runs and databases, which replay requires. The
compiler orders messages chronologically: platform text first (followed, when
present, by the deferred catalog and the protected plan and skill sources), then
history, the current task, and this Run's tool rounds, with one user message per
round of results. The current Run's effect ledger is
appended as notes, never edited. Prepare reads stay linear in the number of
rounds: 200 rounds read about 0.6 MB per prepare, against the 8 MiB
`prepare_bytes` cap.

### Phase-3 metrics

| Metric | Meaning |
| --- | --- |
| `opencitadel.model_call.stream_result_mismatch` / `execution_stream_result_mismatch_total` | streamed deltas disagreed with the formal result |
| `opencitadel.model_call.usage_estimated`, `opencitadel.context_compact.usage_estimated` | a call was charged an estimate (no provider usage) |
| `opencitadel.model_call.reasoning_dropped` | thinking blocks stripped after a signature rejection |
| `opencitadel.model_call.thinking_adjusted` | thinking sent in another shape than configured (`from`, `to`, `reason`, `source`) |
| `execution_round_parallelism` | tool calls requested per round |
| `opencitadel.round_batch.parallel_active`, `opencitadel.approval_batch.pending` | planned, not emitted yet. Use `execution_activity_rows{status}` and the projection's `pending_approval_count` |

## GenAI span derivation and deterministic identity

OpenTelemetry GenAI spans are derived observations, never authority. The
formal projector derives them while it consumes formal events (not inside
workers), so a killed or retried worker neither loses nor duplicates a span, and
a span exists for exactly the events that were committed. Export failure is
counted and never raised into the projector transaction. Export is described
in the [observability runbook](../operations/observability.md).

| Span | Source fact | Identity |
| --- | --- | --- |
| `invoke_agent {family}` | Run lifecycle (root or child) | `run` identity |
| `chat {model}` | each physical model call, a fallback attempt gets its own span | `dispatch` identity from the call identity (attempt and ordinal), not the Activity |
| `execute_tool {tool}` | each tool Invocation | `invocation` identity; `gen_ai.tool.call.id` is the invocation id |
| `compact` | each context compaction shard | `compaction` identity |
| `approval.wait` | approval wait interval | `approval` identity (batch id) |

Identity is deterministic: `trace_id` is a hash of the root Run id and each
`span_id` is a hash of the span kind and its kernel identity. The root Run is
resolved by following `parent_run_id` (at most 16 levels), so a child Run joins
its root's trace. A child `invoke_agent` is parented to the delegating
`execute_tool` span when a delegation record exists. Workers compute the same
IDs to write MCP `_meta.traceparent` and A2A trace headers before the projector
has seen the event, and the evaluation event derives the subject Run's span ID
the same way. The three internal kernel spans (`run.decision`, `activity.execute`,
`lane.run_once`) stay outside the GenAI tree and carry span links to the
matching GenAI span.

Attributes carry digests, counts, model and tool names, and reason codes only.
`OTEL_CAPTURE_CONTENT=redacted_preview` adds a redacted preview of at most 1 KB
to `execute_tool` spans. Resource attributes hold a workspace hash, never the
workspace id. `opencitadel.run.purpose` is inferred from the source entity type
(`production`, `evaluation_subject`, `evaluation_judge`). Policy attributes
(`opencitadel.approval.tier`, `opencitadel.policy.decision`) are copied only when
the formal payload carries them; they stay absent until the phase-4 policy plane
emits that fact. A rebuild of a projection does not re-export spans unless
`OTEL_REEXPORT_ON_REBUILD` or `--reexport-spans` is set.

The Run view adds `usage.tokens {input, output, cache_read, cache_write}`
(`null` means not reported, never zero), per-call stage latency (`queue_wait_ms`,
`ttft_ms`, `stream_ms`, `total_ms`) and `trace_id` plus an optional `trace_url`.
`queue_wait_ms` is `ActivityCallStarted - ActivityRequested` for the matching
attempt, and `null` when the attempt cannot be matched.

## Governed execution (phase 4)

The policy plane is enforced inside the Run/Activity protocol (serializer 12):

- **Run principal and delegated grant.** `CreateRun` writes, in the same
  transaction, the Run principal `agent:{run_id}` and a delegated grant bound to
  the requester (tools, knowledge-base versions and integrations the Run may
  use; default lifetime 30 days). A delegated child Run inherits the requester,
  gets depth + 1 and a grant that is a subset of its parent's. Every call is
  checked against the grant (out-of-grant tool, KB version or integration →
  deny, no send). Before a send the activity worker holds the grant row and
  the requester's user/team-membership rows (`FOR KEY SHARE`) on its own pool
  across preflight and send, so a concurrent revocation, team removal or
  deactivation either waits (bounded, then a typed 409) or wins and the call
  ends `TOOL_AUTHORIZATION_CHANGED` with nothing sent. A signed run-grant
  envelope (Alembic 0063) protects the grant rows under RLS.
- **New events (v1).** `PolicyEvaluated` (frozen tier and policy digests per
  Invocation), `ApprovalQuorumProgress` (T2 votes), `ApprovalEscalated`,
  `ApprovalExtended`, `PreviewProduced` (preview digest; body only in object
  storage), `GrantRevoked`. New commands: `EscalateApproval`, `RevokeGrant`.
  Upgraded with upcasters: `RequestApproval`/`ApprovalRequested` v3,
  `DeclareRoundBatch` v2, `ApprovalBatchRequested` v2, `DecideApproval` v4,
  `DecideApprovalBatch` v2, `ExpireApproval` v3. `RunState` adds
  `approval_activities`, `approval_quorum`, `previews` and `revoked_grants`.
  The full ledger is `api/app/domain/execution/EVOLUTION.md`.
- **Second line of defence.** The aggregate rejects a `tool.call` Activity
  whose frozen decision is `require_approval` without a matching approved
  subject, and a preview-bound approval whose digest no `PreviewProduced`
  recorded. A T3 call is still requested as an Activity carrying
  `policy_decision.outcome="deny"`; the handler backfills `POLICY_DENIED`
  without building a send.
- **Send-time checks** (none sends on failure): kill switch
  (`KILL_SWITCH`), grant and standing (`TOOL_AUTHORIZATION_CHANGED`), policy
  re-evaluation (`POLICY_DRIFT`), preview recompute (`TOOL_PREVIEW_CHANGED`:
  `ApprovalSuperseded`, re-preview and a new approval of the same invocation
  under the next preview cycle's identities; `TOOL_PREVIEW_UNSTABLE` after 3
  changes; an Activity whose effect journal entry was already prepared cannot
  hand its invocation over and fails the Run as before), credential scan (`CREDENTIAL_LEAK_BLOCKED`). A remediation whose effect may
  already be applied consults the effect journal before any send-time deny.
- **Approval audit outbox.** Decisions write their audit row in the decision
  transaction (`execution_approval_audit_outbox`); the kernel outbox pass
  delivers it to the audit chain with backoff and parks it after 10 attempts.
  `ApprovalSuperseded` is not an outbox row: it stays in the Run's event
  stream, and the re-approval's decision row carries `preview_changed: true`.
- **Agent v4 and v5.** Agent v4 is v3 plus the `tool.preview` handler; v5 is v4
  plus the read-only `safety.classify` handler (P4-07). Under a frozen
  `safety.injection_detector=external` the v5 context gate requests
  `safety.classify` after a ready `context.prepare` whose untrusted text is new
  (Activity key `context:safety:{text digest}`, so unchanged text reuses the
  settled result) and hands the result to `model.call`, which freezes the
  round's tool calls with it. New installs default to v5; existing heads stay
  on their pinned version (v1–v4 Runs never classify).

## Runtime ownership and shutdown

`app.composition.kernel` constructs one immutable `KernelRuntime`; it never
shares the API's resources. Its `TaskSupervisor` owns the execution loop,
heartbeat, scheduler, policy listener, sandbox pool, and maintenance loops. It
also owns four critical evaluation lanes: scheduling, reconciliation, scoring,
and cleanup.
Critical-task failure requests process shutdown, while an auxiliary listener
may restart under its declared bounded policy.

The health marker is written atomically by the owned heartbeat and removed in
its `finally` block. Readiness requires that marker, a ready Runtime Policy,
the execution schema, and the dedicated database role; liveness checks only
the process identity and marker freshness. On SIGTERM the supervisor first
revokes readiness, then cancels and waits for owned tasks within
`OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS`.

Every execution mutation follows the same transaction rule as the API:
repositories flush but never commit, application code calls `uow.commit()`,
and an uncommitted context exit rolls back. Outbox delivery and Redis wake-ups
are post-commit effects.

## Process and privilege boundaries

- API role: submit commands and read owner-scoped projections.
- Execution role: append events, claim Activities/timers/outbox, and update
  formal projections.
- Migration role: schema ownership and DDL only.
- PostgreSQL bootstrap role: provisions the narrower roles; applications do not
  own execution tables.

Row-level security is enabled and forced on every owner-scoped execution table.
The store rejects an append whose context differs from the existing stream
scope even when the caller has system authorization.

## Implementation anchors

- Runtime ownership: `api/app/composition/kernel.py`,
  `api/app/composition/kernel_runtime.py`.
- Formal authority and projections: `api/app/infrastructure/execution/postgres_event_store.py`,
  `api/app/infrastructure/execution/postgres_formal_projector.py`.
- Progress and observation journal: `api/app/infrastructure/execution/postgres_progress_sink.py`,
  `api/app/infrastructure/execution/postgres_view_observations.py`.
- Bounded views and cursors: `api/app/application/services/execution_view_service.py`,
  `api/app/application/execution/view_cursor.py`,
  `api/app/infrastructure/execution/postgres_execution_view.py`.
- Definition lifecycle and verified recovery:
  `api/app/infrastructure/execution/postgres_definition_store.py`,
  `api/app/infrastructure/execution/verified_run_loader.py`.
- Context preparation and checkpoints:
  `api/app/infrastructure/execution/context_preparation.py`,
  `api/app/infrastructure/execution/context_wire_payload.py`,
  `api/app/infrastructure/execution/postgres_context_checkpoint.py`.
- Private object retention:
  `api/app/infrastructure/execution/execution_object_lifecycle.py`,
  `api/app/infrastructure/execution/execution_object_roots.py`.
- Phase-3 agent capability: `api/app/application/execution/decisions/agent_v3.py`,
  `api/app/application/execution/round_scheduler.py`,
  `api/app/application/execution/tool_exposure.py`,
  `api/app/application/execution/activities/child_run.py`,
  `api/app/application/execution/delegation_cascade.py`,
  `api/app/application/execution/code_callbacks.py`,
  `api/app/application/execution/context_handles.py`,
  `api/app/domain/execution/run_plan.py`.
