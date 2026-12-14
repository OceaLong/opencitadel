# Security

[中文](security.zh-CN.md)

OpenCitadel treats model output, uploaded files, retrieved text, remote
integrations and sandbox workloads as untrusted. Security is layered: a single
public entry point, authenticated principals bound to one workspace, signed
database claims checked by forced row-level security, isolated sandboxes with
policy-controlled egress, credentials that are only decrypted at send time, and
a signed audit chain plus verifiable evidence. Tool-level authority (risk
tiers, approvals, run grants) is described in [governance](governance.md).

## Trust boundaries

![Trust boundaries](../assets/diagrams/security-trust-boundaries.png)

| Surface | Exposure |
| --- | --- |
| Reverse proxy (`deploy/nginx`) | the only public HTTP/HTTPS port |
| API, UI | internal, behind the proxy |
| Execution kernel | internal; metrics on a private scrape port |
| PostgreSQL, Redis, object storage | internal only |
| Sandbox broker | internal network; only API/kernel hold its bearer token |
| Sandboxes | internal-only sandbox network shared with API, kernel and the egress proxy |
| mcp-runner | its own internal network shared only with the kernel and the egress proxy |
| Ops Collector / Actuator | dedicated ops network joined only by API and kernel, bearer token; Actuator off by default (Compose profile `actuator`) |
| LLM, remote MCP/A2A, web | outbound only, through the SSRF guard or the egress proxy |

- The API accepts identity and commands but does not execute workflow steps; the
  execution kernel runs Activities with its own database role.
- Agent shell, files, code and Chromium run inside sandboxes; in Compose only the
  sandbox broker gets the Docker socket.
- The proxy sends `X-Content-Type-Options: nosniff`, `Referrer-Policy:
  strict-origin-when-cross-origin` and a `Content-Security-Policy` with
  `frame-ancestors 'none'` and `object-src 'none'` (`deploy/nginx/templates/`;
  the HTTPS template adds `Strict-Transport-Security`), and runs with
  `server_tokens off` (`deploy/nginx/nginx.conf`).
- Without a session only CORS preflight, `/api/health/live`, `/api/health/ready`,
  `/api/status`, `/api/auth/*`, public invitation preview/registration, inbound
  webhooks, shared-artifact links, `/.well-known/agent-card.json`, service-key
  routes (`/api/a2a`, `/api/service/...`) and `/api/metrics` (404 when
  `METRICS_TOKEN` is empty, bearer token otherwise) are reachable
  (`api/app/interfaces/endpoints/routes.py`, `api/app/main.py`).

## Authentication

### Sessions

| Item | Behaviour | Code |
| --- | --- | --- |
| Tokens | HS256 JWTs, issuer `opencitadel`, `typ` `access`/`refresh`, `ver` = user `token_version` | `api/app/infrastructure/security/jwt_service.py` |
| Lifetime | access `ACCESS_TOKEN_TTL_SECONDS` (900), refresh `REFRESH_TOKEN_TTL_SECONDS` (30 days) | `api/core/config.py` |
| Key rotation | `JWT_SECRET` signs; `JWT_PREVIOUS_SECRETS` still verify | `jwt_service.py` |
| Cookies | `access_token`, `refresh_token` (HttpOnly) and `csrf_token`, `SameSite=Lax`; named `__Host-…` with `Secure`, `Path=/`, no `Domain` whenever no `COOKIE_DOMAIN` is set and cookies are secure | `api/app/infrastructure/security/cookie.py` |
| CSRF | double submit: unsafe methods with an auth cookie need header `X-CSRF-Token` equal to the cookie (constant-time compare); exempt: `/api/auth/login`, `/register`, `/refresh`, `/api/a2a` | `api/app/interfaces/middleware/csrf.py` |
| Refresh | the stored refresh token is consumed and a new pair issued; a token whose `ver` differs from the user's is rejected | `api/app/application/services/auth_service.py` |
| Principal | every request re-reads the user (must be `active`, `ver` must match) and its team roles | `api/app/interfaces/middleware/auth_context.py` |

`COOKIE_SECURE` defaults to the scheme of the frontend URL and must be true in
production.

**Passwords.** 8–128 characters, not blank. `POST /api/auth/password` (current
password required) and the admin reset `POST /api/admin/users/{user_id}/password`
both bump `token_version`, revoke every refresh token and write an audit row
(`auth.password.change` / `admin.user.password.reset`). There is no
self-service e-mail reset flow.

**Lockout and rate limits.** Login failures are counted per normalized login
input (so an unknown account behaves the same): 5 failures in 15 minutes lock it
for 5 minutes, doubling per further failure up to 1 hour. The counter lives in
Redis and fails open. The rate limiter (`api/app/interfaces/middleware/rate_limit.py`)
keeps separate per-IP and per-credential buckets; `/api/auth/*` uses Operations
`traffic.auth_requests_per_minute` (10), everything else
`traffic.requests_per_minute` (120). It fails closed in production when Redis is
unavailable.

**OAuth.** Google (OIDC) and GitHub are registered only when both client id and
secret are set (`api/app/infrastructure/security/oauth_clients.py`). The callback
requires a provider-verified e-mail (GitHub: the primary *and* verified address
from `/user/emails`). An existing identity signs in; otherwise the account with
that verified e-mail is linked; a new account requires a platform or team
invitation for that address. `redirect` is restricted to safe relative paths.

| Method | Path |
| --- | --- |
| POST | `/api/auth/register`, `/api/auth/login`, `/api/auth/refresh`, `/api/auth/logout`, `/api/auth/password` |
| GET | `/api/auth/me`, `/api/auth/oauth/providers`, `/api/auth/oauth/{provider}/login`, `/api/auth/oauth/{provider}/callback` |

### Roles

| Global role | Meaning |
| --- | --- |
| `admin` | manages users, teams, integrations, Runtime Policy, KEK rotation |
| `user` | personal and team workspaces |
| `auditor` | read-only everywhere: `enforce_auditor_read_only` rejects every non-GET/HEAD/OPTIONS on authenticated routes, RLS never lets an auditor write, auditors cannot decide approvals or use service keys |

## Teams and workspaces

A workspace is either personal (`OwnerScope.personal(user_id)`) or a team
(`OwnerScope.team(user_id, team_id)`); resource rows carry `owner_user_id` or
`team_id`, never both semantics at once. The UI sends `X-Workspace-Id: <team_id>`;
`get_workspace_context` (`api/app/interfaces/auth_dependencies.py`) accepts it
only if the principal has a role in that team (`errors.workspaceAccessDenied`),
otherwise uses the personal scope.

| Team role | Can |
| --- | --- |
| `owner` | everything below, change member roles, dissolve the team; the last owner cannot leave or be removed |
| `admin` | create invitations, remove members, manage approver groups |
| `member` | use team resources |

Invitations expire after 7 days. Platform invitations (`POST /api/admin/invitations`)
grant platform access; team invitations may be bound to an e-mail (new users
register and join in one step, existing users must match the e-mail) or left open
(only existing accounts may accept). Dissolving a team uses strategy
`transfer_to_owner` (default; resources move to an owner's personal space) or
`cascade`, and the choice is audited.

| Method | Path | Notes |
| --- | --- | --- |
| POST / GET | `/api/teams` | create (creator becomes owner) / list mine |
| GET / DELETE | `/api/teams/{team_id}` | detail / dissolve (owner) |
| GET | `/api/teams/{team_id}/members` | |
| PATCH / DELETE | `/api/teams/{team_id}/members/{user_id}` | role change (owner) / remove |
| POST | `/api/teams/{team_id}/leave`, `/api/teams/{team_id}/invitations` | |
| GET / POST | `/api/invitations/{token}`, `/api/invitations/{token}/register` | public |
| POST | `/api/invitations/{token}/accept` | authenticated |

Admins also manage teams under `/api/admin/teams` (`api/app/application/services/team_service.py`).

## Tenant isolation in PostgreSQL

![Tenancy and RLS](../assets/diagrams/security-tenancy-rls.png)

Application repositories filter by `OwnerScope`; PostgreSQL enforces the same
rule again with forced RLS, so a missed ORM filter cannot cross tenants.

**Signed claims.** Each transaction sets transaction-local settings
`app.auth_mode`, `app.user_id`, `app.team_id`, `app.is_admin`, `app.is_auditor`,
`app.request_id`, `app.system_actor` and `app.auth_signature` = HMAC-SHA256 over
the other seven (`api/app/infrastructure/security/db_authorization.py`). The
key is `DATABASE_AUTHORIZATION_SIGNING_SECRET`, falling back to
`SESSION_SECRET`; in production an explicit value must be ≥ 32 characters and
distinct from the other secrets. `opencitadel_authorization_valid()` verifies
the signature inside every policy.

**Database roles** (`deploy/helm/opencitadel/files/postgres/init-app-role.sh`, same
script for Compose):

| Role | Attributes | Used by |
| --- | --- | --- |
| `postgres` (admin) | superuser | initialization only |
| `opencitadel_migration_runtime` | LOGIN, NOINHERIT, NOSUPERUSER, NOBYPASSRLS, CREATE on schema | Alembic migrations, RLS matrix |
| `opencitadel_app` | LOGIN, INHERIT, member of `opencitadel_execution_api` | API |
| `opencitadel_execution_kernel_runtime` | LOGIN, INHERIT, member of `opencitadel_execution_kernel` | execution kernel |

All three runtime names are configurable (`POSTGRES_MIGRATION_USER`,
`POSTGRES_USER`, `POSTGRES_KERNEL_USER`); the init script refuses equal names or
passwords.

**Policy matrix** (`api/app/infrastructure/security/tenant_rls.py`,
`apply_row_level_security`). Every table gets `ENABLE` + `FORCE ROW LEVEL
SECURITY` and four policies; every predicate is wrapped as
`opencitadel_authorization_valid() AND …`, auditors may select everywhere and
never satisfy a write predicate.

| Family | Tables (examples) | Predicate |
| --- | --- | --- |
| Private roots | `sessions`, `memory_entries`, `knowledge_bases`, `files`, `scheduled_jobs`, `patrol_packs`, `integration_secrets` | system/admin, or team row of `app.team_id`, or personal row of `app.user_id` |
| Visibility roots | `inference_models`, `inference_endpoints`, `skills`, `mcp_servers`, `a2a_servers` | as above; `visibility='global'` readable, writable only by admin |
| Team roots | `approver_groups` | rows of the current team; writes system/admin |
| Child tables | `artifacts`, `knowledge_chunks`, `patrol_runs`, `service_api_key_scopes`, … | `EXISTS` on the parent row |
| Execution roots | `execution_events`, `execution_outbox`, `execution_activity_tasks`, `execution_approval_projection`, `execution_delegated_grants`, … | owner predicate, and a present run-grant envelope must be valid |
| Execution views | `execution_view_*`, `artifact_version_provenance`, `execution_usage_facts` | owner predicate |
| Policy control plane | policy revisions, Cedar revisions, `runtime_policy_heads`, `execution_recovery_requests` | system/admin |
| Own-user rows | `service_api_keys`, `oauth_identities`, `refresh_tokens`, `notifications`, `user_quotas` | owner column = `app.user_id`, or system/admin |
| Preferences | `inference_bindings` | `global` readable; `user`/`team` rows by owner or current team |
| Identity | `users`, `team_members` (self); `teams`, `team_quotas`, team `invitations` (members of that team) | reads as listed; writes system/admin (team invitations: team members) |
| Audit | `audit_logs` | write system/admin; read admin/auditor |

`audit_logs`, `execution_events`, `execution_stream_owners` and the policy
revision tables also have immutability triggers (`opencitadel_reject_audit_log_mutation`,
`opencitadel_reject_execution_event_mutation`,
`opencitadel_reject_runtime_policy_revision_mutation`) that reject `UPDATE` and
`DELETE` regardless of role.

### Run grant envelope

On the send path the kernel additionally binds `app.run_id`,
`app.grant_digest`, `app.run_grant_envelope` and `app.run_grant_signature`
(HMAC with domain `opencitadel:p4:run-grant:v1:`, bound to the transaction's
`app.auth_signature`). `opencitadel_run_grant_valid()` checks the MAC first, then
that the grant is current, unrevoked and unexpired and the requester still
active and in the Run's team. The execution-root write policies refuse a
transaction whose envelope is present but invalid; an empty envelope keeps the
plain owner predicate for non-send writers. The envelope binds the transaction to
one Run's grant, not each row; only the run-grant module may set it. Writers
that conflict with an in-flight send (revocation, team removal or deletion, user
deletion)
wait at most 5 seconds and then fail with 409
(`api/app/infrastructure/security/run_grant_authorization.py`).

## Service API keys and A2A

Service keys (`api/app/domain/models/service_api_key.py`) are `sk-…` strings
shown once, stored as SHA-256 hashes with a 12-character prefix, revocable and
rotatable.

| Scope | Grants |
| --- | --- |
| `a2a:invoke` | start A2A tasks, continue/cancel the key's own tasks |
| `runs:read` | read any task of the workspace; continue another task together with `a2a:invoke` |
| `approvals:decide` | decide T0/T1 approvals (must be declared; see [governance](governance.md#who-may-decide-approver_eligibilitypy)) |
| `kb:read:{id}` | accepted at creation; no route consumes it yet |

New keys must declare at least one scope and may be bound to one team the creator
belongs to. Keys minted before scopes existed are `legacy_full` (full previous
behaviour, flagged in the UI, no approval power). `require_service_api_key`
rejects revoked or unknown keys, inactive owners and auditor-owned keys; a
team-bound key works only in its team while the owner is still a member, and an
unbound key only in the owner's personal workspace (`SERVICE_KEY_TEAM_MISMATCH`).

| Method | Path |
| --- | --- |
| GET / POST | `/api/service-keys` |
| POST | `/api/service-keys/{key_id}/rotate` |
| DELETE | `/api/service-keys/{key_id}` |

**Inbound A2A.** `POST /api/a2a` (JSON-RPC, header `X-Api-Key`) supports
`message/send`, `message/stream` (SSE), `tasks/get` and `tasks/cancel`
(`api/app/interfaces/endpoints/a2a_routes.py`); `/.well-known/agent-card.json` is
public. Tasks are A2A sessions running normal Agent execution under the key
owner and the key's workspace. Cancelling a task the key did not start needs a
`legacy_full` key (`SERVICE_KEY_TASK_NOT_STARTED`).

**Outbound MCP/A2A.** MCP and A2A servers are owner-scoped rows
(`/api/integrations/mcp-servers`, `/api/integrations/a2a-servers`). Global
records and tool policies are admin-only; stdio MCP is admin-only because it
starts a process. Global Skills may only reference global integrations.

## Credentials and secrets

**Integration secrets.** MCP `url`/`headers`/`env` values are stored in
`integration_secrets`, Fernet-encrypted under `SECRETS_KEK`
(`api/app/infrastructure/security/kek_cipher.py`); records keep only
`secret://<uuid>` references and reads show `secret://****`. Sending back the
mask keeps the stored value. Each KEK id has a stored key check value
(HMAC of a fixed label, table `integration_secret_keks`), so a wrong key under
a known id fails closed.

**CredentialProxy.** Only `api/app/application/services/credential_proxy.py`
(and mcp-runner start-up) may resolve references; an import-linter contract in
`api/pyproject.toml` keeps every other module away from the resolver.
Plaintext exists only in the values handed to the transport. Tool arguments,
model tool-call arguments and MCP sends are scanned for credential patterns
(`api/app/domain/services/tools/credential_patterns.py`); a hit refuses the
call `CREDENTIAL_LEAK_BLOCKED` before send. Tool results are redacted before
they reach a model context (`safety.secret_scan`).

**KEK rotation.** Set the new `SECRETS_KEK`/`SECRETS_KEK_ID` on every API and
kernel process and move the old pair into `SECRETS_PREVIOUS_KEKS`, then:

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/admin/secrets/kek` | rows still under each previous kek id |
| POST | `/api/admin/secrets/kek/rotate` | `confirm_kek_id` must equal this replica's `SECRETS_KEK_ID`; cluster-wide advisory lock (409 `KEK_ROTATION_IN_PROGRESS`); batched and resumable (`max_rows` per call, repeat until `complete`); re-encrypts integration secrets and the stored evidence signing key; audited as `admin.kek_rotation` |

Remove the old KEK only when usage is empty.

**Other deployment secrets** (`api/core/config.py`):

| Setting | Purpose |
| --- | --- |
| `API_KEY_SECRET`, `API_KEY_SECRET_ID`, `API_KEY_PREVIOUS_SECRETS` | inference endpoint credentials as `v2.<key-id>.<fernet>` envelopes |
| `JWT_SECRET`, `JWT_PREVIOUS_SECRETS` | session tokens |
| `SESSION_SECRET`, `DATABASE_AUTHORIZATION_SIGNING_SECRET` | Starlette session cookie; DB claim HMAC |
| `AUDIT_SIGNING_KEY`, `AUDIT_SIGNING_KEY_ID`, `AUDIT_PREVIOUS_SIGNING_KEYS` | audit chain HMAC and evidence compatibility signature |
| `SECRETS_KEK`, `SECRETS_KEK_ID`, `SECRETS_PREVIOUS_KEKS` | integration secrets, evidence signing key at rest |
| `SANDBOX_TOKEN_SEED` | per-sandbox token `HMAC-SHA256(seed, sandbox_id)` |
| `SANDBOX_BROKER_TOKEN`, `OPS_COLLECTOR_TOKEN` | broker and Ops MCP bearer tokens |
| `EVIDENCE_SIGNING_PRIVATE_KEY_B64`, `EVIDENCE_SIGNING_KEY_ID` | optional preset Ed25519 key (API only) |

In production startup rejects placeholder values; requires `API_KEY_SECRET`,
`AUDIT_SIGNING_KEY`, `JWT_SECRET` and `SESSION_SECRET` to be ≥ 32 characters
and distinct, `API_KEY_SECRET_ID`, `AUDIT_SIGNING_KEY_ID` and `SECRETS_KEK_ID`
to be set, and `SECRETS_KEK` to be present and distinct from them; requires a
≥ 32-character `SANDBOX_TOKEN_SEED` (and `SANDBOX_BROKER_TOKEN` when a broker
URL is set), PostgreSQL and Redis passwords of ≥ 16 characters, non-default
MinIO credentials when `STORAGE_PROVIDER=minio`, and `COOKIE_SECURE=true`. Secrets are masked in
API responses and never enter logs, metric labels, public events, Runtime
Policy revisions or evidence packages.

## Egress

**API and kernel outbound HTTP** (`api/app/domain/utils/outbound_url.py`,
`api/app/infrastructure/security/outbound_http.py`) validates scheme, host, port
(`OUTBOUND_ALLOWED_PORTS`, default `80,443,8080,8443,8090,8091,11434`) and every
resolved address. Private, link-local, metadata and NAT64/translation ranges are
refused unless the exact host is in `OUTBOUND_PRIVATE_HOST_ALLOWLIST`. DNS is
resolved asynchronously and pinned for the connection; redirects are
re-validated.

**Sandbox egress** goes only through the Squid proxy (`deploy/squid/squid.conf`).
The base config denies non-safe ports, CONNECT outside SSL ports, local and
metadata names and private/metadata address ranges (resolved, so DNS rebinding is
denied), then includes the published mode file: the API writes it to
`/etc/squid/opencitadel.d`, and the proxy entrypoint (`deploy/squid/entrypoint.sh`)
validates it and installs the active copy it includes. Operations
`egress_proxy.mode` decides the rest:

- `denylist` (default): everything else is allowed.
- `allowlist`: only `source_access.url_allowlist` hosts and their subdomains;
  an empty list denies all egress.

`EgressPolicyPublisher` (`api/app/application/services/egress_policy_publisher.py`)
renders the include from validated LDH host names (`api/app/infrastructure/egress/squid_config.py`)
and writes it atomically to a shared volume (Compose) or a ConfigMap
(Kubernetes). It never overwrites content rendered from a newer policy head; the
proxy reconfigures only when the file changed and parses. The mode is
deployment-wide, not per workspace. On Kubernetes, NetworkPolicy limits sandbox
egress to the proxy.

## Sandbox isolation

Docker sandboxes (`api/app/infrastructure/external/sandbox/sandbox_container_policy.py`)
run as `1000:1000` with a read-only root, `cap_drop: ALL`,
`no-new-privileges`, `noexec` tmpfs for `/tmp` and `/run`, and the memory, CPU,
PID and TTL limits from the active Operations revision (each create request
carries the revision id; the container is labelled with it). Kubernetes Pods use
the `RuntimeDefault` seccomp profile and optionally
`sandbox.runtime_class_name` (gVisor, Kata); a missing RuntimeClass fails
creation instead of falling back. `SANDBOX_RUNTIME` selects a Docker runtime
(`runsc`, `sysbox-runc`). `sandbox.chromium_sandbox` decides Chromium's own
sandbox: `auto` (default) drops `--no-sandbox` only when
`sandbox.runtime_class_user_namespaces` is true, `enabled` never passes it,
`disabled` always does.

The data-plane bearer token is `HMAC-SHA256(SANDBOX_TOKEN_SEED, sandbox_id)`
(`token.py`): every API/kernel replica derives the same token, the seed never
enters the sandbox, and the sandbox compares in constant time. stdio MCP servers
run in per-integration `mcp-runner` containers or Pods (uid 10001, read-only
root, egress through the proxy); `MCP_STDIO_IN_PROCESS=true` is development only.
See [agent capabilities](agent-capabilities.md) and `sandbox/README.md`.

## Audit chain, evidence and compliance

**Audit chain** (`api/app/domain/services/audit_chain.py`). Each `audit_logs`
row stores `chain_seq`, `prev_hash` and `entry_hash` = HMAC-SHA256
(`AUDIT_SIGNING_KEY` ring) over the canonical entry and the previous hash. The
chain is sharded: `team:<id>`, `user:<id>` or `system`, each starting at a
genesis hash and appended under its own `pg_advisory_xact_lock`, so tenants do
not serialize on one lock. Verification walks each shard; the first broken row
is reported as `first_broken_seq`.

**Evidence packages** (`api/app/application/services/evidence_service.py`) are
deterministic ZIPs (fixed 1980-01-01 timestamps, canonical JSON) built without
an LLM: `manifest.json` with sha256 of every member, governance profile,
redacted audit material, `execution/` (per-Run event structure, per-invocation
contract/tier/policy/approval/preview digests, model-call usage), artifact
metadata/content when authorized, and a PDF summary when the renderer is
available. `include_content=true` adds sanitized, secret-scanned bodies up to
`EVIDENCE_MAX_CONTENT_BYTES` (default 1 MiB, max 64 MiB).

Signing: `signatures.json` holds an Ed25519 signature (key ring
`evidence_signing_keys`; private key encrypted under `SECRETS_KEK` or preset via
`EVIDENCE_SIGNING_*`; held only by the API) and the compatibility HMAC
(`chain-signature.txt`). With `anchor=true` and `EVIDENCE_ANCHOR=rfc3161` or
`transparency_log` (`EVIDENCE_ANCHOR_URL`), a receipt over
`sha256(manifest.json)` is stored in `anchor/receipt.bin` and
`anchor/receipt.json`; a failed anchor marks the manifest `anchor_unavailable`
and the export continues. `scripts/verify_evidence_package.py` verifies offline
against keys from `GET /api/compliance/signing-keys` (exit 0 verified, 1
failed, 2 usage, 3 not fully trusted). A valid signature proves the bytes are
unchanged, not that the chains verified; chain results are inside the manifest.

**Compliance report.** `GET /api/admin/compliance/report` maps controls of
`djbh2.0` (等保 2.0) and `iso27001` (ISO/IEC 27001:2022) to evaluators
(`api/app/domain/services/compliance/control_mapping.py`); filters `framework`,
`start`, `end`; `format=json|md|pdf` (PDF unavailable → 501
`apiErrors.compliance.pdfUnavailable`).

| Method | Path | Access |
| --- | --- | --- |
| GET | `/api/admin/audit`, `/api/admin/audit/logs/{log_id}`, `/api/admin/audit/summary`, `/api/admin/audit/export` | admin / auditor |
| GET | `/api/admin/audit/verify-chain`, `/api/admin/audit/verify-chain/sessions/{session_id}` | admin / auditor |
| GET | `/api/admin/evidence/sessions`, `/api/admin/evidence/sessions/{session_id}/package` | admin / auditor; every export attempt audited as `evidence.package.export` before bytes are returned |
| GET | `/api/admin/governance/overview`, `/api/admin/governance/sessions/{session_id}/profile` | admin / auditor |
| GET | `/api/admin/compliance/report` | admin / auditor |
| GET | `/api/compliance/signing-keys` | authenticated |

## Operational notes

- Production needs NetworkPolicy, Redis authentication, secure cookies, narrow
  `TRUSTED_PROXY_CIDRS` (broad ranges overlapping the pod/sandbox network are
  rejected, otherwise a sandbox could forge `X-Forwarded-For`) and distinct
  database credentials per role.
- Never regenerate keys when restoring a database; rotate with the
  previous-secret rings instead (`JWT_PREVIOUS_SECRETS`,
  `API_KEY_PREVIOUS_SECRETS`, `AUDIT_PREVIOUS_SIGNING_KEYS`,
  `SECRETS_PREVIOUS_KEKS`).
- Enable etcd encryption at rest on clusters that run stdio integrations: the
  per-runner Secret holds resolved credentials.
- Archive `GET /api/compliance/signing-keys` output; it is the trust anchor for
  offline evidence verification.
- Any hash, RLS, signature or decryption error fails closed; investigate rather
  than bypass.

Related: [governance](governance.md), [execution kernel](execution-kernel.md),
[deployment](../operations/deployment.md), [observability](../operations/observability.md).
