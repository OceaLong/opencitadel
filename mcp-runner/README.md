# mcp-runner

[中文](README.zh-CN.md)

`mcp-runner` runs exactly one **stdio MCP server** in its own hardened container
and exposes it to the OpenCitadel execution kernel over **streamable HTTP**. The
kernel never spawns stdio MCP servers in its own process (unless the
development flag `MCP_STDIO_IN_PROCESS=true` is set), and Agent sandboxes never
hold integration credentials.

## How it is used

- One runner per MCP integration record, owner scope (personal / team /
  global) **and kernel MCP manager** (one connection-pool entry: owner scope +
  enabled-server configuration hash). Each manager therefore has its own
  server process, exactly as with in-process stdio, and an elicitation from
  that process always belongs to that manager's single in-flight call. Cost:
  one container per manager (several kernel replicas, several scopes or a
  changed tool policy each start their own), not one per record. The runner is
  started on the manager's first connection and stopped when the manager is
  cleaned up (pool idle TTL, invalidation) or the record changes.
- Kernel shutdown does not stop runners: when the kernel stops (or crashes),
  its connections close and each runner exits by itself after
  `MCP_RUNNER_IDLE_SECONDS` without a client (default 600 s). Docker removes
  the container (`--rm`). A Kubernetes Pod that exited stays as a Succeeded/
  Failed object: the kernel's periodic reap (`release_stale`) deletes runner
  Pods of this deployment (runner + deployment labels, generated name) it does
  not track that are Succeeded/Failed, or still Pending past the start deadline
  annotated on the Pod by the replica that created it (Running Pods may belong
  to another replica and are left to their idle exit); the Pod's Secret is owned by the Pod and is
  garbage-collected with it. `activeDeadlineSeconds`
  (`MCP_RUNNER_MAX_LIFETIME_SECONDS`, default 24 h) is the backstop.
- A start that fails or is cancelled (Run cancelled, deadline) deletes the
  half-started container/Pod before the error is raised. One Docker race
  remains: if the broker request is cut off and the delete reaches the broker
  before the container exists, the container still starts; nobody connects to
  it, so it exits after `MCP_RUNNER_IDLE_SECONDS` and `--rm` removes it.
- At most `MCP_RUNNER_MAX_RUNNERS` (default 32, Helm `mcpRunner.maxRunners`)
  runners per kernel process; beyond that a connection fails with
  `MCP_RUNNER_LIMIT_REACHED`.
- Only the execution kernel launches runners. In the API process a stdio
  integration (e.g. a notification channel check) fails with
  `MCP_RUNNER_NOT_CONFIGURED`.
- Docker (Compose): created by `opencitadel-sandbox-broker` (`/v1/mcp-runners`)
  with the sandbox hardening: non-root uid 10001, read-only root, `cap_drop:
  ALL`, `no-new-privileges`, `init` (zombie reaping), tmpfs `/tmp` and
  `/home/runner`, memory/CPU/pids limits, optional Docker runtime
  (`MCP_RUNNER_RUNTIME`, empty = `SANDBOX_RUNTIME`). It joins the internal `opencitadel-mcp-runner-network`
  shared only with the kernel and the egress proxy.
- Kubernetes (Helm `mcpRunner.*`): a Pod with the sandbox Pod securityContext
  (+ `runtimeClassName`: `MCP_RUNNER_RUNTIME_CLASS_NAME`, empty =
  `SANDBOX_RUNTIME_CLASS_NAME`), `shareProcessNamespace` for zombie reaping, and its
  env from a per-runner Secret owned by the Pod. NetworkPolicy: ingress only
  from the kernel on 8090, egress only DNS and the egress proxy.
- Credentials: the integration's `env` is resolved by the kernel's credential
  proxy at connect time and placed only in the runner's environment (container
  env / Pod Secret). It is not logged, labelled, or echoed in errors.
- Egress: `HTTP(S)_PROXY` are set from the sandbox proxy settings; the server
  cannot override them.

## Runner process

| Variable | Meaning |
|----------|---------|
| `MCP_RUNNER_COMMAND` | server executable (required) |
| `MCP_RUNNER_ARGS` | JSON array of string arguments |
| `MCP_RUNNER_TOKEN` | per-runner bearer token, >= 32 chars (required) |
| `MCP_RUNNER_PORT` | listen port, default `8090` |
| `MCP_RUNNER_IDLE_SECONDS` | exit after this long without a client (0 = never) |
| `MCP_RUNNER_MAX_REQUEST_BYTES` | request body limit, default 4 MiB (413 above) |
| `MCP_RUNNER_MAX_SESSIONS` | concurrent HTTP sessions, default 8 (the launcher sets it from `MCP_RUNNER_MAX_SESSIONS`, default 4) |

Every other variable is the server's environment. `MCP_RUNNER_*` variables are
left out of the server's environment. The server runs under the same uid as
the runner, so it could still read the token from the runner process
(`/proc/1/environ`): the token protects the endpoint from other callers
(sandboxes, other workloads on the network), not from the server it serves,
which holds the integration's credentials anyway.

- `POST/GET/DELETE /mcp`: streamable HTTP, `Authorization: Bearer <token>`
  compared in constant time; anything else gets 401.
- `GET /healthz`: `{"ok": true}` while the server process is alive (no auth,
  no detail).
- The server exiting stops the runner (exit status 1). SIGTERM shuts down HTTP
  first, then closes the server's stdin and terminates it.

## What is relayed

JSON-RPC messages are relayed verbatim (only ids are rewritten). The kernel
manager normally holds one HTTP session; if it reconnects, the new session
shares the same server session:

- tools, `_meta` (W3C trace context), notifications such as
  `tools/list_changed` (sent to every session) and progress (to the requester);
- **elicitation** (`elicitation/create`) goes to the one request in flight on
  its SSE stream and the kernel's answer goes back to the server. If no single
  request can be named (several concurrent calls) the server gets a JSON-RPC
  error instead of a guess; the kernel serializes calls per session when
  elicitation is offered, so this does not happen in normal operation. A
  session that did not offer elicitation never receives one;
- **experimental Tasks** (`tasks/get`, `tasks/result`, `tasks/cancel`) are
  ordinary requests; a Task survives a reconnect of the same manager while its
  runner lives. A Task does not survive its runner (manager cleanup, idle exit,
  record change, kernel restart, node loss): the kernel reports
  `MCP_TASK_LOST`/transport failure as with an in-process server that ended;
- the first `initialize` reaches the server; later sessions receive the cached
  result (a stdio server is initialized once).

Not relayed: `sampling/createMessage` and `roots/list` requests from the server
are routed like elicitation but the kernel client does not offer them.

## Image

`docker compose build opencitadel-mcp-runner` builds `python:3.12-slim` with the
runner in a virtualenv, no package manager, pip or shell. Bake PyPI server
packages in with `--build-arg MCP_SERVER_PACKAGES="mcp-server-fetch==<version>"`
(command e.g. `python -m mcp_server_fetch`). Servers that need Node.js or a
shell need a derived image built the same way (multi-stage, copy in); otherwise
packages must be reachable through the egress allowlist.

## Tests

```bash
cd mcp-runner && uv run pytest -q
```

The tests start the runner process with a local stdio fixture server and use
the MCP SDK client: bearer rejection, request size limit, tool/`_meta` round
trip, child env without the token variable, elicitation (accept and refused),
experimental Tasks, shared child across sessions, child exit, SIGTERM and idle
exit. Runner Pods under gVisor/Kata are `external_evidence_required`.
