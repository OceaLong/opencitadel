# Environment capacity

Limits on concurrently held isolated evaluation environments (suite mode `isolated`). They
are independent of Run execution slots and physical model-send capacity. Model:
`EnvironmentCapacityPolicy` in `api/app/domain/evaluation/environment_capacity.py`.

| Field | Setting | Default |
| --- | --- | --- |
| `revision` | `EVALUATION_ENVIRONMENT_POLICY_REVISION` | `1` |
| `workspace_limit` | `EVALUATION_ENVIRONMENT_CONCURRENCY` | `2` |
| `global_limit` | `EVALUATION_ENVIRONMENT_GLOBAL_LIMIT` | unset (uncapped) |
| `user_limit` (lease requester) | `EVALUATION_ENVIRONMENT_USER_LIMIT` | unset (uncapped) |

Every lease that is not `verified_clean` holds a slot — `allocated`, `preparing`, `ready`,
`leased`, `cleaning` and `quarantine` all count. Occupancy is derived from the lease rows,
so restarts, policy changes and claim expiry cannot reset it. A quarantined lease is freed
only after administrator repair (`POST /api/evaluation/environments/leases/{lease_id}/repair`)
and a verified cleanup; there is no force release.

## Bootstrap and change

The kernel bootstraps revision 1 (`initialize_environment_capacity`,
`api/app/composition/environment_capacity.py`) or requires an exact match with the active
policy. To change limits, from `api/` with the kernel's database credentials:

```sh
python -m scripts.environment_capacity_policy --policy /absolute/path/environment-policy.json --expected-revision 1
```

Example policy keeping global/user uncapped and lowering the workspace limit:

```json
{"revision": 2, "workspace_limit": 1, "global_limit": null, "user_limit": null}
```

Repeats are idempotent; stale revisions or different content fail. Align the settings and
restart the workers afterwards.

## Behaviour

- Tightening below current occupancy blocks new allocations; cleanup continues and existing
  holds are kept. Raising a limit does not rewrite leases.
- An allocation uses the minimum of the environment version's requested concurrency and the
  active workspace limit; registered environment versions need no republication.
- Allocation, lease insertion and the prepare intent share the scheduler's kernel
  transaction; a capacity rejection rolls back all three. The API never allocates.
- Enabling the local adapter needs `EVALUATION_LOCAL_DOCKER_ENABLED=true`, an
  `EVALUATION_TEST_INVENTORY_PATH` file (see `local-fixture.example.json`) and `ENV` other
  than `production`.

## Local fixture inventory

`local-fixture.example.json` is the closed schema read by
`api/app/infrastructure/evaluation/environment_inventory.py`: `schema_version: 1`, allowed
sandbox `images`, `fixture_image`, `bootstrap_image`, `targets` (`TestTarget`: `kind`
`http|mcp|a2a|actuator`, `protocol` `http-fixture-v1|mcp-stateless-json-2025-03-26|a2a-jsonrpc-0.3`,
endpoint such as `http://allowed.e04.test:8081`) and `credentials` (only the synthetic
resolver `synthetic-e04-v1`). Image values are local Docker content ids (`sha256:…`), not
registry digests; nothing is pulled or built automatically. An administrator then registers
targets through `GET /api/evaluation/environments/inventory` and
`POST /api/evaluation/environments/inventory/{kind}/{identity}/register`, and the environment
version through `POST /api/evaluation/environments/registry`. The owned-Docker tests run only
with `E04_REAL_DOCKER=1`.
