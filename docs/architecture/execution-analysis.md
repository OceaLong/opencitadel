# Execution Views, Analysis, Comparison and Export

[中文](execution-analysis.zh-CN.md)

The execution read side turns the kernel's journal into things people look at: the Run
workbench, the `/analysis` dashboard, fixed comparisons with Step alignment and artifact
diffs, and CSV/JSON exports. None of it decides whether a Run, invocation or evaluation
succeeded — that authority stays with the [execution kernel](execution-kernel.md). The read
side has two jobs: show the same facts every time a given cut is requested, and never show
them to someone who has since lost access.

Two rules run through every module below:

- **Facts are fixed, permission is not.** A playback boundary, analysis watermark,
  comparison revision or export pins *which* facts are read. It does not pin the right to
  read them. Every response passes a fresh `READ COMMITTED` authority check after the facts
  were assembled; if membership, grants or coverage changed, the request fails closed
  (`analysis_coverage_changed`, `comparison_coverage_changed`, 403/409) and is never
  quietly answered from a new live selection.
- **Captures go through signed database operations.** Analysis, comparison and export
  tables have row-level security forced on and are revoked from the API and kernel roles.
  Repositories call `SECURITY DEFINER` functions (`opencitadel_analysis_capture`,
  `opencitadel_comparison_materialize`, `opencitadel_export_accept`, ...) with a payload
  signed by `DATABASE_AUTHORIZATION_SIGNING_SECRET` via `DBCurrentAuthority`.

![Execution analysis read side](../assets/diagrams/analysis-read-flow.png)

## Execution views (Run workbench)

`PostgresExecutionView` (`api/app/infrastructure/execution/postgres_execution_view.py`)
reads the projection tables created by migration `0002execution_view`
(`api/app/infrastructure/migrations/execution_view_ddl.py`, models in
`api/app/infrastructure/models/execution_view.py`): `execution_view_runs`,
`execution_view_steps`, `execution_view_checkpoints`, `execution_view_observations`,
`artifact_version_provenance` and `execution_usage_facts`. Migration `0002view_queries`
adds the query-side tables: read cuts, cohorts, shadow runs/steps, generations and the
active-generation control row.

A read is pinned to a `PlaybackBoundary` (`api/app/domain/models/playback.py`): Run id,
`formal_position`, `progress_position`, `observed_order`, `projection_revision`,
`observed_at` and `projector_version`. Formal facts (terminal state, accounting) and
sanitized progress observations are combined up to that cut; an observation never
overrides a formal fact. Missing intervals and fields are reported in `completeness`
instead of being guessed.

`ExecutionViewService` (`api/app/application/services/execution_view_service.py`) encodes
the boundary plus the active projection generation into the opaque `at` token
(HMAC-SHA256 over scope, kind and payload). Steps, contexts, step details and content
reads accept `at`, so a page of Steps and the content shown beside it come from the same
cut. If the projection generation was rebuilt and activated since the token was issued
(`rebuild_scope_shadow` / `activate_shadow`, or `python -m app.rebuild_execution_projection`),
the read fails with `ViewRevisionExpired` (409 `revision_conflict`) and the client reloads. Read cuts and Run-list
cohorts (at most 100,000 Runs) live 15 minutes; the kernel lane `execution-view-cache`
deletes expired ones.

Content readers (`ExecutionContentService`, `ExecutionEventService`, wired in
`api/app/composition/execution_content.py`) use separate cursor keys derived from the same
secret, so a Step-page cursor, content-page cursor and SSE cursor cannot be swapped. Content
is returned in bounded UTF-8 pages (`limit_bytes` 4–65,536) after
`sanitize_content`. The SSE stream revalidates scope before every event; on revocation,
rebuild or expiry it emits an `event: refresh` with a code and closes.

| Endpoint | Notes |
|---|---|
| `GET /execution-runs` | Filters `source_entity_type`, `source_entity_id`, `family`, `state`, `mode`, `configuration`, `start`, `end`, `purpose`; `limit` 1–200 (50) |
| `GET /execution-runs/{run_id}/view` | Composite view, optional `at`; returns new `at`, `first_replayable_cursor`, `trace_id`/`trace_url` |
| `GET /execution-runs/{run_id}/steps`, `/steps/{step_id}` | `at`, `revision`, `cursor`, `limit` 1–500 (200) |
| `GET /execution-runs/{run_id}/contexts`, `/contexts/{step_id}` | Context-bearing Steps; the cursor continues even when a page has no match |
| `GET /execution-runs/{run_id}/steps/{step_id}/content` | `at` required, `content_kind` (default `output`), byte-bounded page |
| `GET /execution-runs/{run_id}/timeline` | `start`, `end` required; optional `target_time`, `direction` (`before`), `anchor_at`; `bucket_count` 1–200 (100) |
| `GET /execution-runs/{run_id}/events`, `/events/stream` | Persistent public events (`after`/`before`/`latest`, `limit` 1–500, default 200); SSE resumes strictly after `Last-Event-ID` (or `after`, which must not conflict) |
| `GET /execution-runs/{run_id}/tools`, `/delegations`, `/plan`, `/definition-availability` | Tool exposure, delegations, plan history, definition availability |
| `GET /execution-artifacts/{artifact_id}/content`, `GET /artifacts/{artifact_id}/provenance` | Versioned artifact body and provenance (`version` required) |
| `GET /execution-sources/{citation_id}/content`, `/download` | Citation text page; binary download with `Cache-Control: no-store` |
| `POST /execution-runs/{run_id}/tool-intents/{activity_id}/refresh` (202, `Idempotency-Key` header), `GET .../refresh/{command_id}`, `POST /execution-runs/{run_id}/grant/revoke` | Commands on the same router; the POSTs are blocked for auditors |

`trace_url` is built from `OTEL_TRACE_URL_TEMPLATE` (see
[observability](../operations/observability.md)); view cursors use `PUBLIC_CURSOR_SECRET`,
falling back to `API_KEY_SECRET`. Every response carries `Cache-Control: no-store`. Errors map to
`invalid_argument` (400), `permission_denied` (403), `not_found` (404), `revision_conflict` and
`resource_unavailable` (409), and `projection_rebuilding` (503).

## Analysis summary

`GET /execution-analysis/summary` takes `filters` (JSON object, at most 8 KiB), `grain`
(`hour` | `day`, default `day`), `timezone` (default `UTC`) and an optional `watermark`; any
other query parameter is rejected. `AnalysisQuery.parse`
(`api/app/application/ports/execution_analysis.py`) accepts only these filter keys:
`family`, `session`, `model_revision`, `configuration_revision`, `mode`, `tool`, `status`,
`purpose`, `batch_id`, `accounting`, `comparison_config_version_ids` (≤5 UUIDs), `start`,
`end`. Times must be timezone-aware; the range defaults to the last 7 days and may not
exceed 90 days. `accounting` is `run`, `selected_result` or `batch_total` (the last requires
`batch_id`). The requested IANA zone is always validated, but the workspace preference wins
when set.

Capture (`DBExecutionAnalysisRepository.capture`, `REPEATABLE READ`, retried up to 5 times
on serialization failure/deadlock):

1. `begin` fixes Run members, accounting members and a manifest in `analysis_captures`,
   `analysis_capture_members` (≤100,000) and `analysis_capture_accounting` (≤1,000,000).
2. Chart facts (`db_analysis_charts.py`) and retained evaluation points
   (`db_analysis_points.py`) are captured in the same snapshot.
3. Metrics are assembled in Python (`_metrics`, `api/app/domain/analysis/`) and `seal`ed.

A sealed capture is immutable (trigger `analysis_capture_immutable`), expires after 15
minutes, and each caller may hold at most 20. An identical query within 30 seconds of
sealing reuses the capture (migration `0024analysis_sealed_cache`). Passing `watermark`
re-reads that exact capture; if the query differs or `METRIC_VERSION`
(`execution-analysis-v2`) changed, the result is `analysis_refresh_required` (409) and the
client must start a new capture — old captures are never rebuilt from current data.
Expired captures are deleted by `opencitadel_analysis_cleanup`, called from the evaluation
runtime inventory loop.

`ExecutionAnalysisService` keeps an in-process cache of up to 32 captures for 30 seconds
per caller, and `AnalysisServiceFactory` keeps up to 32 caller services. A cache hit still
calls `repository.current()` — a fresh `READ COMMITTED` transaction that recomputes the
authority revision and manifest fingerprint. A mismatch evicts the entry and raises
`analysis_coverage_changed`.

The response (`MetricEnvelope`) contains:

| Section | Content |
|---|---|
| `series` | Per family/purpose/mode/configuration/bucket: Run counts by state, `success_rate` (completed / (completed + failed), others counted as excluded), `latency_p50`/`latency_p95` |
| `intervals` | Activity occupancy, tool work time, tool error rate, unknown/deferred/cancelled/execution-error/business-error attempts |
| `approvals` | Approval wait time with overlapping intervals merged |
| `usage` | Physical usage by purpose (subject vs. Judge), at the requested accounting grain |
| `allocations`, `scores` | Cost allocations; score summary with comparability strata and paired configuration contrasts |
| `charts` | Latency histogram on fixed edges (`execution-latency-ms-v1`, 0 ms…600 s plus overflow) and other chart facts |
| `evaluation_series` | Retained evaluation points (scoring source, dimension, rubric, cost basis) |
| `coverage`, `captured_at`, `limits`, `metric_version` | Capture metadata |

Every metric keeps unit, numerator/denominator, `sample_count`, `missing_count` and
`excluded_count`. Configuration contrasts only compare rows with the same comparability key
(`comparable_key` in `api/app/domain/analysis/comparability.py`: family, dataset version,
mode, environment version, rubric, metric version, scoring source, dimension, applicable
dimensions). `paired_case_comparison` uses paired case means; a seeded (seed 0) bootstrap
interval with 2,000 samples is only produced with at least 20 paired cases, and is labelled
`paired_descriptive`.

`GET /execution-analysis/runs` pages the capture's Run members (`limit` 1–200, default 50).
The cursor is Fernet-encrypted and binds scope, caller, watermark and ordinal
(`db_analysis_native.py`); authority is rechecked before and after the page read.

`GET/PUT /execution-analysis/preferences` stores the optional workspace timezone with an
`expected_revision` and `request_id`. In a team workspace only owners and admins may change
it; auditors never can.

## Fixed comparisons

`POST /execution-comparisons` creates a comparison from `ComparisonRequest`
(`api/app/application/ports/execution_comparison.py`): `request_id`, `filters`, `grain`,
`timezone`, `mode` (`explicit` with `run_ids`, or `all_matching` with optional
`excluded_run_ids`), up to 5 `detail_run_ids`, and `baseline_configuration`. A request
fingerprint (SHA-256 of the intent without `request_id`) makes retries idempotent and
rejects reuse of a `request_id` for a different intent.

`DBExecutionComparisonRepository.materialize` acquires resource pins, captures members,
accounting, usage, scores, allocations, retained Step details and artifact references, and
publishes an immutable revision in one transaction (tables from `0017execution_comparisons`,
models in `api/app/infrastructure/models/execution_comparison.py`: `comparison_sets`,
`comparison_revisions`, `comparison_members`, `comparison_accounting`, `comparison_usage`,
`comparison_scores`, `comparison_resources`, `comparison_details`, `comparison_artifacts`,
`comparison_alignments`, `comparison_alignment_pairs`, `comparison_diff_jobs`,
`comparison_diff_pages`, `comparison_receipts`, ...). Pins keep retained resources
available for the life of the revision; they do not grant access.

| Endpoint | Notes |
|---|---|
| `POST /execution-comparisons` | 201, returns the first revision |
| `POST /execution-comparisons/{id}/refresh` | Same body as create plus `expected_revision`; creates a new immutable revision |
| `GET /execution-comparisons/{id}?revision=` | Exact revision required; member page `limit` 1–200 (50), `cursor`, up to 5 `detail_run_ids` |
| `POST /execution-comparisons/{id}/alignments` | `revision`, `request_id`, `expected_revision` (alignment revision), 1–100 `confirm`/`unpair` edits |
| `POST /execution-comparisons/{id}/artifact-diffs` | 202; `revision`, `request_id`, `left`/`right` = `{run_id, step_id, artifact_id, version}`, `format` `text` (default) \| `json` |
| `GET /execution-analysis/diff-jobs/{job_id}` | Diff result pages with their own cursor |
| `GET /execution-comparisons/{id}/body` | `revision`, `run_id`, `step_id`, `kind` `input`/`output` (default)/`artifact` (+ `artifact_id`, `version`); `limit_bytes` 4–65,536 |

On every read, `ExecutionComparisonService.get` derives alignment suggestions from the
retained Step identities of the detail Runs (`suggest_alignments` in
`api/app/domain/analysis/comparison.py`), in order: `direct_reference` (explicit),
`fixed_case_semantic` (unique fixed-case semantic key + compatible tool contract), then
`serial_path_heuristic` (unique serial parent path and local order, needs confirmation).
Anything else is `unmatched / insufficient_evidence`. Manual alignments overlay the
suggestions and never rewrite the captured cut. The read is retried up to three times if
authority moves between the read and the current check, then fails with
`comparison_coverage_changed`.

Retained bodies go through `ComparisonBodyService`, which reuses the execution content
paging and sanitization contract. A preview limit or unavailable binary body is reported as
such; it never falls back to a newer artifact version or another Run.

Auditor principals may read comparisons but cannot create, refresh, align or request diffs
(`comparison_read_only_principal`). All comparison and analysis routes require the
`execution.read` grant.

## Artifact diffs and exports (asynchronous)

![Asynchronous exports and artifact diffs](../assets/diagrams/analysis-async-jobs.png)

Both jobs run in the execution kernel's maintenance supervisor
(`api/app/composition/kernel.py`) as the lanes `comparison-artifact-diff`,
`execution-export` and `execution-export-cleanup`.

**Artifact diffs.** `ComparisonDiffWorker`
(`api/app/application/services/comparison_diff_worker.py`) claims one leased job, reads
both exact retained versions (≤2 MiB each) through `ComparisonArtifactReader`, and computes
the diff in `IsolatedDiffCompute`
(`api/app/infrastructure/execution/comparison_diff_compute.py`): a spawned process with a
CPU rlimit, a 5-second wall clock and a 1 MiB result cap. Text uses a unified diff; JSON is
compared structurally (ambiguous duplicate keys are rejected); if either side is a web
artifact, both are sanitized and returned as side-by-side previews (≤32 KiB each);
non-UTF-8 content falls back to a digest-only `metadata_only` result. Truncation or limits
are reported as `input_limit`, `output_limit`, `preview_limit` or `compute_limit`;
unparseable or overly complex input as `invalid_or_complex_input`. The repository rechecks
the fixed selection and lease before publishing up to 16 pages of 64 KiB. Job states:
`queued`, `running`, `complete`, `partial`, `failed`.

**Exports.** `POST /execution-analysis/exports` (202) accepts one of three sources
(`api/app/interfaces/schemas/execution_export.py`):

| `source_kind` | Fixed by |
|---|---|
| `filter` | `selection`: `mode` (default `all_matching`), `run_ids`/`excluded_run_ids`, `filters`, `grain`, `timezone` — captured at acceptance |
| `comparison` | `comparison_id` + `revision` |
| `batch` | `batch_id`, `evaluation_revision`, `source` (`rule`/`human`/`model`), `dimension`, `rubric_id`, optional `snapshot_id`/`batch_revision`, `timezone` |

All take `request_id` and `format` (`csv` | `json`). Acceptance (`opencitadel_export_accept`)
checks current authority, writes the receipt and fingerprint, freezes source facts and
enforces quotas in one transaction: per caller at most 20 unexpired exports and 5 in
`capturing`/`queued`/`running`. Exports expire after 24 hours. Auditors cannot create
exports. `EXECUTION_EXPORT_ACCEPT_TIMEOUT_SECONDS` (default 30) bounds acceptance.

`ExecutionExportWorker` (`execution_export_worker.py`) processes one export per iteration
with a 600-second budget and renews its lease every 30 seconds. It reads 200 rows per page,
encodes with `ExportEncoder` (`execution_export_encoding.py`; 128 MiB output, 256 KiB per
row, 4 KiB per text cell, 128 KiB per JSON cell), and writes 1 MiB chunks (at most 128). Each chunk first commits
a durable write intent, then is uploaded, read back and checked by size and SHA-256. Up to
5 uploads may be pending; unknown SDK outcomes stay in the cleanup inventory. Before
`publish`, the worker takes a fresh authority proof; publication repeats it atomically with
the lease fence. CSV text cells starting with `=`, `+`, `-`, `@` (after whitespace) or with
tab/CR are prefixed with `'`; typed numeric columns keep numeric encoding.

`GET /execution-analysis/exports/{id}` returns status (`queued`, `running`, `ready`,
`failed`, `invalidated`, `expired`), `failure_code`, `row_count`. `GET .../content`
runs `ExportDownloader.prepare`: `acquire_use` (≤5 concurrent download uses, each ≤10
minutes), verify every chunk's ordinal, size and digest into an anonymous temp spool,
`finish_use` (fresh proof after provider reads), `release_use`, then stream the spool with
`Cache-Control: no-store` and `Content-Disposition: attachment`. There is no public
object-storage URL. Export errors map to 400, 403, 404, 409, 410 (`export_expired`), 413
(`export_capacity_exceeded`), 429 (quota) and 503 (`projection_rebuilding`).

## UI

| Route | Components |
|---|---|
| `/analysis` | `ui/src/components/analysis/analysis-page.tsx`: filter bar, metric summary, charts (Recharts), Run table, evaluation series, export panel |
| `/analysis/comparisons/[id]?revision=` | `comparison-workspace.tsx`, `artifact-diff.tsx`; revision is mandatory |
| `/runs/[id]` | `ui/src/app/runs/[id]/run-page-client.tsx`: workbench, playback controls, trace view, delegations, effects; redirects to `/sessions/{id}` when the Run belongs to a session |

`AnalysisBoundary` gates the pages on the `execution.read` grant. `useAnalysisSource`
re-reads the fixed source every 30 seconds and on focus/pageshow and invalidates the view
when its public facts change. Selections allow up to 5 detail Runs. Chart choice follows
`ui/src/lib/analysis-view/chart-contracts.ts`: fewer than 8 observed buckets render
discrete points, fewer than 20 latency samples render exact values, fewer than 5 cases
render points instead of a box plot, fewer than 12 complete cases render a table instead of
a scatter plot. API client: `ui/src/lib/api/execution-analysis.ts`.

## Key code locations

| Area | Path |
|---|---|
| Routes | `api/app/interfaces/endpoints/execution_{view,analysis,comparison,export}_routes.py` |
| Schemas | `api/app/interfaces/schemas/execution_{view,analysis,comparison,export}.py` |
| Services | `api/app/application/services/execution_{view,analysis,comparison,export}_service.py`, `execution_export_{worker,download,encoding,rows}.py`, `comparison_{body_service,diff_worker,artifact_reader}.py` |
| Ports | `api/app/application/ports/execution_{view,analysis,comparison,export}.py` |
| Repositories | `api/app/infrastructure/repositories/db_execution_{analysis,comparison,export}_repository.py`, `db_analysis_{charts,native,points,preferences}.py`, `db_comparison_diff_jobs.py` |
| Domain | `api/app/domain/analysis/` |
| Wiring | `api/app/composition/execution_{analysis,comparison,export,content}.py`, `api/app/composition/kernel.py` |
| Migrations | `0002execution_view`, `0002view_queries`, `0002artifact_provenance`, `0016execution_analysis`, `0017execution_comparisons`, `0018analysis_preferences`, `0020execution_exports`, analysis follow-ups `0019`, `0021`–`0029`; `0047usage_fact_latency` (usage-fact cache tokens and stage latency) |

Related: [security](security.md) (database authorization and RLS),
[evaluation](evaluation.md) (batches and scores feeding evaluation series and batch
exports), [frontend](frontend.md).
