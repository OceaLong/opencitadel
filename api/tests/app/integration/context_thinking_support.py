"""Reviewed Anthropic profile whose candidates declare reasoning passthrough and a budget."""

import json

from sqlalchemy import text

from app.application.evaluation.budget_service import BudgetAuthority
from app.domain.evaluation.budget_capabilities import BudgetInventory
from tests.app.execution_test_support import execution_admin_session

THINKING_SETTINGS = {
    "kind": "chat",
    "temperature": 0.7,
    "max_output_tokens": 8192,
    # Haiku 4.5 is an older model: explicit budget mode (current models use adaptive).
    "thinking_mode": "budget",
    "thinking_budget_tokens": 2048,
}


async def install_thinking_anthropic(configurations):
    """Primary and fallback become passthrough Anthropic models with a thinking budget."""
    service = configurations[0]
    async with execution_admin_session() as db:
        await db.execute(
            text("""
INSERT INTO inference_endpoints(id,display_name,provider,base_url,credential,credential_encryption)
SELECT 'context-anthropic','Context thinking','anthropic','https://api.anthropic.com',credential,credential_encryption
FROM inference_endpoints WHERE id='e02-endpoint'
""")
        )
        await db.execute(
            text("""
UPDATE inference_models SET endpoint_id='context-anthropic',model_name='claude-haiku-4-5-20251001',
 settings=CAST(:settings AS jsonb),capabilities=CAST(:capabilities AS jsonb)
WHERE id IN ('e02-model','e05-fallback')
"""),
            {
                "settings": json.dumps(THINKING_SETTINGS),
                "capabilities": json.dumps({"reasoning_passthrough": True}),
            },
        )
        await db.commit()
    inventory = service.budgets.inventory.model_dump(mode="json")
    inventory["revision"] = "context-thinking-anthropic-v1"
    inventory["endpoints"]["context-anthropic"] = {
        "provider": "anthropic",
        "origin": "https://api.anthropic.com",
        "pool": "context-anthropic-owned",
    }
    inventory["profiles"].append(
        {
            "endpoint_id": "context-anthropic",
            "model": "claude-haiku-4-5-20251001",
            "profile": "anthropic-haiku45-messages-v1",
        }
    )
    service.budgets = BudgetAuthority(BudgetInventory.model_validate(inventory))
