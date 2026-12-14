# Ops Patrol: read-only checks, then approved remediation

[中文](06-ops-patrol.zh-CN.md)

This tutorial runs Ops Patrol twice. Part 1 uses the local Docker Compose stack: a read-only Collector, a seeded Pack, a manufactured Finding and the signed evidence ZIP. Part 2 moves to Kubernetes and adds the Ops Actuator: propose a restart, approve it, watch the single write, and see the automatic recheck resolve the Finding. Part 3 shows how to rehearse both paths on a throwaway kind cluster.

How it works is described in [Ops Patrol architecture](../architecture/ops-patrol.md); production settings are in the [operations runbook](../operations/ops-patrol.md).

## Part 1: read-only Patrol on Docker Compose

### Before you start

- Docker with Compose v2 and the repository checked out.
- No model endpoint is needed: Patrol verdicts are computed by the server.

The Compose Collector has no Kubernetes credentials, so this part uses only HTTP and TCP probes against Compose services.

### 1. Allow the Collector hostname

The platform refuses outbound connections to private addresses unless the exact hostname is allowlisted. Before starting, add this line to `.env` (create it with `make configure` if it does not exist yet):

```bash
OUTBOUND_PRIVATE_HOST_ALLOWLIST=opencitadel-ops-collector
```

Port 8090 is already in the default `OUTBOUND_ALLOWED_PORTS`.

### 2. Start the stack with the demo seed

```bash
bash scripts/quickstart.sh --demo
```

`--demo` adds the `local`, `patrol` and `demo` Compose profiles (API, kernel, UI, `opencitadel-ops-collector`, the `ops-console` sample app), generates `OPS_COLLECTOR_TOKEN` if missing, waits for readiness and then runs `python -m app.seed_demo` inside the API container. The seed is idempotent and:

- registers a global MCP server `ops-collector` at `http://opencitadel-ops-collector:8090/mcp` with the bearer header and all nine read-only tool policies;
- optionally registers an inference endpoint if `DEMO_INFERENCE_*` variables are set (not needed here);
- creates a draft Pack **Demo Governance Patrol** owned by the bootstrap administrator, with three checks: `dependency-health` (`dependency_status` on `primary-dependencies`), `endpoint-health` (`http_probe` on `primary-endpoint`) and `demo-console-health` (`dependency_status` on `demo-console-tcp`).

Log in with the URL and credentials quickstart prints.

### 3. Validate and activate

1. Open **Ops Patrol** (`/patrols`) and select **Demo Governance Patrol**.
2. Select **Revalidate**. The Pack goes to `validating` while the execution kernel runs a validation Run: `get_capabilities`, then one read-only dry run per distinct probe.
3. When the summary shows `ok`, the capability hash and the enabled tools, select **Activate**.

If validation fails, the summary lists the reason. `Collector unavailable` usually means the allowlist from step 1 is missing or the token header does not match.

### 4. Run and review

1. On the Pack page select **Run now**. The UI sends a fresh `Idempotency-Key`; double clicks do not create a second Run.
2. Open the Run (`/patrol-runs/{id}`). It ends as `completed` when all three checks pass.
3. For each check, review status, severity, observed fields, assertion results and evidence references. The report is also saved as a document artifact `patrol-{run_id}.md` in the Run's Session.
4. Select **Download evidence package** and inspect `manifest.json`, `patrol/check-results.json` and `signatures.json`. Verification steps are in the [runbook](../operations/ops-patrol.md#evidence-verification).

### 5. Manufacture a Finding

```bash
docker compose stop ops-console
```

Select **Run now** again. `demo-console-health` now fails: the TCP dial is refused, the Collector still returns `status=ok` with `data.healthy=false`, and the server assertion `$.healthy eq true` turns that into `fail` with the check's `severity_on_fail` (`warning` in the seed). The Run ends `completed_with_findings` and an open Finding appears.

Decide the Finding with **Acknowledge**, **Resolved** or **False positive** (a reason is mandatory for false positive). Running again while it is still failing refreshes the same Finding (`occurrence_count` grows) instead of opening a new one.

```bash
docker compose start ops-console
```

A check against a stopped HTTP endpoint behaves differently: the probe returns `unavailable`, assertions are skipped, and the check becomes `error` with the Collector's error code and a fixed `warning` severity. Both produce Findings; only `fail` reflects the Pack's own threshold and severity.

### 6. Build your own Pack and schedule it

**Ops Patrol → Create patrol** opens a four-step wizard: choose the Collector and a template (`compose-services-baseline-v1` matches the Compose Collector's default probes; `kubernetes-baseline-v1` needs a Kubernetes Collector), set `target_ref` (must equal `OPS_COLLECTOR_TARGET_REF`, `opencitadel-local` by default), cluster, namespaces and environment, review the fixed checks, then the daily schedule, timezone and notification channels. **Create and dry run** creates the Pack, validates it and activates it when validation passes.

Enable the schedule only after a manual Run looks right. The cron must be daily (`minute hour * * *`). Any later edit increments the Pack version, returns it to `draft` and pauses the schedule until it is revalidated and activated.

## Part 2: Kubernetes and approved remediation

Remediation needs a real cluster: the Compose Actuator has no workload registry and no Kubernetes credentials.

### 1. Deploy Collector and Actuator

With the Helm chart (details in the [runbook](../operations/ops-patrol.md#helm)):

```yaml
opsCollector:
  enabled: true
  targetRef: cluster-a
  allowedNamespaces: [opencitadel]
opsActuator:
  enabled: true
  targetRef: cluster-a
  allowedNamespaces: [opencitadel]
  allowedWorkloads:
    opencitadel:
      opencitadel-ui:
        kind: deployment
        min_replicas: 1
        max_replicas: 3
env:
  OUTBOUND_PRIVATE_HOST_ALLOWLIST: opencitadel-ops-collector,opencitadel-ops-actuator
```

Use one `targetRef` for both services. Register the Kubernetes probe targets the template needs (`pvc-utilization`, `app-5xx-ratio`, `primary-tls`, `primary-database`, `primary-dependencies`, `primary-endpoint`) or build a Pack whose checks only use the Kubernetes probes. If the chart's NetworkPolicies are enabled, add kernel egress to the Actuator on 8091 (see [RBAC and network boundaries](../operations/ops-patrol.md#rbac-and-network-boundaries)).

### 2. Register and switch on

As an administrator:

1. Register the Collector as in Part 1, URL `http://opencitadel-ops-collector:8090/mcp`, with the nine tool policies.
2. Register the Actuator with name exactly `ops-actuator`, visibility **global**, URL `http://opencitadel-ops-actuator:8091/mcp` and its own `Authorization: Bearer` header. Do not attach its tools to any Skill.
3. In **Settings → Runtime policy → Operations**, set `patrol.remediation` to `enabled` (`propose_only` lets you rehearse proposals without execution).

Create, validate and activate a Pack from `kubernetes-baseline-v1` with namespace `opencitadel` and `target_ref` `cluster-a`, then run it until a Kubernetes check (for example `k8s-workload-availability`) reports a Finding.

### 3. Propose

1. In the Run detail, select **Propose remediation** on the Finding. It is offered only for checks whose probe starts with `k8s_`.
2. Choose **Restart workload**, **Scale workload** (enter target replicas within the registered bounds) or **Rollback workload** (Deployments only; always the immediately previous revision).
3. Enter the workload name (`opencitadel-ui`); the baseline probes do not name one.
4. Review the impact summary and rollback plan, confirm, and submit.

The API checks the Actuator capability manifest, resolves the target UID with `get_target`, checks `patrol.remediation`, evaluates the policy tier, asks `plan_operation` for a read-only plan, and admits a `remediation` Run. The remediation is `proposed`.

### 4. Approve

Select **View approval session**, or open the approval inbox (`/approvals`). T1/T2 approvals show the plan card: plan digest, target and UID, impact and patch. Approve it. (A T0 tier runs without approval; T3 is denied; a rejected or expired approval ends the Run without any Actuator call and the remediation becomes `cancelled`.)

Before sending, the Activity re-checks the remediation mode, the kill switch and the policy verdict, and recomputes the plan; if the workload changed since approval you are asked to approve the new plan. Then exactly one `restart_workload` call is sent with `rem:{id}`, the operation id, payload digest and target UID.

### 5. Verify

The remediation moves `executing → executed`. A recheck Patrol Run starts automatically from the original Pack snapshot (**View recheck run**). If the remediated check passes, the remediation becomes `verified` and the original Finding `resolved`; otherwise it becomes `failed` with `recheck_failed` and the Finding stays open. If the status shows **Outcome unknown**, do not rerun the action; follow [the runbook](../operations/ops-patrol.md#remediation-with-an-unknown-outcome).

Download the evidence ZIP of both the original and the recheck Run; the remediation Run and its approval appear in the governance and audit views.

### 6. Switch off safely

- `patrol.remediation=disabled` stops new proposals and execution; read-only Patrol keeps working.
- `patrol.admission=paused` stops all new Patrol Runs, manual and scheduled; existing Runs, Findings and evidence stay readable.

## Part 3: rehearse on a disposable kind cluster

`scripts/run-patrol-fixtures.sh` (also `make test-patrol-fixtures`) is a local-only check, not part of CI. It needs Docker, kind, kubectl, jq and uv, creates its own `kind-opencitadel-patrol-*` cluster (or reuses one named by `PATROL_DEMO_CONTEXT`), asserts the Collector is read-only and the Actuator's write scope, applies each fault in `demo/patrol/fixtures/`, observes the Kubernetes cases (01–09, 20) through the real Collector adapter, resets the baseline after every case, then runs the Collector golden-fixture tests and the API Patrol integration tests and writes a score to `tmp/patrol-fixture-score.json`. The cluster is deleted at the end unless `PATROL_KEEP_DEMO_CLUSTER=true`.

```bash
make test-patrol-fixtures
PATROL_RUN_REMEDIATION_FIXTURE=true ./scripts/run-patrol-fixtures.sh   # adds fixture 21: restart via the real Actuator
```

Fixture 21 builds and deploys the Kustomize Actuator into the kind cluster, restarts a crash-looping Deployment through the authenticated Actuator (`scripts/drive_remediation_fixture.py`), checks idempotent replay, heals the workload and checks recovery; the script then also runs the Actuator operation-recovery integration tests. It exercises the adapters and permission boundaries, not the platform approval chain. See [demo/patrol](../../demo/patrol/README.md).
