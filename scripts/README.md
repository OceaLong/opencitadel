# Repository Scripts

[中文](README.zh-CN.md)

Operational, test and documentation scripts run from the repository root.
Most are wrapped by `make` targets.

## Scripts

| Script | Make target | Purpose |
| --- | --- | --- |
| [`quickstart.sh`](quickstart.sh) | `make quickstart` | Create or reuse `.env`, build the sandbox image, start Compose and wait for readiness; `--demo` adds the `local,patrol,demo` profiles and runs `python -m app.seed_demo` |
| [`configure-local.sh`](configure-local.sh) | `make configure` | Create `.env` with generated secrets without starting containers; sourced by `quickstart.sh` |
| [`backup.sh`](backup.sh) | | Quiesced backup of the local Compose PostgreSQL and bundled MinIO with a hashed manifest |
| [`verify-backup.sh`](verify-backup.sh) | | Offline check of a backup manifest and its payloads |
| [`restore.sh`](restore.sh) | | Recovery drill into fresh volumes and an isolated PostgreSQL container |
| [`backup_tool.py`](backup_tool.py) | | Implementation behind the three backup scripts (standard library + Docker CLI) |
| [`verify_evidence_package.py`](verify_evidence_package.py) | | Offline verification of an evidence package ZIP: Ed25519 signatures against trusted keys, optional HMAC, per-member SHA-256, optional RFC 3161 / transparency-log anchor |
| [`run-acceptance-e2e.sh`](run-acceptance-e2e.sh) | `make acceptance-e2e` | Local full-stack acceptance; runs `python -m scripts.acceptance.runner` |
| [`acceptance/`](acceptance/) | | Runner, evidence manifests, capacity and fault helpers behind the acceptance run; `compose.loopback.yml` binds host ports to loopback |
| [`run-patrol-fixtures.sh`](run-patrol-fixtures.sh) | `make test-patrol-fixtures` | Create a disposable kind cluster, replay the Ops Patrol fixtures in `demo/patrol/fixtures/` and score them |
| [`score_patrol_fixtures.py`](score_patrol_fixtures.py) | | Writes the measured fixture score; called by the runner |
| [`drive_remediation_fixture.py`](drive_remediation_fixture.py) | | LLM-free driver for fixture 21 (Actuator remediation); used when `PATROL_RUN_REMEDIATION_FIXTURE=true` |
| [`seed_execution_visualization.py`](seed_execution_visualization.py) | | Deterministic capacity fixture construction used by the capacity tooling |
| [`execution_capacity/`](execution_capacity/) | `make test-capacity` | Capacity source, live load and reference-evidence tooling with its own tests |
| [`check-docs.sh`](check-docs.sh) | | Documentation checks used by CI: bilingual pairs and size parity, index coverage, link resolution, diagram references, banned terms, env-template consistency |
| [`tests/`](tests/) | | Unit tests for backup tooling, quickstart, Nginx rendering and the evidence verifier (CI: `cd api && uv run python -m unittest discover -s ../scripts/tests`), plus live-stack checks `egress_allowlist_check.sh` and `mcp_runner_compose_check.sh` |

## Quickstart and configuration

`quickstart.sh` needs Docker with Compose v2 and a running daemon. It never
overwrites stored secrets; an existing `.env` without any installation secret
is refused. `make configure` prepares `.env` without Docker. Behavior, generated
keys and derived gateway settings are described in
[Deployment](../docs/operations/deployment.md#quick-start).

## Backup and recovery

```bash
bash scripts/backup.sh [backups/<name>]
bash scripts/verify-backup.sh backups/<name>
bash scripts/restore.sh backups/<name> restore_<target>
```

Only the bundled MinIO backend is supported. The backup stops application
services during the dump. The restore is a drill that ends with
`payload_verified` and `application_smoke_verified: false`. See
[Deployment: Backup and recovery](../docs/operations/deployment.md#backup-and-recovery-compose).

## Evidence verification

```bash
python scripts/verify_evidence_package.py package.zip --public-keys keys.json [--tsa-root tsa-root.pem]
```

`keys.json` is an archived copy of the signing keys served by
`GET /api/compliance/signing-keys`. Set `AUDIT_SIGNING_KEY` to also check the
HMAC signature. Exit codes: `0` verified, `1` a check failed, `2` usage or
unusable trusted inputs, `3` not fully trusted (embedded keys only, or an
anchor that cannot be verified offline).

## Acceptance and Patrol fixtures

Both are local-only and not run in CI.

```bash
make acceptance-e2e
./scripts/run-acceptance-e2e.sh --disposable
make test-patrol-fixtures
```

The acceptance runner owns a unique Compose project and run id and only
removes resources carrying its exact labels; see [E2E](../e2e/README.md).

`run-patrol-fixtures.sh` needs `kind`, `kubectl` and Docker. It creates
`kind-opencitadel-patrol-<timestamp>` (node image `PATROL_KIND_NODE_IMAGE`,
default `kindest/node:v1.35.0`), refuses any context not named
`kind-opencitadel-patrol-*`, validates fixtures with a server-side dry run,
replays fixtures 01–20 read-only and deletes the cluster unless
`PATROL_KEEP_DEMO_CLUSTER=true`. `PATROL_RUN_REMEDIATION_FIXTURE=true` also
builds the Actuator and runs fixture 21. Never apply fixture manifests to a
shared cluster. See [Ops Patrol fault lab](../demo/patrol/README.md).

## Documentation checks

```bash
./scripts/check-docs.sh
```

Run after changing docs; CI runs it in the "Documentation checks" job. It
requires every doc under `docs/architecture`, `docs/operations` and
`docs/tutorials` and every listed module README to exist as an English/Chinese
pair (Chinese docs under `docs/` at least 60% of the English line count), links
in `docs/README.md` / `docs/README.zh-CN.md` to every doc of that language,
resolvable relative links and images, PNG-only diagrams that are all
referenced, no removed terms, and consistent `.env.example` / `.env.e2e` /
configuration reference.

## Related

- [Deployment](../docs/operations/deployment.md)
- [Self-host in 10 minutes](../docs/tutorials/01-self-host-10-minutes.md)
- [E2E acceptance](../e2e/README.md)
- [Deploy scripts](../deploy/scripts/README.md)
