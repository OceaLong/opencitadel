# Evaluation

[中文](evaluation.zh-CN.md)

Evaluation runs a fixed set of cases against one or more agent configurations and scores
the results with deterministic rules, a restricted model Judge and human review. Every
subject and Judge call is an ordinary Run of the [execution kernel](execution-kernel.md):
evaluation adds no Run family and no side channel to providers or tools. The API only
persists versioned definitions and commands; four kernel lanes do the admission,
scoring and cleanup. The same machinery powers the CI evaluation gate (`make eval-gate`),
which replays a recorded suite with zero provider calls.

![Evaluation control plane](../assets/diagrams/evaluation-control-plane.png)

## Building blocks

| Object | What it is | Code |
| --- | --- | --- |
| Dataset | Draft cases (`case_key`, input messages, optional reference, rules) published as an immutable `DatasetVersion` with a `membership_digest`. Cases can be imported (validate → apply) or captured from an existing Run (`from-run`). | `api/app/domain/evaluation/dataset.py`, `api/app/application/evaluation/dataset_service.py` |
| Configuration | Subject selection: `mode` `agent` or `ask`, model, prompt, tools, `knowledge_policy: fixed_only`, purpose `evaluation_subject` or `evaluation_judge`. Published versions carry a fingerprint and the budget proof. | `api/app/domain/evaluation/configuration.py` |
| Rubric | Judge dimensions with 0–4 anchors, `evidence: output | trajectory`, `reference_policy`, `judge_mode: pointwise | pairwise`. The default rubric includes `process_efficiency` and `tool_appropriateness`. | `api/app/domain/evaluation/rubric.py` |
| Suite | `SuiteDefinition`: one dataset version, 1–5 configuration versions, a rubric version, `mode` (`recorded`, `isolated`, `replay_full`), recording versions or an environment version, and settings (budget, repeat, timeouts, concurrency). | `api/app/domain/evaluation/configuration.py` |
| Batch | One execution of a suite version. Expands to a case × configuration × repetition matrix of slots and attempts. | `api/app/domain/evaluation/batch.py`, `api/app/application/evaluation/batch_service.py` |
| Recording | A frozen copy of one source Run: tool result slots (with recorded policy decisions), a model cassette and a trajectory. | `api/app/domain/evaluation/recording.py`, `cassette.py`, `trajectory.py` |
| Environment | A registered isolated test environment version (sandbox image, fixture, targets) leased per case. | `api/app/domain/evaluation/environment.py` |

Suite mode rules (`SuiteDefinition.bindings`): `isolated` requires an environment;
`recorded` forbids one; `replay_full` requires at least one recording version and forbids
an environment. Mode is part of the suite fingerprint.

## Batch lifecycle

1. **Preflight** (`POST /api/evaluation/batches/preflight`): validates version membership,
   resource pins, current policy, budget inventory proof and environment availability
   without writing a batch.
2. **Create** (`POST /api/evaluation/batches`, 202): persists the batch and its command under
   the caller's OwnerScope. The API never calls a provider or runs a case.
3. **Schedule** (kernel lane `evaluation-scheduler`, `api/app/application/evaluation/scheduler.py`):
   claims and fences the batch, then for each slot, in one kernel UoW: source prebinding
   (recording or environment lease), budget binding, lineage link for retries,
   `evaluation_execution.prepare` (execution slot) and the `CreateRun` command. Subject
   Runs use the configuration's family (`agent` or `ask`) with source type
   `evaluation_recorded_case` (modes `recorded`, `replay_full`) or `evaluation_isolated_case`.
4. **Score** (lane `evaluation-scoring`): rule scores for completed results, then Judge
   intents. A Judge Run is an `ask` Run with source type `evaluation_judge`,
   `parent_run_id` = the subject Run and purpose `evaluation_judge`.
5. **Reconcile** (lane `evaluation-reconciler`): Judge intents (including late physical
   facts) and durable review commands.
6. **Clean** (lane `evaluation-cleanup`): recording jobs, environment operations, object
   cleanup and summary inventory.

Batch status (`BatchStatus`): `created`, `validating`, `queued`, `running`, `waiting`,
`cancelling`, and the terminal `rejected`, `completed`, `completed_with_errors`, `failed`,
`cancelled`. Review status (`not_required | pending | complete`) and cleanup status are
tracked separately. Suite settings add `token_budget`, optional `money_budget`, `repeat`
(1–5), `seed` and `max_results`; timeouts and concurrency may not exceed the deployment
ceilings.

Cancellation (`POST .../{batch_id}/commands/cancel`) submits ordinary Run cancel commands and
waits for their outcome. `POST .../{batch_id}/commands/retry-failed` creates a child
sub-batch whose new attempts are linked to their predecessors
(`evaluation_lineage.link_replacement`); a predecessor with an unknown effect cannot be
retried. A lane failure withdraws kernel readiness instead of leaving a dead consumer
marked healthy (`api/app/composition/kernel.py`).

## Sources: recorded, replay_full, isolated

**Recorded** (`ReplayRuntime`, `api/app/application/evaluation/replay_runtime.py`). The
subject model is called for real, but every tool call is served from the recording's
slots. The catalog is rebuilt from the recorded contracts; a missing, changed or revoked
binding raises `ReplayMismatch` (for example `contract_changed`, `slot_unmatched`,
`recording_authority_revoked`) and the Run fails closed — replay never falls through to a
real tool. The current tool policy is re-evaluated for every call and compared with the
decision captured at recording time; a different outcome or tier is `policy_drift`.

**Replay_full** (`ReplayTransport`, `api/app/application/evaluation/replay_transport.py`).
Tools replay as above and model calls replay too. The real provider adapter still builds
the native payload and runs the dispatch guard; only the network send is replaced.
Entries are selected by logical identity, attempt and fallback ordinal and must match the
native payload digest; a recorded rejection is replayed as the provider's HTTP status
error, so retry and fallback paths run as recorded. Any divergence raises
`cassette_payload_mismatch` with the first divergent JSON field; any other send in the Run
fails with `replay_send_not_replayable`. Replayed calls record `replayed=true`, zero cost
and the recorded usage, and take no budget reservation.

**Isolated** (`EnvironmentRuntime`, `api/app/application/evaluation/environment_runtime.py`).
The scheduler allocates an environment lease for the exact case slot; the Run uses a test
catalog bound to that lease instead of a normal session sandbox. Lease states:
`allocated → preparing → ready → leased → cleaning → verified_clean`, with `quarantine` for
any uncertain or failed step. Only `verified_clean` frees the slot; a quarantined lease
needs `POST /api/evaluation/environments/leases/{lease_id}/repair` by an administrator. The
only shipped adapter is `docker-http-cell-v1`, run through the sandbox broker
(`/v1/evaluation/lifecycle|case|check`, `api/app/infrastructure/external/sandbox/broker.py`)
and enabled only with `EVALUATION_LOCAL_DOCKER_ENABLED=true`, an
`EVALUATION_TEST_INVENTORY_PATH` file, and `ENV` ≠ `production`
(`api/app/infrastructure/evaluation/environment_inventory.py`). See
[environment capacity](../../deploy/evaluation/environment-capacity.md).

### Recordings, trajectories and cassettes

`POST /api/evaluation/recordings` (202) starts a recording job for a source Run
(`GET /api/evaluation/recordings/sources/{run_id}` lists candidates). The kernel-side
`RecordingWorker` publishes a recording version containing:

- **Tool slots** with sanitized results and, in schema v2, the `PolicyEvaluated` decision
  (tier, policy revision) of the original call.
- **Trajectory** (`evaluation_trajectories`): ordered steps (`model_call`, `tool_call`,
  `approval`, `child_run`, `compaction`) keyed by Run-independent logical identities,
  holding digests and counts only — never prompt, argument or result text.
- **Model cassette** (`evaluation_model_cassettes`): one entry per physical send with the
  native payload digest and a redacted response or a conclusive rejection. A send whose
  body was not captured (over 1 MiB, capture denied, or never settled) is a `gap` and is
  not replayable.

Trajectory and cassette follow OwnerScope row-level security.

**Re-record.** `POST /api/evaluation/recordings/{job_id}/rerecord` (body `{request_id}`)
regenerates a stale recording. The source Run must be a case of a `recorded` suite batch;
the service submits a one-slot `retry_failed` sub-batch (real, billed calls) and binds a
new recording job to its Run. The old recording version stays immutable; publish a new
suite version to use the new one. Refusals (409): `rerecord_source_not_batch`,
`rerecord_requires_recorded_suite`, `recording_busy`. The new job fails with
`rerecord_source_failed` or `rerecord_source_unavailable`. Audit actions
`evaluation.recording.rerecord` and `evaluation.batch.retry_failed` share the request id.

## Scoring

**Rules** (`api/app/domain/evaluation/rule_engine.py`, validation in `rule_validation.py`):

| Kind | Fields |
| --- | --- |
| `text_exact`, `text_normalized` | `expected` |
| `json_schema` | `schema` |
| `jsonpath` | `path`, `op`, `expected` |
| `required_fields` | `fields` |
| `citations` | `sources` |
| `artifact` | `artifact_kind` (`doc`/`web`), `schema` |
| `trajectory_contains` | `tool`, `args_match` |
| `trajectory_order` | `tools` |
| `trajectory_max_calls` | `tool`, `n` (`n: 0` is the negative constraint) |
| `trajectory_no_effect_without_approval`, `trajectory_policy_consistent` | — |
| `trajectory_delegation_depth`, `trajectory_compactions_max`, `trajectory_tokens_max` | `n` |

A missing trajectory or one over 5000 steps scores `not_evaluable`;
`trajectory_policy_consistent` is `not_evaluable` when a tool call has no recorded policy
decision. Each rule score also emits a `gen_ai.evaluation.result` log event
(`api/app/infrastructure/observability/genai_events.py`).

**Judge** (`api/app/application/evaluation/judge_service.py`, protocol in
`api/app/domain/evaluation/judge_protocol.py`): the Judge sees fixed materials only — no
tools, retrieval, memory or external knowledge — and must answer JSON matching the rubric
dimensions; a dimension with `evidence: trajectory` gets a redacted trajectory summary.
Invalid output allows up to two repair rounds inside the same Judge Run. Before scoring,
`DBEvaluationJudgeRepository.current()` takes a `FOR SHARE` lock on the subject's current
completed projection so the score binds a stable cut; a newer projection
(`ScoringProjectionAdvanced`) is deferred to the next tick.

**Pairwise**: with `judge_mode: pairwise` each configuration is compared with the suite's
first configuration per case and repetition; presentation order is swapped to remove
position bias and the swap never reaches the Judge. Results live in
`evaluation_pairwise_results`; `GET /api/evaluation/batches/{batch_id}/pairwise` returns the
preferences and a deterministic 95% bootstrap win-rate interval (tie = half a win).

**Human review**: `POST /api/evaluation/results/{result_id}/scores` appends a human score;
`.../commands/rescore` and `.../commands/cancel-judge` are durable commands. Rule, model
and human scores are separate immutable revisions (`evaluation_scores`,
`evaluation_score_heads`); missing dimensions stay null, never zero. The required-rule
pass rate (`required-rule-cases-v1`) uses valid completed cases as its denominator.

## Budgets and capacity

Three independent capacity systems apply; each has an immutable, revisioned policy that
the kernel bootstraps at revision 1 and that changes only through an operator CLI:

| Layer | Default | Settings | Reference |
| --- | --- | --- | --- |
| Run execution slots | 5 subjects, 2 Judges per workspace; global/user uncapped | `EVALUATION_SUBJECT_CONCURRENCY`, `EVALUATION_JUDGE_CONCURRENCY`, `EVALUATION_EXECUTION_*` | [execution-policy.md](../../deploy/evaluation/execution-policy.md) |
| Physical model sends | counted, uncapped; hard evaluation needs all three caps | `PHYSICAL_GLOBAL/USER/PROVIDER_CONCURRENCY`, `PHYSICAL_BUDGET_POLICY_REVISION` | [physical-policy.md](../../deploy/evaluation/physical-policy.md) |
| Isolated environments | 2 per workspace | `EVALUATION_ENVIRONMENT_*` | [environment-capacity.md](../../deploy/evaluation/environment-capacity.md) |

Token and money limits come from the batch's budget namespace. Each physical send (subject
or Judge, including retries and fallbacks) reserves against it before I/O
(`evaluation_budget_reservations`) using the code-reviewed ceilings in the budget inventory
([budget-inventory.md](../../deploy/evaluation/budget-inventory.md)). Unknown usage stays
unknown and keeps its hold; an uncertain outcome blocks unsafe retry, scoring and archival.
A delegated child Run of a subject reserves against the same batch, and its sends count in
the result's subject usage (migration `0070delegated_usage_summary`).

## Suite bundles

A suite version exports to a portable bundle: `bundle.json` plus content-addressed
`objects/<sha256>` (dataset cases, recordings, model cassettes and judge cassettes).

- HTTP: `GET /api/evaluation/suite/versions/{version_id}/bundle` (zip),
  `POST /api/evaluation/suite/bundles/import`.
- CLI (`api/app/evaluation_bundle.py`):
  `python -m app.evaluation_bundle export --suite-version <uuid> --out <dir> --user <id> [--team <id>]`,
  `python -m app.evaluation_bundle import --path <dir> --user <id> [--team <id>] [--request-id <id>]`.

Import treats the bundle as untrusted (`api/app/application/evaluation/bundle_service.py`):
every object digest, the suite fingerprint and the dataset membership digest are
recomputed; identities are rebound to the importing caller and models re-resolved in its
scope. Limits: 256 MiB uncompressed, 20 000 objects, compression ratio 1000, two concurrent
bundle operations per process (429 `bundle_busy`). Isolated suites and cases with
resources, attachments or knowledge bindings are refused; trajectories are not carried.
Import is audited as `evaluation.suite.publish`.

## CI evaluation gate

![Evaluation gate pipeline](../assets/diagrams/evaluation-gate-pipeline.png)

`python -m app.eval_gate` (`api/app/eval_gate.py`) imports a bundle into an `ENV=test`
database, drives one `replay_full` batch in-process (no supervisor or sandbox pool;
`api/app/composition/eval_gate.py`) and applies a threshold file. The runtime is wrapped by
`CapturingReplayRuntime`: any Run that is not replaying, or any model call without a
cassette transport, fails with `gate_unreplayed_send` before reaching a provider, tool or
memory. Object storage is process-local (`InMemoryObjectStorage`), so a database can host
one gate run only.

```bash
make eval-gate                                                        # built-in bundle, expect 0
make eval-gate EVAL_GATE_THRESHOLDS=api/evaluation_gate/eval-gate.demo-fail.yaml   # expect 1
```

Threshold file (`EvalGateThresholds`, `api/app/domain/evaluation/gate.py`; unknown keys reject
the file):

| Key | Meaning |
| --- | --- |
| `required_rules` | Rule ids that must pass on every result; `not_evaluable`, error or missing counts as failure. |
| `rule_pass_rate_min` | 0–1 floor over all rule scores. |
| `judge.dimension_min_mean` | Optional per-dimension mean floor (0–4). |
| `judge.max_regression` | Optional allowed drop against `judge.baseline_path` (required with it). |

Judge thresholds use the bundle's recorded judgements; the gate never runs the Judge. A
replayed result with no matching judge cassette is `judge_recording_missing`.

| Exit | Cause |
| --- | --- |
| 0 | All thresholds met. |
| 1 | Thresholds not met. |
| 2 | Replay mismatch (including `policy_drift` and `cassette_payload_mismatch`, reported as "cassette out of date — re-record required"), any real provider send, `judge_recording_missing`, invalid input, tampered bundle, missing `ENV=test` / physical caps / `POSTGRES_KERNEL_USER`+`POSTGRES_KERNEL_PASSWORD`, or infrastructure failure. |

Reports (`tmp/eval-gate/summary.md`, `tmp/eval-gate/junit.xml`) contain rule ids, dimension
names, scores, counts and reason codes only. The CI job "Evaluation gate" calls the CLI
directly (make folds every failure into its own exit 2), runs the default thresholds, then
runs `eval-gate.demo-fail.yaml` on a second database and requires exit 1. The built-in
bundle is rebuilt with
`ENV=test python -m app.eval_gate record --provider http://127.0.0.1:18080 --out <dir> [--judge]`
(`api/app/eval_gate_record.py`): it records against the deterministic acceptance provider
only (loopback URL), and `--judge` also records one judge cassette per subject output. The
bundle, its cases and the re-record procedure are described in
[`api/evaluation_gate/README.md`](../../api/evaluation_gate/README.md).

## Reference

### Endpoints (all under `/api/evaluation`)

| Area | Routes | File |
| --- | --- | --- |
| Datasets | `GET/POST /datasets`, `GET /datasets/{id}`, `PATCH /datasets/{id}/cases/{case_key}`, `POST /datasets/{id}/imports/validate`, `POST /datasets/{id}/imports/{import_id}/apply`, `POST /datasets/{id}/from-run[/preview]`, `POST /datasets/{id}/publish`, `GET /datasets/{id}/versions`, `GET /dataset-versions/{id}`, `POST /dataset-versions/{id}/analysis-certification` | `evaluation_dataset_routes.py` |
| Configs, rubrics, suites | `GET/POST /{configs|rubrics|suites}`, `GET/PATCH/DELETE /{collection}/{id}`, `POST /{collection}/{id}/publish`, `GET /{collection}/versions[/{id}]`, `GET /config-options/tools`, `POST /batches/preflight`, bundle export/import | `evaluation_configuration_routes.py` |
| Batches | `POST /batches`, `GET /batches`, `GET /batches/{id}`, `/results`, `/environments`, `/summary`, `/pairwise`, `/events/stream` (SSE), `POST /batches/{id}/commands/{cancel|retry-failed}` | `evaluation_batch_routes.py`, `evaluation_summary_routes.py` |
| Recordings | `GET/POST /recordings`, `GET /recordings/sources/{run_id}`, `GET /recordings/{job_id}[/result]`, `POST /recordings/{job_id}/rerecord` | `evaluation_recording_routes.py` |
| Reviews | `GET /reviews`, `GET /results/{id}/review-context`, `GET/POST /results/{id}/scores`, `POST /results/{id}/commands/{rescore|cancel-judge}`, `GET /reviews/commands/{id}` | `evaluation_review_routes.py` |
| Environments | `GET /environments`, `GET /environments/inventory`, `POST /environments/inventory/{kind}/{identity}/register`, `POST /environments/registry`, `GET /environments/{version_id}`, `POST /environments/leases/{lease_id}/repair` | `evaluation_environment_routes.py` |
| Archives | `POST /archives`, `GET /archives/pins` | `evaluation_archive_routes.py` |

Route files live in `api/app/interfaces/endpoints/`. Environment registration, inventory and
repair require a workspace administrator.

### Deployment settings (`api/core/config.py`, `DeploymentSettings`)

| Variable | Default | Purpose |
| --- | --- | --- |
| `EVALUATION_POLL_INTERVAL_SECONDS` | `1.0` | Lane poll interval. |
| `EVALUATION_CASE_TIMEOUT_SECONDS` / `EVALUATION_BATCH_TIMEOUT_SECONDS` | `1800` / `86400` | Ceilings for suite settings. |
| `EVALUATION_SUBJECT_CONCURRENCY` / `EVALUATION_JUDGE_CONCURRENCY` | `5` / `2` | Execution slot pools. |
| `EVALUATION_BUDGET_INVENTORY_PATH` | empty | Budget inventory JSON; empty = no hard-budget evaluation. |
| `EVALUATION_TEST_INVENTORY_PATH`, `EVALUATION_LOCAL_DOCKER_ENABLED` | empty, `false` | Isolated environment inventory and the local Docker adapter. |
| `EVALUATION_ACCEPTANCE_ENABLED` | `false` | Allows the `acceptance-chat-v1` profile (only with `ENV=test`). |
| `EVALUATION_BROKER_JOURNAL_PATH` | `/var/lib/opencitadel-evaluation/operations.sqlite` | Broker operation journal. |
| `PHYSICAL_*`, `EVALUATION_EXECUTION_*`, `EVALUATION_ENVIRONMENT_*` | see the table above | Capacity policies. |

### UI

`ui/src/app/evaluations/`: overview, `datasets`, `configs`, `rubrics`, `suites`, `batches/[id]`,
`recordings` (with the re-record action behind a billed-calls confirmation), `reviews` and
`environments`. Components are in `ui/src/components/evaluation/`.

### Tables

Migrations `api/alembic/versions/0005`–`0015`, `0030`, `0049`, `0050` (replay marker on
model dispatches and settlements), `0052` and `0070` (delegated child usage in summaries). Main groups:
datasets (`evaluation_datasets`, `evaluation_case_revisions`, `evaluation_dataset_versions`),
definitions (`evaluation_config_versions`, `evaluation_rubric_versions`,
`evaluation_suite_versions`), batches (`evaluation_batches`, `evaluation_batch_results`,
`evaluation_batch_attempts`, `evaluation_batch_commands`), recordings
(`evaluation_recording_versions`, `evaluation_recording_slots`,
`evaluation_model_cassettes`, `evaluation_trajectories`), environments
(`evaluation_environment_registry`, `evaluation_environment_leases`,
`evaluation_environment_operations`), budgets and capacity (`evaluation_budget_namespaces`,
`evaluation_budget_reservations`, `evaluation_execution_pools`,
`evaluation_physical_policy_versions`), scoring (`evaluation_scores`,
`evaluation_score_heads`, `evaluation_judge_intents`, `evaluation_judge_invalidations`,
`evaluation_pairwise_results`, `evaluation_review_*`), and `evaluation_summary_snapshots`, `evaluation_resource_archives`.

## Operational notes

- Archival (`POST /api/evaluation/archives`) hides resources from discovery but keeps
  immutable evidence and pins; busy or unresolved resources are rejected.
- Container cleanup never resolves an unknown model call; accounting and scores are kept.
- Changing the budget inventory invalidates old proofs for new hard-budget admission:
  publish a new configuration version.
- Execution analysis consumes evaluation scores as an analysis source; see
  [execution analysis](execution-analysis.md).
