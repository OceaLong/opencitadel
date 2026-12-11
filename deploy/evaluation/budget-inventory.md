# Evaluation budget inventory

Hard-budget evaluation reserves a fixed, code-reviewed token ceiling for every physical
model send. The inventory tells the deployment which endpoints map to which reviewed
profile and provider account. Set `EVALUATION_BUDGET_INVENTORY_PATH` to an
administrator-owned JSON file shaped like `budget-inventory.example.json` (loader:
`api/app/infrastructure/evaluation/budget_inventory.py`; model: `BudgetInventory` in
`api/app/domain/evaluation/budget_capabilities.py`). Configurations published without an
inventory stay unavailable for hard-budget evaluation.

```json
{
  "revision": "<any non-empty string>",
  "endpoints": {"<endpoint id>": {"provider": "openai", "origin": "https://api.openai.com/v1", "pool": "<account>"}},
  "profiles": [{"endpoint_id": "<endpoint id>", "model": "gpt-4.1-2025-04-14", "profile": "openai-gpt41-chat-v1", "price": null}]
}
```

- Endpoint ids must be existing model endpoint ids; `origin` must equal the profile's origin
  exactly; endpoints of one provider account share a `pool`.
- No credentials belong here; they stay in the scoped endpoint store.

## Profiles

| Profile | Provider / model | Origin | Reserved input + max output |
| --- | --- | --- | --- |
| `openai-gpt41-chat-v1` | openai / `gpt-4.1-2025-04-14` | `https://api.openai.com/v1` | 1,047,576 + 32,768 |
| `anthropic-haiku45-messages-v1` | anthropic / `claude-haiku-4-5-20251001` | `https://api.anthropic.com` | 200,000 + 64,000 |
| `gemini25-flash-generate-content-v1` | gemini / `gemini-2.5-flash` | `https://generativelanguage.googleapis.com` | 1,048,576 + 65,536 |
| `acceptance-chat-v1` | openai / `acceptance-chat` | `http://acceptance-inference:8080/v1` | 262,144 + 4,096 |

The full input window is reserved even for a short prompt, so batch budgets must be large.
Profiles cover text and client-executed function tools only; images, remote files, provider
server tools and multiple candidates are rejected. `acceptance-chat-v1` is the test fixture:
it needs `"acceptance_fixture": true` in the file, `EVALUATION_ACCEPTANCE_ENABLED=true` and
`ENV=test`.

## Prices

`price: null` gives token-only authority. A suite with `money_budget` needs a `PriceSnapshot`
with every applicable rate (input, output, cache read/write, reasoning); missing rates are
never treated as zero. The example ships no rates.

## Changes

Configuration publication captures the inventory fingerprint and every fallback candidate
allowed by the execution resilience policy; a candidate without a profile blocks
publication. Any inventory change invalidates old proofs for new admissions: publish a new
configuration version (old versions are never rewritten). Loading the inventory does not
schedule anything or reserve quota.
