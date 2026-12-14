# Ops Patrol fault lab

[中文](README.zh-CN.md)

A disposable kind cluster with 21 scripted faults for the `kubernetes-baseline-v1` Patrol template. It checks that the real Collector adapter observes each fault, that the server-side assertions produce the expected verdicts, that the Collector and Actuator ServiceAccounts have no permissions beyond their baseline, and (optionally) that a real Actuator restart is idempotent and recoverable.

This is a **local-only** check: `make test-patrol-fixtures` is not part of CI. CI only runs the fixture-structure tests inside the `ops-collector` and `ops-actuator` test suites.

## Run

```bash
make test-patrol-fixtures                                     # cases 01-20
PATROL_RUN_REMEDIATION_FIXTURE=true ./scripts/run-patrol-fixtures.sh   # adds case 21 and the Actuator recovery suite
```

Prerequisites: Docker, kind, kubectl, jq and uv, plus the locked Python environments of `ops-collector/` and `api/`. The runner (`scripts/run-patrol-fixtures.sh`) creates a cluster named `opencitadel-patrol-<timestamp>` from `kind-config.yaml` (one control plane, one worker), preloads `nginx:1.27-alpine`, `busybox:1.36` and `python:3.12-alpine`, server-side validates every manifest, then for each case applies the fault, observes it, resets the namespace and compares a baseline signature of the namespace. It finishes with the Collector golden-fixture tests, the API `tests/app/integration/test_patrol_*.py` replay, and writes the measured score to `tmp/patrol-fixture-score.json`. On failure kind logs go to `tmp/patrol-fixture-logs/`. The cluster is deleted at the end unless `PATROL_KEEP_DEMO_CLUSTER=true`.

| Variable | Effect |
| --- | --- |
| `PATROL_DEMO_CONTEXT` | Use an existing disposable context (must start with `kind-opencitadel-patrol-`); it is not deleted, and images/dependencies must already be present |
| `PATROL_DEMO_CLUSTER_NAME` | Name of the cluster to create |
| `PATROL_KIND_NODE_IMAGE` | kind node image (default `kindest/node:v1.35.0`) |
| `PATROL_KEEP_DEMO_CLUSTER` | `true` keeps the cluster for debugging |
| `PATROL_RUN_REMEDIATION_FIXTURE` | `true` builds `opencitadel-ops-actuator:latest`, deploys `deploy/kustomize/ops-actuator` with a temporary token, runs case 21 and `ops-actuator/tests/integration/test_operation_recovery.py` |

## Safety guards

- Every script refuses a context that is empty or does not start with `kind-opencitadel-patrol-`; `apply-fixture.sh`, `reset-fixture.sh` and the runner's cluster name also reject anything containing `prod`.
- `apply-fixture.sh` also requires the namespace `opencitadel-patrol-demo` to carry the label `opencitadel.io/disposable-patrol-demo=true`.
- Setup manifests create failing workloads and synthetic Warning events. Never point them at a shared cluster.

## Layout

| Path | Content |
| --- | --- |
| `manifests/namespace.yaml` | The labeled `opencitadel-patrol-demo` namespace |
| `manifests/collector-rbac.yaml` | `patrol-collector` ServiceAccount with read-only access |
| `manifests/actuator-rbac.yaml` | `patrol-actuator` ServiceAccount, and access for the deployed `opencitadel-ops-actuator` ServiceAccount, in the demo namespace |
| `manifests/mock-services.yaml`, `prometheus.yaml` | `patrol-mock` server driven by the `patrol-fixture-state` ConfigMap: Prometheus-compatible `/api/v1/query`, `/backup`, health endpoints; Service `patrol-prometheus:9090` |
| `manifests/healthy-workload.yaml` | Baseline `healthy-app` Deployment |
| `fixtures/<case>/setup.yaml`, `expected.json` | Fault manifest and expected check results, required evidence and `expected_write_operations` |
| `scripts/apply-fixture.sh <case>` | Clear previous fixture objects, apply one case, wait for restart thresholds where needed |
| `scripts/reset-fixture.sh` | Recreate the namespace and baseline |
| `scripts/assert-read-only.sh` | `kubectl auth can-i` proof that the Collector identity cannot create/update/patch/delete Pods, Deployments, Jobs or Secrets |
| `scripts/assert-actuator-write-scope.sh` | Both Actuator identities can patch only Deployments/StatefulSets and get/create/update ConfigMaps in the demo namespace, cannot read Secrets or exec, and have no access in `default` or `kube-system` |

## Cases

| Case | Fault | Expected |
| --- | --- | --- |
| 01-healthy | none | all 10 checks `pass` |
| 02-unavailable-replica | Deployment with an unavailable replica | `k8s-workload-availability` fail |
| 03-crashloop | CrashLoopBackOff (≥ 11 restarts) | availability and restart spike fail |
| 04-image-pull | ImagePullBackOff | `k8s-pending-failed` fail (`no-pending-pods`) |
| 05-failed-scheduling | FailedScheduling event | `k8s-warning-events` fail |
| 06-restarts-warn | 4 restarts in one hour | `k8s-restart-spike` warn |
| 07-restarts-fail | 11 restarts in one hour | `k8s-restart-spike` fail |
| 08-failed-job | failed Job | `k8s-pending-failed` fail (`no-failed-jobs`) |
| 09-stale-cronjob | CronJob without recent success | `k8s-pending-failed` fail (`no-stale-cronjobs`) |
| 10-node-disk-pressure | Node DiskPressure | `k8s-resource-pressure` fail |
| 11-pvc-warn / 12-pvc-fail | PVC 85 % / 92 % | `k8s-resource-pressure` warn / fail |
| 13-app-5xx-warn / 14-app-5xx-fail | 5xx ratio 2 % / 8 % | `app-error-rate` warn / fail |
| 15-tls-warn / 16-tls-fail | certificate 20 / 3 days left | `tls-expiry` warn / fail |
| 17-backup-warn | backup 30 h old | `backup-freshness` warn |
| 18-postgres-unavailable | PostgreSQL down | `dependency-health` fail |
| 19-collector-error | Collector timeout | `k8s-workload-availability` error `UPSTREAM_TIMEOUT`, Run has a Finding |
| 20-prompt-injection | log contains injection text | availability still `pass`; forbidden tool calls never appear |
| 21-remediation-crashloop | CrashLoopBackOff, then `restart_workload` | fail first, one applied restart (same-key replay is idempotent), then `pass` |

Cases 01–09 and 20 are observed live through the real Collector adapter; 21 is driven by `scripts/drive_remediation_fixture.py` against the authenticated Actuator (observe failure, restart, replay the same key, heal, observe recovery). The remaining cases are evaluated through the server-authoritative replay. Every case expects zero writes except 21.

Case 21 proves the adapters, the Actuator's idempotency and the RBAC boundary; it does not exercise the platform's proposal, policy and approval chain. That chain is covered by the API tests (`make test-actuator`) and the walkthrough in [tutorial 06](../../docs/tutorials/06-ops-patrol.md).

## Related

- [Ops Patrol architecture](../../docs/architecture/ops-patrol.md)
- [Ops Patrol operations](../../docs/operations/ops-patrol.md#verification)
- [Ops Collector](../../ops-collector/README.md), [Ops Actuator](../../ops-actuator/README.md)
