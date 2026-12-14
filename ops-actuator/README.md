# OpenCitadel Ops Actuator

[中文](README.zh-CN.md)

The Ops Actuator is the write-side sibling of the [Ops Collector](../ops-collector/README.md): a separately deployed MCP service that can restart, scale or roll back Kubernetes workloads an operator registered in advance, and nothing else. Only the platform's `remediation.execute` Activity calls its write tools, after the remediation was policy-evaluated and (for T1/T2) approved; no model ever receives these tools. Each write is journaled before it is sent, bound to a platform-frozen operation identity, and answered with a receipt the platform verifies. The full lifecycle is in [Ops Patrol architecture](../docs/architecture/ops-patrol.md#remediation).

![Approved remediation sequence](../docs/assets/diagrams/patrol-remediation-sequence.png)

## Tools

| Tool | Annotation | Arguments | Result |
| --- | --- | --- | --- |
| `get_capabilities` | read-only | — | Manifest: `schema_version` 2, `actuator_version`, `target_ref`, `enabled_tools`, input/output schema hashes, `effect_contract`, `overall_capability_hash` |
| `get_target` | read-only | `namespace`, `workload`, `kind` (`deployment`/`statefulset`) | `TargetIdentity`: `schema_version` 2, `target_ref`, namespace, workload, kind, current `uid` |
| `plan_operation` | read-only | `action`, `namespace`, `workload`, `kind`, `parameters` | `PlanEnvelope`: `target`, `capability_hash`, `before_snapshot` (incl. `template_sha256`), `planned_patch`, `impact_summary`, `plan_digest`; no patch and no journal entry |
| `get_operation` | read-only | `operation_id` | Retained receipt, or a conservative resolution of an unfinished operation; never patches a workload |
| `restart_workload` | destructive | `namespace`, `workload`, `kind`, `idempotency_key`, `operation_id`, `payload_digest`, `target_uid` | Sets pod-template annotation `opencitadel.io/restarted-at` |
| `scale_workload` | destructive | same + `replicas` (0–1000, within registered bounds) | Sets `spec.replicas` |
| `rollback_workload` | destructive | same as restart; Deployments only | Replaces the pod template with the previous owned ReplicaSet's template (`deployment.kubernetes.io/revision`); fails `NO_ROLLBACK_REVISION` if there is none |

`plan_digest` is SHA-256 of canonical JSON `{action, target, capability_hash, baseline, planned_patch}` where `baseline` is `uid`, `generation`, `replicas`, `template_sha256` from the before-snapshot. The platform binds it into the approval and recomputes it before sending.

`payload_digest` is SHA-256 of canonical JSON `{action, target_ref, namespace, workload, kind, target_uid, parameters}` (`contracts.operation_payload_digest`), with `parameters` `{"replicas": N}` for scale and `{}` otherwise. A write whose digest does not recompute is `PAYLOAD_DIGEST_MISMATCH`.

## Write protocol

Per write call (`actuator.py: _run`):

1. Validate arguments; require the namespace in `ALLOWED_NAMESPACES`, the workload in `ALLOWED_WORKLOADS` with the same kind (`TARGET_DENIED`, `KIND_MISMATCH`), replicas within `min_replicas..max_replicas` (`REPLICAS_OUT_OF_BOUNDS`), non-empty identity fields and a matching digest.
2. Create or read the key journal ConfigMap (`oca-op-<hash>` of provider namespace, target ref, caller authority, key) in state `preparing`. An existing journal with a different binding is `OPERATION_CONFLICT`; a terminal one is returned as a replay (`action_outcome=skipped_idempotent`). The operation id is bound once (`oca-id-<hash>`).
3. Acquire the per-target gate (`oca-gate-<hash>` of namespace/kind/workload). If the previous operation on that target has no durable terminal receipt, the call returns `OPERATION_PENDING`.
4. Read the target once, check its UID (`TARGET_UID_MISMATCH`), build the patch (business change plus `opencitadel.io/operation-id` and `opencitadel.io/payload-digest` annotations, preconditioned on the original UID and `resourceVersion`), reject sensitive literals (`OPERATION_JOURNAL_SENSITIVE`: secret-shaped strings or non-empty `value`, `command`, `args`, password/token-like keys, which conservatively rejects rollbacks to templates with literal env values or commands), and persist it as `prepared`.
5. Move to `sending` by compare-and-swap, apply the single patch, and write the receipt (`applied`, or `not_applied` for a rejection before sending).
6. If the patch call fails or a concurrent contender won, resolve from the journal and the target annotations instead of retrying; a conflict never rebases onto a newer `resourceVersion`.

Envelope (`ActuatorEnvelope`, `schema_version` 2): `operation_id`, `state` (`pending`, `applied`, `not_applied`, `unknown`), `action_outcome` (`applied`, `skipped_idempotent`, `failed`, `pending`, `unknown`), `receipt_revision`, `payload_digest`, `key_digest`, `target` (`cluster`, namespace, workload, kind, uid), `receipt`, `before`, `after`, evidence and error. A receipt carries `schema_version` 1, identities, `caller_authority`, `provider_namespace`, state, `revision`, `before`, `after`, `error_code` and `recorded_at`; its evidence ref is `actuator://operations/{operation_id}/receipts/{revision}` with the receipt's SHA-256 and a 90-day expiry. A failure without a durable receipt always reports `state=unknown`; only a receipt may claim `not_applied`. If the response would exceed `MAX_OUTPUT_BYTES`, duplicate snapshots are dropped first and identities are never truncated.

Journals have no TTL and no delete path: terminal receipts double as permanent idempotency tombstones. Each ConfigMap is limited to 512 KiB with 16 KiB reserved for the receipt (`OPERATION_JOURNAL_TOO_LARGE`). Journal read/write failure is `OPERATION_JOURNAL_UNAVAILABLE` and fails closed before a new patch. Other Kubernetes writers can still remove recovery proof (annotations), so this is not a distributed exactly-once guarantee; such cases stay `unknown`.

### Error codes

`NAMESPACE_DENIED`, `TARGET_DENIED`, `TARGET_NOT_FOUND`, `KIND_MISMATCH`, `REPLICAS_OUT_OF_BOUNDS`, `IDEMPOTENCY_KEY_MISSING`, `NO_ROLLBACK_REVISION`, `K8S_ERROR`, `TIMEOUT`, `OUTPUT_TOO_LARGE`, `INTERNAL`, `OPERATION_CONFLICT`, `OPERATION_NOT_FOUND`, `OPERATION_UNKNOWN`, `OPERATION_PENDING`, `OPERATION_JOURNAL_UNAVAILABLE`, `OPERATION_JOURNAL_TOO_LARGE`, `OPERATION_JOURNAL_SENSITIVE`, `PAYLOAD_DIGEST_MISMATCH`, `TARGET_UID_MISMATCH`. Raw Kubernetes exception text is never returned.

## Configuration

Environment only, prefix `OPS_ACTUATOR_` (`config.py`).

| Variable | Default / range | Purpose |
| --- | --- | --- |
| `OPS_ACTUATOR_TARGET_REF` | `opencitadel-local` | Cluster identity; must equal the Pack `target_ref` |
| `OPS_ACTUATOR_CALLER_AUTHORITY` | `opencitadel-platform` | Principal represented by the bearer token; part of journal names |
| `OPS_ACTUATOR_PROVIDER_NAMESPACE` | `opencitadel-ops-actuator` | Stable provider identity; part of journal names |
| `OPS_ACTUATOR_JOURNAL_NAMESPACE` | `opencitadel` (manifests: Pod namespace) | Where journal ConfigMaps live |
| `OPS_ACTUATOR_ALLOWED_NAMESPACES` | `["opencitadel"]` | Non-empty namespace allowlist |
| `OPS_ACTUATOR_ALLOWED_WORKLOADS` | `{}` | `{namespace: {workload: {kind, min_replicas (0), max_replicas}}}`; anything unlisted is denied |
| `OPS_ACTUATOR_TOKEN` | `""` | Bearer token; HTTP transport refuses to start below 32 characters |
| `OPS_ACTUATOR_TRANSPORT` / `_ALLOW_STDIO` | `streamable-http` / `false` | stdio for development only |
| `OPS_ACTUATOR_HOST` / `OPS_ACTUATOR_PORT` | `0.0.0.0` / `8091` | Listener; MCP path `/mcp` |
| `OPS_ACTUATOR_CONCURRENCY` | `4` (1–8) | Concurrent Kubernetes calls |
| `OPS_ACTUATOR_MAX_OUTPUT_BYTES`, `_MAX_ROWS`, `_MAX_ARRAY_ITEMS`, `_MAX_STRING_CHARS` | 65536, 200, 200, 32768 | Output bounds |
| `PATROL_DEMO_CONTEXT` | — | Required outside a cluster; there is no fallback to the current kubectl context |

Do not change `TARGET_REF`, `CALLER_AUTHORITY` or `PROVIDER_NAMESPACE` for a deployment that already has journals: they are hashed into journal names and existing operations would no longer be found.

```yaml
opsActuator:
  enabled: true
  targetRef: cluster-a
  allowedNamespaces: [opencitadel]
  allowedWorkloads:
    opencitadel:
      opencitadel-api:
        kind: deployment
        min_replicas: 2
        max_replicas: 10
```

## Deployment and permissions

- Helm: `opsActuator.enabled=true` renders Deployment, Service (8091), generated token Secret, RBAC and NetworkPolicy. Kustomize: `deploy/kustomize/ops-actuator` (token Secret is empty and must be provisioned).
- RBAC: a Role per allowed namespace grants `get/list/watch/patch` on `deployments` and `statefulsets` and `get/list` on `replicasets`; a Role in the Actuator's namespace grants `get/create/update` on `configmaps`. No Secrets, exec/attach, create/delete, list/watch/delete of ConfigMaps.
- NetworkPolicy: ingress 8091 only from `api` and `execution-kernel` Pods; egress only DNS and TCP 443/6443. The Helm execution-kernel NetworkPolicy needs an added egress rule to 8091 (see [operations](../docs/operations/ops-patrol.md#rbac-and-network-boundaries)).
- Register it on the platform as a **global** MCP server named exactly `ops-actuator` with an `Authorization: Bearer` header. Never attach its tools to a Skill.
- Compose (`docker compose --profile actuator up -d opencitadel-ops-actuator`) passes no workload registry and mounts no kubeconfig: transport and authentication only.

Container hardening matches the Collector: UID/GID 10001, read-only root, all capabilities dropped, `RuntimeDefault` seccomp, 32 MiB `/tmp`.

## Tests

```bash
cd ops-actuator
uv sync --frozen
uv run pytest -q
```

CI runs this in the "Ops Actuator tests" job. `make test-actuator` runs it together with the API-side remediation, activity-worker and RBAC tests. `tests/test_rbac_baseline.py` asserts the shipped Kustomize and fixture RBAC and egress ports. The real recovery suite needs a disposable `kind-opencitadel-patrol-*` context and is local-only:

```bash
ACTUATOR_K8S_INTEGRATION=1 \
ACTUATOR_EVIDENCE_DIR=/absolute/path/to/evidence \
PATROL_DEMO_CONTEXT=kind-opencitadel-patrol-... KUBECONFIG=/path/to/disposable/kubeconfig \
uv run pytest -q tests/integration/test_operation_recovery.py
```

It runs separate MCP processes, kills one after a successful PATCH while withholding the response, and checks concurrent calls, conflicting keys, retained receipts, missing recovery proof and journal permission loss. `PATROL_RUN_REMEDIATION_FIXTURE=true ./scripts/run-patrol-fixtures.sh` creates the cluster and runs it together with fixture 21 (see [demo/patrol](../demo/patrol/README.md)).

## Related

- [Ops Patrol architecture](../docs/architecture/ops-patrol.md)
- [Ops Patrol operations](../docs/operations/ops-patrol.md)
- [Tutorial 06](../docs/tutorials/06-ops-patrol.md)
- [Governance](../docs/architecture/governance.md)
