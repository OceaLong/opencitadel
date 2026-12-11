# Tutorial 3: Connect Internal Systems via MCP

[中文](03-mcp-integrations.zh-CN.md)

Model Context Protocol (MCP) servers give the agent tools for internal APIs,
databases and SaaS without changing the platform. In OpenCitadel an MCP server
is an owner-scoped **Integration** record; the execution kernel connects to it
when it assembles a Run's tool catalog, and every discovered tool goes through
the same capability filter and approval gate as native tools. Background:
[agent capabilities](../architecture/agent-capabilities.md) and
[governance](../architecture/governance.md).

This tutorial registers a remote HTTP server, an internal server behind a
private hostname, and a stdio server packaged into an `mcp-runner` container,
then declares tool policies and verifies the tools in a session.

## Transports and who may register what

| Transport | Fields | Runs where | Who may create |
| --------- | ------ | ---------- | -------------- |
| `streamable_http` (default) | `url`, optional `headers` | Remote server; the kernel connects over HTTP | Any user (private) |
| `sse` | `url`, optional `headers` | Remote server using the SSE transport | Any user (private) |
| `stdio` | `command`, `args`, optional `env` | One hardened `mcp-runner` container per integration | Administrators only |

Further rules enforced by `api/app/application/services/integration_server_service.py`:

- `visibility` is `private` (bound to the current workspace scope) or `global`
  (administrators only). It cannot be changed by an update.
- Only administrators may declare or change `tool_policies`.
- HTTP URLs are validated against the outbound policy at registration:
  the port must be in `OUTBOUND_ALLOWED_PORTS` (default
  `80,443,8080,8443,8090,8091,11434`), and private addresses are refused unless
  the exact hostname is listed in `OUTBOUND_PRIVATE_HOST_ALLOWLIST`.
- Registration does not probe the server. Tools are discovered when a Run
  builds its catalog.

## Where to manage servers

Account menu → **System settings** → **Integrations** → **MCP servers**. **Add
server** opens a dialog that takes one JSON resource (the fields of the API
request body). Each server row has an enable switch, an edit form (secret values
masked; leave them blank to keep them) and delete. The same tab manages A2A
agents and service API keys.

API (all under `/api`, scoped to the current workspace):

| Method | Path | Purpose |
| ------ | ---- | ------- |
| `GET` | `/integrations/mcp-servers` | List servers (secrets masked) |
| `POST` | `/integrations/mcp-servers` | Create |
| `PUT` | `/integrations/mcp-servers/{id}` | Replace configuration |
| `PATCH` | `/integrations/mcp-servers/{id}/enabled` | `{"enabled": false}` to disable |
| `DELETE` | `/integrations/mcp-servers/{id}` | Delete |

## Example 1: a remote HTTP server

Paste into **Add server** (replace the URL with a server you have reviewed):

```json
{
  "name": "docs_reader",
  "transport": "streamable_http",
  "url": "https://mcp.example.com/mcp",
  "description": "Public documentation reader",
  "enabled": true,
  "visibility": "private"
}
```

The record is saved immediately; no restart is needed. If the server speaks the
older SSE transport (often a `/sse` path), use `"transport": "sse"`.

## Example 2: an internal server with a token

Internal services usually sit on a private address and need a credential.

1. Allow the exact hostname and, if needed, its port in `.env`:

   ```bash
   OUTBOUND_PRIVATE_HOST_ALLOWLIST=mcp-gateway.internal
   # OUTBOUND_ALLOWED_PORTS=80,443,8080,8443,8090,8091,11434   (default; add a port if needed)
   ```

   Restart the stack (`make quickstart` reapplies `.env`).
2. Register it:

   ```json
   {
     "name": "internal_crm",
     "transport": "streamable_http",
     "url": "http://mcp-gateway.internal:8080/mcp",
     "headers": { "Authorization": "Bearer <token>" },
     "enabled": true,
     "visibility": "private"
   }
   ```

Credential handling:

- Header and `env` values whose key looks like a credential (contains
  `authorization`, `token`, `api_key`, `secret`, `password`, `cookie`, ... or
  ends in `_key`) and URLs with a query string or password are moved into the
  `integration_secrets` table, encrypted under `SECRETS_KEK`. The record keeps
  only a `secret://` reference, and reads return masked values.
- Without `SECRETS_KEK` a save that contains credentials fails with a
  server error naming `SECRETS_KEK`. Quickstart generates the key; keep it with
  your backups.
- Do not put integration credentials in deployment variables or Runtime policy.

## Example 3: a stdio server in mcp-runner

stdio servers never run inside the API or the kernel process. The kernel asks
the sandbox broker to start one `mcp-runner` container per integration (and per
owner scope), on the internal `opencitadel-mcp-runner-network` that only the
kernel and the egress proxy can reach. The runner wraps the stdio process and
exposes it to the kernel over streamable HTTP with a per-runner token. Details:
`mcp-runner/README.md`.

1. **Bake the server into the runner image.** The image is
   `opencitadel-mcp-runner` (Compose profile `mcp-runner-image`; it is built,
   never started by Compose). PyPI packages are added with the
   `MCP_SERVER_PACKAGES` build argument:

   ```bash
   MCP_SERVER_PACKAGES="mcp-server-fetch==<version>" \
     docker compose build opencitadel-mcp-runner
   ```

   `make quickstart` does not build this image; `make build` does (without
   extra packages). The image has no shell, pip or package manager, so `npx` or
   `uvx` commands do not work; servers that need Node.js require a derived image.
2. **Register it** (administrator):

   ```json
   {
     "name": "web_fetch",
     "transport": "stdio",
     "command": "python",
     "args": ["-m", "mcp_server_fetch"],
     "env": {},
     "enabled": true,
     "visibility": "global"
   }
   ```

   `env` values are resolved by the kernel at connect time and placed only in
   the runner's environment.
3. The runner starts on first use and exits after `MCP_RUNNER_IDLE_SECONDS`
   (default 600) without a client. Limits come from `MCP_RUNNER_MEMORY_LIMIT`
   (`512m`), `MCP_RUNNER_CPU_LIMIT` (`0.5`), `MCP_RUNNER_PIDS_LIMIT` (`256`) and
   `MCP_RUNNER_MAX_RUNNERS` (`32` per kernel process). The runner's outbound
   traffic goes through the egress proxy.

`MCP_STDIO_IN_PROCESS=true` spawns stdio servers inside the kernel instead. It
is for development only and logs a warning on every connection. An empty
`MCP_RUNNER_IMAGE` disables stdio integrations (`MCP_RUNNER_NOT_CONFIGURED`).

## Declare tool policies

A discovered tool is exposed to the model as `mcp_<server name>_<tool name>`
(sanitized, at most 64 characters), e.g. `mcp_web_fetch_fetch`. Without a
declaration every MCP tool gets the conservative policy:
`capability=unknown`, `effect=interactive`, `approval=always`. That means:

- every call stops for human approval, and
- the tool is not offered in **Ask** sessions, which only accept integration
  tools declared `capability=integration_read` with `effect=read_only`.

An administrator declares policies per source tool name (the name the server
reports) in `tool_policies`, through the edit form or `PUT`:

```json
{
  "tool_policies": {
    "fetch": {
      "capability": "integration_read",
      "effect": "read_only",
      "idempotency": "safe",
      "approval": "never"
    }
  }
}
```

`effect` is one of `read_only`, `workspace_write`, `external_write`,
`interactive`, `irreversible`; `approval` is `never`, `policy` or `always`. Any
effect other than read-only requires approval regardless of `approval`.
Workspace governance rules can still require approval
([governance](../architecture/governance.md)). MCP tools are deferred by
default: when the catalog is large (`agent.tool_search_threshold`, default 12
deferred tools, or `agent.tool_schema_budget_tokens`, default 8192), the agent
finds them through `tool_search` before calling them. Set
`"exposure_tier": "core"` in a policy to expose a tool every round.

## Verify in a session

1. Start a chat (Agent mode) and ask: *Which MCP tools can you use? Fetch
   https://example.com with the fetch tool and summarize it.*
2. If the tool has no read-only declaration, a **Tool action requires approval**
   card appears in the session and in the **Approval inbox** (`/approvals`).
   Approve or reject it.
3. If the server sends an elicitation, the session shows an input card labeled
   as requested by that MCP server; treat its text as external content.
4. The tool call, its policy and the approval decision are recorded in the Run
   trace.

Connection timeouts come from the Execution policy group **Tool activity**:
`activity.mcp_connect_timeout_seconds` (30) and `activity.tool_timeout_seconds`
(120).

## Troubleshooting

| Symptom | Cause / fix |
| ------- | ----------- |
| Registration rejected with a URL error | Port not in `OUTBOUND_ALLOWED_PORTS`, or private host not in `OUTBOUND_PRIVATE_HOST_ALLOWLIST` |
| Forbidden when saving stdio, global or `tool_policies` | These need an administrator; otherwise register a private HTTP server |
| Tools never appear | Server disabled, unreachable, or wrong transport; check `docker compose logs opencitadel-execution-kernel` |
| `MCP_RUNNER_NOT_CONFIGURED` | `MCP_RUNNER_IMAGE` empty, or a stdio check ran outside the kernel |
| stdio server fails to start | Runner image not built or package missing; rebuild with `MCP_SERVER_PACKAGES` |
| `MCP_RUNNER_LIMIT_REACHED` | More than `MCP_RUNNER_MAX_RUNNERS` runners in one kernel process |
| Tool missing in Ask sessions | Declare `capability=integration_read`, `effect=read_only` |

## Security checklist

- Register only servers you have reviewed; keep `visibility` private unless
  the server is meant for everyone.
- Use least-privilege service accounts for the credentials you store.
- Declare read-only tools explicitly; leave everything else on approval.
- Disable unused servers (`enabled: false`).
- Back up `SECRETS_KEK` together with the database.

## Next

- [Tutorial 4: Governed web operator](04-governed-web-operator.md)
- [Agent capabilities](../architecture/agent-capabilities.md)
- [Deployment guide](../operations/deployment.md)
