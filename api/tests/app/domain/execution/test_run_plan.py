"""P3-08: ``RunPlan`` versions, ``plan_write`` / ``plan_update`` and ``PlanVersionProduced``."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.application.execution.decisions.base import command
from app.domain.execution.run import InvalidRunTransitionError
from app.domain.execution.run_plan import (
    PlanHead,
    RunPlan,
    new_plan,
    plan_id_for,
    update_item,
)
from app.domain.models.scope import OwnerScope
from app.domain.models.tool_policy import ToolEffect
from app.domain.services.tools.errors import ToolInvocationError
from app.domain.services.tools.plan_tool import PLAN_CALL_INPUT, PLAN_UPDATE, PLAN_WRITE, PlanTool
from tests.app.application.execution.test_agent_v3_decisions import (
    _apply,
    _call,
    _declared,
    _next,
    _run_to_model,
    _settle,
    _tool_id,
    ro,
)
from tests.app.application.execution.test_agent_v3_decisions import _state as v3_state

RUN = UUID("00000000-0000-0000-0000-0000000000a1")
SCOPE = OwnerScope.personal("user-1")
ITEMS = [
    {"item_id": "a", "title": "Read the logs"},
    {"item_id": "b", "title": "Fix the bug", "depends_on": ["a"]},
]


class _MemoryStore:
    def __init__(self):
        self.rows: dict[str, tuple[UUID, RunPlan, UUID]] = {}

    async def put(self, scope, run_id, plan, *, activity_id):
        self.rows.setdefault(plan.digest, (run_id, plan, activity_id))

    async def get(self, scope, run_id, digest):
        row = self.rows.get(digest)
        return row[1] if row is not None and row[0] == run_id else None

    async def for_activity(self, scope, run_id, activity_id):
        return next(
            (
                plan
                for owner, plan, by in self.rows.values()
                if (owner, by) == (run_id, activity_id)
            ),
            None,
        )

    async def head(self, scope, run_id):
        plans = [plan for owner, plan, _ in self.rows.values() if owner == run_id]
        return max(plans, key=lambda plan: plan.version, default=None)


def _base(plan):
    return {"version": plan.version, "digest": plan.digest} if plan is not None else None


def _tool(store, *, committed=None, round_index=0, base=None, activity=None, call_input=...):
    return PlanTool(
        store=store,
        scope=SCOPE,
        run_id=RUN,
        committed=committed,
        call_input={"round": round_index, "plan_base": _base(base)}
        if call_input is ...
        else call_input,
        activity_id=activity or uuid4(),
    )


# --- RunPlan ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_plan_write_creates_v1_and_replan_v2_keeps_v1_readable():
    first = new_plan(RUN, ITEMS, round_index=0, previous=None)
    assert (first.version, first.created_from_round) == (1, 0)
    assert first.plan_id == plan_id_for(RUN)
    assert [item.status for item in first.items] == ["pending", "pending"]
    # Deterministic content address.
    assert new_plan(RUN, ITEMS, round_index=0, previous=None).digest == first.digest
    second = new_plan(RUN, [{"item_id": "c", "title": "Ship"}], round_index=3, previous=first)
    assert (second.plan_id, second.version, second.created_from_round) == (first.plan_id, 2, 3)
    assert second.digest != first.digest

    # Through the tool: the replan is a new version, v1 stays readable by digest.
    store = _MemoryStore()
    tool = _tool(store)
    written = await tool.invoke(PLAN_WRITE, items=ITEMS)
    assert written.success is True
    assert written.data == first.model_view()
    assert tool.kernel_state(PLAN_WRITE, written) == {
        "plan_head": {
            "plan_id": str(first.plan_id),
            "version": 1,
            "digest": first.digest,
            "created_from_round": 0,
        }
    }
    replan = _tool(store, committed=first.head(), round_index=3, base=first)
    rewritten = await replan.invoke(PLAN_WRITE, items=[{"item_id": "c", "title": "Ship"}])
    assert rewritten.data["version"] == 2
    assert await store.get(SCOPE, RUN, first.digest) == first
    assert (await store.head(SCOPE, RUN)).digest == second.digest


def test_p3_plan_model_view_is_run_independent():
    one = new_plan(RUN, ITEMS, round_index=0, previous=None)
    other = new_plan(uuid4(), ITEMS, round_index=0, previous=None)
    assert one.digest != other.digest
    assert one.model_view() == other.model_view()
    assert str(one.plan_id) not in str(one.model_view())


def test_p3_plan_update_only_changes_status_and_note():
    plan = new_plan(RUN, [*ITEMS[:1], {**ITEMS[1], "note": "keep"}], round_index=0, previous=None)
    updated = update_item(plan, "a", "done", "logs read", round_index=1)
    assert (updated.version, updated.created_from_round, updated.plan_id) == (2, 1, plan.plan_id)
    assert updated.items[0].model_dump() == {
        **plan.items[0].model_dump(),
        "status": "done",
        "note": "logs read",
    }
    assert updated.items[1] == plan.items[1]
    # note=None keeps the existing note.
    assert update_item(plan, "b", "in_progress", round_index=1).items[1].note == "keep"
    with pytest.raises(ValueError, match="PLAN_ITEM_IMMUTABLE"):
        update_item(plan, "a", "done", round_index=1, title="Another title")
    with pytest.raises(ValueError, match="PLAN_ITEM_NOT_FOUND"):
        update_item(plan, "zz", "done", round_index=1)
    with pytest.raises(ValidationError):
        update_item(plan, "a", "finished", round_index=1)


@pytest.mark.parametrize(
    "items",
    [
        [],
        [{"item_id": "a", "title": "x"}, {"item_id": "a", "title": "y"}],
        [{"item_id": "a", "title": "x", "depends_on": ["missing"]}],
        [{"item_id": "a", "title": "x", "depends_on": ["a"]}],
        [{"item_id": "a", "title": ""}],
        [{"item_id": "a" * 65, "title": "x"}],
        [{"item_id": "a", "title": "x", "note": "n" * 1001}],
        [{"item_id": f"i{index}", "title": "x"} for index in range(65)],
    ],
)
def test_p3_plan_rejects_invalid_items(items):
    with pytest.raises(ValueError, match=r"PLAN_|validation error"):
        new_plan(RUN, items, round_index=0, previous=None)


def test_p3_stored_plan_body_is_digest_verified():
    plan = new_plan(RUN, ITEMS, round_index=0, previous=None)
    body = plan.model_dump(mode="json")
    assert RunPlan.model_validate(body) == plan
    body["items"][0]["status"] = "done"
    with pytest.raises(ValidationError, match="PLAN_DIGEST_MISMATCH"):
        RunPlan.model_validate(body)


# --- PlanTool --------------------------------------------------------------


def test_p3_plan_tools_are_kernel_state_and_approval_free():
    tool = _tool(_MemoryStore())
    for name in (PLAN_WRITE, PLAN_UPDATE):
        descriptor = tool.get_tool_descriptor(name)
        assert descriptor.policy.effect is ToolEffect.KERNEL_STATE
        assert descriptor.policy.concurrency_group == "plan"
        assert descriptor.policy.requires_approval() is False


@pytest.mark.asyncio
async def test_p3_plan_update_tool_builds_on_the_expected_base_and_fails_typed():
    store = _MemoryStore()
    with pytest.raises(ToolInvocationError, match="PLAN_NOT_FOUND"):
        await _tool(store).invoke(PLAN_UPDATE, item_id="a", status="done")
    first = new_plan(RUN, ITEMS, round_index=2, previous=None)
    await _tool(store, round_index=2).invoke(PLAN_WRITE, items=ITEMS)
    # A later plan call of the same round builds on the base the planner passes.
    tool = _tool(store, round_index=2, base=first)
    result = await tool.invoke(PLAN_UPDATE, item_id="a", status="done")
    assert result.data == {
        "version": 2,
        "item": {**first.items[0].model_dump(mode="json"), "status": "done"},
    }
    assert tool.kernel_state(PLAN_UPDATE, result)["plan_head"]["version"] == 2
    with pytest.raises(ToolInvocationError, match="PLAN_ITEM_NOT_FOUND"):
        await _tool(store, round_index=2, base=first).invoke(
            PLAN_UPDATE, item_id="zz", status="done"
        )
    with pytest.raises(ToolInvocationError, match="PLAN_INVALID: status"):
        await _tool(store, round_index=2, base=first).invoke(
            PLAN_UPDATE, item_id="a", status="finished"
        )


@pytest.mark.asyncio
async def test_p3_plan_update_refuses_immutable_and_unknown_arguments():
    store = _MemoryStore()
    first = new_plan(RUN, ITEMS, round_index=0, previous=None)
    await store.put(SCOPE, RUN, first, activity_id=uuid4())
    tool = _tool(store, base=first)
    with pytest.raises(
        ToolInvocationError, match="PLAN_ITEM_IMMUTABLE: depends_on, title"
    ) as error:
        await tool.invoke(PLAN_UPDATE, item_id="a", status="done", title="x", depends_on=[])
    assert error.value.kind == "invalid_arguments"
    with pytest.raises(ToolInvocationError, match="PLAN_ARGUMENT_UNKNOWN: plan_id"):
        await tool.invoke(PLAN_WRITE, items=ITEMS, plan_id="x")
    # Nothing was stored by the refused calls.
    assert len(store.rows) == 1


@pytest.mark.asyncio
async def test_p3_plan_update_result_stays_small_for_a_maximal_plan():
    import json

    items = [
        {
            "item_id": f"{index:02d}" + "i" * 62,
            "title": "t" * 200,
            "note": "n" * 1000,
            "depends_on": [f"{other:02d}" + "i" * 62 for other in range(index)][:64],
        }
        for index in range(64)
    ]
    store = _MemoryStore()
    written = await _tool(store).invoke(PLAN_WRITE, items=items)
    plan = new_plan(RUN, items, round_index=0, previous=None)
    updated = await _tool(store, base=plan).invoke(
        PLAN_UPDATE, item_id=items[0]["item_id"], status="done"
    )
    write_bytes = len(json.dumps(written.data))
    update_bytes = len(json.dumps(updated.data))
    # plan_update carries one item, never the plan: bounded by one item's size.
    assert update_bytes < 1_500
    assert write_bytes > 100 * update_bytes
    # plan_write's full plan is bounded by the schema limits.
    assert write_bytes < 400_000


@pytest.mark.asyncio
async def test_p3_rerun_of_the_same_plan_call_returns_its_stored_version():
    store = _MemoryStore()
    activity = uuid4()
    first = await _tool(store, activity=activity).invoke(PLAN_WRITE, items=ITEMS)
    # The same Activity re-run (lease lost after the put) gets its version back,
    # even with different arguments; nothing new is stored.
    tool = _tool(store, activity=activity)
    again = await tool.invoke(PLAN_WRITE, items=[{"item_id": "z", "title": "Other"}])
    assert again.data == first.data
    assert len(store.rows) == 1
    head = tool.kernel_state(PLAN_WRITE, again)["plan_head"]
    assert head["digest"] == new_plan(RUN, ITEMS, round_index=0, previous=None).digest
    # A retry attempt (new Activity) on the same base yields the same digest.
    retried = _tool(store)
    await retried.invoke(PLAN_WRITE, items=ITEMS)
    assert retried.kernel_state(PLAN_WRITE, again)["plan_head"] == head
    assert len(store.rows) == 1


@pytest.mark.asyncio
async def test_p3_stored_then_failed_call_never_poisons_a_later_call():
    store = _MemoryStore()
    recorded = new_plan(RUN, ITEMS, round_index=0, previous=None)
    await store.put(SCOPE, RUN, recorded, activity_id=uuid4())
    # Stored by a plan call that then failed: never recorded, never a base.
    dangling = update_item(recorded, "a", "blocked", round_index=1)
    await store.put(SCOPE, RUN, dangling, activity_id=uuid4())
    tool = _tool(store, committed=recorded.head(), round_index=1, base=recorded)
    result = await tool.invoke(PLAN_UPDATE, item_id="a", status="done")
    assert result.data["version"] == 2
    assert result.data["item"]["status"] == "done"
    assert tool.kernel_state(PLAN_UPDATE, result)["plan_head"]["digest"] != dangling.digest


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unstored", "older_than_head", "head_missing", "wrong_version"])
async def test_p3_plan_tool_refuses_a_base_mismatch(case):
    store = _MemoryStore()
    first = new_plan(RUN, ITEMS, round_index=0, previous=None)
    second = update_item(first, "a", "done", round_index=1)
    await store.put(SCOPE, RUN, first, activity_id=uuid4())
    await store.put(SCOPE, RUN, second, activity_id=uuid4())
    committed, base = {
        "unstored": (first.head(), update_item(first, "b", "done", round_index=1)),
        "older_than_head": (second.head(), first),
        "head_missing": (first.head(), None),
        "wrong_version": (first.head(), None),
    }[case]
    call_input = (
        {"round": 1, "plan_base": {"version": 3, "digest": second.digest}}
        if case == "wrong_version"
        else ...
    )
    tool = _tool(store, committed=committed, round_index=1, base=base, call_input=call_input)
    with pytest.raises(ToolInvocationError, match="PLAN_BASE_MISMATCH") as error:
        await tool.invoke(PLAN_UPDATE, item_id="a", status="blocked")
    assert error.value.kind == "execution_failed"
    assert len(store.rows) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call_input",
    [
        None,
        {"round": 0},
        {"plan_base": None},
        {"round": -1, "plan_base": None},
        {"round": "0", "plan_base": None},
        {"round": 0, "plan_base": {"version": 1}},
        {"round": 0, "plan_base": {"version": "1", "digest": "a" * 64}},
    ],
)
async def test_p3_plan_tool_fails_closed_without_the_planner_input(call_input):
    from app.domain.execution.tool_contract import ToolPreparationFailed

    store = _MemoryStore()
    with pytest.raises(ToolPreparationFailed):
        await _tool(store, call_input=call_input).invoke(PLAN_WRITE, items=ITEMS)
    no_activity = PlanTool(
        store=store,
        scope=SCOPE,
        run_id=RUN,
        committed=None,
        call_input={"round": 0, "plan_base": None},
        activity_id=None,
    )
    with pytest.raises(ToolPreparationFailed):
        await no_activity.invoke(PLAN_WRITE, items=ITEMS)
    assert store.rows == {}


@pytest.mark.asyncio
async def test_p3_plan_tool_without_a_result_declares_no_kernel_state():
    tool = _tool(_MemoryStore())
    assert tool.kernel_state(PLAN_WRITE, None) is None
    assert tool.kernel_state("other", None) is None


# --- RecordPlanVersion / PlanVersionProduced --------------------------------


def _running_with_plan_call(outcomes=None):
    outcomes = {} if outcomes is None else outcomes
    state, _ = _run_to_model(v3_state(), outcomes)
    activity = uuid4()
    return _settle(state, activity, outcomes), activity


def _record(state, plan, activity, **overrides):
    return command(
        state,
        "RecordPlanVersion",
        {
            "plan_id": str(plan.plan_id),
            "version": plan.version,
            "digest": plan.digest,
            "created_from_round": plan.created_from_round,
            "activity_id": str(activity),
            **overrides,
        },
    )


def test_p3_plan_version_produced_requires_monotonic_version():
    state, activity = _running_with_plan_call()
    first = new_plan(state.run_id, ITEMS, round_index=0, previous=None)
    second = update_item(first, "a", "done", round_index=1)
    third = update_item(second, "b", "done", round_index=1)
    with pytest.raises(InvalidRunTransitionError):
        _apply(state, _record(state, second, activity))
    state = _apply(state, _record(state, first, activity))
    assert state.plan_head == PlanHead(
        plan_id=first.plan_id, version=1, digest=first.digest, created_from_round=0
    )
    # Recording the head again is an idempotent no-op.
    before = state.stream_version
    assert _apply(state, _record(state, first, activity)).stream_version == before
    with pytest.raises(InvalidRunTransitionError):
        _apply(state, _record(state, third, activity))
    state = _apply(state, _record(state, second, activity))
    assert state.plan_head.version == 2
    with pytest.raises(InvalidRunTransitionError):
        _apply(state, _record(state, first, activity))


def test_p3_plan_version_produced_event_payload_and_trust_checks():
    from app.domain.execution.commands import CommandEnvelope
    from app.domain.execution.run import RunAggregate
    from tests.app.application.execution.test_agent_v3_decisions import NOW

    state, activity = _running_with_plan_call()
    plan = new_plan(state.run_id, ITEMS, round_index=0, previous=None)
    registered = _record(state, plan, activity)
    envelope = CommandEnvelope(
        command_id=registered.command_id,
        command_type=registered.command_type,
        command_schema_version=registered.command_schema_version,
        stream_type="run",
        stream_id=str(state.run_id),
        expected_stream_version=registered.expected_stream_version,
        owner_user_id=state.owner_user_id,
        team_id=state.team_id,
        correlation_id=state.correlation_id,
        causation_id=None,
        issued_at=NOW,
        payload=registered.payload,
    )
    (event,) = RunAggregate().decide(state, envelope).events
    assert event.event_type == "PlanVersionProduced"
    assert event.public_payload == registered.payload
    assert event.internal_payload == {}
    # Another Run's plan id, an unsettled activity, a malformed digest: refused.
    other = new_plan(uuid4(), ITEMS, round_index=0, previous=None)
    with pytest.raises(InvalidRunTransitionError):
        _apply(state, _record(state, other, activity))
    with pytest.raises(InvalidRunTransitionError):
        _apply(state, _record(state, plan, uuid4()))
    # A plan call of an earlier generation (before RetryRun) names nothing new.
    retried = state.model_copy(update={"retry_generation": 1})
    with pytest.raises(InvalidRunTransitionError):
        _apply(retried, _record(retried, plan, activity))
    with pytest.raises(ValidationError):
        _apply(state, _record(state, plan, activity, digest="not-a-digest"))


# --- v3 planner -------------------------------------------------------------


def _plan(call_id):
    return _call(call_id, name=PLAN_WRITE, group="plan", effect="kernel_state")


_EARLIER = UUID("00000000-0000-0000-0000-0000000000e1")


def _plan_state(plan):
    head = plan.head()
    return {"kernel_state": {"plan_head": head.model_dump(mode="json")}}


def test_p3_planner_records_plan_versions_before_exposure_and_next_round():
    state, outcomes, _ = _declared([_plan("p1"), ro("s"), _plan("p2")])
    first = new_plan(state.run_id, ITEMS, round_index=0, previous=None)
    second = update_item(first, "a", "done", round_index=0)
    p1, p2 = _tool_id(state, 0, 0, "p1"), _tool_id(state, 0, 2, "p2")
    state = _settle(state, p1, outcomes, _plan_state(first))
    state = _settle(
        state,
        _tool_id(state, 0, 1, "s"),
        outcomes,
        {"kernel_state": {"exposed_deferred_tools": ["mcp__a"]}},
    )
    # A round still in flight records nothing (the serial plan call goes next).
    pending = _next(state, outcomes)
    assert pending.command_type == "RequestActivity"
    assert pending.payload["activity_id"] == str(p2)
    # p2 builds on p1's version (succeeded earlier in the round).
    assert pending.payload["input_payload"]["plan_base"] == _base(first)
    state = _settle(state, p2, outcomes, _plan_state(second))
    recorded = _next(state, outcomes)
    assert recorded.command_type == "RecordPlanVersion"
    assert recorded.payload == {
        "plan_id": str(first.plan_id),
        "version": 1,
        "digest": first.digest,
        "created_from_round": 0,
        "activity_id": str(p1),
    }
    state = _apply(state, recorded)
    recorded = _next(state, outcomes)
    assert (recorded.payload["version"], recorded.payload["activity_id"]) == (2, str(p2))
    state = _apply(state, recorded)
    assert state.plan_head.digest == second.digest
    assert _next(state, outcomes).command_type == "RecordToolExposure"


def test_p3_planner_passes_the_recorded_head_as_base_to_the_first_plan_call():
    state, _outcomes, declaration = _declared([_plan("p1"), ro("s")])
    p1 = _tool_id(state, 0, 0, "p1")
    calls = {call["activity_id"]: call for call in declaration.payload["calls"]}
    assert calls[str(p1)]["input_payload"]["plan_base"] is None
    # Only plan-group calls carry a base.
    assert "plan_base" not in calls[str(_tool_id(state, 0, 1, "s"))]["input_payload"]


def test_p3_planner_never_builds_on_a_failed_plan_call():
    state, outcomes, _ = _declared([_plan("p1"), _plan("p2")])
    first = new_plan(state.run_id, ITEMS, round_index=0, previous=None)
    # The recorded head, from a plan call of an earlier round.
    state = _settle(state, _EARLIER, outcomes)
    state = _apply(state, _record(state, first, _EARLIER))
    # p1 stored a version but its result failed: no kernel state to build on.
    p1, p2 = _tool_id(state, 0, 0, "p1"), _tool_id(state, 0, 1, "p2")
    state = _settle(state, p1, outcomes, None)
    request = _next(state, outcomes)
    assert request.payload["activity_id"] == str(p2)
    assert request.payload["input_payload"]["plan_base"] == _base(first)
    second = update_item(first, "a", "done", round_index=0)
    state = _settle(state, p2, outcomes, _plan_state(second))
    recorded = _next(state, outcomes)
    assert (recorded.payload["version"], recorded.payload["activity_id"]) == (2, str(p2))
    assert recorded.payload["digest"] == second.digest


def test_p3_retried_plan_call_with_the_same_base_is_recorded():
    """A re-run plan call yields the same digest (same base, arguments, round): recorded once."""
    state, outcomes, _ = _declared([_plan("p1")])
    first = new_plan(state.run_id, ITEMS, round_index=0, previous=None)
    again = new_plan(state.run_id, ITEMS, round_index=0, previous=None)
    assert again.digest == first.digest
    p1 = _tool_id(state, 0, 0, "p1")
    state = _settle(state, p1, outcomes, _plan_state(again))
    recorded = _next(state, outcomes)
    assert recorded.payload["digest"] == first.digest
    state = _apply(state, recorded)
    assert state.plan_head.digest == first.digest


def test_p3_planner_skips_unrecordable_and_untrusted_plan_state():
    state, outcomes, _ = _declared([_plan("p1"), _plan("p2")])
    first = new_plan(state.run_id, ITEMS, round_index=0, previous=None)
    gap = update_item(update_item(first, "a", "done", round_index=0), "b", "done", round_index=0)
    state = _settle(state, _tool_id(state, 0, 0, "p1"), outcomes, _plan_state(gap))
    state = _settle(
        state,
        _tool_id(state, 0, 1, "p2"),
        outcomes,
        {"kernel_state": {"plan_head": {"version": "1"}}},
    )
    following = _next(state, outcomes)
    assert following.payload["activity_type"] == "context.prepare"


# --- catalog assembly and the trusted adapter ---------------------------------


@pytest.mark.asyncio
async def test_p3_plan_pack_only_for_plan_recording_pins_with_a_store():
    from types import SimpleNamespace

    from app.application.execution.agent_tool_catalog import _assemble_plan
    from tests.app.application.execution.test_agent_tool_catalog import CONTEXT, _pinned

    store = _MemoryStore()
    with_store = SimpleNamespace(_run_plans=store)
    v3 = _pinned(3)
    v3 = v3.model_copy(
        update={"run": v3.run.model_copy(update={"plan_head": None})},
    )
    v3 = v3.model_copy(update={"activity_id": uuid4()})
    site = SimpleNamespace(context=v3, payload={PLAN_CALL_INPUT: {"round": 4, "plan_base": None}})
    (pack,) = await _assemble_plan(with_store, site)
    assert isinstance(pack, PlanTool)
    assert (pack._call, pack._run_id, pack._activity_id) == (
        (4, None),
        v3.run.run_id,
        v3.activity_id,
    )
    # A build without the planner's input (model.call catalog) still lists the
    # tools; invoking them fails closed.
    (listed,) = await _assemble_plan(with_store, SimpleNamespace(context=v3, payload={}))
    assert listed._call is None
    assert await _assemble_plan(SimpleNamespace(_run_plans=None), site) == []
    for context in (_pinned(1), _pinned(2), CONTEXT):
        assert await _assemble_plan(with_store, SimpleNamespace(context=context, payload={})) == []


@pytest.mark.asyncio
async def test_p3_catalog_attaches_plan_head_as_trusted_kernel_state(monkeypatch):
    from app.application.execution.agent_tool_catalog import _BuiltCatalog
    from tests.app.application.execution.test_agent_tool_catalog import _bound, _catalog, _pinned

    store = _MemoryStore()
    v3 = _pinned(3)
    catalog, _, _ = _catalog(None)
    pack = PlanTool(
        store=store,
        scope=SCOPE,
        run_id=v3.run.run_id,
        committed=None,
        call_input={"round": 0, "plan_base": None},
        activity_id=uuid4(),
    )

    async def fake_build(payload, context):
        return _BuiltCatalog(packs=[pack], retrieval=[], fingerprint="fp")

    monkeypatch.setattr(catalog, "_build", fake_build)
    snapshot = await catalog.definitions({}, v3)
    assert snapshot.tool_names == (PLAN_UPDATE, PLAN_WRITE)
    assert {item.requires_approval for item in snapshot.definitions} == {False}
    arguments = {"items": ITEMS}
    bound = await _bound(catalog, {}, v3, PLAN_WRITE, arguments)
    result = await catalog.invoke({}, v3, name=PLAN_WRITE, arguments=arguments, **bound)
    plan = new_plan(v3.run.run_id, ITEMS, round_index=0, previous=None)
    assert result["data"] == plan.model_view()
    assert result["_kernel_state"] == {"plan_head": plan.head().model_dump(mode="json")}
    assert await store.get(SCOPE, v3.run.run_id, plan.digest) == plan


@pytest.mark.asyncio
@pytest.mark.parametrize("has_base", [True, False])
async def test_p3_tool_call_hands_the_planner_round_and_base_to_the_catalog(has_base):
    from app.application.execution.activities.tool_call import ToolCallActivityHandler
    from tests.app.application.execution.test_conversation_activities import (
        CONTEXT as TOOL_CONTEXT,
    )
    from tests.app.application.execution.test_conversation_activities import (
        Catalog,
        Objects,
        request,
    )

    seen = []

    class _PlanCatalog(Catalog):
        async def invoke(self, payload, context, *, name, arguments, **_):
            seen.append(payload)
            return {"success": True, "data": {}}

    base = {"version": 1, "digest": "a" * 64}
    objects = Objects()
    # A plan input smuggled into the loaded (Run input) payload never survives.
    smuggled = {"round": 9, "plan_base": {"version": 7, "digest": "b" * 64}}
    objects.input = {**objects.input, PLAN_CALL_INPUT: smuggled}
    handler = ToolCallActivityHandler(objects=objects, tools=_PlanCatalog())
    outcome = await handler.execute(
        request(
            "tool.call",
            input_payload={
                "round": 3,
                **({"plan_base": base} if has_base else {}),
                "tool_call": {
                    "call_id": "c",
                    "name": PLAN_WRITE if has_base else "search_web",
                    "arguments": {"items": []} if has_base else {"query": "x"},
                },
            },
        ),
        TOOL_CONTEXT,
    )
    assert outcome.status == "succeeded"
    if has_base:
        assert seen[0][PLAN_CALL_INPUT] == {"round": 3, "plan_base": base}
    else:
        assert PLAN_CALL_INPUT not in seen[0]
