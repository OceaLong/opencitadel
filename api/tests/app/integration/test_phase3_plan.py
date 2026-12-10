# ruff: noqa: F401,F811 -- owned PostgreSQL fixture graph
"""Phase 3 acceptance (P3-08): plan_required round 0 and the plan as a protected source.

Real admission, workers, projector, context.prepare (source validation at the
model call's permit) and the plan store on PostgreSQL; the model is scripted.
"""

import json

import pytest

from app.domain.services.tools.plan_tool import PLAN_CALL_INPUT, PlanTool
from app.infrastructure.execution.postgres_run_plans import PostgresRunPlanStore, read_run_plan
from tests.app.infrastructure.repositories.test_context_physical_dispatch import (
    budget_binding_fixture,
    compact_runtime,
    configurations,
    datasets,
    fresh_f07_database,
    isolated_database,
    object_sessions,
)
from tests.app.integration.test_phase3_round_batches import (
    Harness,
    RoundTools,
    _call,
    _prepared_manifests,
    _runtime,
    v3_handler_closure,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("fresh_f07_database")]

PLAN_ITEMS = [
    {"item_id": "facts", "title": "Collect the facts"},
    {"item_id": "report", "title": "Write the report", "depends_on": ["facts"]},
]
PLAN_TURNS = [
    [
        {
            "id": "plan-0",
            "type": "function",
            "function": {"name": "plan_write", "arguments": json.dumps({"items": PLAN_ITEMS})},
        },
        _call("read-0", "lookup", 0),
    ],
]


def _with_plan_tool(h):
    """The fixture builds its own packs; add the plan pack as the catalog assembles it."""
    r = h.r
    store = PostgresRunPlanStore(lambda: r.uow(r.auth))
    build = r.catalog._build

    async def with_plan(payload, context):
        built = await build(payload, context)
        built.packs.append(
            PlanTool(
                store=store,
                scope=context.run.owner_scope,
                run_id=context.run.run_id,
                committed=context.run.plan_head,
                call_input=payload.get(PLAN_CALL_INPUT),
                activity_id=context.activity_id,
            )
        )
        return built

    r.catalog._build = with_plan
    r.catalog._run_plans = store


def _tool_names(wire):
    return {item["function"]["name"] for item in wire.get("tools") or ()}


@pytest.mark.parametrize(
    "compact_runtime",
    [_runtime(PLAN_TURNS, agent_policy={"plan_required": True, "plan_threshold_rounds": 1})],
    indirect=True,
)
async def test_p3_a19_plan_required_run_plans_first_then_sees_its_plan(compact_runtime):
    h = await Harness(compact_runtime, RoundTools()).start()
    _with_plan_tool(h)
    try:
        done = await h.drive(lambda s: s.status.value in {"completed", "failed", "cancelled"})
    finally:
        await h.close()
    assert done.status.value == "completed", (done.status, done.activity_failure_codes)
    assert done.plan_head is not None
    assert done.plan_head.version == 1

    first, second = h.r.responses.main[:2]
    # Round 0: plan_write and read-only tools only; plan_update and writes wait.
    assert "plan_write" in _tool_names(first)
    assert "plan_update" not in _tool_names(first)
    assert "lookup" in _tool_names(first)
    assert not any(m.get("content", "").startswith("Current plan") for m in first["messages"])
    # Round 1: the full catalog, and the recorded plan right after the platform text.
    assert {"plan_write", "plan_update"} <= _tool_names(second)
    contents = [m.get("content") for m in second["messages"]]
    plan_text = next(c for c in contents if isinstance(c, str) and c.startswith("Current plan"))
    assert "- facts [pending] Collect the facts" in plan_text
    assert "- report [pending] Write the report (after: facts)" in plan_text
    # Run-independent: the model never sees the plan id or digest.
    assert done.plan_head.digest not in json.dumps(second)
    assert str(done.plan_head.plan_id) not in json.dumps(second)

    manifests = [m for m in await _prepared_manifests(h.r, done) if m is not None]
    assert manifests[0].exposure_set is not None
    assert manifests[0].exposure_set.reason == "plan_required"
    plan_refs = [ref for ref in manifests[-1].sources if ref.kind == "plan"]
    assert [ref.source_id for ref in plan_refs] == [f"plan:{done.plan_head.digest}:{done.run_id}"]
    assert manifests[-1].handle_of(plan_refs[0].source_id) == "plan"

    # The API role reads the recorded head and its version under tenant RLS.
    async with h.r.api_uow() as work:
        stored = await read_run_plan(work.db_session, done.run_id)
    assert stored["head"]["digest"] == done.plan_head.digest
    assert [item["version"] for item in stored["versions"]] == [1]
    assert stored["versions"][0]["body"]["items"][1]["depends_on"] == ["facts"]
