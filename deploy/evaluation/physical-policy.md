# Physical provider capacity

Concurrency caps on physical model sends — every provider request, including retries and
fallbacks, for ordinary and evaluation Runs. Occupancy is always counted; caps are optional.
Model: `BudgetPolicy` in `api/app/domain/evaluation/budget.py`.

| Field | Setting | Default |
| --- | --- | --- |
| `revision` | `PHYSICAL_BUDGET_POLICY_REVISION` | `1` |
| `global_concurrency` | `PHYSICAL_GLOBAL_CONCURRENCY` | unset (uncapped) |
| `user_concurrency` (original requester) | `PHYSICAL_USER_CONCURRENCY` | unset (uncapped) |
| `provider_concurrency` (per provider kind and per inventory account) | `PHYSICAL_PROVIDER_CONCURRENCY` | unset (uncapped) |

Hard-budget evaluation requires all three caps to be set (`hard_evaluation_available`), and
the CI gate refuses to start without them. `physical-policy.example.json` is the uncapped
default, not a recommendation.

## Bootstrap and change

- The kernel bootstraps revision 1 from its settings
  (`initialize_physical_policy`, `api/app/composition/physical_budget.py`); a later start
  whose settings differ from the active policy fails with `budget_policy_changed`.
- The API only reads the policy (`verify_physical_policy`) and refuses to start on a
  mismatch; an absent policy is tolerated until the kernel creates it.

To change caps, from `api/` with the kernel's database credentials:

```sh
python -m scripts.physical_budget_policy --policy /absolute/path/physical-policy.json --expected-revision 1
```

The file must hold the next revision and the complete policy. Repeats are idempotent;
`--expected-revision 0` bootstraps revision 1. Update the kernel and API settings to match
and restart them.

## Behaviour

- Activation keeps occupied slots and all reserved or spent budgets. Lowering a cap below
  occupancy blocks new sends only; unsetting a cap stops enforcement but keeps counting.
- A send releases its slot on final response evidence, or on a verified native rejection.
  Timeouts, cancellations and ambiguous errors keep both the slot and the billing hold —
  neither expiry nor restart clears an unknown remote effect.
- Each send takes a provider-kind bucket and an account bucket (the inventory `pool`);
  endpoints missing from the budget inventory share one unknown-account bucket.
