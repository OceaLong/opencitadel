# OpenCitadel Sandbox

[中文](README.zh-CN.md)

The sandbox is the isolated container in which an Agent session's file, shell,
browser and `code_execute` tools run. The execution kernel creates one per
session on demand (Docker or Kubernetes), talks to it only over an
authenticated HTTP data plane on port 8080, and never gives it platform
credentials. How the kernel uses it (tool packs, approvals, Web Operator,
`code_execute` callbacks) is described in
[agent capabilities](../docs/architecture/agent-capabilities.md).

## Contents

| Path | Role |
|------|------|
| `Dockerfile` | Ubuntu 22.04 image: Python 3.12 (`/venv`, uv-managed), Node.js 24, Chromium, Xvfb, x11vnc, supervisord, CJK fonts; runs as user `ubuntu` |
| `supervisord.conf` | starts `xvfb`, `chrome`, `x11vnc`, `app` (group `services`) |
| `app/main.py` | FastAPI app: `/api/*` routes, `/vnc` and `/cdp` proxies, token and keep-alive middleware |
| `app/services/` | `file.py`, `shell.py`, `supervisor.py`, `callbacks.py` |
| `tools_client/opencitadel_tools.py` | standard-library client used by `code_execute` scripts, installed into `/venv/lib/python3.12/site-packages` |
| `tests/` | pytest suite |

## Processes and ports

| Process | Listens on | Notes |
|---------|-----------|-------|
| `app` (uvicorn, FastAPI) | `0.0.0.0:8080` | the only port reachable from the sandbox network |
| `chrome` (Chromium) | DevTools `127.0.0.1:8222` | display `:1`, profile `/home/ubuntu/.browser-profile`, extra flags from `CHROME_ARGS` |
| `x11vnc` | `127.0.0.1:5900` | shared, no password; reached only through `/vnc` |
| `xvfb` | display `:1`, 1280x1080x24 | |

`supervisord` runs with `autoshutdown=true`; the API must run with a single
uvicorn worker because callback sessions live in process memory (do not add
`--workers` through `UVI_ARGS`).

## Data-plane API

Every `/api/*` and `/cdp/*` HTTP request needs
`Authorization: Bearer <SANDBOX_ACCESS_TOKEN>` (constant-time compare). If the
variable is unset the sandbox answers 503 to everything; a wrong or missing
header is 401. The kernel and API derive the token as
`HMAC(SANDBOX_TOKEN_SEED, sandbox_id)` and inject only the derived value; the
seed never enters the container. WebSocket routes (`/vnc`,
`/cdp/devtools/...`) check the same token during the handshake.
`/openapi.json` is outside the protected prefixes.

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/api/file/read-file`, `write-file`, `replace-in-file`, `search-in-file`, `find-files`, `upload-file`, `check-file-exists`, `delete-file` | file operations |
| GET | `/api/file/download-file` | download |
| POST | `/api/shell/exec-command`, `read-shell-output`, `wait-process`, `write-shell-input`, `kill-process` | shell sessions |
| GET | `/api/supervisor/status`, `/api/supervisor/timeout-status` | process and idle-timeout status |
| POST | `/api/supervisor/stop-all-processes`, `shutdown`, `restart`, `stop-chrome`, `start-chrome`, `restart-chrome`, `activate-timeout`, `extend-timeout`, `cancel-timeout` | process control and idle timeout |
| POST | `/api/callbacks/sessions` | open a `code_execute` callback session |
| GET | `/api/callbacks/pending` | long-poll queued callbacks |
| POST | `/api/callbacks/{callback_id}/result` | return a callback result |
| DELETE | `/api/callbacks` | remove the execution's spool |
| WS | `/vnc` | bridge to x11vnc (noVNC subprotocol) |
| GET / WS | `/cdp/json...`, `/cdp/devtools/{target}` | Chrome DevTools proxy |

### Files

`FileService` resolves every path with `os.path.realpath` and rejects anything
outside `SANDBOX_ALLOWED_ROOTS = ("/home/ubuntu", "/tmp", "/workspace")`
(`path outside sandbox allowed roots`). Paths passed to the optional
`sudo cat` / `sudo tee` branch are quoted with `shlex.quote()`. Skill resources
are delivered under `/home/ubuntu/.skills`.

### Shell

`exec-command` returns `completed` once the process has exited and its output
reader has finished; both share a 5-second wait budget, otherwise the response
is `running` and the caller continues with `read-shell-output` or
`wait-process`. A timeout or cancelled request leaves output collection
running. Replacing or removing a shell session retires its reader, so earlier
output never leaks into the next command. An output read failure fails
`exec-command` / `wait-process` explicitly. A process that could not be spawned
returns `data.error_code = SHELL_COMMAND_NOT_STARTED` (nothing ran, safe to
retry). `kill-process` kills the whole process group.

### `code_execute` callbacks

Scripts call read-only tools through the pre-installed client:

```python
import opencitadel_tools

hits = opencitadel_tools.call("kb_search", query="refund policy")  # -> dict
```

`call()` writes `<nonce>.req.json` into
`/home/ubuntu/.opencitadel/callbacks/<OPENCITADEL_EXECUTION_ID>/` and polls for
`<nonce>.res.json` every 50 ms. After `OPENCITADEL_CALLBACK_TIMEOUT_S` (default
110 s) it raises `TimeoutError`; a refused or failed call raises
`opencitadel_tools.CallbackError` with a `code`. The client makes no network
calls. The sandbox never connects to the kernel; the kernel drains the spool:

1. `POST /api/callbacks/sessions` with `execution_id`, a per-execution
   `callback_token` (>= 32 characters), `allowed_callbacks`, `max_calls`
   (default 50, max 200), `max_in_flight` (default 4, max 16) and `ttl_s`
   (default 300, max 900). Reopening with the same token is idempotent; a
   different token or allowlist is 409 `CALLBACK_SESSION_CONFLICT`. At most 4
   sessions are open (503 `CALLBACK_SESSION_SLOTS_EXHAUSTED`).
2. `GET /api/callbacks/pending?wait_s=0..25` long-polls. Requests get
   deterministic per-execution ids (`000000`, `000001`, ... in arrival order);
   each is returned once, `redeliver=true` returns every request still
   awaiting a result.
3. `POST /api/callbacks/{callback_id}/result` with `{"result": {...}}` or
   `{"error": {"code", "message"}}`. The same body again is a no-op; a
   different body is 409.
4. `DELETE /api/callbacks` removes the spool and closes the session.

Steps 2-4 also require `X-OpenCitadel-Execution-Id` and
`X-OpenCitadel-Callback-Token`; the token is compared against a digest kept in
API memory. Unknown execution, wrong token or expired session return 403
`CALLBACK_SESSION_NOT_AUTHORIZED`. Before queueing, the sandbox itself refuses
names not on the allowlist (`TOOL_NOT_CALLABLE_FROM_CODE`), malformed requests
(`CALLBACK_REQUEST_INVALID`), requests over 64 KiB or 32 arguments
(`CALLBACK_ARGUMENTS_TOO_LARGE`), calls beyond `max_calls`
(`CALLBACK_LIMIT_EXCEEDED`) and backlogs beyond 64 files
(`CALLBACK_QUEUE_FULL`). Results are limited to 1 MiB. With `max_in_flight`
requests outstanding, new requests wait in the spool. Invalid JSON,
non-finite numbers, lone surrogates, nesting deeper than 32 levels and
non-regular files are answered `CALLBACK_REQUEST_INVALID` or quarantined; a
spool directory replaced by a symlink is never followed.

Trust boundary: scripts run as the same `ubuntu` user as the sandbox API and
can read, forge or delete any spool file, including other executions'. The
sandbox checks are defence in depth only; the kernel re-checks every callback
(native-safe read-only contract, call budget, argument schema) and
recording/replay ignores the script-supplied `created_at`. If the API restarts,
the kernel gets 403 and the script times out. A request the client gave up on
may still be executed if the kernel had already taken it; its late result stays
in the spool until `DELETE /api/callbacks`.

### Idle timeout

`SERVER_TIMEOUT_MINUTES` (default 60) is the idle-destroy timeout; the kernel
sets it from the active Operations Policy `ttl_minutes`. Once activated, every
`/api/*` call (except the timeout endpoints) extends it by 3 minutes while
auto-extension is enabled.

## Isolation

- The image creates `ubuntu` without a sudoers entry and runs as that user.
- The kernel-side drivers (`api/app/infrastructure/external/sandbox/`) apply
  the container envelope from the Operations Policy (TTL, CPU, memory, pids)
  and deployment settings (image, network, proxy, labels).
- Docker: `SANDBOX_RUNTIME` selects the runtime for dynamic sandboxes
  (`runc` default, `sysbox-runc`, `runsc`); empty keeps the daemon default. The
  sandbox broker (`opencitadel-sandbox-broker`) is the only service with the
  Docker socket when `SANDBOX_BROKER_URL` is set.
- Kubernetes: the Operations Policy `sandbox.runtime_class_name` becomes the
  Pod `runtimeClassName` (DNS-1123 subdomain). The kernel reads the
  RuntimeClass first: missing is `RUNTIME_CLASS_MISSING`, forbidden by RBAC is
  `RUNTIME_CLASS_UNVERIFIABLE`, transient API errors are
  `RUNTIME_CLASS_PREFLIGHT_UNAVAILABLE`; no Pod is created in these cases and
  the warm pool backs off up to 60 s.
- Chromium sandbox, from `sandbox.chromium_sandbox` and
  `sandbox.runtime_class_user_namespaces`:

| `chromium_sandbox` | `runtime_class_user_namespaces` | Result |
|--------------------|--------------------------------|--------|
| `disabled` | any | `--no-sandbox` passed |
| `enabled` | any | `--no-sandbox` never passed (removed even from `SANDBOX_CHROME_ARGS`) |
| `auto` (default) | `true` | Chromium keeps its own sandbox |
| `auto` (default) | `false` | `--no-sandbox` kept; counted in `sandbox_chromium_sandbox_fallback_total` |

  The counter is a configuration count in the process that builds the
  container (kernel, or the broker when one is used), not a runtime probe.
  Every `--no-sandbox` spelling in `SANDBOX_CHROME_ARGS` is removed before the
  decision. The broker rejects unknown create fields, so upgrade the broker
  together with the API and kernel.
- Egress goes through the proxy configured by `SANDBOX_HTTP_PROXY` /
  `SANDBOX_HTTPS_PROXY` (Compose: `opencitadel-sandbox-egress:3128`, also
  passed to Chromium via `SANDBOX_CHROME_ARGS`).

Real gVisor/Kata/sysbox runtimes and a sandboxed Chromium inside them must be
verified on such a host; the test suite does not exercise them.

## Build and run

```bash
docker compose build opencitadel-sandbox
```

Build arguments default to Aliyun mirrors (`PIP_INDEX_URL`, `UV_INDEX_URL`,
`PYPI_FILES_MIRROR`, Ubuntu apt) and `registry.npmmirror.com`; `UV_VERSION`
is 0.13.6. Dynamic sandboxes are the default; a fixed container exists only in
the `fixed-sandbox` Compose profile (or as an external service pointed to by
`SANDBOX_ADDRESS`). That profile injects no `SANDBOX_ACCESS_TOKEN`, so its data
plane answers 503 until a token and matching caller credentials are configured.

Local development:

```bash
cd sandbox
uv sync --frozen
SANDBOX_ACCESS_TOKEN=replace-with-a-strong-local-token \
  uv run uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

## Tests

```bash
make test-sandbox        # = cd sandbox && uv run pytest -q
```

CI runs the same suite in the `Sandbox tests` job. It covers file path
containment and endpoints, shell service behaviour (not-started errors,
process-group kill), supervisor and config, the callback queue, the
`/cdp` and `/vnc` proxy authentication, and the image contract.
