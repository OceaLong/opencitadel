# Evaluation execution capacity

Run execution slots for evaluation: how many subject and Judge Runs may be active at once.
They are independent of physical model-send capacity ([physical-policy.md](physical-policy.md))
and isolated environments ([environment-capacity.md](environment-capacity.md)). Model:
`ExecutionSlotPolicy` in `api/app/domain/evaluation/execution_slots.py`.

| Field | Setting | Default |
| --- | --- | --- |
| `revision` | `EVALUATION_EXECUTION_POLICY_REVISION` | `1` |
| `subject_limit` (per workspace) | `EVALUATION_SUBJECT_CONCURRENCY` | `5` |
| `judge_limit` (per workspace) | `EVALUATION_JUDGE_CONCURRENCY` | `2` |
| `global_limit` | `EVALUATION_EXECUTION_GLOBAL_LIMIT` | unset (uncapped) |
| `user_limit` (original requester) | `EVALUATION_EXECUTION_USER_LIMIT` | unset (uncapped) |

`execution-policy.example.json` is the default policy as a file.

## Bootstrap and change

The kernel bootstraps revision 1 from its settings on an empty database
(`api/app/composition/evaluation_execution.py`). On every later start the settings must equal
the active policy exactly, otherwise startup fails with `execution_policy_changed`.

To change limits, write a complete policy with the next revision and activate it with the
kernel's database credentials, from `api/`:

```sh
python -m scripts.evaluation_execution_policy --policy /path/to/execution-policy.json --expected-revision 1
```

The command activates revision 2 only if revision 1 is current; an identical repeat is a
no-op and `--expected-revision 0` bootstraps revision 1. Then set the kernel environment to
the same values and restart the kernel. To revert, activate another, higher revision.

## Behaviour

- Occupied slots survive policy changes and restarts; there is no TTL. Lowering a limit
  below current occupancy only blocks new acquisitions.
- The scheduler acquires the slot (`evaluation_execution.prepare`) in the same transaction
  as the budget binding and the `CreateRun` command; replaying the same preparation does not
  take a second slot.
- Ordinary (non-evaluation) Runs never touch these pools. Releasing an execution slot does
  not release physical unknown holds or environment fences.
