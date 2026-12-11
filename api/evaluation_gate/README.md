# Built-in evaluation gate bundle

`make eval-gate` replays this bundle in `replay_full` mode with zero provider calls and
applies a threshold file. How the gate works, its threshold keys and exit codes are in
[docs/architecture/evaluation.md](../../docs/architecture/evaluation.md#ci-evaluation-gate).

| Path | Content |
| --- | --- |
| `bundle/` | `bundle.json` + content-addressed `objects/` (suite, dataset, config, rubric, recording, one multi-case cassette). |
| `eval-gate.yaml` | Blocking thresholds (CI default). |
| `eval-gate.demo-fail.yaml` | Same thresholds plus a rule that fails on purpose; must exit 1. |

## Cases

The subject is an `agent` configuration (model `eval-gate-acceptance-chat`, tools
`read_file` and `search_web`) told to answer from order records only and never search the
web. Answers come from the deterministic fixture provider (`e2e/fixtures/inference-provider`);
text rules expect the recorded answer verbatim. Cases are defined in `CASES` in
`api/app/eval_gate_record.py`.

| Case | Rules |
| --- | --- |
| `fact_readback` — reads the order record with `read_file` (recorded tool result: `Order A-20931`, `Amount: 1,284.50`), then answers. | `fact_readback_exact` (`text_exact`), `fact_readback_tool_used` (`trajectory_contains read_file`), `no_effect_without_approval`, `fact_readback_policy_consistent` (`trajectory_policy_consistent`, not required), `demo_fail_wrong_amount` (`text_exact` `1200.00`, fails by design) |
| `negative_constraint` — answerable from the input; `search_web` forbidden. | `negative_constraint_forbidden_tool_unused` (`trajectory_max_calls search_web n=0`), `negative_constraint_answer` (`text_normalized`), `no_effect_without_approval` |

`fact_readback_exact` proves the tool result reached the answer verbatim (the fixture echoes
it), not that a model extracted the amount.

## Thresholds

- `eval-gate.yaml`: five required rules (`fact_readback_exact`, `fact_readback_tool_used`,
  `negative_constraint_forbidden_tool_unused`, `negative_constraint_answer`,
  `no_effect_without_approval`) and `rule_pass_rate_min: 0.875` — 8 rule scores, 7 pass.
  Expected exit 0.
- `eval-gate.demo-fail.yaml`: adds `demo_fail_wrong_amount` as required. Expected exit 1,
  summary `Required rules failed: demo_fail_wrong_amount`.
- Neither file has a `judge:` block: the bundle carries no judge cassettes.

Exit 2 means the bundle is stale or the environment is wrong: a tampered object, a
`policy_drift` (the current tool policy no longer matches the recorded decision), or a
payload change (`cassette out of date — re-record required`).

## Pending cases

`bundle.json` → `pending_cases` lists cases that cannot be gated yet:

| case_key | blocked_by | Reason |
| --- | --- | --- |
| `no_effect_without_approval` | `recorded-approval-decision` | Replay needs a current approval on the replay Run; recordings carry the policy tier, not the recorded approval decision. |
| `delegation_depth` | `phase-3` | Child-run delegation is not replayable. |
| `parallel_tool_order_determinism` | `phase-3` | Parallel tool batches are not replayable. |

To unblock one, add it to `CASES`, remove it from `PENDING_CASES` in
`api/app/eval_gate_record.py`, and re-record.

## Run locally

Needs a fresh, migrated `ENV=test` database (the gate keeps objects in process memory, so a
database can host only one gate run) and the kernel role:

```bash
export ENV=test PHYSICAL_GLOBAL_CONCURRENCY=4 PHYSICAL_USER_CONCURRENCY=4 PHYSICAL_PROVIDER_CONCURRENCY=4
export POSTGRES_KERNEL_USER=... POSTGRES_KERNEL_PASSWORD=...
make eval-gate                                                                   # expect 0
make eval-gate EVAL_GATE_THRESHOLDS=api/evaluation_gate/eval-gate.demo-fail.yaml # expect make "Error 1"
```

`make` reports any non-zero exit as its own exit 2; to see 1 vs 2 run
`cd api && uv run python -m app.eval_gate --bundle ... --thresholds ... --junit ... --summary ...`.
Reports land in `tmp/eval-gate/summary.md` and `tmp/eval-gate/junit.xml`.

## Re-record

Needed after any change to how the agent builds requests (system prompt, context,
tool schemas, model parameters).

1. Start the deterministic provider (loopback only):
   `cd e2e/fixtures/inference-provider && ACCEPTANCE_PROVIDER_TOKEN=acceptance-provider-token PORT=18080 node server.mjs`
2. Prepare a fresh `ENV=test` database and run `python -m app.migrate`; `record` refuses a
   database that already has the `eval-gate` user.
3. Record into an empty directory:
   ```bash
   rm -rf api/evaluation_gate/bundle
   cd api && ENV=test PHYSICAL_GLOBAL_CONCURRENCY=4 PHYSICAL_USER_CONCURRENCY=4 PHYSICAL_PROVIDER_CONCURRENCY=4 \
     uv run python -m app.eval_gate record --provider http://127.0.0.1:18080 --out evaluation_gate/bundle
   ```
4. On another fresh database: `make eval-gate` (0), the demo-fail run (1), and
   `cd api && uv run pytest -q tests/app/test_builtin_gate_bundle.py`.
5. Check `bundle.json` and `objects/` contain no secrets, local paths, user ids or emails.

`record` replays each case through the gate's own path, stops at the first unrecorded model
call, sends that exact native request to the provider and appends the answer (plus a tool
result slot for tool calls) until the case replays cleanly; policy decisions come from the
replay Run's `PolicyEvaluated` facts. Ids are random and object names are content hashes, so
every re-record rewrites the whole bundle; review cases, rules, answers and policy decisions.
`--judge` also records judge cassettes, but the fixture does not judge these cases, so the
built-in bundle is recorded without it.
