# Automation and Artifacts

[中文](automation-artifacts.zh-CN.md)

This chapter covers what happens without a user typing: scheduled and webhook-triggered
jobs, the leader-elected maintenance tick that also runs retention and garbage
collection, outbound notifications, and the artifacts (reports and HTML pages) that Runs
produce, including their provenance and public share links.

A scheduled job is a product record. Every firing becomes a formal **Automation Run**
that links one child Run (Agent for generic jobs, Patrol for Patrol packs); the execution
kernel, not the scheduler, owns the lifecycle. Artifacts are versioned objects in object
storage whose every version has a committed provenance receipt.

![Automation and artifact flow](../assets/diagrams/automation-artifacts-flow.png)

## Scheduled jobs

`ScheduledJob` (`api/app/domain/models/scheduled_job.py`, table `scheduled_jobs`):

| Field | Meaning |
| --- | --- |
| `trigger_type` | `cron`, `interval` or `webhook`. |
| `trigger_spec` | `interval`: integer seconds (minimum effective interval 60 s). `cron`: daily only, `HH:MM` or `minute hour * * *`; other cron forms are rejected (`validate_trigger_spec`). |
| `timezone` | IANA zone for cron wall-clock times; DST gaps skip to the next valid day. |
| `prompt_template` | Agent prompt; `{{payload.<key>}}` is replaced from a webhook JSON body. |
| `model_id`, `skill_id`, `knowledge_base_id` | Optional resources, validated against the owner scope on create, patch and every firing. |
| `operator_scope`, `operator_domains` | Optional Web Operator scope (`owned` / `third_party_saas`) and allowed domains. |
| `notify_channels` | List of `mcp`, `webhook` or `email` channels. |
| `source_type`, `source_id` | `generic`, or `patrol_pack` with the pack id. |
| `next_run_at`, `last_run_*`, `last_execution_run_id` | Scheduling cursor and query summary of the latest firing. |
| `webhook_token`, `webhook_secret_hash` | Webhook routing token and the encrypted HMAC secret. |

Scheduling helpers live in `api/app/domain/utils/schedule_utils.py`; the scheduler has
no cron library dependency on purpose.

### Firing

`ScheduledJobService.trigger_job` (`api/app/application/services/scheduled_job_service.py`):

1. Returns without action when the Operations Policy `scheduler.enabled` is false
   (checked again just before admission).
2. Patrol jobs delegate to `PatrolRunService.trigger_pack` with idempotency key
   `schedule:<job>:<firing>`; it admits the Automation Run (`scheduled:<job>:<firing>`)
   whose child is the Patrol Run (see [ops patrol](ops-patrol.md)).
3. Generic jobs lock the job row (`FOR UPDATE`). A firing with the same `fired_at` that
   already has a session returns that session; a disabled job is skipped, and a job whose
   summary is still `running` is skipped (its current session is returned).
4. Session quota is checked inside the same transaction; a bound knowledge base is
   validated by `ResourceGuardService` and its current published version is bound to the
   new session (see [knowledge base](knowledge-base.md)).
5. A `[定时] <name>` Agent session is created, `next_run_at` advanced, and an
   `AUTOMATION` Run admitted with idempotency key `scheduled:<job>:<firing>` and
   private input that names the child Agent Run.
6. A `job_started` notification and channel deliveries are queued in the same commit.

Firing ids are deterministic: `schedule:<job>:<next_run_at>` for cron and interval,
`webhook:<sha256(body)>:<time bucket>` for webhooks, and a random id for manual triggers.
If admission raises before a Run exists, `record_trigger_failure` stores
`last_run_status=failed`, retries at the next schedule (or 60 s later) and queues a
`job_failed` notification.

### Webhook trigger

`POST /api/webhooks/{job_token}` is unauthenticated but signed:

- The caller sends `X-Webhook-Signature: hex(HMAC-SHA256(secret, raw_body))`.
- The secret is generated with `secrets.token_urlsafe(32)`, returned only on creation and
  on `POST /api/scheduled-jobs/{id}/rotate-secret`, and stored encrypted with the
  `API_KEY_SECRET` cipher (`v2.<key_id>.<token>`, despite the column name
  `webhook_secret_hash`).
- Bodies are deduplicated per `scheduler.webhook_idempotency_ttl_seconds` window
  (default 600 s): the same body in the same window returns the earlier session with
  `duplicate: true`.
- Responses: `401` for a missing or wrong signature, `404` for an unknown or disabled
  job (or when no session was admitted, for example with `scheduler.enabled=false`),
  otherwise `{"session_id", "duplicate"}`.

### Status reconciliation

`last_run_*` fields are summaries; `last_execution_run_id` points at the authoritative
Run projection. Each leader tick calls `reconcile_running_runs`, which reads the Run
status for jobs still marked `running` and, on a terminal status, sets
`completed`/`failed`/`cancelled` and queues `job_complete`, `job_failed` or
`job_cancelled`. Process death cannot invent a terminal state.
`GET /api/scheduled-jobs/{id}/runs` lists the full firing history from the Run
projection.

## Scheduler loop and leader tick

`run_scheduler_loop` (`api/app/infrastructure/external/scheduler/job_scheduler.py`)
runs as a critical supervised task in every execution-kernel replica
(`api/app/composition/kernel.py`). Each iteration:

1. Reads the Operations Policy with `require_fresh=True`; on integrity, staleness or
   unavailability errors it logs and waits.
2. Releases stale MCP and A2A pooled connections (every replica, no leadership needed).
3. Acquires or renews the Redis lease `scheduler:leader` (`RedisLeaseManager`,
   TTL `scheduler.leader_lease_seconds`, default 30). Non-leaders sleep
   `poll_interval_seconds` (default 10).
4. The leader runs one tick under `run_under_renewed_lease`, which renews the lease every
   TTL/3 for the whole tick and cancels the tick if the lease is lost.

The leader tick, each step isolated by its own error handling:

| Step | Guard | Service |
| --- | --- | --- |
| Reconcile running jobs | `max_concurrent_jobs` per tick | `ScheduledJobService.reconcile_running_runs` |
| Knowledge-version GC | `resource_gc.knowledge_base.enabled`, own lease `scheduler:knowledge-version-gc` | `ResourceVersionGCService` |
| Patrol retention | own lease `scheduler:patrol-retention` | `PatrolRetentionService` |
| Recycle-bin purge | `RECYCLE_BIN_RETENTION_DAYS` > 0 | `RecycleBinRetentionService` |
| Execution queue retention | enabled by settings | `ExecutionQueueRetentionService` |
| Due jobs | `scheduler.enabled` | `list_due(now, limit=max_concurrent_jobs)` then `trigger_job` (webhook jobs skipped) |

The lease only reduces duplicate polling. Correctness comes from the job row lock,
deterministic firing ids, Run admission idempotency and the `running` summary guard. If
Redis is unavailable, no replica becomes leader and scheduling pauses until it returns.

**Recycle bin.** Soft-deleted sessions and knowledge bases are purged in batches of
`RECYCLE_BIN_PURGE_BATCH_SIZE` (default 100) once `deleted_at` is older than
`RECYCLE_BIN_RETENTION_DAYS` (default 30; `0` disables automatic purge). Each purge writes
a `recycle_bin.auto_purge` audit record.

Other maintenance runs in separate supervised lanes (`run_maintenance_loop`, every 5 s)
so a slow lane never delays scheduling: `notification-delivery`, `artifact-provenance`,
`execution-usage`, `execution-export` and its cleanup, `execution-recovery`,
`execution-effects`, `execution-definitions`, `comparison-artifact-diff`,
`patrol-recheck`, `execution-object-retention` and `execution-view-cache`.

## Notifications

`NotificationService` (`api/app/application/services/notification_service.py`) has two
outputs:

- **Inbox** rows in `notifications` (`NotificationType`: `job_started`,
  `job_complete`, `job_failed`, `job_cancelled`, `execution_blocked`,
  `approval_waiting`, `approval_expired`, `approval_expired_declined`,
  `approval_expired_extended`, `approval_escalated`, `clarification_waiting`,
  `clarification_expired`, `artifact_final`, `patrol_complete`),
  readable through `GET /api/notifications` and the SSE stream
  `GET /api/notifications/stream`.
- **Deliveries** in `notification_deliveries`, one per channel, with an id derived from
  the owner, idempotency key and channel index so retries of the same event never
  duplicate.

The `notification-delivery` lane claims one delivery at a time (90 s lease, 60 s send
timeout):

| Channel | Transport |
| --- | --- |
| `webhook` | HTTP(S) POST of `{message, user_id, delivery_id}` through the SSRF-safe client (15 s timeout); `Idempotency-Key` header; `X-OpenCitadel-Signature: sha256=<hmac>` when the channel has a secret. URL must be HTTP(S) without credentials. |
| `email` | SMTP via `SMTP_HOST` and related settings; unavailable when `SMTP_HOST` is empty. |
| `mcp` | Calls the configured tool of an MCP integration (`server_id`, `tool_name`, `message_arg`, optional `idempotency_arg`). |

Failures become `retrying` with exponential backoff capped at one hour until
`max_attempts` (5), then `failed`. Stored errors are generic (type name only) so channel
secrets and message bodies never land in `last_error`. A message matching a credential
pattern fails once with `CREDENTIAL_LEAK_BLOCKED` and is never retried.

Channel definitions, including a webhook channel `secret`, are stored as plain JSON in
`scheduled_jobs.notify_channels` and `notification_deliveries.channel`; unlike the
trigger secret they are not encrypted. Use a dedicated low-privilege signing secret.

## Artifacts

`Artifact` (`api/app/domain/models/artifact.py`, table `artifacts`) belongs to a session:
`kind` `doc` (Markdown) or `web` (HTML), `status` `draft` → `updated` → `final`,
`version_refs` (one immutable object key per version) and optional share token. Agents
write them with the `artifact_write` and `artifact_finalize` tools; Patrol writes its
report the same way.

### Write path and provenance

`ArtifactService.write_content` (`api/app/application/services/artifact_service.py`):

1. Locks the artifact. With a producer (`ArtifactProducer`: Run, Activity, generation,
   claim generation) the operation id is deterministic, so a replayed Activity returns the
   already committed version instead of writing twice; reuse with different content is
   rejected.
2. Registers a durable upload intent and uploads to
   `artifacts/{session_id}/{artifact_id}/uploads/{upload_id}` through the object storage
   adapter (COS or MinIO, `STORAGE_PROVIDER`), then reads the object back to verify it.
3. Appends the key to `version_refs` and records an `ArtifactVersionProvenance` row
   (`artifact_version_provenance`) with the `sha256:` content digest. Producer writes are
   `evidence_kind=direct`, `binding_status=pending`; writes without a producer are
   `unknown` / `unavailable` rather than inventing a Run binding.

`ArtifactProvenanceMaintenance`
(`api/app/infrastructure/execution/postgres_artifact_provenance.py`, lane
`artifact-provenance`) turns pending `artifact_production_receipts` into
`RecordArtifactVersionProduced` Run commands, which bind the version to the exact Run
event boundary, or settles them as unavailable. The same lane deletes objects from upload
intents older than one hour that never committed, and retired objects
(`artifact_upload_intents`, `artifact_retired_objects`).

### Reading

- `GET /api/sessions/{session_id}/artifacts` and `GET /api/artifacts/{id}` require the
  session to be visible in the workspace scope.
- `GET /api/artifacts/{id}/content` reads one version (`version`, default latest) with
  `cursor` and `limit_bytes` (4–65536) paging and returns `truncated` and
  `next_cursor`. Historical selection with `run_id`, `step_id` or `at` requires an
  explicit `version` and only returns versions bound at or before that event boundary.
- If the stored object is missing, the service tries to recover the content from
  matching session files or the sandbox and rewrites it.

### Share links

| Action | API |
| --- | --- |
| Create or rotate | `POST /api/artifacts/{id}/share` → `share_token`, `share_url` (`/share/artifact/{token}`), `share_expires_at` |
| Revoke | `DELETE /api/artifacts/{id}/share` |
| Public read | `GET /api/share/artifact/{token}` (no authentication) |

The token is `secrets.token_urlsafe(24)` with a 168-hour TTL; creating again replaces
token and expiry. Creation and revocation write `artifact.share.create` /
`artifact.share.revoke` audit records in the same transaction (only the last four token
characters are logged). Expired or unknown tokens return 404
(`apiErrors.artifact.shareInvalid`). The public route serves the latest stored version;
it is not a historical replay.

### HTML safety

`sanitize_html_for_preview` strips `<script>` elements and inline event handlers on the
server. The UI renders every HTML artifact through `SafeArtifactPreview`
(`ui/src/components/session/safe-artifact-preview.tsx`): an allowlist rebuild inside a
`sandbox=""` iframe with `referrerPolicy="no-referrer"` and a `default-src 'none'` CSP.
The session workbench, execution detail and the public share page
(`ui/src/app/share/artifact/[token]`) use the same component.

## Files

`FileService` (`api/app/application/services/file_service.py`) backs uploads used by
sessions and knowledge bases: `POST /api/files` (storage quota checked first),
`GET /api/files/{id}`, `GET /api/files/{id}/download`, `DELETE /api/files/{id}`. Uploads
are spooled and hashed (`immutable_upload.py`), so each file has a `content_digest` and
`object_identity`; `read_fixed` re-verifies both for pinned reads. Deletion leaves a
retryable tombstone and is refused while a live resource pin references the file unless
forced.

## API reference

| Method and path | Purpose |
| --- | --- |
| `GET /api/scheduled-jobs`, `POST /api/scheduled-jobs` | List; create (webhook jobs return the secret once). |
| `PATCH /api/scheduled-jobs/{id}`, `DELETE /api/scheduled-jobs/{id}` | Update (re-validates spec and resources); delete. |
| `POST /api/scheduled-jobs/{id}/trigger` | Manual firing (job must be enabled). |
| `POST /api/scheduled-jobs/{id}/rotate-secret` | New webhook secret and token if missing. |
| `GET /api/scheduled-jobs/{id}/runs` | Firing history from the Run projection. |
| `POST /api/webhooks/{job_token}` | Signed webhook trigger. |
| `GET /api/notifications`, `POST /api/notifications/{id}/read`, `GET /api/notifications/stream` | Inbox and SSE. |
| `POST /api/notifications/channels/validate`, `POST /api/notifications/channels/test` | Validate a channel; queue a test delivery. |
| `GET /api/notifications/deliveries`, `GET .../deliveries/{id}`, `POST .../deliveries/{id}/retry` | Delivery status and manual retry. |

The UI for jobs is `/automation` (`ui/src/app/automation`).

## Configuration

Operations Policy `scheduler` (`api/app/domain/runtime_policy/operations.py`):

| Field | Default |
| --- | --- |
| `enabled` | `true` |
| `poll_interval_seconds` | 10 |
| `max_concurrent_jobs` | 5 |
| `leader_lease_seconds` | 30 |
| `webhook_idempotency_ttl_seconds` | 600 |

Deployment settings: `RECYCLE_BIN_RETENTION_DAYS`, `RECYCLE_BIN_PURGE_BATCH_SIZE`,
`SMTP_HOST` and the other `SMTP_*` values, `STORAGE_PROVIDER` with the `COS_*` or
`MINIO_*` values, `API_KEY_SECRET` (webhook secrets). See
[deployment](../operations/deployment.md).
