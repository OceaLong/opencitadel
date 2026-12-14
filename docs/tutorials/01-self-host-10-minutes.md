# Tutorial 1: Self-Host OpenCitadel

[中文](01-self-host-10-minutes.zh-CN.md)

This tutorial takes a single machine from a fresh clone to a first Agent task:
start the local Compose stack with `make quickstart`, log in as the bootstrap
administrator, connect one chat model, and run a task in the sandbox. It is a
local evaluation setup; production hardening is covered in the
[deployment guide](../operations/deployment.md).

## What you need

- Docker Engine or Docker Desktop with Compose v2. `docker info` must succeed;
  the script stops with an error if Docker, Compose v2 or the daemon is missing.
- `openssl` or a readable `/dev/urandom` (used to generate secrets).
- An inference endpoint you can reach: a hosted provider API key (OpenAI,
  Anthropic, Gemini, Azure OpenAI) or a local Ollama. The model must support
  tool calls for Agent tasks.
- Time for a cold build: base images, browser/system packages and language
  dependencies are downloaded once and can take more than ten minutes on a slow
  network. Later starts reuse the cached layers.

## 1. Start the stack

```bash
git clone https://github.com/OceaLong/opencitadel.git
cd opencitadel
make quickstart
```

`make quickstart` runs `scripts/quickstart.sh`, which sources
`scripts/configure-local.sh` and then:

1. **Creates a private `.env`** (mode `0600`) from `.env.example` when none
   exists. It generates independent random secrets, including
   `BOOTSTRAP_ADMIN_PASSWORD` and the integration-secret key `SECRETS_KEK`
   (with `SECRETS_KEK_ID=primary`), and writes `BOOTSTRAP_ADMIN_EMAIL`
   (default `admin@example.com`). An existing `.env` is never regenerated;
   stored secrets are preserved on every rerun.
2. **Builds the sandbox image** with `docker compose build opencitadel-sandbox`.
   The kernel starts one sandbox container per task from this image.
3. **Starts the stack** with `docker compose up -d --build --wait
   --wait-timeout <seconds>`, waiting up to `QUICKSTART_WAIT_TIMEOUT_SECONDS`
   (default `300`) for every service to become healthy and for migrations to
   finish.
4. **Prints the login** once the stack is ready.

Expected tail of the output:

```text
OpenCitadel is ready.
  URL: http://localhost:8088
  Login: admin@example.com
  First administrator password: <64 hex characters>
After login, add an endpoint, model and chat binding in Settings → Inference.
Optional deployment settings: deploy/config/.env.reference
```

The generated password is printed only on the first successful start. Later
runs print `Password: stored BOOTSTRAP_ADMIN_PASSWORD in <path>/.env (or your
configured identity provider).` instead; read it from `.env` if you lose it.

If readiness fails, the script prints `docker compose ps --all` and the last 80
log lines of `opencitadel-migrate`, `opencitadel-api`,
`opencitadel-execution-kernel` and `opencitadel-nginx`. Fix the cause and rerun
`make quickstart`; the saved credentials are reused.

To only write `.env` without starting containers, run `make configure`.
Optional overrides are documented in `deploy/config/.env.reference`.

### What the defaults mean

| Setting | Quickstart value | Effect |
| ------- | ---------------- | ------ |
| `ENV` | `development` | Development mode; do not expose this installation publicly |
| `COMPOSE_PROFILES` | `local` | Starts the bundled MinIO object store |
| `STORAGE_PROVIDER` | `minio` | Artifacts and uploads go to the bundled MinIO |
| `FRONTEND_BASE_URL` | `http://localhost:8088` | Public origin; quickstart derives the nginx port and HTTPS switch from it |

Because the origin is plain HTTP on localhost, secure cookies are not required.
Before any shared or public deployment, follow the configuration, secrets and
HTTPS sections of the [deployment guide](../operations/deployment.md).

### Check health

```bash
curl -fsS http://localhost:8088/api/health/live
curl -fsS http://localhost:8088/api/health/ready
```

`live` reports that the API process is up; `ready` reports that its runtime
dependencies are usable.

## 2. Log in

Open the printed URL (default <http://localhost:8088>) and sign in with
`BOOTSTRAP_ADMIN_EMAIL` and the generated password. The bootstrap account is a
global administrator, so every settings tab is visible.

## 3. Connect a chat model

Inference is configured explicitly in three layers: an **endpoint** owns the
provider, base URL and credential; a typed **model** belongs to an endpoint; a
**purpose binding** selects the model used for each purpose. See
[inference](../architecture/inference.md) for the full model.

Open the account menu → **System settings** → **Inference** (the settings icon
in the left rail opens the same tab), then:

1. **Add endpoint**: enter an endpoint name, pick a provider (`OpenAI`,
   `Anthropic`, `Gemini`, `Ollama` or `Azure OpenAI`), the Base URL and the
   credential.
2. Under that endpoint, **Add model**: display name, the provider's model name,
   and model kind `chat`. Use **Probe** to check that the endpoint answers.
3. Under **Purpose bindings**, bind **Chat** to the new model.

Credentials are stored server-side and never shown again; the endpoint shows
only "Credential configured". The home page shows "Please configure a model
first" until a chat model is available.

That is all a first task needs. Knowledge bases work without further models
(text parsing and keyword search). Embedding, reranking, GraphRAG and OCR are
optional and covered in [Tutorial 2](02-internal-knowledge-base.md).

## 4. Run your first task

On the **Chat** home page, type a task, for example:

> Summarize the top three trends in enterprise AI agents and save the result as report.md

A session started from the home page runs in **Agent** mode: the agent plans,
calls tools in an isolated sandbox, and streams its steps. Generated files
appear as artifacts of the session. Tool calls that need human approval stop
with an approval card in the session and in the **Approval inbox** (header
indicator, route `/approvals`); see [governance](../architecture/governance.md).

## Optional: local models with Ollama

1. Install Ollama on the host and pull a model that supports tool calls.
2. In `.env`, allow the host gateway as a private outbound target (exact
   hostname, no wildcard):

   ```bash
   OUTBOUND_PRIVATE_HOST_ALLOWLIST=host.docker.internal
   ```

   Port `11434` is already in the default `OUTBOUND_ALLOWED_PORTS`
   (`80,443,8080,8443,8090,8091,11434`). The API and kernel containers map
   `host.docker.internal` to the host gateway.
3. Rerun `make quickstart` to apply the change.
4. Add an endpoint with provider `Ollama` and Base URL
   `http://host.docker.internal:11434/v1`, a `chat` model, and the Chat binding.

Local inference alone does not make the installation offline: web browsing,
package downloads and integrations still need network access.

## Optional: demo data

```bash
bash scripts/quickstart.sh --demo
```

This adds the `local`, `patrol` and `demo` Compose profiles to `.env` and runs
`python -m app.seed_demo` in the API container after the stack is ready. To have
the seed also register an inference endpoint, set `DEMO_INFERENCE_BASE_URL`,
`DEMO_INFERENCE_CREDENTIAL`, `DEMO_INFERENCE_MODEL` and
`DEMO_INFERENCE_PROVIDER` in `.env` first. The guided walkthrough is
[Tutorial 7](07-ten-minute-governance-demo.md); the patrol side is
[Tutorial 6](06-ops-patrol.md).

## Troubleshooting

| Symptom | What to check |
| ------- | ------------- |
| `ERROR: Docker daemon is unavailable` | Start Docker Desktop / Docker Engine and rerun |
| `ERROR: Existing .env has no installation secrets` | A hand-copied template is in place; move it aside for a fresh install, or restore the original `.env` for an existing database |
| `SECRETS_KEK is missing but SECRETS_KEK_ID is set` | The integration-secret key was lost; restore it. Quickstart refuses to generate a new key because stored integration credentials depend on it |
| Startup times out | Raise `QUICKSTART_WAIT_TIMEOUT_SECONDS` for slow machines; read the printed logs, especially `opencitadel-migrate` |
| "Please configure a model first" | No effective Chat binding; finish step 3 |
| Agent fails on the first model call | Probe the model; check the credential and that the model supports tool calls |
| Ollama unreachable | `OUTBOUND_PRIVATE_HOST_ALLOWLIST=host.docker.internal` set and stack restarted; Ollama listening on the host |

## Next

- [Tutorial 2: Internal knowledge base](02-internal-knowledge-base.md)
- [Tutorial 3: MCP integrations](03-mcp-integrations.md)
- [Deployment guide](../operations/deployment.md)
