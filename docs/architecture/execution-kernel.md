# Execution Kernel

[中文](execution-kernel.zh-CN.md)

The execution kernel is the only component that changes Run state. Every Run
family (`agent`, `ask`, `kb_ingest`, `automation`, `patrol`, `remediation`;
`api/app/domain/execution/family.py`) is the same event-sourced aggregate
(`RunAggregate`, `api/app/domain/execution/run.py`) driven by durable
commands, executed through lease-fenced Activities and read through
projections rebuilt from the event stream. The API process only enqueues
commands and reads projections (`api/app/application/execution/command_ingress.py`);
it never runs `decide()` or appends events.

Why this shape: a Run may live for hours, wait on humans, cross process
restarts and call external systems that cannot be retried blindly. Keeping one
deterministic state machine, a hash-chained event log and explicit
"outcome unknown" handling makes every step replayable, auditable and safe to
recover after a crash.

Related documents: [overview](overview.md), [agent capabilities](agent-capabilities.md)
(tools, skills, MCP, sandbox), [governance](governance.md) (policy tiers,
approvals, grants), [inference](inference.md) (model dispatch),
[execution analysis](execution-analysis.md) (read models),
[observability](../operations/observability.md).

## Process model

`api/execution-kernel.sh` runs `python -m app.execution_kernel_main`.
`open_kernel_runtime()` (`api/app/composition/kernel.py`) builds the complete
graph; `build_execution_kernel_runtime()` (`api/app/composition/kernel_runtime.py`)
wires the durable workers into `ExecutionKernelRuntime` (`api/app/execution_kernel.py`).

`ExecutionKernelProcess.run()` runs two planes concurrently:

| Plane | Work per pass | Source |
|-------|---------------|--------|
| Control plane | `projectors` -> `inbox` -> `decisions` -> `timers` -> `outbox`, each lane isolated (a failing lane logs and counts as zero work) and timed (`lane.run_once` span + per-lane histogram) | `execution_kernel_main.py` |
| Activity plane | `ActivityWorker.serve()`: up to `EXECUTION_ACTIVITY_MAX_CONCURRENCY` concurrent claims | `application/execution/activity_worker.py` |

When a control-plane pass does no work the process blocks on the Redis stream
`execution:wakeup` for `EXECUTION_IDLE_POLL_SECONDS`; if Redis is unavailable
it keeps polling PostgreSQL at the same cadence. Redis is a hint only;
PostgreSQL is the source of truth.

The same supervisor also runs critical maintenance loops
(`api/app/composition/kernel.py`): `execution-definition-capabilities`,
`scheduler` (leader tick, which also purges queues),
`evaluation-scheduler` / `-reconciler` / `-scoring` / `-cleanup`,
`execution-definitions`, `execution-export(-cleanup)`,
`comparison-artifact-diff`, `notification-delivery`, `patrol-recheck`,
`execution-recovery`, `execution-effects`, `artifact-provenance`,
`execution-usage`, `execution-object-retention`, `execution-view-cache`, and
(when no fixed `SANDBOX_ADDRESS` is set) `sandbox-pool` and
`sandbox-maintenance`. A critical task that keeps failing stops the process.
With Redis available it also runs the auxiliary `runtime-policy-hints`
listener, whose failure does not stop the process.

Startup asserts that every Run family has a planner and every planner's
declared Activity types have a handler (`validate_decision_registry`), and that
every published execution definition resolves to local code
(`definitions.validate_handlers`). Shutdown is a drain:
both planes stop claiming, in-flight handlers get
`0.8 x OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` before cancellation, and a handler
that ignores cancellation makes the process exit with status 70.

Health: the heartbeat lane rewrites `EXECUTION_KERNEL_HEALTH_FILE` (default
`/tmp/opencitadel-execution-kernel.health`) every 5 s and refreshes the
execution gauges. `python -m app.execution_kernel_health liveness` fails when
the marker is older than `EXECUTION_KERNEL_HEALTH_MAX_AGE_SECONDS` (30);
`readiness` additionally checks the runtime-policy marker, the database role,
that the execution schema is migrated and that `execution_events` is
append-only for that role. Metrics are served on `EXECUTION_KERNEL_METRICS_PORT` (9108):
bearer-protected with `METRICS_TOKEN`, loopback-only without it.

## Run lifecycle

![Run lifecycle](../assets/diagrams/kernel-run-lifecycle.png)

`RunStatus` is `new`, `queued`, `running`, `waiting`, `completed`, `failed`,
`cancelled`. `decide(state, command)` validates the transition and returns a
`Decision` (events, Activity requests, scheduled commands); `evolve(state, event)`
is the only way state changes. A `waiting` Run carries a `wait_reason`:
`approval`, `retry`, `activity_retry`, `external_outcome_unknown`,
`result_material_missing`, `contract_changed`, `authorization_changed` or
`tool_intent_refresh_failed`. Selected rules from `run.py`:

| Transition | Rule |
|------------|------|
| `CreateRun` -> `RunCreated` | only from `new`, lands in `queued`; payload carries family, definition pin + manifest, policy snapshot, `semantic_payload` (input reference and digest) |
| `StartRun` -> `RunStarted` | only from `queued` |
| `WaitRun` -> `RunWaiting` | only from `running`; `approval` requires a pending approval |
| `ApprovalRequested` | parks the Run in `waiting(approval)` only when no Activity is in flight |
| `ResumeRun` -> `RunResumed` | not allowed for `retry`, `external_outcome_unknown`, `result_material_missing` |
| `RefreshToolIntent` -> `ToolIntentRefreshRequested` + `RunResumed` | agent only, from `waiting(contract_changed / authorization_changed / tool_intent_refresh_failed)` for a definitely unsent intent |
| `FailRun` -> `RunFailed` | from `running` or `waiting` when not retryable |
| `FailRun(retryable)` -> `RunAttemptFailed` | `waiting(retry)` plus a durable `RetryRun` timer after `min(5 s x 2^retry_generation, 300 s)`; refused while external effects are unknown |
| `RetryRun` -> `RunRetried` | only from `waiting(retry)` with no active Activity; back to `queued`, `retry_generation + 1`, rounds and attempts reset |
| `RetryActivity` -> `ActivityAttemptScheduled` | `waiting(activity_retry)` plus a `ResumeRun` timer; the generation is kept |
| `CompleteRun` -> `RunCompleted` | only from `running` with no active Activity |
| `CancelRun` -> `RunCancelled` | from any non-terminal created state (repeat on a cancelled Run is a no-op); also cancels active Activities |

On a terminal Run only the matching terminal command, late `ExpireApproval` /
`EscalateApproval` and `RevokeGrant` are absorbed as no-ops; `RecordModelUsage`
and `RecordArtifactVersionProduced` are still accepted. An effect operation in
integrity conflict blocks every progress command (start, resume, retry,
complete, new Activities or approvals).

Terminal events mark the Run's open `execution_activity_tasks` rows `cancelled`
(`RUN_CANCELLED` / `RUN_FAILED` / `RUN_COMPLETED`) and cancel matching timers in
the same transaction.

## Commands and ingress

A `CommandEnvelope` (`api/app/domain/execution/commands.py`) is addressed to one
stream (`stream_type`, `stream_id`) and carries `command_id`, schema version,
optional `expected_stream_version`, owner scope (`owner_user_id` xor
`team_id`), `correlation_id`, `causation_id`, `issued_at`, the payload and, for
worker outcomes, an `ActivityLeaseProof` (`activity_id`, request and claim
generation, `worker_id`).

Run commands (`_COMMAND_PAYLOADS` plus `EFFECT_COMMAND_MODELS`):
`CreateRun`, `StartRun`, `WaitRun`, `ResumeRun`, `RetryRun`, `CompleteRun`,
`FailRun`, `CancelRun`, `RequestActivity`, `MarkActivityCallStarted`,
`CompleteActivity`, `FailActivity`, `MarkActivityOutcomeUnknown`,
`RequestApproval`, `DecideApproval`, `ExpireApproval`, `EscalateApproval`,
`DeclareRoundBatch`, `DecideApprovalBatch`, `RetryActivity`,
`RecordToolExposure`, `RecordPlanVersion`, `RevokeGrant`, `RefreshToolIntent`,
`RecordModelUsage`, `RecordArtifactVersionProduced`, `PrepareEffectOperation`,
`StartEffectDispatch`, `RecordEffectObservation`, `ResolveActivityOutcome`,
`SupplyActivityResult`, `AbandonEffectResolution`.

Run events (`_EVENT_SPECS` plus `EFFECT_EVENT_TYPES`):

- Run: `RunCreated`, `RunStarted`, `RunWaiting`, `RunResumed`,
  `RunAttemptFailed`, `RunRetried`, `RunCompleted`, `RunFailed`, `RunCancelled`.
- Activity: `ActivityRequested`, `ActivityCallStarted`, `ActivityCompleted`,
  `ActivityFailed`, `ActivityOutcomeUnknown`, `ActivityCancelled`,
  `ActivityAttemptScheduled`.
- Approval: `ApprovalRequested`, `ApprovalDecided`, `ApprovalExpired`,
  `ApprovalBatchRequested`, `ApprovalBatchExpired`, `ApprovalSuperseded`,
  `ApprovalQuorumProgress`, `ApprovalEscalated`, `ApprovalExtended`,
  `ApprovalTimerDeferred`, `PolicyEvaluated`, `PreviewProduced`.
- Rounds, tools and plans: `RoundBatchDeclared`, `ToolIntentRefreshRequested`,
  `ToolExposureChanged`, `PlanVersionProduced`, `GrantRevoked`.
- Delegation: `DelegationStarted`, `DelegationCompleted`, `DelegationFailed`.
- Usage and artifacts: `ModelUsageRecorded`, `RunUsageAccrued`,
  `ArtifactVersionProduced`.
- Effects: `EffectOperationPrepared`, `EffectDispatchStarted`,
  `EffectReceiptRecorded`, `EffectOutcomeObserved`,
  `EffectManualResolutionAccepted`, `EffectResultAttached`,
  `EffectResolutionAbandoned`, `EffectIntegrityConflict`.

Every command, wherever it comes from, passes through
`execution_command_inbox`:

- The API writes it through `CommandIngress.submit()`; timers and delegation
  cascades insert rows; kernel workers call the orchestrator in-process
  (`RunService.submit`), which still claims the inbox row first
  (`handle_in_session`). The row is the idempotency record: a repeated
  `command_id` returns the stored result, a different payload under the same id
  is an envelope conflict.
- `CreateRun` with a positive `EXECUTION_MAX_ACTIVE_RUNS_PER_SCOPE` (default
  200) takes a per-scope advisory lock, counts reserved root Runs including
  pending `CreateRun` rows, and raises `AdmissionLimitExceededError` (HTTP 429,
  `errors.quota.maxConcurrentTasks`). Parent and child Runs share the capacity.
- A row claimed more than `EXECUTION_INBOX_MAX_CLAIM_ATTEMPTS` (10) times is
  parked as `dead_lettered` with rejection code `COMMAND_DEAD_LETTERED`.

Rejections are results, not exceptions: `INVALID_TRANSITION`,
`UNKNOWN_COMMAND`, `INVALID_COMMAND_SCHEMA`, `EXPECTED_VERSION_CONFLICT`,
`CONCURRENCY_CONFLICT`, `PAYLOAD_TOO_LARGE` (`api/app/domain/execution/errors.py`).
A command that finds another worker holding its claim, or evaluation capacity
exhausted, is `deferred` and retried later.

## Command -> event -> activity -> projection

![Command pipeline](../assets/diagrams/kernel-command-pipeline.png)

`SqlAlchemyExecutionOrchestrator._process()`
(`api/app/infrastructure/execution/sqlalchemy_orchestrator.py`) handles one
command in one PostgreSQL transaction:

1. Upcast the payload to the latest registered schema version.
2. For worker and effect commands, take the scope advisory lock and verify the
   lease fence (`postgres_activity_fence.py`) before loading state.
3. Load verified state (`VerifiedAggregateLoader`): latest snapshot, anchor
   event hash check, tail replay with hash verification.
4. `RunAggregate.decide()`; map domain errors to rejection codes.
5. Append events (optimistic `expected_version`; up to 3 attempts with
   10/30 ms backoff on conflict).
6. In the same transaction: bind content events, project effect events, settle
   the operational Activity row (status, `decision_payload` off the event
   stream), insert one `execution_outbox` row per event, insert new
   `execution_activity_tasks` and `execution_scheduled_commands`, cancel timers
   whose cancellation events appeared, and save a snapshot every 50 stream
   versions or on a terminal event.

External work is only ever caused by a persisted event: a `Decision` with
Activity requests or timers but no events raises.

## Event store and snapshots

`PostgresEventStore` (`api/app/infrastructure/execution/postgres_event_store.py`):

- `execution_events` is append-only. Each event stores `prev_hash` and
  `event_hash` per stream; reads verify the chain and record
  `event_hash_mismatch` on failure.
- An append holds a per-owner-scope advisory lock for the whole transaction, so
  the global `position` is gapless in commit order within a scope and the scope
  projector can never skip a not-yet-visible position. Different scopes append
  in parallel.
- `execution_stream_owners` pins each stream to one owner scope; a mismatch
  raises `StreamOwnerScopeMismatchError`.
- Event payloads are limited to 64 KiB (`PAYLOAD_TOO_LARGE`). Large inputs,
  results and decision payloads live in object storage or on the Activity row
  and are bound by digest.
- Events have a public and an internal half; only the public half reaches
  public projections.
- `execution_snapshots` are disposable (`PostgresSnapshotStore`); a snapshot
  whose serializer version (currently 12) or anchor hash does not match is
  ignored and the stream is replayed.

Schema evolution follows `api/app/domain/execution/EVOLUTION.md`: a persisted
version is never re-registered with a different shape, every field change adds
a version plus an upcaster, and `test_schema_guards.py` pins the field sets.

## Decisions

`DecisionWorker` (`api/app/application/execution/decision_worker.py`) loads Runs
whose `execution_run_projection.decision_due_at` has passed
(`PostgresRunDecisionSource`), hydrates digest-verified decision payloads of
settled Activities, and calls `next_command()`
(`api/app/application/execution/decisions/__init__.py`). With a definition pin
the pinned planner is used; the legacy `DECISION_PLANNERS` table only serves
unpinned Runs when no definition registry is configured. The resulting command
is submitted through `RunService`. A planner exception is retried after 5 s and
10 s; the third failure parks the Run in `execution_poisoned_runs` (no further
decisions) and notifies its owners (`execution_blocked`). A projection row that
cannot be decoded is quarantined there too instead of failing the batch. `RequestApproval` and
`DeclareRoundBatch` get the live Operations Policy approval TTL injected, and
the TTL is part of the command id.

`lifecycle_command()` (`decisions/base.py`) handles common states: `queued`
submits `StartRun`; `waiting` is idle (timers or human commands resume it);
terminal Runs are idle.

Planners per family: Agent `agent.v1`/`agent.v2` (`decisions/agent.py`) and
`agent.v3`-`agent.v5` (`decisions/agent_v3.py`); Ask (`decisions/ask.py`);
`kb_ingest`, `automation`, `patrol`, `remediation` use declarative
`WorkflowPlan`s through `next_plan_command()`. Contextual definitions put a
`context.prepare` -> `context.compact` -> `context.prepare`
(-> `safety.classify`) gate before every model round (`decisions/context.py`).

### Parallel tool calls and approval sets

From `agent.v3` a model round's tool calls are declared together with
`DeclareRoundBatch` -> `RoundBatchDeclared` (round index, call order, batch
digest). `round_scheduler.dispatchable()` decides which calls start:

- at most `parallel_tool_calls` (Agent policy, default 4, max 8) in flight;
  `max_tool_calls_per_round` caps a round (16);
- `filesystem`, `shell`, `browser` and `plan` concurrency groups run serially;
- an `external_write` or `interactive` call is a barrier: it starts alone, only
  after everything declared before it is terminal;
- an approval-gated call waits for its approval.

Approval-gated calls of a round become one approval batch
(`ApprovalBatchRequested`, deterministic `batch_id`). Reviewers decide items one
by one (`DecideApproval`) or together (`DecideApprovalBatch`); a T2 call needs
the frozen `governance.quorum` distinct approvals. Expiry follows the frozen
`governance.on_expire`; timers deferred while the approval cannot be decided
re-arm after 15 min, doubling up to 4 h. Before approval, `agent.v4`+ runs a
read-only `tool.preview`; the approved subject binds the preview digest, and a
changed preview at send time supersedes the approval (`ApprovalSuperseded`).
Endpoints and reviewer rules are in [governance](governance.md).

## Activities

An Activity is one unit of external work requested by an event and executed by
a registered handler (`api/app/application/execution/activity_types.py`):

| Type | Handler | Used by |
|------|---------|---------|
| `model.call` | `activities/model_call.py` | agent, ask |
| `retrieval.search` | `activities/retrieval.py` | agent, ask |
| `context.prepare`, `context.compact` | `activities/context_prepare.py`, `activities/context_compact.py` | contextual agent/ask definitions |
| `safety.classify` | `activities/safety_classify.py` | `agent.v5` |
| `tool.call` | `activities/tool_call.py` | agent |
| `tool.preview` | `activities/tool_preview.py` | `agent.v4`+ |
| `tool.intent_refresh` | `activities/tool_intent_refresh.py` | agent |
| `child_run.start` | `activities/child_run.py` | agent (`agent_delegate`), automation |
| `knowledge.build` | `activities/resource_build.py` | kb_ingest |
| `patrol.execute`, `patrol.validate` | `activities/patrol.py` | patrol |
| `remediation.execute` | `activities/remediation.py` | remediation |

### Lease, fences and heartbeats

`ActivityWorker` claims rows from `execution_activity_tasks` through
`PostgresActivityStore`, using a dedicated connection pool
(`execution_activity_max_concurrency + 1` connections) so claims and heartbeats
never queue behind handler transactions.

- Claim TTL is 30 s; the worker renews every 10 s (`claim_ttl / 3`), each
  renewal bounded by `claim_ttl / 6`. A rejected or late heartbeat loses the
  lease locally; a late response cannot resurrect it.
- Before the handler runs the worker resolves the exact handler version from
  the Run's definition pin (a mismatch with the row's `definition_digest` /
  `handler_version` is a `DefinitionIntegrityError`; missing local code defers
  the claim), marks the call started (`mark_call_started` +
  `MarkActivityCallStarted`), and only then starts the handler.
- Every outcome carries the `ActivityLeaseProof`. The orchestrator checks it
  against the locked task row in the settling transaction
  (`authorize_activity_command`, `ensure_activity_lease_current`), so a worker
  that lost its lease cannot settle.
- Public data and result summaries are credential-redacted before submission
  (`credential_redactions_total`).

### Timeouts, retries and unknown outcomes

- `ActivityRequested` schedules a timer that delivers
  `FailActivity(ACTIVITY_TIMEOUT)` at `timeout_at`. The worker also stops the
  handler at that deadline. For a started, non-idempotent Activity
  `PostgresActivityTimeoutGuard` rejects the timeout and requests the
  unknown-outcome protocol instead.
- A handler that raises an infrastructure error (`SQLAlchemyError`, `OSError`,
  `TimeoutError`) and is idempotent or recovery-safe is deferred with backoff
  `min(5 s x claim_generation, 60 s)`; other exceptions settle
  `ACTIVITY_HANDLER_ERROR`, or `NON_IDEMPOTENT_OUTCOME_UNKNOWN` for a
  non-idempotent handler. A row claimed more than
  `EXECUTION_ACTIVITY_MAX_CLAIM_ATTEMPTS` (5) times before its call started is
  `dead_lettered`, and the same transaction writes
  `FailActivity(ACTIVITY_DEAD_LETTERED)` into the inbox so the Run converges on
  the next pass (the timeout timer remains the backstop). A row whose call
  already started is never dead-lettered by count.
- A claim recovered after `call_started` on a non-idempotent handler is settled
  `ActivityOutcomeUnknown`, never re-executed.
- Activity-level retry (`RetryActivity`) re-runs one logical Activity under a
  new attempt identity for `MODEL_PROVIDER_UNAVAILABLE`, `MODEL_CALL_TIMEOUT`,
  `ACTIVITY_TIMEOUT`, `ACTIVITY_DEFERRED_LIMIT`,
  `CONTEXT_PREPARATION_TRANSIENT`, with backoff `min(5 s x 2^attempt, 300 s)`
  and the Agent policy's `max_attempts` (default 3). A `tool.call` retries
  only when its frozen call contract is recovery-safe; other failures fail the
  Run without a Run-level retry.

## Outbox, inbox worker and timers

- `InboxWorker` delivers pending inbox rows to the orchestrator.
- `TimerDispatcher` claims due `execution_scheduled_commands` rows (30 s claim
  TTL) and writes their command envelopes into the inbox. Timers are
  deterministic (`uuid5` ids) and cancelled by listed event types (and
  optionally an Activity id).
- `OutboxDispatcher` claims `execution_outbox` rows and delivers by
  destination: `execution.events` (Redis wake-up hint), `approval.notice`
  (in-app reviewer notices), `approval.escalation` (in-app plus the SSRF-safe
  escalation webhook, one 10 s attempt), `run.delegation_cascade` (child
  cancellation / grant revocation). Approval decisions also write
  `execution_approval_audit_outbox` rows that are delivered once into the
  signed audit chain.

## Admission, grants and budgets

`RunAdmissionService.admit()` (`api/app/application/execution/admission.py`) is
the single entry for creating any Run, inside one admission transaction:

1. Run id from the idempotency key (`uuid5`) or random; command id likewise.
2. Resolve the definition: the current head for the family, or the parent's
   exact pin for a delegated child.
3. Freeze the policy snapshot: `derive_run_policy_snapshot()` from the active
   Execution Policy (fresh head required), or the parent's exact revision for a
   delegated child.
4. Build the private input: strip kernel-only keys, drop `skill_bindings`
   unless the pinned planner loads skills, resolve context resources and freeze
   conversation collections for contextual definitions, attach the usage
   marker (`production`, `evaluation_subject`, `evaluation_judge`) and
   configuration id.
5. Store the input object (`put_input`) and bind it by digest.
6. Issue the Run principal and delegated grant (`run_grants.issue_run_grant`):
   tools and integrations from the requester's primary Skill (or `*`),
   knowledge-base versions, budget from the frozen policy. Delegated children
   get depth `parent + 1` and a grant narrowed to the parent's.
7. Submit `CreateRun` v3 (with the admission cap).

Physical model concurrency is a separate budget: `PHYSICAL_GLOBAL_CONCURRENCY`,
`PHYSICAL_USER_CONCURRENCY`, `PHYSICAL_PROVIDER_CONCURRENCY` (null = no cap,
occupancy still counted) and `PHYSICAL_BUDGET_POLICY_REVISION`
(`api/app/composition/physical_budget.py`). The kernel bootstraps the policy;
the API only verifies it. Model sends reserve and settle occupancy in the
caller's transaction (`infrastructure/execution/budget_dispatch.py`,
`ordinary_budget_dispatch.py`; direct non-Run requests use
`direct_physical_dispatch.py`). Details: [inference](inference.md).

Run token cap (`api/app/domain/execution/run_budget.py`): `RunUsageAccrued` is
the only source of `usage_total`. The v3 planner stops requesting model calls
once usage exceeds the effective cap (`run_token_cap`, default 2,000,000, or a
delegated child's frozen cap), so it overruns by at most one round. A model
call with no provider usage is charged a conservative estimate.

## External effects

An external side effect (an MCP write, a remediation) is journaled inside the
Run stream, not as a separate lifecycle (`api/app/domain/execution/effect.py`,
`api/app/application/execution/effect_service.py`):

1. `PrepareEffectOperation` records an `EffectOperationSpec` (operation and
   invocation ids, provider identity and registered locator, contract,
   arguments and target digests, idempotency key, capability, deadlines).
2. `StartEffectDispatch` binds the send to the current lease proof.
3. The send's observation is recorded (`RecordEffectObservation`):
   `applied`, `not_applied`, `pending` (an MCP Task still running) or
   `unknown`.

Effect states: `prepared`, `sending`, `pending`, `unknown`, `applied`,
`not_applied`. Capabilities (`native_safe`, `dedupe_resolve`, `dedupe_only`,
`resolve_only`, `manual_only`) decide what recovery may do. While an outcome is
unknown the Run waits in `external_outcome_unknown` (or
`result_material_missing` when applied but the result is missing) and cannot
retry the Run. A retried Activity first reads its journal (`recover`) and never
sends twice.

`EffectReconciler` (`effect_reconciler.py`, maintenance loop `execution-effects`)
processes `execution_effect_requests`: provider queries, evidence-backed manual
resolutions (`ResolveActivityOutcome`, `SupplyActivityResult`) and
`AbandonEffectResolution`. Requests re-check the actor's authority before
reading evidence. When no unresolved operation remains the Run resumes. API:
`GET /api/execution-runs/{run_id}/effects`,
`GET .../effects/{operation_id}`, `POST .../effects/{operation_id}/queries`,
`.../resolutions`, `.../abandon`, `GET .../effects/{operation_id}/requests/{request_id}`.

## Run plans

`plan_write` / `plan_update` produce content-addressed `RunPlan` versions
(`api/app/domain/execution/run_plan.py`; up to 64 items, statuses `pending`,
`in_progress`, `done`, `blocked`, `skipped`). The tool stores the version in
`execution_run_plans` (keyed by digest, immutable) before returning; the
planner then records `RecordPlanVersion` -> `PlanVersionProduced`, which sets
`RunState.plan_head`. With `plan_required` (Agent policy) and more than
`plan_threshold_rounds` (6) allowed rounds, a round taken while no plan is
recorded exposes only `plan_write` and read-only tools (the gate turns itself
off, with a public note, if `plan_write` is not in the roster).
`GET /api/execution-runs/{run_id}/plan` reads the current plan.

## Delegation

`agent_delegate` (policy `DELEGATION_INTERACTIVE`, Activity `child_run.start`)
starts a child Agent Run (`activities/child_run.py`):

- The child is admitted with the parent's exact definition pin and policy
  snapshot, the parent's requester, depth `parent + 1` (bounded by
  `delegation.max_depth`, default 1, max 2) and a grant narrowed to the
  parent's. `max_fanout` (default 4, max 16) bounds the parent's active
  children, checked when the child is admitted.
- The child sees only the brief, explicit context source handles and the
  parent's binding subset; its result returns as the delegate call's tool
  result.
- Budget: the child's token cap is `budget_fraction` (default
  `default_budget_fraction` 0.25) of the parent's remaining tokens; the
  fractions a Run commits sum to at most 1 (`DELEGATION_BUDGET_INVALID`).
  The child's `usage_total` is charged to the parent.
- Facts: `DelegationStarted`, `DelegationCompleted`, `DelegationFailed`;
  projected into `execution_delegations`
  (`GET /api/execution-runs/{run_id}/delegations`).
- Cascade (`delegation_cascade.py`): a cancelled parent cancels every child
  whose delegation is `started` or `unknown` (`CancelRun(parent_cancelled)`)
  after revoking its grant; a revoked parent grant revokes the children's
  grants. The projector writes cascade rows to the outbox in its transaction;
  the dispatcher delivers them at least once with deterministic command ids.

Automation Runs use the same Activity to start a linked child Run described by
their input.

## Streaming

Progress is display-only telemetry and never enters the event stream
(`api/app/application/execution/progress.py`). Handlers call
`context.report_progress`; `PostgresActivityProgressSink` writes sanitized rows
to `execution_public_events` with deterministic ids. Kinds: `step`, `message`,
`text_delta`, `stream_reset`, `tool_calls_started`.

`model.call` always streams. Text is published in `text_delta` slices of at
most 4,096 characters with a per-Activity `seq`; tool-call deltas are never
published. A transport retry after the first chunk emits `stream_reset` and
restarts `seq` at 0. Reasoning text is published (phase `reasoning_summary`)
only when the Agent policy enables `stream_reasoning_summary`. The formal
result is the settled `CompleteActivity`; if delivered deltas diverge from it,
the result wins and `opencitadel.model_call.stream_result_mismatch` counts it.
A stream is bounded at 1 MiB.

## Context compiler, compaction and checkpoints

For contextual definitions (`context.prepare` in the manifest), the model input
is compiled deterministically (`api/app/application/execution/context_compiler.py`)
under the definition's attested `ContextPolicy`
(`api/app/domain/runtime_policy/context.py`: `max_input_tokens` 32,768,
`main_output_tokens` 4,096, `summary_output_tokens` 1,024, `selected_sources`
128, `recent_units` 4, `read_bytes` 64 KiB, `prepare_bytes` 8 MiB,
`compactions_per_round` 2 (4 for v2+ agent/ask), `compactions_per_run` 128).

- Order is append-only across rounds: platform instructions (and the deferred
  tool catalog), the Run plan and loaded skills, earlier conversation, task
  evidence, the current task, then this Run's rounds. Only kernel-held texts at
  the top (plan, catalog, loaded skills) may change in place, which keeps
  provider prefix caches stable.
- Untrusted originals (tool and child results, retrieval, memory,
  attachments) are fenced; a summary drawing on any of them is fenced as well.
- When the selection does not fit, `context.compact` summarizes chunks;
  summaries carry their exact original closure. The model can page originals
  back with `context_read_source` using Run-independent handles.
- Completed summaries are published as context checkpoints
  (`execution_context_checkpoints`, `execution_context_checkpoint_heads`) only
  from formal compact completions; a stale writer cannot replace a head.

## Projections and public events

`PostgresFormalProjector` derives every formal read model solely from
`execution_events`, per owner scope, behind `execution_projector_checkpoints`
and `execution_scope_head`: `execution_run_projection` (status, decision due
time), `execution_activity_projection`, `execution_approval_projection`,
`execution_resource_build_projection`, `execution_public_events`,
`execution_tool_exposure`, `execution_delegations`. It also writes the
approval-notice, escalation and cascade outbox rows and exports GenAI spans
when OpenTelemetry is enabled.

A scope whose projection fails 3 times in a row is quarantined in
`execution_poisoned_scopes`; the pass continues with other scopes.

Public events are read with HMAC-signed opaque cursors
(`PublicEventCursor`; `PUBLIC_CURSOR_SECRET`, falling back to a value derived
from `API_KEY_SECRET`):

- `GET /api/execution-runs/{run_id}/events?after=<cursor>`
- `GET /api/execution-runs/{run_id}/events/stream` (SSE; resume with
  `Last-Event-ID` or `after`; event name `execution`; a `refresh` event with a
  code ends the stream when the view expired, is rebuilding or access was
  revoked).

The richer execution view (`/api/execution-runs`, `/view`, `/steps`,
`/timeline`, `/tools`, content and citation reads) is described in
[execution analysis](execution-analysis.md).

## Recovery

- Administrators request a scope rebuild with `POST /api/admin/execution/recover`
  (`scope_key` `user:<id>` or `team:<id>`, reason; audited) and read state with
  `GET /api/admin/execution/projection-status`.
- `PostgresRecoveryWorker` (loop `execution-recovery`) runs
  `rebuild_verified_scope()`: mark the scope rebuilding, rebuild projections
  from events, verify decision inputs (`recover_scope`), clear the mark, and
  audit the result. While a scope is rebuilding, Activity claims for it are
  deferred (`RunContextUnavailableError`) instead of failing.
- Operators can rebuild one scope offline with the kernel's database
  credentials: `python -m app.rebuild_execution_projection --scope user:<id>`
  (or `team:<id>`; `--reexport-spans` re-sends GenAI spans).
- Poisoned Runs and scopes stay excluded until recovered.

## Retention and garbage collection

| What | Setting (default) | Mechanism |
|------|-------------------|-----------|
| settled inbox rows | `EXECUTION_INBOX_RETENTION_DAYS` (7) | scheduler leader tick, `ExecutionQueueRetentionService` |
| dead-lettered inbox rows | `EXECUTION_INBOX_DEAD_LETTER_RETENTION_DAYS` (30) | same |
| outbox rows | `EXECUTION_OUTBOX_RETENTION_DAYS` (7) | same |
| timers | `EXECUTION_TIMER_RETENTION_DAYS` (30) | same |
| terminal Activity rows | `EXECUTION_ACTIVITY_RETENTION_DAYS` (30), only after the Run is terminal | same |
| batch size | `EXECUTION_QUEUE_PURGE_BATCH_SIZE` (500) | 0 days disables a queue's purge |
| private objects (`execution/inputs`, `results`, `context_documents`, `context_sources`) | `EXECUTION_OBJECT_RETENTION_DAYS` (30), `EXECUTION_OBJECT_ORPHAN_HOURS` (24), `EXECUTION_OBJECT_GC_BATCH_SIZE` (100) | `ExecutionObjectGC`; retained sessions, pins and unresolved effects override age |

Events are never deleted by these jobs. Execution view caches are cleaned by
the `execution-view-cache` loop.

## Execution definitions

A `DefinitionManifest` (`api/app/domain/execution/definition.py`) is the
code-owned meaning of a Run: family, `definition_version`, planner and context
compiler versions, context protocol version, the exact handler versions it may
request, supported command/event schema ranges, the build artifact digest and,
for contextual definitions, an attested `ContextPolicy`. Its digest becomes the
Run's `DefinitionPin`, frozen in `RunCreated`; every `RequestActivity` carries
the definition digest and handler version.

Code definitions (`api/app/composition/execution_definitions.py`):

| Family | Versions |
|--------|----------|
| agent | v1 (legacy rounds), v2 (+ `context.prepare`/`context.compact`), v3 (round batches, delegation, `context.v3`), v4 (+ `tool.preview`), v5 (+ `safety.classify`) |
| ask | v1, v2 (contextual), v3 (`context.v3`) |
| kb_ingest, automation, patrol, remediation | v1 |

Migration is by pinning, not rewriting: a running Run keeps its exact pin until
it ends; only new admissions take the family head. Initial heads are the
highest local version; existing heads are never moved by a deploy. Each kernel
publishes its capabilities (`execution_worker_capabilities`) and the decision,
inbox and Activity sources only offer work whose definition, schemas and
handlers the local process supports; anything else waits
(`DefinitionUnavailable`) rather than failing. Administrators move heads or
retire versions through requests processed by the `execution-definitions`
loop (admin only, audited in `execution_definition_changes`):

- `GET /api/admin/execution-definitions`, `GET /api/admin/execution-workers`
- `POST /api/admin/execution-definitions/{family}/head`
- `POST /api/admin/execution-definitions/{family}/{version}/retire`
- `GET /api/admin/execution-definition-requests/{request_id}`
- `GET /api/execution-runs/{run_id}/definition-availability`

## Key tables

| Table | Role |
|-------|------|
| `execution_events` | append-only hash-chained events |
| `execution_stream_owners` | stream -> owner scope |
| `execution_snapshots` | disposable replay snapshots |
| `execution_command_inbox` | command idempotency, admission reservation, dead letters |
| `execution_outbox` | per-event and destination deliveries |
| `execution_scheduled_commands` | durable timers |
| `execution_activity_tasks` | Activity requests, leases, `decision_payload` |
| `execution_run_projection`, `execution_activity_projection`, `execution_approval_projection`, `execution_resource_build_projection` | formal projections |
| `execution_public_events` | sanitized public feed (formal events + progress) |
| `execution_projector_checkpoints`, `execution_scope_head` | projector positions |
| `execution_poisoned_runs`, `execution_poisoned_scopes`, `execution_recovery_requests` | quarantine and recovery |
| `execution_approval_audit_outbox` | approval decisions to the signed audit chain |
| `execution_run_principals`, `execution_delegated_grants` | Run identity and grant |
| `execution_delegations`, `execution_run_plans`, `execution_tool_exposure` | delegation, plan and exposure records |
| `execution_mcp_input_requests` | MCP elicitation requests |
| `execution_effect_operations`, `execution_effect_receipts`, `execution_effect_requests` | effect journal and reconciliation |
| `execution_context_cuts`, `execution_context_checkpoints`, `execution_context_checkpoint_heads`, `execution_context_summary_proposals` | context source cuts and checkpoints |
| `execution_objects`, `execution_object_runs` | private object intents and GC fences |
| `execution_definitions`, `execution_definition_heads`, `execution_worker_capabilities`, `execution_definition_requests`, `execution_definition_changes`, `execution_definition_admissions` | execution definitions |

Tables are created by `api/alembic/versions/` and protected by tenant RLS.

## Configuration

| Setting | Default | Meaning |
|---------|---------|---------|
| `EXECUTION_ACTIVITY_BATCH_SIZE` | 100 | batch size of each control-plane lane |
| `EXECUTION_ACTIVITY_MAX_CONCURRENCY` | 8 | concurrent Activity claims per process; the kernel refuses to start if it exceeds `POSTGRES_POOL_SIZE + POSTGRES_MAX_OVERFLOW` |
| `EXECUTION_IDLE_POLL_SECONDS` | 1.0 | idle wait / Redis block time |
| `EXECUTION_ACTIVITY_MAX_CLAIM_ATTEMPTS` | 5 | Activity dead-letter threshold |
| `EXECUTION_INBOX_MAX_CLAIM_ATTEMPTS` | 10 | inbox dead-letter threshold |
| `EXECUTION_MAX_ACTIVE_RUNS_PER_SCOPE` | 200 | active root Runs per owner scope (0 = unlimited) |
| `EXECUTION_KERNEL_METRICS_PORT` | 9108 | metrics port (0 = off) |
| `EXECUTION_KERNEL_HEALTH_FILE` | `/tmp/opencitadel-execution-kernel.health` | liveness marker |
| `EXECUTION_KERNEL_HEALTH_MAX_AGE_SECONDS` | 30 | marker age that fails liveness |
| `OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` | 90 | shutdown drain window |
| retention settings | see above | queue and object GC |

Per-Run behaviour (rounds, retries, parallelism, timeouts, token cap,
delegation, approval quorum and expiry) comes from the frozen Execution Policy
snapshot, not from deployment settings; see [governance](governance.md).

## Operational notes

- Run several kernel replicas for throughput; correctness relies on PostgreSQL
  locks, leases and idempotent commands, not on a single leader (the scheduler
  uses a lease for its leader tick).
- A deploy that removes a definition version still pinned by live Runs leaves
  them waiting; retire versions only after their Runs ended.
- A stuck Run is usually `waiting` on an approval, an unresolved effect
  (`/effects`) or a retry timer; check the public events and the effect
  operations before cancelling.
- `execution_events` must never be edited by hand: the hash chain check will
  quarantine the scope.
