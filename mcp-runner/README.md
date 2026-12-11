# mcp-runner

[中文](README.zh-CN.md)

`mcp-runner` runs exactly one **stdio MCP server** in its own hardened
container and exposes it to the OpenCitadel execution kernel over **streamable
HTTP**. It exists so that stdio integrations never run inside the kernel
process and so that an integration's credentials live only in that one
container, never in an Agent sandbox. How MCP integrations fit into the tool
catalog is described in
[agent capabilities](../docs/architecture/agent-capabilities.md#mcp-integrations).

## Contents

| Path | Role |
|------|------|
| `app/main.py` | configuration from the environment, ASGI app (`/healthz`, bearer-gated `/mcp`), child process lifecycle, idle exit |
| `app/bridge.py` | `ChildBridge`: JSON-RPC multiplexer between HTTP client sessions and the single stdio child |
| `Dockerfile` | minimal `python:3.12-slim` runtime image |
| `tests/` | process-level tests with a local stdio fixture server |

## How the kernel uses it

The launcher lives in the API code base
(`api/app/infrastructure/external/tools/mcp_runner_launcher.py`, pool
`McpRunnerPool`):

- One runner per MCP integration record, owner scope and kernel MCP manager
  (one connection-pool entry). Every manager therefore has its own server
  process, and an elicitation from that process always belongs to that
  manager's call. The runner starts on the manager's first connection, is
  reused while the record is unchanged, is retired when the configuration
  changes, and is stopped when the manager releases it.
- Only the execution kernel launches runners. Without `MCP_RUNNER_IMAGE` a
  stdio integration fails with `MCP_RUNNER_NOT_CONFIGURED` (this is also the
  case in the API process). At most `MCP_RUNNER_MAX_RUNNERS` (default 32)
  runners per kernel process; more fail with `MCP_RUNNER_LIMIT_REACHED`. Other
  launcher errors: `MCP_RUNNER_INVALID_CONFIG`, `MCP_RUNNER_LAUNCH_FAILED`,
  `MCP_RUNNER_START_TIMEOUT` (`MCP_RUNNER_READY_TIMEOUT_SECONDS`, default 60).
- A start that fails or is cancelled deletes the half-started container or
  Pod. The scheduler tick calls the pool's `release_stale()`, which runs
  `reap_idle()`: runners no session holds for `MCP_RUNNER_IDLE_SECONDS` are
  stopped, and Kubernetes runner Pods of this deployment that this process
  does not track and that have ended, or missed the start deadline annotated
  on the Pod (`opencitadel.io/mcp-runner-start-deadline`), are deleted.
  Running Pods of other replicas are left to their own idle exit.
- Kernel shutdown does not stop runners: their connections close and each
  runner exits by itself after `MCP_RUNNER_IDLE_SECONDS` without a client.
  Docker removes the container (`remove=True`). One Docker race remains: a
  cancelled broker create whose delete arrives before the container exists
  leaves a runner nobody connects to, which then exits idle.

### Docker (Compose)

Created by `opencitadel-sandbox-broker` (`POST/GET/DELETE /v1/mcp-runners`),
the only service with the Docker socket, with the sandbox hardening: uid/gid
10001, read-only root, `cap_drop: ALL`, `no-new-privileges`, `init` (tini as
PID 1), tmpfs `/tmp` (64 MiB, `noexec`) and `/home/runner` (128 MiB, 0700),
memory/CPU/pids limits and the optional Docker runtime (`MCP_RUNNER_RUNTIME`,
empty = `SANDBOX_RUNTIME`). It joins `MCP_RUNNER_NETWORK` (Compose:
`opencitadel-mcp-runner-network`, shared only with the kernel and the egress
proxy).

### Kubernetes (Helm `mcpRunner.*`)

A Pod with the sandbox Pod security context, `runtimeClassName` from
`MCP_RUNNER_RUNTIME_CLASS_NAME` (empty = `SANDBOX_RUNTIME_CLASS_NAME`),
`shareProcessNamespace` for zombie reaping, `activeDeadlineSeconds` =
`MCP_RUNNER_MAX_LIFETIME_SECONDS` (default 24 h) as a backstop, and its
environment from a per-runner Secret owned by the Pod (garbage-collected with
it). The chart's NetworkPolicy allows ingress only from the kernel on 8090 and
egress only to DNS and the egress proxy.

### Credentials and egress

The integration's `env` is resolved by the kernel's credential proxy at
connect time and placed only in the runner's environment (container env or Pod
Secret); it never appears in a label, annotation, log line or error message.
An integration may not set `MCP_RUNNER_*` or proxy variables; the launcher sets
`HTTP(S)_PROXY` / `NO_PROXY` from the sandbox proxy settings, so the server's
outbound traffic goes through the egress proxy. Env keys must match
`[A-Za-z_][A-Za-z0-9_]{0,127}`, values are limited to 32 KiB, and at most 64
arguments are accepted.

## Runner process

| Variable | Meaning |
|----------|---------|
| `MCP_RUNNER_COMMAND` | server executable (required) |
| `MCP_RUNNER_ARGS` | JSON array of string arguments |
| `MCP_RUNNER_TOKEN` | per-runner bearer token, at least 32 characters (required) |
| `MCP_RUNNER_HOST` / `MCP_RUNNER_PORT` | listen address, default `0.0.0.0:8090` |
| `MCP_RUNNER_IDLE_SECONDS` | exit after this long without a client (0 = never; the launcher sets `MCP_RUNNER_IDLE_SECONDS`, default 600) |
| `MCP_RUNNER_MAX_REQUEST_BYTES` | request body limit, default 4 MiB (413 above) |
| `MCP_RUNNER_MAX_SESSIONS` | concurrent HTTP sessions, default 8 (the launcher sets it from `MCP_RUNNER_MAX_SESSIONS`, default 4) |

All other variables form the server's environment; `MCP_RUNNER_*` variables
are removed from the runner's own environment at start and never passed to the
child. The child runs under the same uid and could still read the token from
the runner process (`/proc/1/environ`): the token protects the endpoint from
other callers on the network, not from the server it serves, which holds the
integration's credentials anyway. Invalid configuration exits with status 2.

Endpoints:

- `POST/GET/DELETE /mcp`: streamable HTTP with
  `Authorization: Bearer <token>` (constant-time compare); anything else is
  401. A request without a session id must be a `POST` and opens a new session
  (503 when the child is not ready or `max_sessions` is reached); an unknown
  session id is 404.
- `GET /healthz`: `{"ok": true}` while the child is alive, else 503; no auth,
  no detail.

Lifecycle: the child exiting stops the runner with status 1. SIGTERM stops the
HTTP server first (10 s graceful shutdown), then the child.

## What is relayed

`ChildBridge` relays JSON-RPC messages verbatim and rewrites only ids, so
requests from different HTTP sessions never collide on the single child
session:

- client requests get a runner-local id; the response returns to the session
  and SSE stream that sent the request, with its original id;
- the first `initialize` is forwarded and its result cached; later sessions
  get the cached result and their `notifications/initialized` is not repeated;
- child requests (`elicitation/create`, `roots/list`, `ping`, ...) go to the
  single request in flight on its SSE stream (`related_request_id`); if no
  single request can be named, the child gets a JSON-RPC error instead of a
  guess. `elicitation/create` is refused for a session whose `initialize` did
  not offer elicitation. The kernel serializes calls per session when it
  offers elicitation;
- `notifications/progress` follows its `progressToken` to the requester; other
  child notifications (`tools/list_changed`, logging, task status) go to every
  attached session;
- `notifications/cancelled` from a client is rewritten to the child id, and a
  session that goes away cancels its in-flight requests;
- experimental Tasks (`tasks/get`, `tasks/result`, `tasks/cancel`) are
  ordinary requests. A Task survives a reconnect of the same manager while its
  runner lives, but not the runner itself (manager cleanup, idle exit, record
  change, kernel restart, node loss); the kernel then reports the Task lost.

The kernel client does not offer sampling or roots, so `sampling/createMessage`
and `roots/list` from a server are never answered with data.

## Image

```bash
docker compose build opencitadel-mcp-runner
docker build mcp-runner --build-arg MCP_SERVER_PACKAGES="mcp-server-fetch==<version>"
```

Two stages on `python:3.12-slim` (`uv==0.13.6`, `uv sync --frozen`). PyPI server
packages are baked in with `MCP_SERVER_PACKAGES` (command e.g.
`python -m mcp_server_fetch`). The runtime stage removes pip, apt/dpkg, perl,
setuid helpers and every shell, runs as uid 10001 and expects a read-only root
with `/tmp` and `/home/runner` mounted writable. Servers that need Node.js or a
shell need a derived image built the same way; otherwise their packages must be
reachable through the egress allowlist.

## Tests

```bash
make test-mcp-runner     # = cd mcp-runner && uv run pytest -q
```

CI runs the same suite in the `mcp-runner tests` job. The tests start the
runner process with `tests/stdio_fixture_server.py` and use the MCP SDK client:
bearer rejection, request size limit, strong-token and JSON-args validation,
tool and `_meta` round trip with a child environment that lacks the token,
elicitation (accepted and refused), experimental Tasks, sessions sharing one
child and a Task surviving reconnect, child exit, SIGTERM and idle exit.
Launcher rendering is covered on the API side
(`api/tests/app/infrastructure/external/tools/test_mcp_runner_launcher.py`,
`api/tests/app/deploy/test_mcp_runner_render.py`). Runner Pods under
gVisor/Kata must be verified on such a cluster.
