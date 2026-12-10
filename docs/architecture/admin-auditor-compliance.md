# Admin, Auditor, and Compliance

[简体中文](admin-auditor-compliance.zh-CN.md)

Administration and audit are separate authorities. Administrators manage
platform resources; auditors read governance and evidence but cannot mutate
product or execution state.

## Read models

The compliance UI consumes formal, owner-scoped projections:

- session metadata and frozen Operator scope/domains;
- Run family, state, creation, and terminal time;
- approval request, decision, actor, subject, and feedback;
- Activity type, state, attempt, and sanitized failure code;
- execution-event and audit-chain verification status;
- patrol findings and remediation outcomes.

These views do not reconstruct workflow state from UI events or audit text.
Run, approval, and Activity rows come from the formal execution projections;
the audit chain supplies independent action evidence.

## Main endpoints

- `GET /api/admin/governance/overview`: approval backlog/outcomes, daily
  approval requests and Activity failures, patrol trend, remediation status,
  audit-chain status.
- `GET /api/admin/governance/sessions/{id}/profile`: one session's Run,
  approval, Activity, and verified-chain timeline.
- `GET /api/admin/evidence/sessions`: eligible sessions with event counts.
- `GET /api/admin/evidence/sessions/{id}/package`: signed, redacted evidence
  archive; query parameters `include_content` (attach sanitized bodies) and
  `anchor` (request a timestamp anchor). Every export attempt, including 404s and
  failures, is audited as `evidence.package.export` with both parameters, the
  outcome, `content_bytes`, `content_truncated` and the package sha256; if the
  audit write fails no package is returned.
- `GET /api/compliance/signing-keys`: the evidence signing public keys (the
  trust anchor for offline verification).
- `GET /api/admin/audit/verify-chain`: platform chain verification.
- `GET /api/admin/audit/verify-chain/sessions/{session_id}`: session chain verification.
- `GET /api/admin/compliance/report`: aggregate compliance report with `framework`,
  `start`, `end`, and `format=json|md|pdf` filters. Unavailable PDF rendering
  returns HTTP 501 with `apiErrors.compliance.pdfUnavailable`.

Cross-owner session access is resolved server-side under auditor authority;
ordinary users cannot use these endpoints to enumerate foreign resources.

## Evidence package

The package is built by server code without an LLM. ZIP members use a fixed
timestamp (1980-01-01) and the JSON under `execution/` is canonically encoded
(sorted keys, compact), so those files are byte-identical across exports of the
same data; the manifest `generated_at` and the audit material (including the
previous export's audit record) change, so the whole package is not. It includes a manifest,
governance profile in JSON/Markdown, audit material, artifact metadata/content
when authorized, and a PDF summary when the renderer is available. Audit and
governance export data is redacted; authorized artifact bytes are included as
content and are not passed through that profile redactor. The manifest includes
session metadata, chain verification results, and file digests; its HMAC
signature supports offline integrity checks.

The `execution/` directory (always present; empty when the session has no
Run): `runs/{run_id}/events.json` holds the structural fields of the formal
public event stream (free text is listed by field name in `omitted_fields`; at
most 5000 events per Run, then `truncated`); `invocations/{invocation_id}.json`
holds contract/argument/target/result digests, the policy evaluation (tier,
policy revision digest, matched policy ids), approval decisions, preview digest
and input/output body digests; `model_calls/{activity_id}.json` holds usage and
payload digests. With `include_content=true`, `content/{digest}.json` adds the
captured bodies after `sanitize_content` and a per-string secret scan
(including JSON strings and escaped JSON; a single string over 512 Ki
characters is replaced by `[REDACTED:oversized]`), bounded in total by
`EVIDENCE_MAX_CONTENT_BYTES` (default 1 MiB, at most 64 MiB); beyond the budget
only references remain and the manifest marks `execution.content_truncated` /
`content_omitted`. Internal references (object-store keys, provider locators,
decision payloads) never leave. The manifest adds `execution` and `anchor`, and
`file_hashes` is sorted by name. Patrol evidence packages use the same builder
and therefore carry `execution/` (without bodies) and these manifest fields.

Signing and anchoring (phase 4): `manifest.json` is signed with Ed25519
(`signatures.json`, keys in `signing-keys.json`; key generated on first API
start and stored under `SECRETS_KEK`, or preset through the API-only
`EVIDENCE_SIGNING_*` settings) alongside the compatibility HMAC
(`chain-signature.txt`). With `anchor=true` and `EVIDENCE_ANCHOR=rfc3161` or
`transparency_log`, a receipt over `sha256(manifest.json)` is added under
`anchor/`; a failed anchor never blocks the export: the manifest says
`anchor_unavailable` and `evidence_anchor_unavailable_total` increments.
`scripts/verify_evidence_package.py` verifies a package offline against trusted
public keys (exit 0 verified, 1 failed, 2 usage, 3 not fully trusted); the trust
model and options are in [deployment](../operations/deployment.md#configuration-and-secrets).

Missing optional PDF support does not change the source evidence; the package
records the omission. A failed chain check is recorded in the profile/manifest
and the export can still be generated and signed. A valid package signature
proves the exported bytes have not changed; it does not prove the event or
audit chain passed verification.

## UI

- `/admin/governance` shows platform trends.
- `/admin/compliance` lists evidence sessions and exports.
- `/admin/compliance/sessions/[sessionId]` renders the formal governance
  profile.
- `/admin/audit` provides audit search and chain verification.

Auditor views hide all mutation controls. Admin mutation routes still require
CSRF protection, explicit role checks, scope validation, and append-only audit
recording.
