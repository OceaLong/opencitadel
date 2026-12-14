# Ten-Minute Governance Demo

[中文](07-ten-minute-governance-demo.zh-CN.md)

A single Compose stack demonstrates the governance loop in about ten minutes:
a read-only Ops Patrol, a deterministic Finding, one persisted browser
approval, audit and execution chain verification, and a signed evidence
package verified offline. Everything runs locally; no Kubernetes cluster is
needed.

## 1. Start and seed

```bash
bash scripts/quickstart.sh --demo
```

What happens:

| Step | Source | Result |
|---|---|---|
| Configure `.env` | `scripts/configure-local.sh` | First run generates and persists `BOOTSTRAP_ADMIN_PASSWORD`, `OPS_COLLECTOR_TOKEN` and the other installation secrets |
| Select profiles | `scripts/quickstart.sh` | Adds `local`, `patrol`, `demo`: `opencitadel-ops-collector` and `ops-console` start with the core stack |
| Build and wait | `scripts/quickstart.sh` | Builds the sandbox image, then `docker compose up -d --build --wait` |
| Seed | `python -m app.seed_demo` (`api/app/seed_demo.py`) | Registers the `ops-collector` MCP server with the Collector bearer token and nine read-only tool policies; optionally registers a demo inference endpoint, model and `chat` binding; creates the draft Pack **Demo Governance Patrol** |

Quickstart prints the URL (default `http://localhost:8088`), the admin login
and, on first run only, the generated password. The seed is idempotent; rerun
quickstart at any time.

For the inference step, set `DEMO_INFERENCE_BASE_URL`,
`DEMO_INFERENCE_CREDENTIAL` and `DEMO_INFERENCE_MODEL` (optionally
`DEMO_INFERENCE_PROVIDER`, default `openai`) in `.env` before running
quickstart. Otherwise add an endpoint, model and `chat` binding in
**Settings → Inference** after login. Section 3 needs a tool-capable model;
the Patrol in section 2 does not use the model for its verdicts.

## 2. Run the Patrol and manufacture a Finding

The seeded Pack has three checks, all against the Collector's registered
targets (defaults in `docker-compose.yml`, `OPS_COLLECTOR_HTTP_PROBES` and
`OPS_COLLECTOR_DEPENDENCIES`):

| Check id | Probe | Target | Severity on fail |
|---|---|---|---|
| `dependency-health` | `dependency_status` | `primary-dependencies` (PostgreSQL) | critical |
| `endpoint-health` | `http_probe` | `primary-endpoint` (`http://opencitadel-api:8000/api/status`) | critical |
| `demo-console-health` | `dependency_status` | `demo-console-tcp` (TCP `ops-console:9099`) | warning |

1. Open **Ops Patrol** (`/patrols`) and select **Demo Governance Patrol**.
2. Click **Revalidate**. Validation runs as a formal execution-kernel Run that
   checks the live Collector capabilities against the Pack.
3. Click **Activate** (enabled once the current version is validated).
4. Click **Run now** and open the run (`/patrol-runs/{id}`). All three checks
   pass.

Now make the third check fail on purpose:

```bash
docker compose --profile demo stop ops-console
```

Click **Run now** again. `demo-console-health` fails and produces a warning
Finding. The refused TCP dial still returns a Collector envelope with
`status="ok"` and `data.healthy=false`, so the server-side
`PatrolAssertionEngine` evaluates `$.healthy eq true` and records a FAIL; no
model decides the outcome. (An `http_probe` against a stopped target would
return `status="unavailable"` and skip assertion evaluation; the seed avoids
that on purpose, see the docstring in `api/app/seed_demo.py`.)

Restore the target before continuing:

```bash
docker compose --profile demo start ops-console
```

If you changed `COMPOSE_PROJECT_NAME`, add `--project-name <name>` to both
commands. On the Finding you can **Acknowledge**, mark **Resolved** or
**False positive**; **Download evidence package** on the run exports its
Collector evidence.

## 3. Approve one browser action

This step needs the sandbox browser to reach `ops-console`. With stock
settings the sandbox egress proxy denies private addresses and port 9099;
apply the `.env` change in
[Governed Web Operator, step 2](04-governed-web-operator.md#2-let-the-sandbox-browser-reach-opsconsole)
first.

1. Open **Chat** (`/`), pick the **Web Operator** Skill and your model.
2. Ask: `Open http://ops-console:9099 and sign in as agent/agent123.`
3. In the **Web Operator scope** dialog keep **Owned infrastructure** and the
   allowed domains `ops-console, localhost`, then **Start Web Operator
   session**.
4. The first `browser_navigate` call stops at an approval card showing the
   frozen tool, arguments and risk. Click **Approve**.

**Approve** sends `POST /api/approval-batches/{approval_id}/commands/decide`
for that single persisted invocation. It does not post a message into the
chat and authorizes nothing else; the next interactive call asks again.

## 4. Verify the evidence

| What | Where |
|---|---|
| Governance trends | **Admin → Governance** (`/admin/governance`): pending approvals, audit chain status, governance events by day, approval outcomes, Ops Patrol trend, remediation outcomes |
| Audit hash chain | **Admin → Audit log** (`/admin/audit`) → **Verify chain** |
| Session timelines | **Admin → Evidence center** (`/admin/compliance`) → open the Web Operator session → Run, approval and Activity timelines; **Verify chain** checks the execution chain |
| Signed package | Evidence center → **Download ZIP**; `manifest.json` lists each member's SHA-256, signatures are in `signatures.json` and `chain-signature.txt` |

Verify the package offline. On the Evidence center page click **Download
public keys** (it saves `opencitadel-evidence-signing-keys.json`, the
response of `GET /api/compliance/signing-keys`), then:

```bash
python scripts/verify_evidence_package.py evidence-<sessionId>.zip \
  --public-keys opencitadel-evidence-signing-keys.json
```

| Exit code | Meaning |
|---|---|
| `0` | Verified: signatures, file hashes and anchor (if any) all OK |
| `1` | Failed: tampered, unlisted or duplicate member, wrong key, anchor mismatch |
| `2` | Usage or configuration error |
| `3` | Not fully trusted: checked only against keys embedded in the package, or an anchor that cannot be fully checked offline |

Tamper test: unzip the package, edit `audit-report.md`, zip it again and rerun
the script; it exits `1`.

## What this demo does not cover

The Compose demo has no Kubernetes target, so it stops at Findings. The
proposal → approval → Ops Actuator → re-check loop for remediation runs
against a disposable kind cluster; see [Ops Patrol](06-ops-patrol.md) and the
operator guide in [operations/ops-patrol](../operations/ops-patrol.md).

## Further reading

- [Governance](../architecture/governance.md): tiers, approvals, evidence
- [Ops Patrol architecture](../architecture/ops-patrol.md): Packs, Collector, assertion engine
- [Execution kernel](../architecture/execution-kernel.md): Runs and validation Runs
- [Deployment](../operations/deployment.md): profiles, `.env`, credentials
