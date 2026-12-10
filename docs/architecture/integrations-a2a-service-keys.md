# MCP, A2A, and Service Keys

[简体中文](integrations-a2a-service-keys.zh-CN.md)

Integrations are owner-scoped resources. They are resolved at Activity time
under the Run's frozen OwnerScope and selected Skill references.

## Outbound MCP and A2A

MCP records define transport, endpoint/command, headers/env, enabled state,
tool policies, visibility, and owner/team. A2A records define endpoint,
enabled state, tool policies, visibility, and owner/team. HTTP destinations
pass outbound SSRF validation. Configuring stdio MCP (including updates) is administrator-only because it
starts a local process in the execution-kernel trust boundary.

The Agent tool catalog resolves only enabled, accessible records. A Skill with
server refs narrows the set further. Tool definitions are filtered by mode and
policy before the model sees them, then resolved and checked again before
invocation. Missing or ambiguous tool names fail closed.

Secret values in MCP URLs, headers, and environment dictionaries are stored in
`integration_secrets`, encrypted under `SECRETS_KEK`; the integration record
keeps only `secret://` references (phase-4 migration moved the earlier Fernet
values there). Dictionary updates replace the supplied dictionary; keys
omitted from it are removed, while supplied masked/blank values retain the
corresponding existing value. Responses mask them. A client may send back only
the mask or a reference the record already holds; a real new value is written
through the secret service in the same transaction.

## Inbound A2A

Inbound `/api/a2a` uses a service API key and submits normal Agent execution
under the key owner's personal authority. The request authenticates with
`X-Api-Key`; the JSON-RPC methods are `message/send`, `message/stream`,
`tasks/get`, and `tasks/cancel`. `/.well-known/agent-card.json` is public. Service keys are shown once, stored as hashes,
revocable, and audited. An auditor-owned key cannot invoke A2A. Service keys do
not implicitly select a team; team-scoped interactive APIs use session auth and
`X-Workspace-Id`.

Remote Agent calls are nondeterministic Activities. Request identity,
timeout/call-start, result reference, and failure are durable. Circuit/open
state can block a provider call but cannot decide Run terminal state.

## Credentials, scopes, and stdio isolation (phase 4)

- **CredentialProxy.** Only the execution kernel's CredentialProxy resolves
  `secret://` references, at the moment an MCP connection opens or a request is
  sent (an import-linter contract keeps every other module away from the
  resolver). The plaintext is never written back to a record, runtime snapshot,
  event, log, manifest or the sandbox filesystem. Before its first resolution
  the kernel checks every configured KEK against its stored key check value; a
  wrong key under a known id fails closed.
- **Leak blocking.** Tool arguments, model tool-call arguments, remediation
  arguments and every MCP send (`MCPClientManager.invoke`) are scanned for
  credential patterns (AWS keys, PEM private keys, bearer/GitHub/Slack/OpenAI
  style tokens, URL passwords, `secret://` literals, ...). A match refuses the
  call before send with `CREDENTIAL_LEAK_BLOCKED` and increments
  `credential_leak_blocked_total{surface,kind}`; Activity outputs and progress
  are redacted before they are written. Approval cards list only integration
  names and scopes (`credential_scopes`), never values.
- **Service key scopes.** Keys carry explicit scopes: `a2a:invoke`, `runs:read`,
  `approvals:decide` and `kb:read:{id}`, and may be bound to one team
  (`team_id`). Keys created before phase 4 are marked `legacy_full` and keep
  their previous full behaviour; the UI flags them. A team-bound key is refused
  outside its team. `tasks/get`, `tasks/cancel` and continuing a task under
  `a2a:invoke` are limited to tasks the key started. An auditor cannot create
  keys. `approvals:decide` lets a key decide T0/T1 approvals of its own
  workspace as `service_key:<id>`, with its owner's standing; T2/T3 and quorum
  approvals are refused `APPROVER_NOT_ELIGIBLE` with a typed `reason` (see the
  governance plane document).
- **stdio MCP in mcp-runner.** By default each stdio MCP integration runs in its
  own hardened `mcp-runner` container (Docker through the sandbox broker) or Pod
  (Kubernetes), uid 10001, read-only root, no shell, bearer-protected streamable
  HTTP; the kernel connects over HTTP and never spawns a child process.
  Credentials exist only in the runner environment. Elicitation, MCP Tasks and
  `_meta` pass through the runner. Idle runners exit; the kernel reaps stale
  runner Pods/Secrets. `MCP_STDIO_IN_PROCESS=true` restores in-process spawning
  for development only and logs a warning on every connection. Settings: see
  [deployment](../operations/deployment.md#governance-plane-settings-phase-4)
  and `mcp-runner/README.md`.

## Security rules

- Global integrations require admin creation; private integrations bind to one
  personal/team OwnerScope.
- Global Skills may reference only global integrations.
- Every integration tool needs an explicit policy; undeclared tools are
  conservative and approval-required.
- Private hosts/ports require deployment allowlisting and redirects are
  revalidated.
- Logs, public events, and evidence omit credentials and raw authentication
  headers.
