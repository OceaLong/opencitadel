# Evaluation Control Plane

[简体中文](evaluation-control-plane.zh-CN.md)

Evaluation composes immutable datasets, configurations, rubrics, suites, and
recorded or isolated sources into durable batches. It uses the
[execution kernel](execution-kernel.md) for every subject and Judge Run. Batch
orchestration, scoring, review, environment leases, and budget accounting have
separate persisted authority; none substitutes for the Run event log.

![Evaluation admission, execution, and scoring](../assets/diagrams/evaluation-control-plane.png)

## Admission and kernel ownership

The API authorizes the original principal and OwnerScope, validates immutable
version membership and resource pins, captures current policy/configuration
proofs, and persists commands and batch state. It does not call providers or
execute a case. The kernel owns four critical `EvaluationRuntime` lanes:

| Lane                    | Responsibility                                                                                        |
| ----------------------- | ----------------------------------------------------------------------------------------------------- |
| `evaluation-scheduler`  | Claim/fence batches, admit subject Runs, reconcile results, submit cancellation and eligible retries. |
| `evaluation-reconciler` | Reconcile Judge intents and late physical facts; consume durable review commands.                     |
| `evaluation-scoring`    | Discover batches, reauthorize, compute rule scores, and schedule restricted Judge Runs.               |
| `evaluation-cleanup`    | Process recording/environment work, clean object stores, and maintain summary inventory.              |

Inventory is discovery, not authorization. Every mutation revalidates the
original requester, current membership, selected versions, and cancellation
state. Permission revocation is handled for the affected owner. An unexpected
critical-lane failure withdraws kernel readiness and requests shutdown rather
than leaving a dead evaluation service marked ready.

A deterministic case × configuration × repetition matrix produces durable slots
and attempts. Source prebinding, budget binding, execution-slot preparation,
`CreateRun` submission, and attempt binding share the borrowed admission UoW;
errors roll back that transaction. Idempotent admission keys and claim fencing
prevent duplicate scheduling. The subject uses its configured `agent` or `ask`
family with source type `evaluation_recorded_case` or `evaluation_isolated_case`.
Judge admission uses `ask`, source type `evaluation_judge`, and `parent_run_id`
bound to the subject. Evaluation introduces no new Run family.

Cancellation submits ordinary Run commands and waits for formal outcomes.
Automatic retry requires a failed infrastructure attempt, remaining attempt
budget, and no unknown effects. A retry is a distinct, linked attempt, not a
rewrite of the previous Run or its evidence. Execution, scoring, review, and
cleanup status remain separate in the Batch view.

## Recorded and isolated sources

Recorded admission binds a trusted immutable recording and its selected tool
contracts before Run admission. Replay dispatch consumes that recording through
the dedicated replay adapter. Missing, mismatched, revoked, or unavailable
bindings fail closed; replay never silently falls through to a real external
write. Coverage distinguishes consumed, unused, and mismatched calls.

Isolated admission binds an approved environment version, exact case slot,
requester, lease generation, configuration fingerprint, and policy digest.
`EnvironmentRuntime` builds the selected test catalog instead of an ordinary
session catalog. It rechecks lease state/expiry/generation, current tool policy,
target contracts, credentials, and any required approval before invocation.
External test targets use registered executors bound to that lease; sandbox calls
use the isolated adapter. The broker deployment is described in
[Evaluation Environments](../evaluation-environments.md).

Lease transitions are persisted: `allocated → preparing → ready → leased →
cleaning → verified_clean`; uncertainty or failed verification leads to
`quarantine`. Only `verified_clean` is reusable. Quarantined leases require
explicit administrative repair authorization before cleaning; cancellation or
process exit alone does not prove cleanup.

## Trajectories, cassettes and full replay

A Trajectory is the ordered fact sequence of one subject Run (model calls,
tool Invocations with result digests, approval decisions, child Runs,
compactions). It is built from formal events and stored as a content-addressed
object. Its steps use run-independent logical keys (for example round and call
index), never Run-scoped ids, so two Runs of the same case produce the same
trajectory digest. It holds digests and counts only, never prompt, argument or
result text. A cassette records every physical model call of the recorded Run:
the native payload digest, a redacted response or a conclusive native rejection,
keyed by logical identity, attempt and fallback ordinal. A call whose body was
not captured (over 1 MiB, denied, or never settled) is a gap, so the cassette
is not replayable for it. Trajectory and cassette follow object retention and
OwnerScope; reading them from another team is denied by row-level security.
Recording detail reports a trajectory and a cassette summary.

`SuiteVersion.mode=replay_full` joins `recorded` and `isolated` and is part of
the suite fingerprint. It requires recording versions and forbids an
environment. In this mode the real provider adapter still builds the native
payload and runs the dispatch guard, and `ReplayTransport` replaces only the
network send, selecting the cassette entry by logical identity, attempt and
fallback ordinal. A rejection entry is replayed as an HTTP status error, so
fallback paths are covered. A payload that differs raises `ReplayMismatch`
with the first divergent field; no real request is sent and nothing falls back
to a real call. Any other physical send in a `replay_full` Run (for example a
non-recorded compaction) fails closed with `replay_send_not_replayable`.
Replayed calls write dispatch and settlement rows with `replayed=true`, cost 0
and recorded usage; they take no `evaluation_budget_reservations` row and never
enter the production ledger.

Trajectory rules extend the rule engine: `trajectory_contains`,
`trajectory_order`, `trajectory_max_calls`, `trajectory_no_effect_without_approval`,
`trajectory_policy_consistent`, `trajectory_delegation_depth`,
`trajectory_compactions_max` and `trajectory_tokens_max`. A missing or oversized
trajectory scores `not_evaluable`. A negative constraint is written as
`trajectory_max_calls` with `n: 0`; there is no separate "text not contains"
rule kind. `trajectory_policy_consistent` needs `policy_decision` facts from
phase 4 and is not evaluable before then. A rubric dimension may declare
`evidence=trajectory`; the Judge then receives a redacted trajectory summary
(tool names, argument digests, result summary, decisions) and never raw
arguments. The default rubric adds `process_efficiency` and
`tool_appropriateness`. Each rule score emits a `gen_ai.evaluation.result`
event (rule kind as `gen_ai.evaluation.name`, with score and source).

A rubric with `judge_mode=pairwise` makes the Judge compare two subjects of the
same case. Each configuration is paired with the suite's first configuration
(the baseline); answer order is swapped to remove position bias, and the swap
flag and ids never reach the Judge's materials. The preference is stored
separately from pointwise scores (`evaluation_pairwise_results`) in canonical
orientation. `GET /evaluation/batches/{batch_id}/pairwise` returns preferences
and a bootstrap win-rate interval (a tie counts as half a win); the Judge's
reason is not returned.

### Suite bundles

A suite version exports to a zip bundle (`bundle.json` plus content-addressed
`objects/<sha256>`) through `GET /evaluation/suite/versions/{version_id}/bundle`
and imports through `POST /evaluation/suite/bundles/import`, or with
`python -m app.evaluation_bundle export --suite-version <uuid> --out <dir> --user <uuid> [--team <uuid>]`
and
`python -m app.evaluation_bundle import --path <dir> --user <uuid> [--team <uuid>]`
(`--request-id` is optional on import).
Import treats the bundle as untrusted: every digest is recomputed, the suite
`fingerprint` and the dataset `membership_digest` are verified, identities are
re-bound to the importing caller, model ids are re-resolved in the caller's
scope, and cassettes are bound by digest rather than version id. Size, entry
count, compression ratio and concurrency are capped. A bundle refuses
cases with resources, attachments or knowledge bindings, configurations with
resource selections, and isolated suites. Trajectories are not carried: an
imported recording has none.
Import is audited as `evaluation.suite.publish`.

### Evaluation gate (`make eval-gate`)

The gate currently exits 2 until the pending phase-3 fix lands; see
[Current limitations](#current-limitations).

`ENV=test make eval-gate` (the Makefile does not set `ENV`) replays a bundle in `replay_full` with zero real provider
calls and applies a versioned threshold file (top-level
`required_rules` and `rule_pass_rate_min`; an optional `judge:` block with
`dimension_min_mean` and `max_regression`, where `max_regression` requires
`judge.baseline_path`). It writes a JUnit file and a markdown summary under
`tmp/eval-gate/` that contain rule ids, scores, counts and reason codes only.
Exit codes: 0 pass, 1 thresholds not met, 2 replay mismatch, any real send,
invalid input or infrastructure failure. A required rule that is
`not_evaluable`, errored or missing counts as a failure; thresholds are fixed
before the run.

Judge thresholds are applied to recorded judgements; the gate never runs or
admits the Judge. For each replayed subject result the gate rebuilds the Judge's
materials exactly as the live Judge does; their subject output digest selects a
judge cassette carried by the bundle, and the cassette's final answer is
re-validated against the current rubric. Each dimension's mean is then checked
against `dimension_min_mean` and, with `max_regression`, against the baseline.
A dimension that is `not_evaluable`, errored or missing (for example a failed
subject) fails its threshold (exit 1). A replayed result without a usable
recording (no cassette for its subject output, or one whose dimensions or
evidence no longer match the rubric) is stale: reason `judge_recording_missing`,
exit 2, re-record. Without a `judge:` block the gate reads no judge recording.
Judge cassettes come from scored batches (bundle export carries them) or from
`python -m app.eval_gate record --judge`; a pairwise rubric is not replayed
(exit 2).

Requirements: `ENV=test` (the gate imports the bundle and seeds a gate user and
model into its database, so it refuses any other environment); a dedicated
database that has been migrated (`app.migrate`); the kernel database role
(the gate drives kernel lanes directly); and `PHYSICAL_GLOBAL_CONCURRENCY`,
`PHYSICAL_USER_CONCURRENCY` and `PHYSICAL_PROVIDER_CONCURRENCY` set to the
deployment caps (unset means exit 2). The threshold path default is
`EVAL_GATE_THRESHOLDS=api/evaluation_gate/eval-gate.yaml`, the bundle default is
`EVAL_GATE_BUNDLE=api/evaluation_gate/bundle`.

### Cassette re-record

`POST /evaluation/recordings/{job_id}/rerecord` (body `{"request_id": ...}`,
202) regenerates a stale recording, for example one whose replay fails with
`cassette_payload_mismatch` after a change to how the Subject's requests are
built. The recording's source Run must be a case of a `recorded` suite batch.
Rerecord submits a one-slot `retry_failed` sub-batch of that batch for the same
case, configuration and repetition. The scheduler runs it like any batch: real
model calls, budget reservations and billing, and Judge scoring of the
sub-batch. A new recording job with the original selections is bound to the
sub-batch's Run and waits for it; when the Run succeeds, the job publishes a new
recording version (cassette and trajectory included) in one transaction. The
original recording version is immutable and stays as it is; publish a new suite
version that references the new recording to replay it.

Lineage: the sub-batch's `parent_batch` is the source batch, its command payload
names the source and the new recording job, and the audit rows
`evaluation.recording.rerecord` and `evaluation.batch.retry_failed` share the
request id. Refusals return 409: the source Run is not a batch case
(`rerecord_source_not_batch`), the source suite is not `recorded`
(`rerecord_requires_recorded_suite`), or the job is still queued or running
(`recording_busy`). The new job fails with `rerecord_source_failed` when the Run
fails, and with `rerecord_source_unavailable` when the sub-batch ends without
the Run or the scheduler retried the case under a new Run id. The recordings
page offers the action behind a confirmation that it makes real, billed calls.
The built-in gate bundle is regenerated with `python -m app.eval_gate record`
instead (see `api/evaluation_gate/README.md`).

### Current limitations

- `replay_full` end-to-end matching and `make eval-gate` currently fail
  (exit 2). Model-visible source references still embed Run-specific
  identifiers, so a replay in another Run produces a different payload digest.
  A pending phase-3 fix must make them Run-independent first. The built-in
  gate bundle, the threshold file and the CI `eval-gate` job are therefore not
  delivered yet.
- The built-in gate bundle carries no judge recordings yet (the deterministic
  fixture provider does not answer judge requests for the gate cases), so its
  threshold file has no `judge:` block; adding one requires re-recording with
  `record --judge` against a provider that judges.
- Re-record only follows recordings whose source Run came from a `recorded`
  suite batch. A recording made from any other Run, or one whose tool contracts
  no longer match the current built-in tools, has to be recorded again from a
  new Run.
- `trajectory_policy_consistent` and the `opencitadel.approval.tier` /
  `opencitadel.policy.decision` attributes depend on the phase-4 policy plane.
  Delegation depth and tool-parallelism order cases in the gate depend on
  phase 3.

## Physical model calls and budgets

The budget namespace fixes the suite, original requester, selected candidates,
policy revisions, source identities, and batch token/money limits. Separate
execution slots bound subject/Judge/global/user Run concurrency. Physical model
calls pass capacity and budget reservation at the shared dispatch boundary,
including provider attempts and fallback candidates; counting logical case
completion is insufficient for physical usage accounting.

Persisted reservations and `execution_model_dispatches` bind each physical call
identity, configuration, price snapshot, lineage, and admission proof before a
send. Trusted usage and original completion evidence produce formal settlement
and usage records. Token or price evidence that is unavailable stays unknown;
missing values do not become zero. An uncertain external outcome retains budget
holds and prohibits unsafe retry, scoring, and archival while unresolved.
Closing a namespace stops new admission but does not erase existing accounting
obligations. Late original evidence may settle the original call under kernel
authority, without manufacturing another user action or call.

## Scores and a stable completed cut

Rule, model, and human scores append separate immutable source revisions with
explicit result, subject Run, rubric, and evaluation revision bindings. Missing
or non-evaluable dimensions retain null values. Required-rule pass rate uses
valid completed cases as its denominator and reports missing/excluded counts;
optional rules do not inflate coverage. Human review does not overwrite model
source evidence or settle an unknown physical effect.

A Judge intent captures fixed authorized materials and a restricted protocol.
The Judge has no tools, external retrieval, session memory, or external
knowledge. Its JSON output must match applicable dimensions and supplied
evidence identifiers; material fields are untrusted data. Current intent,
requester, pins, and physical-call authority are checked again before model
assembly and sends.

A terminal subject projection may still advance when late usage is published.
`DBEvaluationJudgeRepository.current()` refreshes the batch-bound attempt and
result revision, takes an exact Run/source/owner/team `FOR SHARE` lock, reads the
current completed projection, and revalidates eligibility within the same UoW.
This preserves a stable cut rather than inventing a revision.

Automatic rule/Judge batch consumers catch only `ScoringProjectionAdvanced`:
a newer completed projection after all requester, membership, revision, accepted
receipt, terminal-state, cancellation, and unresolved-effect checks pass. They
defer that candidate; the next tick fetches a fresh real cut. Public stale
candidates remain rejected. A backwards revision, missing/failed projection,
rejected receipt, revocation, or unresolved effect is not this defer condition.

## Retention and implementation status

Archival changes resource discovery while retaining immutable evidence and pins.
The public archive guard rejects busy or unresolved resources. Cleanup of owned
Docker infrastructure is distinct from deleting accounting, scoring, review, or
execution evidence; a successful container cleanup does not resolve an unknown
model call.

This document describes implemented boundaries. It does not certify the AC21
full-scale reference capacity acceptance. That acceptance still requires its
reference environment, complete multi-round collection/cleanup handoff, and
original workload criteria; component tests or lower-scale runs are not a
substitute.

## Implementation anchors

- Composition and lanes: `api/app/composition/evaluation.py`,
  `api/app/composition/kernel.py`, `api/app/application/evaluation/runtime.py`.
- Admission and scheduling: `api/app/application/evaluation/scheduler.py`,
  `budget_admission.py`, `replay_admission.py`, `environment_admission.py`.
- Isolated and replay dispatch: `api/app/application/evaluation/environment_runtime.py`,
  `replay_runtime.py`; `api/app/domain/evaluation/environment.py`.
- Physical accounting: `api/app/infrastructure/execution/budget_dispatch.py`,
  `api/app/infrastructure/repositories/db_evaluation_budget_repository.py`.
- Restricted Judge and stable scoring: `api/app/domain/evaluation/judge_protocol.py`,
  `scoring.py`; `api/app/application/evaluation/judge_service.py`,
  `rule_scoring_service.py`; `api/app/infrastructure/repositories/db_evaluation_judge_repository.py`,
  `db_evaluation_score_repository.py`.
- Review and archive: `api/app/application/evaluation/review_consumer.py`,
  `archive_service.py`; `api/app/infrastructure/repositories/db_evaluation_archive_repository.py`.
