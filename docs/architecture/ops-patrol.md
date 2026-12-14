# Ops Patrol architecture

[中文](ops-patrol.zh-CN.md)

Ops Patrol is OpenCitadel's evidence-first infrastructure check. A **Patrol Pack** declares what to probe and which thresholds apply; a separately deployed, read-only **Ops Collector** gathers the observations; the server evaluates every assertion deterministically and persists check results, Findings, a report and a signed evidence package. An optional **Ops Actuator** adds exactly three registered write actions (restart, scale, rollback) that run only inside a formal, policy-evaluated and (by tier) human-approved `remediation` Run, followed by an automatic recheck.

No model decides a pass/fail verdict and no model receives a Collector or Actuator tool. Patrol validation, Patrol execution, scheduled firings, remediation and recheck all run as Runs of the universal [execution kernel](execution-kernel.md); there is no Patrol-specific queue.

| Concern | Code |
| --- | --- |
| Domain contracts (Pack, Run, Check, Finding, Remediation) | `api/app/domain/models/patrol.py` |
| Deterministic assertion engine | `api/app/domain/services/patrol_assertion_engine.py` |
| Pack lifecycle and validation | `api/app/application/services/patrol_pack_service.py` |
| Run admission, finalization, recheck settlement | `api/app/application/services/patrol_run_service.py` |
| Collector client (capabilities, dry run, collect) | `api/app/application/services/patrol_collector_validator.py` |
| Kernel Activities `patrol.execute` / `patrol.validate` | `api/app/application/execution/activities/patrol.py` |
| Workflow plan for `patrol` / `remediation` families | `api/app/application/execution/decisions/patrol.py` |
| Remediation lifecycle | `api/app/application/services/patrol_remediation_service.py` |
| Remediation Activity `remediation.execute` | `api/app/application/execution/activities/remediation.py` |
| Report / evidence ZIP / retention | `patrol_report_service.py`, `patrol_evidence_service.py`, `patrol_retention_service.py` (same directory) |
| Built-in templates | `api/app/application/patrol_templates/` |
| HTTP routes | `api/app/interfaces/endpoints/patrol_routes.py` |
| Collector service | `ops-collector/src/opencitadel_ops_collector/` |
| Actuator service | `ops-actuator/src/opencitadel_ops_actuator/` |

## Read path

![Ops Patrol read path](../assets/diagrams/patrol-read-funnel.png)

Each layer narrows what can reach the next one:

1. **Raw signals.** The Collector's ServiceAccount can only `get/list/watch` workload, Pod, log, event, Service, PVC, Job and CronJob objects in allowed namespaces plus Nodes (`deploy/kustomize/ops-collector/rbac.yaml`). HTTP, TLS, Prometheus, backup and TCP targets exist only if an administrator registered them in Collector environment variables.
2. **Collector allowlist.** Nine fixed MCP tools (`get_capabilities` plus eight probes). Probes accept registered ids (`query_id`, `probe_id`, `backup_id`, `dependency_id`) or an allowlisted namespace, never a raw URL, PromQL, path or command. Output is redacted (`redaction.py`), bounded (`limits.py`: 64 KiB, 200 rows/items, 32 768 chars per string by default) and wrapped in a `CollectorEnvelope` with status `ok | error | unavailable | denied`, a stable `CollectorErrorCode`, and evidence items whose `sha256` is the digest of the canonical `data` JSON (`contracts.py: evidence_for`).
3. **Platform gate.** `MCPPatrolCollectorValidator.collect` calls only the probe tool named by each enabled check, with the Pack's frozen arguments and `defaults.timeout_seconds`. `PatrolRunService.finalize_run` then rejects unknown or duplicate check ids, more than `max_evidence_items` evidence refs, and evidence whose `target_ref` differs from the Pack; it marks an evidence ref `verified` only when its `sha256` equals the server's own hash of the observation and its `ref` starts with `collector://evidence/`. The verification flag is never accepted from input.
4. **Assertion engine.** `PatrolAssertionEngine.evaluate` reads fields through a safe `$.a.b` path subset and applies one of 14 operators. Numeric comparisons require the same type on both sides (booleans never count as numbers); a missing field fails the assertion.
5. **Findings.** Every `warn`, `fail` or `error` check result produces or refreshes a Finding keyed by a fingerprint.
6. **Outputs.** A Markdown report artifact, Prometheus metrics, an in-app notification plus optional external channels, a downloadable signed evidence ZIP, and, for Kubernetes checks, the option to propose a remediation.

## Patrol Pack

A Pack (`patrol_packs`) is owned by a user or team workspace, references one MCP server record (`mcp_server_id`, the Collector) and holds a versioned `PatrolPackConfig`:

| Field | Contract |
| --- | --- |
| `schema_version` | `1` |
| `target_ref` | Must equal the Collector's `OPS_COLLECTOR_TARGET_REF`; evidence with another `target_ref` is rejected |
| `timezone` | IANA name |
| `schedule` | `cron` must be daily `minute hour * * *`; `enabled` defaults to `false` |
| `scope` | `cluster`, 1–50 unique `namespaces`, `environment` in `dev`/`staging`/`production` |
| `defaults` | `timeout_seconds` 1–120 (30), `run_timeout_seconds` 1–1800 (900), `max_evidence_items` 1–50 (10) |
| `checks` | 1–100 checks, unique kebab-case ids, at least one enabled |
| `notify_channels` | Up to 10 channels reusing the scheduled-job channel model (MCP, webhook, email); empty means in-app only |

A check names one probe (`tool`, `args`, `output_schema_hash`), one or more assertions, `severity_on_fail` (`warning`/`critical`), `required_evidence` (subset of `summary`, `resource_refs`, `raw_probe_response`, `log_excerpt`, `metric_sample`, `tls_chain`, `backup_metadata`, `collector_result`) and an optional `runbook_ref`.

Assertion operators: `eq`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `contains`, `regex`, `empty`, `not_empty`, `age_lt_seconds`, `age_lte_seconds`. A `regex` is limited to 256 characters and may not use lookaround or backreferences. Each assertion fails as `warn` or `fail` (`status_on_failure`).

Two built-in templates are loaded by `load_patrol_template` (`api/app/application/patrol_templates/__init__.py`); request `config` keys override top-level template keys, and every probe that has a `namespace` argument is rewritten to the first scope namespace:

| Template id | Checks |
| --- | --- |
| `kubernetes-baseline-v1` (default) | 10 checks: workload availability, restart spike, pending/failed/stale workloads, warning events, node/PVC pressure (`pvc-utilization` query), 5xx ratio (`app-5xx-ratio`), TLS expiry (`primary-tls`), backup freshness (`primary-database`), dependency health (`primary-dependencies`), endpoint health (`primary-endpoint`) |
| `compose-services-baseline-v1` | `http_probe` health/status/latency/body-fingerprint checks on `primary-endpoint` and `demo-console`, plus `dependency_status` on `primary-dependencies` and `demo-console-tcp` |

### Pack lifecycle

| Status | Entered by | Notes |
| --- | --- | --- |
| `draft` | create, any edit, or a passing validation | An edit requires the current `version`, increments it, clears validation and disables the linked scheduled job |
| `validating` | `POST .../validate` after static checks pass | Admits a `patrol` Run (`operation=validate`) |
| `invalid` | failed static or live validation, or the validation Run ended without a result | `validation_summary.errors` lists the reasons (`Validation Run terminated: <code>` when the kernel Run failed or was cancelled) |
| `active` | `POST .../activate` | Allowed only when `last_validated_version == version` and the summary is `ok`; enables the scheduled job if `schedule.enabled` |
| `paused` | `POST .../pause` | Disables the scheduled job |

Deletion is a soft delete and is allowed only from `draft`, `invalid` or `paused`.

**Static validation** (`_validate_static`) fails when the MCP server is disabled; when `get_capabilities` or any enabled probe tool lacks a tool policy of exactly `capability=integration_read`, `effect=read_only`, `idempotency=safe`, `approval=never`; when a probe `namespace` is outside `scope.namespaces`; or when probe args contain `url`, `promql`, `query`, `command` or `script`.

**Live validation** runs inside the kernel (`PatrolValidationActivityHandler`): it calls `get_capabilities`, then a read-only dry run that invokes each distinct `(tool, args)` pair once. The Pack becomes valid only if the dry run is all `ok`, every enabled probe tool is in `enabled_tools`, and each check's `output_schema_hash` equals the Collector's advertised hash. `overall_capability_hash` and `enabled_tools` are stored in `validation_summary`; a stale result (version or validation run changed) is discarded.

## Patrol Run

| Status | Meaning |
| --- | --- |
| `running` | Admitted; a trigger writes the Run directly in `running` (`queued` exists in the enum and is treated as active) |
| `completed` | All enabled checks passed |
| `completed_with_findings` | At least one `warn`, `fail` or `error` |
| `failed` | The kernel Run ended (`RunFailed`) before finalization; the formal projector writes the status and `summary.error_code` (the kernel failure code). No check results or Findings are synthesized |
| `cancelled` | `POST /api/patrol-runs/{id}/cancel` (also submits a `CancelRun` command), or the projector on `RunCancelled` |

Trigger types: `manual` (requires an `Idempotency-Key` header; a reused key returns the existing Run), `schedule` (the scheduled job admits an `automation` Run whose child is the `patrol` Run), `replay` (only when the deployment sets `PATROL_FIXTURE_REPLAY_ENABLED` and `ENV` is not `production`), and `remediation` (recheck). Admission fails when the Operations Policy has `patrol.admission=paused`, when the Pack is not `active`, when it already has a `queued`/`running` Run (also enforced by the partial unique index `uq_patrol_runs_active_pack`), when no validated capability hash exists, or when the session quota is exhausted.

Admission copies the Pack into an immutable `pack_snapshot` (config, MCP server id, capability hash, enabled tools, owner/team). `PatrolExecutionActivityHandler` loads the snapshot, collects, and calls `finalize_run`, which:

- rejects a capability hash that differs from the snapshot (`collectorCapabilityMismatch`);
- evaluates every configured check (a missing enabled result is `error`/`RESULT_MISSING`; a non-`ok` probe is `error` with the Collector's error code, `PROBE_FAILED` when it has none, or `COLLECTOR_CALL_FAILED` when the MCP call itself failed; missing or unverified required evidence is `error`/`EVIDENCE_INCOMPLETE`); these errors always have `warning` severity, assertion failures use `warn`→`warning` or `fail`→`severity_on_fail`; disabled checks are `skipped`;
- writes `patrol_check_results`, upserts Findings, settles a linked remediation if this is a recheck, computes counts and `evidence_completeness` (share of non-skipped checks with complete evidence), completes the Session and queues the terminal notification, all in one transaction;
- afterwards renders the report into a `doc` artifact named `patrol-{run_id}.md` (headings are in Chinese) and records metrics. An output failure is stored in `summary.output_error` and never changes the verdict.

The Activity is declared idempotent: finalization is keyed by `submission_idempotency_key` and returns the completed Run unchanged on replay.

## Findings

A Finding fingerprint is `sha256` of `[pack_id, check_id, target_ref, "", first assertion id or error code]` (`patrol_fingerprint`). If an `open` Finding with the same fingerprint exists it is moved to the new Run, `occurrence_count` increments and `last_seen_at`, severity and summary are refreshed; otherwise a new Finding opens. Operators move Findings to `acknowledged`, `resolved` or `false_positive` (reason mandatory). Opening a Run detail as a non-auditor sets `first_reviewed_at`; `GET /api/patrol-packs/{id}/metrics` reports 30-day sample size, scheduled success rate, Finding and false-positive counts, and median review minutes.

## Evidence package

`GET /api/patrol-runs/{id}/evidence` (`PatrolEvidenceService.build_package`) starts from the Run Session's evidence package, drops its manifest and signatures, and adds `patrol/run.json`, `patrol/pack-snapshot.json`, `patrol/check-results.json`, `patrol/findings.json`, `patrol/report.md` and `patrol/evidence-index.json`. `manifest.json` carries `schema_version`, Run and Session ids, `generated_at`, the SHA-256 of every member (including `signing-keys.json`) and `signing_key_id`. `signatures.json` holds an Ed25519 signature from the active `evidence_signing_keys` key (generated by the API on first start unless preset), plus an HMAC-SHA256 over the exact manifest bytes keyed by `AUDIT_SIGNING_KEY`; `chain-signature.txt` repeats the HMAC. Each download writes a `patrol_evidence_downloaded` audit row with the manifest digest. See [security](security.md) for the signing key ring.

## Remediation

![Approved remediation sequence](../assets/diagrams/patrol-remediation-sequence.png)

### Proposal

`POST /api/patrol-findings/{finding_id}/remediations` with `{action, params, workload?}` calls `PatrolRemediationService.propose`, which requires:

- an `open` or `acknowledged` Finding and no non-terminal remediation for it (also the partial unique index `uq_patrol_remediations_active_finding`);
- a check whose probe tool starts with `k8s_`; all other probes have no actions;
- `params` within the whitelist: `restart_workload` and `rollback_workload` take none, `scale_workload` requires a positive integer `replicas`;
- a `namespace` in the probe args and a workload from the request override or the probe's `workload` argument (kind from the probe's `kind` argument, default `Deployment`);
- an enabled MCP server named exactly `ops-actuator` with global visibility (looked up with `get_by_name` and no workspace scope) that returns a non-empty `overall_capability_hash` and whose capability manifest has `schema_version` 2, the Pack's `target_ref`, an `effect_contract` (`version` 2, `execute`, `resolve=get_operation`, `target_identity=get_target`), and the requested action plus `get_operation`/`get_target` in `enabled_tools`;
- a `get_target` answer that matches the namespace, workload, kind and `target_ref` and returns the current UID.

The service then freezes the operation identity: `idempotency_key = rem:{id}`, `actuator_operation_id = id`, the Actuator capability hash, target UID and `actuator_payload_digest` (SHA-256 of `action, target_ref, namespace, workload, kind, target_uid, parameters`). If the Operations Policy has `patrol.remediation=disabled` the proposal is refused. The remediation is evaluated by the policy engine (see [governance](governance.md)) as the proposing user in the proposing workspace; `deny` refuses it. A read-only `plan_operation` call produces a plan (`before_snapshot`, `planned_patch`, `impact_summary`, `plan_digest` over action, target, capability hash, baseline `uid/generation/replicas/template_sha256` and patch); when the plan is unavailable and the tier is T2 under `require_preview`, the proposal is refused with `PREVIEW_REQUIRED`. Finally a Session and a `remediation` Run (parent and correlation = the Patrol execution Run) are admitted with the frozen verdict and plan in its digest-bound input.

### Approval routing

`patrol_plan` (`decisions/patrol.py`) routes the single `remediation.execute` step by the recorded tier: T0 runs without approval; T1/T2 request approval with the plan card (digest and a sanitized, credential-redacted summary of at most 2048 characters); T3 requests none and the Activity denies it; an unreadable verdict fails closed as `POLICY_UNAVAILABLE`. A rejected or expired approval never reaches the Activity, so the Actuator call count stays zero.

### Execution

The Activity is not idempotent: once the operation was claimed or left the effect journal's `prepared` state, a re-run goes straight to recovery. Before the first send, `RemediationActivityHandler` checks, in order: `patrol.remediation` is `enabled` (`propose_only` allows proposals but not execution); no kill-switch entry matches the remediation Run or the Patrol execution Run; a second policy evaluation equals the recorded verdict (otherwise `POLICY_DRIFT`); the approved plan is recomputed and unchanged (a changed plan raises `TOOL_PREVIEW_CHANGED` with a new card for re-approval, bounded by the preview change limit; a recompute that fails is the retryable `TOOL_PREPARATION_FAILED`, never drift); the write arguments contain no credential-shaped values (`CREDENTIAL_LEAK_BLOCKED`). `PatrolRemediationService.execute` then recomputes the parameter hash (`PARAMS_TAMPERED`), requires the live Actuator capability hash to equal the baseline (`CAPABILITY_DRIFT`), claims the proposal `proposed → executing` under a row lock, and sends exactly one write through the kernel effect store with `provider_identity=ops-actuator`.

The Actuator response is accepted only as a bound receipt: the envelope and receipt must repeat the operation id, payload digest, key digest, target and action, and the referenced `actuator://operations/{id}/receipts/{rev}` evidence must hash to the receipt and be unexpired. Outcomes:

| Remediation status | Meaning |
| --- | --- |
| `proposed` | Waiting for approval |
| `executing` | Send claimed |
| `executed` | Receipt `applied` with after-observation; recheck pending |
| `unknown` | Outcome not proven (`ACTUATOR_OUTCOME_UNKNOWN` lost response, `ACTUATOR_RECEIPT_INVALID`, `ACTUATOR_RESOLVE_UNAVAILABLE`, `ACTUATOR_RESULT_MATERIAL_MISSING` applied without after-observation, contradictory evidence `ACTUATOR_EVIDENCE_CONFLICT`); only `get_operation` may resolve it, issued by the kernel effect reconciler (lane `execution-effects`), never a second write |
| `verified` | Recheck passed; the original Finding is `resolved` by `system:remediation` |
| `failed` | Receipt `not_applied`, rejected before send (`PARAMS_TAMPERED`, `CAPABILITY_DRIFT`, `CREDENTIAL_LEAK_BLOCKED`, ...), the remediation Run terminated while `executing`, or recheck failed/aborted |
| `cancelled` | The remediation Run ended while still `proposed` (approval rejected or expired, Run cancelled); the projector writes it, with `not_sent` for a declined approval |

### Recheck

On `executed`, `_ensure_recheck` admits a Patrol Run with `trigger_type=remediation` and idempotency key `recheck:{remediation_id}`, using the original Run's `pack_snapshot` and capability hash (Pack edits cannot change the question). Dispatch retries up to 5 times with backoff `30 × 2^(n-1)` seconds (a failed dispatch records `recheck_dispatch_failed`); the kernel lane `patrol-recheck` (`reconcile_rechecks`) dispatches stranded rechecks and settles rechecks the projector ended, and `POST /api/patrol-remediations/{id}/retry-recheck` resets the counter and forces one. Settlement compares only the remediated check: `pass` → `verified`; otherwise `failed` with `recheck_failed`, `recheck_definition_mismatch`, `recheck_result_missing`, or `recheck_aborted` when the recheck Run fails or is cancelled.

## Ops Actuator contract

The Actuator (`ops-actuator/`) exposes `get_capabilities`, `get_target`, `get_operation`, `plan_operation` (all read-only) and the writes `restart_workload`, `scale_workload`, `rollback_workload`. Every write requires `idempotency_key`, `operation_id`, `payload_digest` and `target_uid`; it is refused unless the namespace is allowlisted, the workload is registered with the same kind (rollback: Deployments only), `replicas` is within the registered bounds, and the digest recomputes. A ConfigMap journal in `OPS_ACTUATOR_JOURNAL_NAMESPACE` stores the binding and prepared patch before sending; a per-target gate serializes operations; the patch carries `opencitadel.io/operation-id` and `opencitadel.io/payload-digest` annotations and is conditional on the original UID and `resourceVersion`. Receipts are never deleted. Details: [ops-actuator/README.md](../../ops-actuator/README.md).

## Tenant isolation

- `patrol_packs` is a private-root table under PostgreSQL row-level security; `patrol_runs`, `patrol_check_results`, `patrol_findings` and `patrol_remediations` inherit visibility through their parent (`api/app/infrastructure/security/tenant_rls.py`).
- The repository additionally filters by owner scope: a team workspace sees its team's Packs, a personal workspace only the user's Packs without a team (`db_patrol_repository.py`).
- Pack creation and edits resolve the Collector with the caller's scope; a server the workspace cannot see is `targetScopeDenied`.
- All write routes depend on `require_non_auditor`; auditors can read Runs and download evidence, and their reads do not set `first_reviewed_at`.
- Each Collector/Actuator deployment is one `target_ref`; a Pack can only consume evidence stamped with its own `target_ref`.

## Retention

`PatrolRetentionService.cleanup` runs from the execution kernel's scheduler loop under the `PATROL_RETENTION_LEASE_KEY` lease and reads `patrol_retention` from the active Operations Policy:

| Key | Default | Range | Effect |
| --- | --- | --- | --- |
| `run_days` | 30 | 1–90 | Delete finished Runs older than this |
| `finding_days` | 30 | 1–90 | Delete Findings last seen earlier that are not `open`/`acknowledged` |
| `collector_evidence_days` | 7 | 1–90 | Empty `evidence_refs` of older check results |
| `cleanup_batch_size` | 100 | 1–1000 | Rows per category per tick |

Rows referenced by an open/acknowledged Finding or a non-terminal remediation are never touched. Audit rows are outside Patrol retention.

## Operations Policy switches

| Key | Values | Default |
| --- | --- | --- |
| `patrol.admission` | `accepting`, `paused` | `accepting` |
| `patrol.remediation` | `disabled`, `propose_only`, `enabled` | `disabled` |

Both are read with `require_fresh=True` at the moment of use (admission, proposal, send), so a new revision takes effect without restart.

## HTTP API

All routes are under `/api` and require an authenticated workspace context; mutating routes reject auditors.

| Method and path | Purpose |
| --- | --- |
| `GET/POST /patrol-packs` | List / create (`template_id`, or full `config`) |
| `GET/PATCH/DELETE /patrol-packs/{id}` | Read / edit with `version` / soft delete |
| `POST /patrol-packs/{id}/validate`, `/activate`, `/pause` | Lifecycle |
| `POST /patrol-packs/{id}/trigger` | Manual Run; `Idempotency-Key` header required |
| `GET /patrol-packs/{id}/metrics` | 30-day product metrics |
| `GET /patrol-runs`, `GET /patrol-runs/{id}` | List (filters `pack_id`, `status`, `created_from`, `created_to`) / detail with check results and Findings (`allowed_actions`) |
| `GET /patrol-runs/{id}/evidence` | Signed ZIP |
| `POST /patrol-runs/{id}/cancel`, `/replay` | Cancel / fixture replay |
| `POST /patrol-findings/{id}/acknowledge`, `/resolve`, `/false-positive` | Finding decisions (`reason`) |
| `POST /patrol-findings/{id}/remediations` | Propose |
| `GET /patrol-runs/{id}/remediations`, `GET /patrol-remediations/{id}` | Read remediations |
| `POST /patrol-remediations/{id}/retry-recheck` | Force recheck dispatch |

## Observability

| Metric | Labels |
| --- | --- |
| `opencitadel_patrol_runs_total` | `status`, `trigger_type` |
| `opencitadel_patrol_run_duration_seconds` | — |
| `opencitadel_patrol_check_results_total` | `check_id`, `status` |
| `opencitadel_patrol_findings_total` | `severity`, `status` |
| `opencitadel_patrol_evidence_completeness_ratio` | — |
| `opencitadel_patrol_collector_errors_total` | `code` |
| `governance_remediation_transitions_total` | `to_status` |

The `opencitadel_patrol_*` metrics are recorded when a Run is finalized; Runs that the projector marks `failed` or `cancelled` are not counted.

Audit actions include `patrol_pack_*`, `patrol_run_triggered`, `patrol_result_submitted`, `patrol_run_finalized`, `patrol_run_cancelled`, `patrol_run_review_started`, `patrol_finding_decided`, `patrol_evidence_downloaded`, `patrol_remediation_proposed`, `patrol_remediation_policy_denied`, `patrol_remediation_executing`, `patrol_remediation_operation_observed`, `patrol_remediation_rejected_before_send` and `patrol_remediation_recheck_*`. See [observability](../operations/observability.md).

## Related

- Deployment and runbook: [operations/ops-patrol.md](../operations/ops-patrol.md)
- Walkthrough: [tutorials/06-ops-patrol.md](../tutorials/06-ops-patrol.md)
- Services: [ops-collector](../../ops-collector/README.md), [ops-actuator](../../ops-actuator/README.md), fixture lab [demo/patrol](../../demo/patrol/README.md)
