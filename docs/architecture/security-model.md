# Security Model

[简体中文](security-model.zh-CN.md)

OpenCitadel assumes model output, uploaded content, retrieved text, remote
integrations, and sandbox workloads are untrusted. Security controls are
enforced by typed command admission, capability narrowing, durable approval,
database isolation, sandbox boundaries, and verifiable evidence.

## Trust boundaries

![security boundaries](../assets/diagrams/security-boundaries.png)

- Only the reverse proxy is public. API, kernel metrics, PostgreSQL, Redis,
  object storage, broker, sandboxes, Collector, and Actuator stay private.
- API accepts identity and commands but does not execute workflow steps.
- The execution kernel calls providers using a separate database role.
- Agent code, shell, files, and Chromium execute inside sandbox isolation.
- Only the broker receives Docker socket access in Compose.

## Identity, authorization, and tenant isolation

Session JWTs and service API keys resolve a `Principal`. Workspace selection
creates an immutable `AuthorizationContext` and `OwnerScope`. Personal and team
resources are mutually exclusive scopes. Application repositories filter by
scope, while transaction-local PostgreSQL settings enforce forced RLS as a
second boundary.

Runtime database users are non-superuser and cannot bypass RLS. Owner-scoped
tables use `ENABLE ROW LEVEL SECURITY` plus `FORCE ROW LEVEL SECURITY`; this
includes `inference_bindings` as well as execution and product resources.
Forced RLS also covers the identity, tenant, and audit tables so a compromised
application role cannot read across tenants even by bypassing the ORM filter:
`users`, `teams`, `team_members`, `invitations`, `oauth_identities`,
`refresh_tokens`, and `audit_logs`. Identity-owned rows (`refresh_tokens`,
`oauth_identities`) are visible only to their `owner_user_id`; `users`/`teams`
require the caller to be the row or an accepted member. `audit_logs` grants
`SELECT` only to system, admin, or auditor contexts and permits no `UPDATE` or
`DELETE`, so append-only is enforced in the database itself rather than only in
application code. The migration role owns schema changes; the API and execution
kernel receive only required DML. Owner-scoped execution rows freeze
personal/team ownership at creation. The event store also compares each append
context with the existing stream and rejects mismatches even for
system-authorized kernel work.

Run grants (P4-05) add a second, independently signed claim next to that
tuple: the kernel binds `app.run_grant_envelope` / `app.run_grant_signature`
(HMAC domain `opencitadel:p4:run-grant:v1:`, bound to the transaction's
`app.auth_signature`, `app.run_id` and `app.grant_digest`) on the send path,
and holds the grant row `FOR SHARE` and the requester's `users` and
`team_members` rows `FOR KEY SHARE` until the physical send returns, so a
revocation, team removal, team deletion or user deletion commits before the
send's check or waits for the send (password resets, member role changes and
other non-key updates are not blocked; saving a user record through the full-row lock waits
for that user's in-flight sends, and the admin user delete takes the user row
first for every strategy). The requester's status is checked once per send
check, so a status change committed mid-send by another path stops the next
send, not the one in flight. Those writers wait at most 5 seconds and
then fail with 409: overlapping sends can
delay a user's revocation (retry), while stopping or cancelling the Run always
proceeds. The envelope binds the transaction to one Run's grant, not each
written row to that Run. Execution
root write policies refuse a transaction whose envelope is present but invalid
(forged, rebound, expired, revoked grant, or a requester no longer active or no
longer in the Run's team -- so a deactivated requester also stops the sends of
its scheduled and evaluation Runs). An empty envelope keeps the plain owner
predicate for the legitimate non-send writers (API, admission, projector,
reconciler, maintenance); because any code holding the application connection
could clear it, the envelope is an integrity check against application
mistakes, not a boundary against a compromised application role, and only the
run-grant module may set it (enforced by a test).

The grant clause is on the execution root tables only. Other execution tables
carry no run-grant clause by design: `execution_scope_head`,
`execution_poisoned_runs`, `execution_poisoned_scopes`,
`execution_recovery_requests` and `execution_policy_revisions` hold scheduler,
recovery and policy state that the physical send path never writes; a send is
protected by holding the grant and requester rows across preflight and send,
not by those tables' predicates.

The `AUDITOR` global role is read-only. Administrators manage global resources, but global
authorization does not make a personal/team event stream ownerless.

Authentication cookies use the `__Host-` prefix (Secure, `Path=/`, no `Domain`)
whenever no cookie `Domain` is configured, so a subdomain cannot set or override
them. OAuth sign-in accepts only a provider-verified primary email and never
silently links a verified provider identity to an existing password account.
Authentication endpoints have their own rate-limit bucket separate from the
general limiter, and repeated failures lock the account for a cool-down window;
in production the limiter fails closed.

## Execution integrity

Every accepted command has a unique id and persisted result. Every execution
event has a monotonically increasing stream version, previous hash, and current
hash. Replay verifies the complete chain or a verified snapshot plus tail.
Invalid snapshots are deleted and replayed; event tampering stops execution.

Activity requests persist input references/digests, policy, timeout, claim
generation, and call-start before provider access. Stale claim generations
cannot report completion. For non-idempotent external writes, an uncertain
post-call result enters explicit unknown-outcome handling rather than automatic
repetition.

Formal projections are rebuildable and cannot append facts. SSE uses a
sanitized public projection; private inputs, raw provider bodies, secrets, and
internal event metadata never enter the browser stream.

Execution analysis, comparison captures, and exports do not turn historical
access into a permanent capability. Their database authority checks bind the
actual principal and transaction scope to a short-lived signed operation;
current membership and resource access are revalidated at read and worker I/O
boundaries. Captured source revisions remain fixed while revoked authority
fails closed. Evaluation tables and captured analysis/export facts also use
forced RLS. Unknown model-call effects retain budget holds even after sandbox
cleanup or admission closure; cleanup cannot assert a provider outcome.

## Tool and approval policy

Tool exposure is the intersection of:

1. registered platform capability;
2. authenticated role and OwnerScope;
3. Run mode and Operator domain;
4. selected Skill allowlist and integration references;
5. `ToolExecutionPolicy` effect, idempotency, and approval mode.

The external-call intent and policy snapshot are durable before evaluation.
Calls requiring approval create a persisted approval batch and wait. Approval
uses dedicated endpoints and commands; prompt text, chat messages, and model
output cannot approve an invocation. An approval authorizes only the frozen
invocation set and arguments.

Ops Collector exposes fixed registered reads. Ops Actuator exposes only a
closed set of namespace/workload-scoped changes, with dedicated RBAC and
network policy. Both MCP servers require a bearer token on their
streamable-http endpoint (`OPS_COLLECTOR_TOKEN` / `OPS_ACTUATOR_TOKEN`); each
server refuses to start without a strong value and rejects any caller that does
not present `Authorization: Bearer <token>`, so even read-only reconnaissance is
gated. Their Kubernetes RBAC is a namespaced `Role`/`RoleBinding` rendered per
allowed namespace rather than a cluster-wide `ClusterRole`. A model cannot
construct an arbitrary Kubernetes request.

## Sandbox and outbound access

Docker and Kubernetes sandboxes run as non-root where supported, drop
capabilities, apply resource/PID limits, use controlled writable mounts, and
route egress through policy. Attachments and pinned resource versions are
admitted before mounting. Paths are normalized and cannot escape the session
workspace.

The sandbox data-plane bearer token is derived statelessly as
`HMAC(SANDBOX_TOKEN_SEED, sandbox_id)`. Both the API and the execution kernel
compute the same value from the deployment-wide seed, so any replica
re-attaching to a running sandbox authenticates without shared token state; the
seed itself is never injected into the untrusted sandbox container. The sandbox
side compares tokens in constant time and refuses to start without the seed.
Egress is confined to a Squid forward proxy (Compose service and the Helm
`egress-proxy` Deployment) that rejects private/metadata destinations and unsafe ports first, including
names that resolve into those ranges. What remains is decided by the deployment-global Operations Policy
`egress_proxy.mode`: `denylist` (default) permits other destinations; `allowlist` permits only
`source_access.url_allowlist` hosts and their subdomains. The API renders that mode into a strictly
validated Squid include (LDH host names only, punycode, no IP literals, atomic write) shared with the proxy
through a Compose volume or a ConfigMap; the proxy reconfigures only on a change that parses. Allowlist
mode is deployment-wide, not per workspace. The
Kubernetes NetworkPolicy restricts sandbox egress to that proxy only.

Stronger isolation is opt-in (phase 4): the Docker driver can run sandboxes
under another runtime (`SANDBOX_RUNTIME`, e.g. `runsc`), and the Kubernetes
driver sets the Pod `runtimeClassName` from the Operations Policy
(`sandbox.runtime_class_name`, e.g. gVisor or Kata); a RuntimeClass missing from
the cluster fails sandbox creation with a diagnostic instead of falling back to
runc. Chromium keeps `--no-sandbox` under runc; with
`sandbox.chromium_sandbox=auto` it drops the flag only when the operator asserts
the runtime provides user namespaces (`sandbox_chromium_sandbox_fallback_total`
counts the fallback). stdio MCP servers no longer run inside the execution
kernel: each integration gets its own `mcp-runner` container or Pod (non-root,
read-only root, no shell, egress only through the sandbox proxy) and the kernel
connects over authenticated HTTP; in-process spawning is a development-only
switch (`MCP_STDIO_IN_PROCESS`). On Kubernetes the resolved stdio credentials
and the runner bearer token are passed in a per-runner Secret (owned by the
runner Pod and deleted with it); Kubernetes stores Secrets in etcd in plaintext
unless encryption at rest is configured, so enable it on clusters that run
stdio integrations. In Docker the values are only in the runner container's
environment.

Outbound HTTP applies scheme, hostname, DNS/IP, private-network, and port
validation. DNS resolution uses async `getaddrinfo` so it never blocks the
event loop, and the private-network guard also rejects NAT64-mapped ranges
(`64:ff9b::/96`) that would otherwise smuggle a private IPv4 target through an
IPv6 address. Exact private hosts require operator allowlisting. Redirects are
revalidated. MCP/A2A servers are owner-scoped resources; a Skill may reference
only accessible, enabled servers.

## Secrets

- Deployment secrets live in environment/secret-manager inputs, never Runtime
  Policy revisions or UI event payloads.
- Inference endpoint credentials are encrypted as versioned `v2.<key-id>...`
  envelopes with `API_KEY_SECRET`.
- Integration credentials (MCP url/headers/env) live in `integration_secrets`,
  encrypted under `SECRETS_KEK` (at least 32 random bytes, strength-checked at
  startup); records keep only `secret://` references. Each KEK id has a stored
  key check value, so a wrong key under a known id fails closed at startup,
  write and rotation. Only the execution kernel's CredentialProxy (and
  mcp-runner start) resolves plaintext at send time; a send whose arguments
  match a credential pattern is refused with `CREDENTIAL_LEAK_BLOCKED`.
- The evidence Ed25519 signing key is stored encrypted under `SECRETS_KEK` or
  preset through the API-only `EVIDENCE_SIGNING_*` settings; only the API
  process holds it, kernel and other processes build no signing key ring.
- `API_KEY_PREVIOUS_SECRETS` supports planned rotation of versioned envelopes.
- Audit signatures use a separate `AUDIT_SIGNING_KEY` active/previous signing-key ring.
- Session JWTs sign with `JWT_SECRET`; `JWT_PREVIOUS_SECRETS` keeps retired keys
  valid for verification during a rotation window without invalidating tokens
  still in flight.
- The database authorization HMAC (the `app.auth_signature` GUC the RLS policies
  validate) can be split from the Starlette session-cookie trust domain via
  `DATABASE_AUTHORIZATION_SIGNING_SECRET`; it falls back to `SESSION_SECRET`
  when unset so existing deployments are unchanged, and must be strong and
  distinct when configured independently.
- API responses mask stored secrets; blank/masked update values do not replace
  a credential accidentally.
- Logs, metrics, audit metadata, public events, and evidence packages redact
  credential material.
- Tool results are secret-scanned and redacted before they enter a model
  context (`safety.secret_scan`; the formal result is unchanged) and fenced as
  untrusted. Metric labels carry kinds (surface/kind/tier) only, never
  identifiers or matched text.

## Audit and evidence

Audit rows form a signed hash chain. The chain is sharded per tenant
(team/owner scope): each shard advances under its own advisory lock and
sequence, so concurrent writers in different tenants never serialize on a single
global lock and cannot interleave into one chain. Compliance verification walks
each shard independently. Governance projections report Run state, approval
requests/decisions, Activity failures, policy denials, resource bindings, and
chain verification. Evidence packages contain sanitized manifested files and
digests. Audit and execution event rows are append-only to runtime roles; for
`audit_logs`, `execution_events`, and the typed policy-revision tables the
database itself rejects `UPDATE`/`DELETE` through immutability triggers, not
only through role grants.

## Network exposure

| Surface                         | Required exposure                             |
| ------------------------------- | --------------------------------------------- |
| Reverse proxy                   | Public HTTP/HTTPS                             |
| API/UI                          | Internal behind proxy                         |
| PostgreSQL/Redis/object storage | Internal only                                 |
| Execution-kernel metrics        | Internal scrape only                          |
| Sandbox broker and sandboxes    | API/kernel private networks only              |
| Ops Collector/Actuator          | API/kernel only; Actuator disabled by default |
| Remote LLM/MCP/A2A              | Explicit outbound policy and TLS              |

The reverse proxy sets hardening response headers on every response
(`Strict-Transport-Security` on HTTPS, `X-Content-Type-Options: nosniff`,
`Referrer-Policy: strict-origin-when-cross-origin`, and a `Content-Security-Policy`
with `frame-ancestors 'none'` and `object-src 'none'`) and runs with
`server_tokens off`. Shared artifact HTML is rebuilt as a static `srcDoc`
document inside an empty-sandbox iframe with an opaque origin and its own
`default-src 'none'` CSP.

Production must enable NetworkPolicy, strong Redis authentication, secure
cookies, narrow trusted-proxy CIDRs, and separate database credentials. In
production `TRUSTED_PROXY_CIDRS` is validated at startup and rejects broad
private ranges that overlap the sandbox/pod network, since trusting them would
let a compromised sandbox forge `X-Forwarded-For`. Any hash, RLS, OwnerScope,
signature, or credential-decryption error fails closed.

Authentication middleware permits only controlled CORS preflight `OPTIONS`
requests, lifecycle probes `/api/health/live` and `/api/health/ready`, and the
dependency diagnostic `/api/status` without a user session.
`/api/metrics` is disabled when `METRICS_TOKEN` is empty and otherwise requires
its bearer token; execution-kernel metrics remain on a private scrape port.
