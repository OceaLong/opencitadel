# Deployment

[中文](deployment.zh-CN.md)

OpenCitadel ships two deployment surfaces: a Docker Compose stack for a single
host (`docker-compose.yml`, driven by `make quickstart`) and a Helm chart for
Kubernetes (`deploy/helm/opencitadel`). Both run the same processes: a stateless
API, a database-authoritative execution kernel, a one-shot migration, the UI,
and an isolated sandbox plane behind an egress proxy. PostgreSQL is the only
source of truth; Redis only shortens wake-up latency and object storage holds
files and execution originals.

This guide covers the Compose stack end to end (configuration, domain and
HTTPS, migrations, health, sandbox egress, secrets, backup and recovery) and
summarizes the Helm path. Chart values are documented in the
[chart README](../../deploy/helm/opencitadel/README.md).

![Compose topology](../assets/diagrams/deploy-compose-topology.png)

## Processes and database roles

| Process | Compose service | Entrypoint | PostgreSQL login |
| --- | --- | --- | --- |
| Migration (one-shot) | `opencitadel-migrate` | `python -m app.migrate` | `POSTGRES_MIGRATION_USER` (default `opencitadel_migration_runtime`) |
| API | `opencitadel-api` | API image default command | `POSTGRES_USER` (default `opencitadel_app`) |
| Execution kernel | `opencitadel-execution-kernel` | `python -m app.execution_kernel_main` | `POSTGRES_KERNEL_USER` (default `opencitadel_execution_kernel_runtime`) |
| Sandbox broker | `opencitadel-sandbox-broker` | `python -m app.infrastructure.external.sandbox.broker` | none |
| UI | `opencitadel-ui` | Next.js server on `:3000` | none |
| Gateway | `opencitadel-nginx` | `nginx:alpine` + `deploy/nginx/generate-config.sh` | none |

The PostgreSQL administrator (`POSTGRES_ADMIN_USER`, default `postgres`) is used
only by the database container's init script
(`deploy/helm/opencitadel/files/postgres/init-app-role.sh`, mounted as
`/docker-entrypoint-initdb.d/10-opencitadel-app-role.sh`) and by backup tooling.
Compose explicitly blanks the admin and migration credentials in the API and
kernel environments, and the kernel connects with its own login rather than
`POSTGRES_USER`.

The kernel runs command admission, Run decisions, Activities, timers, outbox
delivery, projectors, automation and maintenance ticks; there is no second
worker service. Restarting or scaling it is safe because claims are fenced in
PostgreSQL. See [execution kernel](../architecture/execution-kernel.md).

## Compose services and profiles

Services without a profile always start. Optional services are enabled through
`COMPOSE_PROFILES` in `.env` (comma-separated) or `--profile` on the command
line. `.env.example` sets `COMPOSE_PROFILES=local`.

| Profile | Service | Purpose |
| --- | --- | --- |
| (none) | `opencitadel-postgres` | `pgvector/pgvector:pg16`, volume `postgres_data` |
| (none) | `opencitadel-redis` | `redis:7-alpine` with AOF; password from `REDIS_PASSWORD` |
| (none) | `opencitadel-migrate`, `opencitadel-api`, `opencitadel-execution-kernel`, `opencitadel-ui`, `opencitadel-nginx` | Core application |
| (none) | `opencitadel-sandbox-broker` | Only service with `/var/run/docker.sock`; token-authenticated lifecycle API on `:8090` |
| (none) | `opencitadel-sandbox-egress` | Squid proxy on `:3128` for sandboxes and MCP runners |
| `local` | `opencitadel-minio` | Bundled object storage (`STORAGE_PROVIDER=minio`) |
| `patrol` | `opencitadel-ops-collector` | Read-only Ops Patrol MCP server on `:8090` (ops network) |
| `actuator` | `opencitadel-ops-actuator` | Write-scoped remediation MCP server on `:8091` (ops network only) |
| `demo` | `ops-console` | Sample ticket console on `OPS_CONSOLE_PORT` (default `9099`) |
| `observability` | `opencitadel-otel-collector` | Local OTLP sink on `127.0.0.1:4317`, writes to `./tmp/otel` |
| `acceptance` | `acceptance-inference` | Deterministic inference fixture for `make acceptance-e2e` only |
| `fixed-sandbox` | `opencitadel-sandbox` | A static sandbox container, used by `scripts/tests/egress_allowlist_check.sh` |
| `mcp-runner-image` | `opencitadel-mcp-runner` | Image only, never started by Compose; build with `docker compose build opencitadel-mcp-runner` |

Networks: `opencitadel-network` (application), `opencitadel-ops-network`
(API and kernel to Collector/Actuator), `opencitadel-sandbox-network` and
`opencitadel-mcp-runner-network` (both `internal: true`, no route out except the
egress proxy), and `opencitadel-egress-network` (the proxy's outbound leg).
Every resource carries `com.opencitadel.acceptance.project` /
`com.opencitadel.acceptance.run` labels (default `none`) so acceptance cleanup
can select exactly what it owns.

## Quick start

```bash
make quickstart            # bash scripts/quickstart.sh
bash scripts/quickstart.sh --demo
make configure             # write .env only, start nothing
```

`scripts/quickstart.sh` requires Docker with Compose v2 and a reachable daemon.
It sources `scripts/configure-local.sh` and then:

1. Creates `.env` from `.env.example` on first run (mode `0600`, installed
   atomically through a hard link) and generates a distinct 64-hex value for
   each of: `API_KEY_SECRET`, `AUDIT_SIGNING_KEY`, `JWT_SECRET`,
   `SESSION_SECRET`, `SANDBOX_BROKER_TOKEN`, `SANDBOX_TOKEN_SEED`,
   `PUBLIC_CURSOR_SECRET`, `DATABASE_AUTHORIZATION_SIGNING_SECRET`,
   `METRICS_TOKEN`, `POSTGRES_ADMIN_PASSWORD`, `POSTGRES_MIGRATION_PASSWORD`,
   `POSTGRES_PASSWORD`, `POSTGRES_KERNEL_PASSWORD`, `REDIS_PASSWORD`,
   `MINIO_SECRET_KEY`, `OPS_COLLECTOR_TOKEN`, `OPS_ACTUATOR_TOKEN` and
   `BOOTSTRAP_ADMIN_PASSWORD`. It also writes `BOOTSTRAP_ADMIN_EMAIL`
   (default `admin@example.com`) and a `SECRETS_KEK` (URL-safe base64 of 48
   random bytes) with `SECRETS_KEK_ID=primary`. Values already exported in the
   shell are used instead of generated ones.
2. On later runs, preserves every stored value. An existing `.env` without any
   installation secret is refused rather than regenerated; a missing
   `SECRETS_KEK` is added only when no `SECRETS_KEK_ID` is set (otherwise it
   stops, because stored integration secrets need the original key).
3. Derives the gateway settings from `FRONTEND_BASE_URL` (see
   [Domain and HTTPS](#domain-and-https)) and, on native Linux with the standard
   socket, sets `DOCKER_SOCK_GID` from `/var/run/docker.sock`.
4. Builds `opencitadel-sandbox`, then runs
   `docker compose up -d --build --wait --wait-timeout <QUICKSTART_WAIT_TIMEOUT_SECONDS>`
   (default 300). On failure it prints `ps --all` and the last 80 log lines of
   migrate, API, kernel and Nginx.
5. With `--demo`, adds the `local,patrol,demo` profiles to `.env` and runs
   `python -m app.seed_demo` inside the API container. The optional
   `DEMO_INFERENCE_BASE_URL`, `DEMO_INFERENCE_CREDENTIAL`,
   `DEMO_INFERENCE_MODEL` and `DEMO_INFERENCE_PROVIDER` (default `openai`)
   are read from the API container environment, so put them in `.env`; with
   them the seed registers an inference endpoint, without them it skips that step.
6. Prints the URL (default `http://localhost:8088`), the login email and, only
   on the first successful start, the generated administrator password.

After the first login, configure an endpoint, a model and a chat binding in
**Settings → Inference**; there is no environment-variable fallback for
inference. See [Self-host in 10 minutes](../tutorials/01-self-host-10-minutes.md).

`make build` builds the sandbox, MCP runner, API, kernel and UI images without
starting anything. stdio MCP integrations need the runner image:
`docker compose build opencitadel-mcp-runner` (quickstart does not build it,
because it lives in the `mcp-runner-image` profile).

## Configuration

| File | Role |
| --- | --- |
| `.env.example` | Short template copied to `.env`: `OPENCITADEL_ENV_FILE`, `COMPOSE_PROJECT_NAME`, `COMPOSE_PROFILES`, `ENV`, `STORAGE_PROVIDER`, `FRONTEND_BASE_URL`, execution object retention |
| `.env` | Private installation file. Compose interpolates it and the migrate, API and kernel services load it through `env_file: ${OPENCITADEL_ENV_FILE:-.env}` |
| `.env.api` | Optional API-only file (`OPENCITADEL_API_ENV_FILE`) for the evidence signing key preset; never put the preset into `.env` |
| `deploy/config/.env.reference` | Commented reference of every optional override. Copy single lines into `.env`; never load it wholesale |

Environment variables describe topology, identity, credentials and endpoints.
Runtime behavior (knowledge-base processing, approvals, sandbox runtime class,
egress mode, Patrol admission and so on) lives in typed Runtime Policy
revisions in PostgreSQL, edited under **Settings → Runtime policy** or
`/api/runtime-policies`. Migration seeds the first Execution and Operations
Policy heads on an empty database; later migrations keep the existing head.

Settings you are most likely to touch:

| Variable | Default | Notes |
| --- | --- | --- |
| `FRONTEND_BASE_URL` | `http://localhost:8088` | Public origin. OAuth redirect (`/api/auth/oauth`) and `COOKIE_SECURE` follow it unless set explicitly |
| `ENV` | `development` | `production` enables strict secret validation (below) |
| `STORAGE_PROVIDER` | `minio` | `cos` with `COS_SECRET_ID`, `COS_SECRET_KEY`, `COS_REGION`, `COS_BUCKET` for Tencent COS; leave `COMPOSE_PROFILES` without `local` then |
| `MINIO_PUBLIC_ENDPOINT` | empty | Reachable URL for models to fetch images; empty inlines images as base64 |
| `TRUSTED_PROXY_CIDRS` | `127.0.0.1/32,::1/128` | Peers allowed to send `X-Forwarded-For`; an explicit empty value trusts none |
| `OUTBOUND_ALLOWED_PORTS` | `80,443,8080,8443,8090,8091,11434` | Ports the API/kernel outbound client may dial |
| `OUTBOUND_PRIVATE_HOST_ALLOWLIST` | empty | Exact private hostnames (for example an internal Ollama) |
| `CORS_ORIGINS` | empty | Same-origin through Nginx by default |
| `SEARCH_PROVIDER` | `bing_html` | `searxng` (`SEARCH_ENDPOINT`), `tavily` / `bing_api` (`SEARCH_API_KEY`) or `none` |
| `SMTP_HOST` … `SMTP_USE_TLS` | empty | Enables email notification channels for scheduled jobs |
| `GOOGLE_CLIENT_ID` / `GITHUB_CLIENT_ID` (+ secrets) | empty | Enable SSO buttons |
| `OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` | `90` | Application drain window |
| `OPENCITADEL_STOP_GRACE_PERIOD` | `120s` | Compose `stop_grace_period` for API and kernel |
| `EXECUTION_OBJECT_RETENTION_DAYS` | `30` | Private execution originals; pins, recordings and unresolved effects override age |

With `ENV=production`, `DeploymentSettings` (`api/core/config.py`) refuses to
start unless: `API_KEY_SECRET`, `JWT_SECRET`, `SESSION_SECRET` and
`AUDIT_SIGNING_KEY` are non-placeholder, at least 32 characters and distinct;
`SECRETS_KEK` is set and distinct from them; `SANDBOX_TOKEN_SEED` (and
`SANDBOX_BROKER_TOKEN` when `SANDBOX_BROKER_URL` is set) has at least 32
characters; `COOKIE_SECURE` is true (an HTTPS origin); the database password has
at least 16 characters; `REDIS_PASSWORD` has at least 16 characters; with
`STORAGE_PROVIDER=minio` neither MinIO key is `minioadmin`; the migration
process has explicit migration credentials; the bootstrap
admin password (when an email is set) has at least 12 characters; and
`TRUSTED_PROXY_CIDRS` contains no broad private range (use the exact ingress
address or a /24-or-narrower subnet).

## Domain and HTTPS

The gateway is `opencitadel-nginx`. Its entrypoint hook
`deploy/nginx/generate-config.sh` renders one of two templates from
`deploy/nginx/templates/` into the `nginx_conf` volume:

- `HTTPS_ENABLED=false` (default): `default.http.conf.template`, listening on
  container port 80; an empty `OPENCITADEL_DOMAIN` becomes `server_name _`.
- `HTTPS_ENABLED=true`: `default.https.conf.template`. Port 80 returns `301`
  to the public origin; port 443 terminates TLS 1.2/1.3 with
  `/etc/letsencrypt/live/${OPENCITADEL_DOMAIN}/fullchain.pem` and `privkey.pem`
  and adds HSTS. Startup fails if `OPENCITADEL_DOMAIN` is empty or the redirect
  origin is not a valid `https://` origin.

`make quickstart` derives the gateway settings from `FRONTEND_BASE_URL`, and
explicit values in `.env` win:

| Derived value | From an `http://host:port` origin | From an `https://host:port` origin |
| --- | --- | --- |
| `NGINX_PORT` (host → 80) | the URL port (80 if absent) | `80` |
| `NGINX_HTTPS_PORT` (host → 443) | `8443` | the URL port (443 if absent) |
| `OPENCITADEL_DOMAIN` | URL host | URL host |
| `HTTPS_ENABLED` | `false` | `true` |

A bare `docker compose up` does not perform this derivation; it uses the
Compose defaults (`NGINX_PORT=8088`, `NGINX_HTTPS_PORT=443`), so set the port and
domain overrides yourself when not using quickstart.

To serve a domain over HTTPS:

1. Point DNS at the host and open ports 80 and 443.
2. Obtain certificates (for example
   `certbot certonly --standalone -d citadel.example.com` while port 80 is free)
   so that `/etc/letsencrypt/live/citadel.example.com/` exists. Rendering the
   Nginx config never requests certificates.
3. In `.env` set:

   ```dotenv
   FRONTEND_BASE_URL=https://citadel.example.com
   LETSENCRYPT_DIR=/etc/letsencrypt
   ENV=production
   TRUSTED_PROXY_CIDRS=<exact proxy address, if another proxy sits in front>
   ```

   `LETSENCRYPT_DIR` is mounted read-only at `/etc/letsencrypt`; its default is
   the empty placeholder `deploy/nginx/letsencrypt/`.
4. Run `make quickstart` again (existing secrets are preserved).
5. Verify:

   ```bash
   curl -I http://citadel.example.com           # 301 to https://citadel.example.com/
   curl -I https://citadel.example.com/api/health/ready
   docker compose exec opencitadel-nginx cat /etc/nginx/conf.d/default.conf
   ```

To roll back, set `FRONTEND_BASE_URL` back to an HTTP origin, remove explicit
`HTTPS_ENABLED`, `OPENCITADEL_DOMAIN`, `COOKIE_SECURE`, `OAUTH_REDIRECT_BASE`
and port overrides, use a non-production `ENV`, and rerun quickstart. Renewed
certificates are picked up after `docker compose restart opencitadel-nginx`.

Both templates send `X-Content-Type-Options`, `Referrer-Policy` and a CSP with
`frame-ancestors 'none'`; only HTTPS sends HSTS. `/api/` is proxied with
buffering off and 86400 s read/send timeouts for SSE and the VNC WebSocket.
Details: [Nginx gateway](../../deploy/nginx/README.md).

## Migrations

`python -m app.migrate` (`api/app/migrate.py`) runs once per deploy:

1. Takes a PostgreSQL advisory lock, so concurrent deployers (Helm API
   initContainers) serialize.
2. Runs `alembic upgrade head` over `api/alembic/versions` (a single lineage
   from `0001greenfield_initial` to `0070delegated_usage_summary`).
3. Seeds the Runtime Policy heads and execution-definition heads when absent.

The API checks on startup that the database is at the Alembic head and fails
fast otherwise (`api/app/main.py`). In Compose, API and kernel wait for
`opencitadel-migrate` to complete successfully.

Role provisioning happens before the first migration. On a fresh volume the
init script creates the extensions `vector`, `uuid-ossp`, `pgcrypto` and
`pg_trgm`; the NOLOGIN group roles `opencitadel_execution_api` and
`opencitadel_execution_kernel`; and three distinct logins (migration, API,
kernel), all `NOSUPERUSER NOBYPASSRLS`. The migration login gets `CREATE` on
the database and schema (for fixed-DDL validation in a scratch schema); runtime
logins do not. The script refuses identical usernames or passwords across the
admin, migration, API and kernel roles. For an external database, provision
equivalent roles and verify:

```sql
SELECT rolname, rolsuper, rolbypassrls FROM pg_roles
WHERE rolname IN ('opencitadel_app', 'opencitadel_execution_kernel_runtime',
                  'opencitadel_migration_runtime');
```

The init script runs only on an empty data directory. Changing role passwords in
`.env` afterwards does not change them in PostgreSQL.

## Health checks and shutdown

| Component | Probe | Meaning |
| --- | --- | --- |
| API | `GET /api/health/live` | `{"status":"live"}` while the event loop serves |
| API | `GET /api/health/ready` | `200 ready` only after the full `ApiRuntime` is built; `503 not_ready` before and during drain (Compose healthcheck) |
| API | `GET /api/status` | Dependency diagnostic (PostgreSQL, Redis, …); `503` if any component errors. Not a probe |
| Kernel | `python -m app.execution_kernel_health liveness` | Heartbeat marker (`/tmp/opencitadel-execution-kernel.health`) younger than `EXECUTION_KERNEL_HEALTH_MAX_AGE_SECONDS` (30) |
| Kernel | `python -m app.execution_kernel_health readiness` | Liveness + Runtime Policy ready + connected as the kernel role + execution tables present with append-only grants (Compose healthcheck) |
| UI | `GET /healthz` on `:3000` | Next.js process |
| Broker | `GET /healthz` on `:8090` | Broker process |
| Egress proxy | TCP `3128` and status file not `reload_failed` | Squid accepting connections |

On `SIGTERM` the API withdraws readiness and the kernel stops claiming new work,
then both wait up to `OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS` (90) for in-flight
work. The platform grace period must exceed it: Compose uses
`stop_grace_period: 120s`; Helm uses `shutdown.timeoutSeconds: 90` and
`shutdown.terminationGracePeriodSeconds: 120` and refuses a smaller grace.

Useful commands:

```bash
docker compose ps
docker compose logs -f opencitadel-migrate opencitadel-api opencitadel-execution-kernel
curl -s http://localhost:8088/api/health/ready
```

To recreate containers while keeping data, keep `.env` and the project name and
run `docker compose down && make quickstart`. `down --volumes` deletes the
installation's data.

## Sandbox plane and egress

Only `opencitadel-sandbox-broker` mounts the Docker socket. It runs as uid
10001 with the socket group added through `DOCKER_SOCK_GID` (default `0` for
Docker Desktop; quickstart detects the group on native Linux). API and kernel
call it at `SANDBOX_BROKER_URL` with `SANDBOX_BROKER_TOKEN` and never see the
socket. Each sandbox's data-plane token is `HMAC(SANDBOX_TOKEN_SEED, sandbox_id)`,
computed by API and kernel; the seed never enters a sandbox.

| Variable | Default | Notes |
| --- | --- | --- |
| `SANDBOX_DRIVER` | `docker` | Helm uses `kubernetes` |
| `SANDBOX_IMAGE` | `opencitadel-sandbox` | Built by quickstart |
| `SANDBOX_NETWORK` | `<project>_opencitadel-sandbox-network` | Leave empty; the bare network name fails with "network not found" |
| `SANDBOX_RUNTIME` | empty (daemon default) | `runc`, `sysbox-runc` or `runsc`, installed in the daemon first |
| `MCP_RUNNER_IMAGE` | `opencitadel-mcp-runner` (Compose) | Empty disables stdio MCP (`MCP_RUNNER_NOT_CONFIGURED`) |
| `MCP_STDIO_IN_PROCESS` | `false` | `true` spawns stdio servers in the kernel; development only |
| `MCP_RUNNER_MAX_RUNNERS` etc. | see `.env.reference` | Per-runner memory, CPU, pids, idle, lifetime and session limits |

`SANDBOX_RUNTIME_CLASS_NAME`, `SANDBOX_RUNTIME_CLASS_USER_NAMESPACES` and
`SANDBOX_CHROMIUM_SANDBOX` only seed the first Operations Policy head.

Sandboxes and MCP runners sit on internal networks; their only way out is
`opencitadel-sandbox-egress` (Squid, `deploy/squid/squid.conf`). Squid first
denies non-safe ports (allowed: 80, 443, 8080, 8443), `CONNECT` outside 443/8443,
`.localhost`/`.local`/`.internal` and metadata names, and private, loopback,
link-local, CGNAT, documentation, benchmark (`198.18.0.0/15`) and multicast
ranges. It then includes a deployment-global file driven by the Operations
Policy field `egress_proxy.mode`:

- `denylist` (default): every remaining destination is allowed.
- `allowlist`: only hosts in `source_access.url_allowlist` and their subdomains;
  an empty list denies all egress.

The API renders that include and publishes it (`EGRESS_POLICY_PUBLISHER=file`
into the shared `squid-conf-d` volume in Compose; a ConfigMap in Helm) on
startup, on every Operations Policy publish and every 300 s ±20 % to heal drift.
Publishes are audited as `runtime_policy.egress_proxy.publish`.
`deploy/squid/entrypoint.sh` polls the include every `EGRESS_CONF_POLL_SECONDS`
(5), validates it line by line, runs `squid -k parse`, installs it as
`/tmp/opencitadel-egress/allowlist.conf` and sends `SIGHUP`. A rejected file is
logged and the previous include stays active; a failed reload writes
`reload_failed`, which makes the healthcheck fail. Until a valid include
exists, `EGRESS_PROXY_MODE` seeds it (`allowlist` seeds deny-all); keep it equal
to the policy mode. Established `CONNECT` tunnels survive a reconfigure;
restart the proxy to cut them.

Two scripts check a running stack: `scripts/tests/egress_allowlist_check.sh`
(needs `COMPOSE_PROFILES=local,fixed-sandbox`) and
`scripts/tests/mcp_runner_compose_check.sh` (needs the runner image). Hosts
whose DNS answers with `198.18.0.0/15` addresses (some VPN/TUN tools) see public
names blocked by design. See [security](../architecture/security.md).

## Secrets and key rotation

Never regenerate `.env` for an existing database: stored data is encrypted or
signed with these values. Back up `.env` (and `.env.api`) separately from the
data, in a secret manager.

| Secret | Protects | Rotation |
| --- | --- | --- |
| `API_KEY_SECRET` (`API_KEY_SECRET_ID`) | Inference credential envelopes (`fernet_v2`) | Move the old value to `API_KEY_PREVIOUS_SECRETS` (`{"<id>":"<old>"}`), set a new id and secret, restart API and kernel, re-save each inference endpoint, then drop the old entry |
| `JWT_SECRET` | Access tokens | Old value into `JWT_PREVIOUS_SECRETS` until in-flight tokens expire |
| `AUDIT_SIGNING_KEY` (`AUDIT_SIGNING_KEY_ID`) | Audit chain HMAC | Old value into `AUDIT_PREVIOUS_SIGNING_KEYS` |
| `DATABASE_AUTHORIZATION_SIGNING_SECRET` | RLS authorization context (`app.auth_signature`); empty falls back to `SESSION_SECRET` | The database stamps its copy at first migration. After changing it run `python -m app.rotate_db_signing_secret`, then restart API and kernel |
| `PUBLIC_CURSOR_SECRET` | SSE cursors; empty derives from `API_KEY_SECRET` | Replace; old cursors become invalid |
| `SECRETS_KEK` (`SECRETS_KEK_ID`) | `integration_secrets` and the stored evidence signing key | See below |
| `SANDBOX_BROKER_TOKEN`, `SANDBOX_TOKEN_SEED`, `METRICS_TOKEN`, `OPS_*_TOKEN` | Internal service authentication | Replace and restart the affected services |

KEK rotation (platform administrator):

1. Set a new `SECRETS_KEK` with a new `SECRETS_KEK_ID`, move the old pair into
   `SECRETS_PREVIOUS_KEKS`, and roll it out to every API and kernel process.
2. `GET /api/admin/secrets/kek` reports rows per key id and whether a rotation
   is running.
3. `POST /api/admin/secrets/kek/rotate` with
   `{"confirm_kek_id": "<new id>"}` re-encrypts under the current key in batches
   (`batch_size` default 200, optional `max_rows`); call again until `complete`.
   Mismatched confirmation, a concurrent rotation and a key mismatch return
   `KEK_ROTATION_CONFIRMATION_MISMATCH`, `KEK_ROTATION_IN_PROGRESS` and
   `KEK_KEY_MISMATCH`. Calls are audited as `admin.kek_rotation`.
4. Remove the old pair only after the status reports complete, then restart.

The evidence-package Ed25519 key is generated by the API on first start and
stored encrypted under `SECRETS_KEK`. A preset (`EVIDENCE_SIGNING_PRIVATE_KEY_B64`,
`EVIDENCE_SIGNING_KEY_ID`) belongs only in `.env.api`; rotate it with a new key
id. Public keys are served at `GET /api/compliance/signing-keys`, and packages
verify offline with `python scripts/verify_evidence_package.py`. Evidence
anchoring (`EVIDENCE_ANCHOR`, `EVIDENCE_ANCHOR_URL`) and the content budget
(`EVIDENCE_MAX_CONTENT_BYTES`) are API settings. The trust model is described
in [governance](../architecture/governance.md).

## Observability

`METRICS_TOKEN` guards `GET /api/metrics` (`Authorization: Bearer …`; without a
token it returns 404). The kernel exposes Prometheus metrics on
`EXECUTION_KERNEL_METRICS_PORT` (default `9108`, `0` disables; loopback only
without a token). OpenTelemetry export is off until `OTEL_ENABLED`,
`OTEL_SERVICE_NAME` and `OTEL_EXPORTER_ENDPOINT` are set; the `observability`
profile provides a local collector at `http://opencitadel-otel-collector:4317`
(make `./tmp/otel` writable first). Metrics, alerts and dashboards are covered
in [observability](observability.md).

## Kubernetes (Helm)

```bash
helm lint deploy/helm/opencitadel --set publicUrl=https://citadel.example.com
helm upgrade --install opencitadel deploy/helm/opencitadel \
  --namespace opencitadel --create-namespace \
  --set publicUrl=https://citadel.example.com
```

The chart defaults to `env.ENV=production` and `SANDBOX_DRIVER=kubernetes`,
bundled single-replica PostgreSQL, Redis and MinIO, two API and two kernel
replicas with HPAs, NetworkPolicies and the egress proxy. Migration runs as an
initContainer of the API Deployment (`migrate.enabled`). A production render
fails without an HTTPS origin (`publicUrl`, `env.FRONTEND_BASE_URL` or an
enabled `ingress.host`). Credentials are generated once into role-specific
Secrets and reused on upgrade; `helm template` cannot look them up, so pass
them explicitly or use `existingSecrets`. NOTES prints how to read the first
administrator login. Ingress is off by default: route `/api` to
`<release>-api:8000` and `/` to `<release>-ui:3000`. Optional toggles, all off by
default: `pdb.enabled` (PodDisruptionBudgets for API and kernel),
`monitoring.serviceMonitor` / `monitoring.prometheusRule` /
`monitoring.grafanaDashboards` (see [observability](observability.md)),
`observability.otel.*` (the `OTEL_*` variables), `evidenceSigning.*` (an
API-only evidence key preset) and `backup.enabled`. Full value reference:
[chart README](../../deploy/helm/opencitadel/README.md). The Ops Collector and
Actuator can also be deployed standalone from `deploy/kustomize/`; see
[Ops Patrol operations](ops-patrol.md).

## Host preparation

For a single Ubuntu host, `deploy/scripts/host-tune.sh` (run as root) sets
`somaxconn`/`tcp_max_syn_backlog` to 65535 and `vm.swappiness=10`, adds a 4 GiB
swapfile and rotates Docker JSON logs (100 MB × 3), restarting Docker.
`deploy/scripts/verify-host-health.sh before|after` captures memory, swap,
`vmstat` and container snapshots. See [deploy scripts](../../deploy/scripts/README.md).

## Backup and recovery (Compose)

```bash
bash scripts/backup.sh backups/2026-12-11          # default: backups/<timestamp>
bash scripts/verify-backup.sh backups/2026-12-11
bash scripts/restore.sh backups/2026-12-11 restore_drill_20261211
```

All three wrap `scripts/backup_tool.py` (standard library + Docker CLI). Run
from the repository root with the same `.env` and `COMPOSE_PROJECT_NAME` as the
running stack; the tool always adds `--profile local`.

Backup:

- Supports only the bundled MinIO (`STORAGE_PROVIDER=minio`,
  `MINIO_ENDPOINT=opencitadel-minio:9000`, a named `/data` volume). COS,
  external MinIO and bind mounts are refused; use a provider snapshot workflow.
- The destination must not exist; it is created with mode `0700`.
- Stops every running service except PostgreSQL and Redis (a maintenance
  window), then writes `postgres.dump` (`pg_dump -Fc`), `roles.sql`
  (`--roles-only --no-role-passwords`), `table-counts.tsv` and
  `minio-data.tar.gz` (via `alpine:3.20`, override with
  `OPENCITADEL_BACKUP_ARCHIVE_IMAGE`). Stopped services are restarted in a
  `finally` block, including on failure or `SIGTERM`.
- `manifest.json` (version 1) records sizes, SHA-256 hashes, an object index
  and the source images. It says `complete` only after every step and the
  restart succeeded; otherwise `partial`.
- Redis, sandbox files and secrets are not backed up.

`verify-backup.sh` checks the manifest and payloads offline. `restore.sh`
verifies first, then requires a new `restore_<name>` target different from the
source project, creates fresh volumes and an isolated PostgreSQL container with
no network, restores roles and the dump with a random recovery superuser,
compares every table count, extracts objects into an empty volume and compares
the object index. It writes `restore-<target>.json` with status
`payload_verified` and `application_smoke_verified: false`, stops the container
and keeps the volumes. This is a drill, not a cutover: attach the volumes to a
separately isolated project, reapply role passwords from your secret manager,
keep the original encryption and signing keys, and check login, session
history, a knowledge document, an exported evidence package and pending
approvals before accepting it.

The Helm `backup.enabled` CronJob is a database-only `pg_dump` to a PVC
(`backup.schedule` default `0 2 * * *`, `backup.retention` 7 dumps).
Regression tests for the tooling run without Docker:
`python3 -m unittest discover -s scripts/tests -p test_backup_tooling.py -v`.

## Release images

Release tags build, scan (Trivy) and push nine images with SBOM and provenance
attestations: `api`, `execution-kernel`, `migrate`, `sandbox-broker`, `ui`,
`sandbox`, `mcp-runner`, `ops-collector` and `ops-actuator`
(`.github/workflows/release.yml`). The chart uses `api` (also for the migrate
initContainer), `execution-kernel`, `ui`, `sandbox`, `mcp-runner`,
`ops-collector` and `ops-actuator`; the broker is Compose-only. Deploy by
digest. The `acceptance-inference` fixture is never released and exists only
in the Compose `acceptance` profile.

## Recovering a quarantined owner scope

If the kernel quarantines Runs after repeated planner failures, an administrator
can submit the owner scope (`user:<id>` or `team:<id>`) with a reason in the
**Execution recovery** card of the admin dashboard (`/admin`), or run
`python -m app.rebuild_execution_projection --scope user:<id>` with kernel
credentials. Recovery replays original events and releases only verified Runs;
it never replays an unknown external write. See
[execution kernel](../architecture/execution-kernel.md).
