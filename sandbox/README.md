[English](README.md) · [简体中文](README.zh-CN.md)

# OpenCitadel Sandbox Service

Ubuntu 22.04-based isolated environment for code execution, browser automation, and remote desktop access.

## Tech Stack

- Ubuntu 22.04
- Python 3.12 + FastAPI (uv for dependency management)
- Node.js 24 (LTS)
- Chromium (browser automation)
- Xvfb + x11vnc (virtual display + VNC)
- Supervisor (process management)

## Architecture

Supervisor manages multiple processes:

| Process | Port                | Description                                                                 |
| ------- | ------------------- | --------------------------------------------------------------------------- |
| FastAPI | 8080                | REST API (files, Shell execution) + token-authenticated `/vnc` and `/cdp` proxies |
| Chrome  | 8222 (loopback only) | Browser instance, reached only via `/cdp/...` on 8080                      |
| Xvfb    | —                   | Virtual display (:1)                                                        |
| x11vnc  | 5900 (loopback only) | VNC server, reached only via WebSocket `/vnc` on 8080                      |

## API Endpoints

| Method | Path                           | Description       |
| ------ | ------------------------------ | ----------------- |
| POST   | `/api/file/read-file`          | Read file         |
| POST   | `/api/file/write-file`         | Write file        |
| POST   | `/api/file/upload-file`        | Upload file       |
| GET    | `/api/file/download-file`      | Download file     |
| POST   | `/api/shell/exec-command`      | Execute command   |
| POST   | `/api/shell/read-shell-output` | Read Shell output |
| GET    | `/api/supervisor/status`       | Process status    |
| POST   | `/api/callbacks/sessions`      | Open a code.execute callback session (kernel) |
| GET    | `/api/callbacks/pending`       | Long-poll queued tool callbacks (kernel)      |
| POST   | `/api/callbacks/{id}/result`   | Return a callback result (kernel)             |
| DELETE | `/api/callbacks`               | Clear the execution's callback spool (kernel) |

Every `/api/*` request requires `Authorization: Bearer <SANDBOX_ACCESS_TOKEN>`; an unconfigured token returns 503 and a wrong/missing header returns 401. API/kernel derive and inject each dynamic sandbox token with `HMAC(SANDBOX_TOKEN_SEED, sandbox_id)`; the seed stays outside the sandbox. `/openapi.json` is outside that prefix. CDP/VNC ports do not use this HTTP middleware and must remain behind internal networks and the API proxy.

### Tool callbacks for `code.execute`

Scripts run by `code.execute` can call read-only tools through the pre-installed, standard-library-only client (`tools_client/opencitadel_tools.py`, copied into `/venv/lib/python3.12/site-packages`):

```python
import opencitadel_tools

hits = opencitadel_tools.call("kb_search", query="refund policy")  # -> dict
```

The sandbox never connects to the kernel. `call()` writes `<nonce>.req.json` into `/home/ubuntu/.opencitadel/callbacks/<OPENCITADEL_EXECUTION_ID>/` and polls `<nonce>.res.json` every 50 ms; after `OPENCITADEL_CALLBACK_TIMEOUT_S` (default 110) it raises `TimeoutError`. A refused or failed call raises `opencitadel_tools.CallbackError` with a `code` (for example `TOOL_NOT_CALLABLE_FROM_CODE`). The client itself performs no network or other filesystem side effects.

The kernel drains the spool over the data plane:

1. `POST /api/callbacks/sessions` with `execution_id`, a per-execution `callback_token` (at least 32 characters, unguessable), `allowed_callbacks` (the native_safe read-only tool names), `max_calls`, `max_in_flight` and `ttl_s`. Re-opening with the same token is idempotent (kernel crash recovery); a different token returns 409.
2. `GET /api/callbacks/pending?wait_s=0..25` long-polls until new requests arrive. Each request gets a deterministic per-execution id (`000000`, `000001`, … in arrival order) used for recording/replay alignment. A request is returned once; `redeliver=true` returns every request still waiting for a result.
3. `POST /api/callbacks/{id}/result` with `{"result": {...}}` or `{"error": {"code", "message"}}` wakes the script. The same body again is a no-op; a different body returns 409.
4. `DELETE /api/callbacks` removes the spool and closes the session when the script ends.

Besides the Bearer token, every call in steps 2–4 must send `X-OpenCitadel-Execution-Id` and `X-OpenCitadel-Callback-Token`; the token is compared in constant time against a digest held only in API process memory and expires with the session. Unknown execution, wrong token and expired session all return 403, and results can only reach the matching execution's spool. Before queueing, the sandbox answers these itself: names not on the allowlist (`TOOL_NOT_CALLABLE_FROM_CODE`), malformed requests (`CALLBACK_REQUEST_INVALID`), requests over 64 KiB or 32 arguments (`CALLBACK_ARGUMENTS_TOO_LARGE`), calls beyond `max_calls` (`CALLBACK_LIMIT_EXCEEDED`) and spool backlogs beyond 64 files (`CALLBACK_QUEUE_FULL`). When `max_in_flight` requests are awaiting results, new requests wait in the spool (backpressure). Malformed entries never break the queue: invalid JSON, `NaN`/`Infinity` (including overflowing numbers such as `1e400`), lone surrogates, arguments nested deeper than 32 levels, and directories, FIFOs or symlinks in place of a request file are each answered with `CALLBACK_REQUEST_INVALID` where possible, otherwise quarantined and never retried. `/pending` does not fail because of spool contents. A spool directory replaced by a symlink is never followed.

Trust boundary: scripts run as the same uid as the sandbox API, and that user has sudo. A script can read, forge or delete any spool file, including other executions' spools; there is no filesystem isolation between executions. The sandbox checks are therefore defence in depth only. The kernel must re-check every callback (native_safe/read_only, call count, argument schema), and recording/replay must tolerate entries injected by the script. `created_at` comes from the script and is not deterministic, so it must be excluded from recording/replay alignment.

Error responses carry a stable `data.error_code`. An unknown execution, wrong token or expired session returns 403 `CALLBACK_SESSION_NOT_AUTHORIZED`. Opening a session can fail with 503 `CALLBACK_SESSION_SLOTS_EXHAUSTED` (at most 4 open sessions; a script holding the Bearer token can occupy slots) or 409 `CALLBACK_SESSION_CONFLICT` (the id is already open with another token or allowlist). The kernel should treat both as a sandbox fault.

Operational notes:

- Sessions live in the memory of a single API process. The sandbox API must run with one uvicorn worker (do not add `--workers` via `UVI_ARGS`). If the API restarts, the kernel gets 403 and the script times out.
- When a call times out on the client, its request file is removed. If the kernel had already taken it, the kernel may still run it, and the late `.res.json` stays in the spool until `DELETE /api/callbacks` removes it.

### Shell completion and output

`exec-command` returns `completed` after the process exits and its output reader finishes; the return code reports command success or failure. Both stages share the existing five-second total wait budget. If either is still pending, the response is `running`; use `read-shell-output` for output collected so far or `wait-process` to wait again within its requested timeout.

A timeout or cancellation of the waiting request leaves background output collection active. Replacing or removing the Shell session retires its previous reader, and previous output cannot enter the new command's output or console record. An output read failure makes `exec-command` and `wait-process` fail explicitly instead of reporting `completed` with partial output.

### Path containment and sudo escaping

`FileService` normalizes every file/directory path against
`SANDBOX_ALLOWED_ROOTS = ("/home/ubuntu", "/tmp", "/workspace")`
(`app/services/file.py`). After resolving symlinks and `..` components
with `os.path.realpath`, any path that lands outside those roots is rejected
with `path outside sandbox allowed roots` (`app/services/file.py`) —
the same `realpath` + `commonpath` technique the API side uses in
`source_validator.py`. Sudo-elevated file reads/writes shell out through
`sudo cat` / `sudo tee`, with both the target path and any temp file passed
through `shlex.quote()` so a malicious path cannot break out of the command
string via nested quoting. Covered by `tests/test_file_path_containment.py`,
`tests/test_file_endpoints.py`, and `tests/test_shell_service.py`.

## Local Development

### Prerequisites

```bash
pip install uv
uv sync --frozen
```

### Start Service

Inside a container or locally:

```bash
SANDBOX_ACCESS_TOKEN=replace-with-a-strong-local-token \
  uv run uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

## Docker Deployment

Sandbox deploys via root `docker-compose.yml`. After `UV_INDEX_URL` is set, Dockerfile runs `uv sync --frozen`; dependencies install to `/venv` with `PATH=/venv/bin` for `uvicorn`.

`pip install uv` and `uv sync` use overridable build args (default Aliyun PyPI, `UV_VERSION=0.13.6`, `UV_HTTP_TIMEOUT=300`). npm defaults to `registry.npmmirror.com`.

```bash
docker compose build opencitadel-sandbox
```

The default production path uses dynamic sandboxes. Deployment Settings choose the Docker or Kubernetes driver, image, network, proxy, and namespace; the active Operations Policy supplies TTL and resource limits for each authenticated create request. Fixed containers are available only through `docker compose --profile fixed-sandbox` or an explicitly deployed external sandbox service.

The image runs as the non-root `ubuntu` user without a sudo grant. The shipped `fixed-sandbox` Compose profile does not inject `SANDBOX_ACCESS_TOKEN`, so `/openapi.json` health can pass while data-plane APIs return 503. An external fixed sandbox needs explicit token injection and matching caller credentials.

### Runtime isolation and the Chromium sandbox

These settings only configure the runtime; starting a real gVisor/Kata/sysbox
sandbox and a sandboxed Chromium inside it still has to be verified on such a
host (`external_evidence_required`).

- **Kubernetes**: the Operations Policy field `sandbox.runtime_class_name`
  (Helm seed `sandbox.runtimeClassName`, e.g. `gvisor`, `kata`; empty = cluster
  default) becomes the Pod `runtimeClassName`. Values must be DNS-1123
  subdomains (lowercase, at most 253 characters, no leading/trailing `.`/`-`).
  Before creating the Pod the kernel reads the RuntimeClass; if it is missing
  the tool call fails with `RUNTIME_CLASS_MISSING` (a terminal, typed sandbox
  fault with a diagnostic that names the class and `kubectl get runtimeclass`),
  and `RUNTIME_CLASS_UNVERIFIABLE` when RBAC forbids the read. No quota or Pod
  is consumed in either case.
  Unknown-state errors while checking (HTTP 429/5xx, transport, kubeconfig)
  fail as `RUNTIME_CLASS_PREFLIGHT_UNAVAILABLE`; the warm pool backs off
  exponentially (up to 60 s) on all three codes and logs once per change.
- **Docker / Compose**: `SANDBOX_RUNTIME` selects the Docker runtime. The fixed
  `opencitadel-sandbox` service uses `runtime: ${SANDBOX_RUNTIME:-runc}`;
  dynamic sandboxes (broker or direct driver) use the same variable, empty
  keeping the daemon default. Options: `runc` (default), `sysbox-runc`
  (user namespaces), `runsc` (gVisor). Non-runc runtimes must be installed and
  registered in the Docker daemon first.
- **Chromium**: `sandbox.chromium_sandbox` decides `--no-sandbox` from the
  runtime; `sandbox.runtime_class_user_namespaces` is the operator's assertion
  that the runtime provides user namespaces Chromium can use.

| `chromium_sandbox` | `runtime_class_user_namespaces` | Result                                                                  |
| ------------------ | ------------------------------- | ----------------------------------------------------------------------- |
| `disabled`         | any                             | `--no-sandbox` passed                                                   |
| `enabled`          | any                             | `--no-sandbox` never passed (removed even from `SANDBOX_CHROME_ARGS`)  |
| `auto` (default)   | `true`                          | `--no-sandbox` removed, Chromium keeps its own sandbox                  |
| `auto` (default)   | `false`                         | `--no-sandbox` kept; counted in `sandbox_chromium_sandbox_fallback_total` |

  With `enabled` on a runtime that cannot host the Chromium sandbox, the
  browser fails to start visibly; it never silently falls back. Every
  `--no-sandbox` / `--no-sandbox=<value>` spelling in `SANDBOX_CHROME_ARGS` is
  removed before the decision, and the args are parsed and re-quoted with shell
  rules, so quoted arguments stay intact.

  `sandbox_chromium_sandbox_fallback_total{reason="runtime_without_user_namespaces"}`
  is incremented once per sandbox container/Pod configuration built while
  `auto` resolves to `--no-sandbox` (an explicit `disabled` is not counted). It
  is a configuration count, not a runtime probe: no in-image Chromium start is
  attempted. It is counted in the process that builds the configuration: the
  execution kernel for Kubernetes and direct Docker, the sandbox broker when
  `SANDBOX_BROKER_URL` is set.

  **Upgrade note:** the API/kernel send `chromium_sandbox` and
  `runtime_class_user_namespaces` in the broker's create request, which rejects
  unknown fields. Upgrade `opencitadel-sandbox-broker` together with the API and
  execution kernel (same release); an older broker refuses creates from a newer
  kernel.

### Timeout Configuration

Sandbox idle destroy timeout (minutes):

```bash
SERVER_TIMEOUT_MINUTES=60   # Recommended (pydantic-settings standard)
```

The kernel injects `SERVER_TIMEOUT_MINUTES` from the active Operations Policy `ttl_minutes`; it is not overridden by a `SANDBOX_TTL_MINUTES` environment variable.

### Ports

In Docker Compose, sandbox ports are internal only:

- `8080` — FastAPI REST API, plus the Bearer-token-protected proxies `ws://<ip>:8080/vnc`
  (VNC, bridged to x11vnc) and `http://<ip>:8080/cdp` (Chrome DevTools; `/cdp/json/*` and
  `/cdp/devtools/...`). This is the only port reachable from the sandbox network.
- `8222` / `5900` — Chrome DevTools and VNC RFB, bound to `127.0.0.1` inside the container only.
